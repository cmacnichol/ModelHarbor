"""Codecs and voice files of speech models (issue 471): linked by hand, stored once, following
the models that use them, and named to a front door only in a role it knows. File names and
sizes are of real repositories, read 2027-01-01; the bytes on the tiers are small stand-ins."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import httpx
import pytest
from databases import database_url, on_postgresql
from front_door import load_elsewhere, unload_elsewhere
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, inspect, select, text
from test_apply_updates import NEW as NEW_WEIGHTS
from test_apply_updates import OLD as OLD_WEIGHTS
from test_apply_updates import REV2, _check, _install, _make, _served
from test_automation import _call
from test_behind_berth import _engine, _other, scene  # noqa: F401  (fixture)
from test_front_door_roles import _ask, _prepare
from test_ready import (  # noqa: F401  (fixtures)
    _auth,
    _files,
    _front_door,
    _moves,
    _set,
    _shown,
    env,
)

from modelharbor import schema
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.listener import ReadyListener
from modelharbor.agent.local import copy_dir
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import make_engine, new_session
from modelharbor.mcp_server import build
from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate
from modelharbor.tiers.state import in_use_ids

CODEC = "qwen3-tts-tokenizer-12hz.gguf"       # cstr/qwen3-tts-tokenizer-12hz-GGUF, 344e2795
CODEC_BYTES = 358_453_280
SMALL = "qwen3-tts-0.6b-customvoice-q8_0.gguf"
LARGE = "qwen3-tts-1.7b-customvoice-q8_0.gguf"
VOICE = "qwen3-tts-voice-1.7b.gguf"
OLD_ROLES = "model,mmproj,draft,ple"
ROLES = OLD_ROLES + ",codec,voice"


def _put(alias: str, file: str, on: tuple[str, ...] = ("flash",), size: int = 1000) -> int:
    """A GGUF artifact of one file, with a real copy on each tier in `on`."""
    data = (alias.encode() * size)[:size]
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="gguf", revision="a" * 40,
                       total_bytes=size)
        session.add(art)
        art.files.append(ArtifactFile(path=file, size=size,
                                      sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            target = copy_dir(tier, art) / file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                             state=CopyState.verified, verified_at=utcnow()))
        session.commit()
        return art.id


def _speech(client, model: int) -> dict[str, dict]:
    r = client.get(f"/api/catalog/artifacts/{model}/speech-files")
    assert r.status_code == 200, r.text
    return {k["kind"]: k for k in r.json()}


def _link(client, model: int, file: int, kind: str = "codec", **more):
    return client.post(f"/api/catalog/artifacts/{model}/speech-files",
                       json={"file_id": file, "kind": kind, **more})


def _linked(client, model: int, file: int, kind: str = "codec") -> None:
    r = _link(client, model, file, kind)
    assert r.status_code == 200, r.text


def _unlink(client, model: int, file: int):
    return client.delete(f"/api/catalog/artifacts/{model}/speech-files/{file}")


def _arts(client) -> dict[str, dict]:
    return {a["label"]: a for a in client.get("/api/catalog/artifacts").json()}


def _on(client, alias: str) -> set[str]:
    return {c["tier"] for c in _arts(client)[alias]["copies"] if c["state"] == "verified"}


def _assign(client, model: int, tier: str | None) -> None:
    tiers = {t["name"]: t["id"] for t in client.get("/api/tiers").json()}
    r = client.patch(f"/api/catalog/artifacts/{model}",
                     json={"assigned_tier_id": tiers[tier] if tier else None})
    assert r.status_code == 200, r.text


def _run(worker, times: int = 4) -> None:
    for _ in range(times):
        worker.tick()


@pytest.fixture
def talkers(env):  # noqa: F811
    """Two talkers and their one codec, linked, all on the ready tier."""
    client = env[0]
    small, large, codec = (_put("small", SMALL), _put("large", LARGE), _put("codec", CODEC))
    _linked(client, small, codec)
    _linked(client, large, codec)
    return env, small, large, codec


# ------------------------------------------------------------------ linking
def test_the_user_links_and_unlinks_a_codec(env):  # noqa: F811
    client, _, token, _ = env
    talker, codec = _put("small", SMALL), _put("codec", CODEC)
    plain = _put("chat", "chat-Q8_0.gguf")
    found = _speech(client, talker)["codec"]
    assert found["linked"] is None and found["warning"] is None   # no front door to tell of
    assert [(c["label"], c["named"]) for c in found["candidates"]] == [
        ("codec", True), ("chat", False)]                         # what its name says first
    r = _link(client, talker, codec)
    assert r.status_code == 200 and r.json()["dependencies"] == ["codec"], r.text
    assert _link(client, talker, codec).status_code == 200        # once
    assert _speech(client, talker)["codec"] | {"warning": None} == {
        "kind": "codec", "linked": {"id": codec, "label": "codec"}, "candidates": [],
        "warning": None}
    assert _arts(client)["codec"]["follows"] == ["small"]
    other = _link(client, talker, plain)
    assert other.status_code == 409 and "unlink it first" in other.text
    assert set(_ask(client, token, ROLES)) == {"small", "chat"}   # no model of its own
    assert _unlink(client, talker, codec).json()["dependencies"] == []
    assert _unlink(client, talker, codec).status_code == 404


def test_what_cannot_be_linked_is_refused_with_the_reason(env):  # noqa: F811
    client = env[0]
    talker, codec = _put("small", SMALL), _put("codec", CODEC)
    second = _put("other", LARGE)
    mlx, draft = _put("mlx", "x.gguf"), _put("draft", "mtp-x.gguf")
    two, projector = _put("two", CODEC), _put("eyes", "mmproj-F16.gguf")
    _files(mlx, "config.json", "model.safetensors")
    _files(two, CODEC, "snac_24khz.gguf", format="gguf")
    with new_session() as session:
        session.get(Artifact, draft).role = "draft"
        session.commit()

    def refused(model, file, why, kind="codec"):
        r = _link(client, model, file, kind)
        assert r.status_code == 409 and why in r.json()["detail"], r.text

    refused(talker, talker, "not its own codec")
    refused(talker, mlx, "exactly one file")
    refused(talker, two, "exactly one file")
    refused(talker, projector, "exactly one file")
    refused(talker, codec, "exactly one file", "voice")           # a codec is no voice
    refused(talker, draft, "is a draft")
    refused(draft, codec, "is a draft")
    refused(mlx, codec, "only a GGUF model")
    refused(codec, second, "no model file")
    _linked(client, talker, codec)
    refused(talker, codec, "linked to small already", "voice")
    refused(second, talker, "needs other files itself")
    _linked(client, second, _put("odd", "odd-sound.gguf"))        # a name that says nothing
    odd = _arts(client)["odd"]["id"]
    refused(odd, codec, "codec or voice file of another model")
    for art in (talker, codec):                                   # neither becomes a draft
        r = client.patch(f"/api/catalog/artifacts/{art}", json={"role": "draft"})
        assert r.status_code == 409 and "unlink it first" in r.text
    assert _link(client, talker, 999).status_code == 404


def test_a_front_door_that_does_not_know_the_role_is_warned_of_before(env):  # noqa: F811
    client, _, token, _ = env
    talker, codec = _put("small", SMALL, on=("ssd",)), _put("codec", CODEC, on=("ssd",))
    voice = _put("voice", VOICE, on=("ssd",))
    _front_door(client, token)
    _ask(client, token, OLD_ROLES)
    assert "no longer offered" in _speech(client, talker)["codec"]["warning"]
    assert _speech(client, talker)["voice"]["warning"] is None
    r = _link(client, talker, codec)
    assert r.status_code == 409 and "small is no longer offered" in r.json()["detail"]
    assert _speech(client, talker)["codec"]["linked"] is None
    assert set(_ask(client, token, OLD_ROLES)) == {"small"}       # as before
    _linked(client, talker, voice, "voice")                       # withholds nothing
    assert _link(client, talker, codec, anyway=True).status_code == 200
    assert _shown(client)["small"] == (
        f"small is served with the codec {CODEC}, and the front door has not said that it "
        "knows the role codec")
    assert _unlink(client, talker, codec).status_code == 200
    _ask(client, token, ROLES)
    assert _speech(client, talker)["codec"]["warning"] is None
    _linked(client, talker, codec)
    assert _shown(client)["small"] is None


# ------------------------------------------------------------------ the front door
def test_both_talkers_get_the_one_codec_by_its_own_path(env):  # noqa: F811
    client, _, token, _ = env
    codec = _put("codec", CODEC, on=("ssd",))
    for alias, file in (("small", SMALL), ("large", LARGE)):
        _linked(client, _put(alias, file, on=("ssd",)), codec)
    with new_session() as session:
        session.get(Artifact, codec).total_bytes = CODEC_BYTES
        session.commit()
    listed = _ask(client, token, ROLES)
    assert set(listed) == {"small", "large"}
    for alias, file in (("small", SMALL), ("large", LARGE)):
        files = {"model": f"ssd/hf/org/{alias}/{file}", "codec": f"ssd/hf/org/codec/{CODEC}"}
        assert listed[alias]["files"] == files
        assert listed[alias]["bytes"] == 1000
        assert listed[alias]["dependencies"] == [{
            "alias": "codec", "revision": f"codec@{'a' * 40}", "bytes": CODEC_BYTES,
            "role": "codec"}]
        ready = _prepare(client, token, alias, ROLES)
        assert ready.status_code == 200 and ready.json()["files"] == files
        assert ready.json()["revisions"]["codec"] == f"codec@{'a' * 40}"
    r = _prepare(client, token, "codec", ROLES)
    assert r.status_code == 409 and "follows large, small" in r.json()["reason"]


def test_old_and_new_front_doors_and_agents_never_get_an_incomplete_model(
        env, tmp_path):  # noqa: F811
    client, _, token, sc = env
    _linked(client, _put("small", SMALL, on=("ssd",)), _put("codec", CODEC, on=("ssd",)))

    class Older(ServiceClient):
        def serving_inventory(self, roles=None):
            return super().serving_inventory()

        def serving_prepare(self, body, roles=None):
            return super().serving_prepare(body)

    def ask(through, query):
        listener = ReadyListener(("127.0.0.1", 0), through, berth_token="test-hook",
                                 roots={"ssd": tmp_path}).start()
        try:
            base = f"http://127.0.0.1:{listener.port}"
            args = {"headers": _auth("test-hook"), "trust_env": False, "timeout": 30}
            return (httpx.get(f"{base}/v1/inventory{query}", **args),
                    httpx.post(f"{base}/v1/prepare{query}", **args,
                               json={"alias": "small", "draft": None, "request_id": "x"}))
        finally:
            listener.stop()

    paths = {"model": str(tmp_path / "ssd/hf/org/small" / SMALL),
             "codec": str(tmp_path / "ssd/hf/org/codec" / CODEC)}
    inventory, prepare = ask(sc, f"?roles={ROLES}")
    assert inventory.json()["models"][0]["files"] == paths == prepare.json()["files"]
    older = Older("http://testserver", token, http=client)
    for through, query in ((sc, ""), (sc, f"?roles={OLD_ROLES}"), (older, f"?roles={ROLES}"),
                           (older, "")):
        inventory, prepare = ask(through, query)
        assert inventory.status_code == 200 and inventory.json()["models"] == []
        assert prepare.status_code == 409 and "knows the role codec" in prepare.json()["reason"]


def test_prepare_brings_the_codec_and_is_ready_only_with_it(talkers):
    (client, worker, token, _), *_ = talkers
    assert _prepare(client, token, "small", OLD_ROLES).status_code == 409 and _moves() == []
    assert _prepare(client, token, "small", ROLES).status_code == 202
    _run(worker)
    ready = _prepare(client, token, "small", ROLES)
    assert ready.status_code == 200 and set(ready.json()["files"]) == {"model", "codec"}
    assert _on(client, "codec") == {"ssd", "flash"} and _on(client, "large") == {"flash"}


@pytest.mark.parametrize("spoil", ["two files", "no files", "no copy"])
def test_a_codec_that_cannot_be_named_keeps_its_model_back(env, spoil):  # noqa: F811
    client, _, token, _ = env
    talker, codec = _put("small", SMALL, on=("ssd",)), _put("codec", CODEC, on=("ssd",))
    _linked(client, talker, codec)
    if spoil == "two files":
        _files(codec, CODEC, "snac_24khz.gguf", format="gguf")
    elif spoil == "no files":
        _files(codec, format="gguf")
    else:
        with new_session() as session:
            session.delete(session.scalars(select(Copy).where(Copy.artifact_id == codec)).one())
            session.commit()
    listed = _ask(client, token, ROLES)
    assert listed == {} if spoil != "no copy" else not listed["small"]["on_serving_tier"]
    assert _prepare(client, token, "small", ROLES).status_code != 200


def test_a_voice_is_named_where_it_is_and_never_withholds_a_model(env):  # noqa: F811
    client, worker, token, _ = env
    talker, voice = _put("large", LARGE, on=("ssd",)), _put("voice", VOICE, on=())
    _linked(client, talker, voice, "voice")
    model = {"model": f"ssd/hf/org/large/{LARGE}"}
    # No copy of it anywhere, and roles that do or do not name it: served all the same.
    for roles in (None, OLD_ROLES, ROLES):
        assert _ask(client, token, roles)["large"]["files"] == model
        assert _prepare(client, token, "large", roles).json()["files"] == model
    r = client.post("/api/agent/ready", json={"artifact": "large"}, headers=_auth(token))
    assert r.json()["ready"] is True
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        art = session.get(Artifact, voice)
        session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                         state=CopyState.verified))
        session.commit()
    both = model | {"voice": f"ssd/hf/org/voice/{VOICE}"}
    listed = _ask(client, token, ROLES)["large"]
    assert listed["files"] == both and [d["role"] for d in listed["dependencies"]] == ["voice"]
    assert _prepare(client, token, "large", ROLES).json()["files"] == both
    assert _ask(client, token, OLD_ROLES)["large"]["files"] == model
    _files(voice, VOICE, "qwen3-tts-voice-0.6b.gguf", format="gguf")    # which one?
    assert _ask(client, token, ROLES)["large"]["files"] == model


def test_a_voice_comes_along_with_a_move_and_does_not_hold_it_up(env):  # noqa: F811
    client, worker, _, _ = env
    for alias, on in (("large", ("flash",)), ("stuck", ())):
        talker = _put(alias, LARGE)
        _linked(client, talker, _put(f"{alias}-voice", VOICE, on=on), "voice")
        r = client.post("/api/moves", json={"artifact": alias, "tier": "ssd"})
        assert r.status_code == 201, r.text
        _run(worker)
        assert _on(client, alias) == {"ssd", "flash"}
        assert client.get(f"/api/moves/{r.json()['id']}").json()["state"] == "done"
    assert _on(client, "large-voice") == {"ssd", "flash"} and not _on(client, "stuck-voice")


def test_the_voice_is_planned_after_the_model_and_takes_no_room_from_it():
    tiers = [TierSpec("ssd", 1, 100, 1.0, 0.9, "serving"), TierSpec("flash", 2, 1000, 1.0, 0.9)]
    flash = {"flash": "verified"}
    p = evaluate(tiers, [
        ArtifactView("talker", 80, "pinned", dict(flash), deps=["codec", "voice"],
                     required_deps=["codec", "voice"], optional_deps={"voice"}),
        ArtifactView("codec", 10, "cached", dict(flash)),
        ArtifactView("voice", 30, "cached", dict(flash))], Trigger("manual"))
    assert [(a.op, a.alias) for a in p.actions] == [("copy", "codec"), ("copy", "talker")]


# ------------------------------------------------------------------ one codec, two talkers
def test_the_codec_is_assigned_as_the_hottest_of_its_models(talkers):
    (client, worker, _, _), small, large, _ = talkers
    _assign(client, small, "ssd")
    _assign(client, large, "flash")
    _run(worker)
    assert _arts(client)["codec"]["assigned_tier"] == "ssd"
    assert _on(client, "codec") == {"ssd", "flash"} == _on(client, "small")
    _assign(client, small, "flash")
    _run(worker)
    assert _arts(client)["codec"]["assigned_tier"] == "flash"
    assert _on(client, "codec") == {"flash"} == _on(client, "small")


def test_the_codec_leaves_the_serving_tier_with_the_last_model(talkers):
    (client, worker, _, _), *_ = talkers
    for alias in ("small", "large"):
        assert client.post("/api/moves", json={"artifact": alias, "tier": "ssd"}
                           ).status_code == 201
    _run(worker)
    assert _on(client, "codec") == {"ssd", "flash"}
    with new_session() as session:      # stored once on each tier
        assert session.scalar(select(func.count()).select_from(Copy).join(Artifact).where(
            Artifact.alias == "codec")) == 2
    for alias, left in (("small", {"ssd", "flash"}), ("large", {"flash"})):
        assert client.post("/api/moves", json={"artifact": alias, "tier": "flash"}
                           ).status_code == 201
        _run(worker)
        assert _on(client, alias) == {"flash"} and _on(client, "codec") == left


def test_the_codec_is_removed_with_the_second_talker(talkers):
    (client, worker, _, _), small, large, codec = talkers
    root = Path(worker.settings.tiers[1].root) / "hf/org/codec" / CODEC
    r = client.post(f"/api/catalog/artifacts/{codec}/remove", json={"confirm": "codec"})
    assert r.status_code == 409
    for art, alias, stays in ((small, "small", True), (large, "large", False)):
        r = client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": alias})
        assert r.status_code == 200, r.text
        _run(worker)
        assert _on(client, alias) == set()
        assert (_on(client, "codec") == {"flash"}) is stays and root.exists() is stays
    assert _arts(client)["codec"]["removed"] == "removed"


def test_the_codec_is_in_use_while_either_talker_is(talkers):
    (client, _, _, _), small, large, codec = talkers
    for loaded, other in ((small, large), (large, small)):
        load_elsewhere(loaded)
        with new_session() as session:
            assert in_use_ids(session) == {loaded, codec}
        r = _unlink(client, loaded, codec)
        assert r.status_code == 409 and "is loaded" in r.json()["detail"]
        assert _unlink(client, other, codec).status_code == 200    # not that one's
        _linked(client, other, codec)
    unload_elsewhere()
    with new_session() as session:
        assert in_use_ids(session) == set()


@pytest.mark.parametrize("how", ["own load", "others"])
def test_a_talker_in_or_behind_berth_keeps_the_codec_in_use(scene, how):  # noqa: F811
    talker = scene.installed()                   # `m`
    codec, second = _put("codec", CODEC, on=("ssd", "flash")), _put("second", SMALL)
    for art in (talker, second):                 # this front door has not asked with its roles
        assert _link(scene.client, art, codec, anyway=True).status_code == 200
    if how == "others":
        scene.berth.engines = [_engine([_other(scene.root / "ssd/hf/org/m-GGUF")])]
    else:
        scene.berth.load(dependencies=[{"alias": "codec", "revision": f"codec@{'a' * 40}"}])
    scene.watch()
    with new_session() as session:
        assert in_use_ids(session) == {talker, codec}
    # Unlinked from the other one, it is as much in use as before.
    assert _unlink(scene.client, second, codec).status_code == 200
    _assign(scene.client, talker, "flash")
    scene.run(3)
    assert _on(scene.client, "codec") == {"ssd", "flash"}
    scene.berth.engines, scene.berth.loads = [_engine([])], []
    scene.run(4)
    assert _on(scene.client, "codec") == {"flash"}


# ------------------------------------------------------------------ updates
def test_links_follow_an_update_of_the_codec_and_of_a_talker(talkers):
    (client, *_), small, large, codec = talkers
    with new_session() as session:
        for art in (codec, small):
            new = supersede(session, session.get(Artifact, art))
            new.revision = "b" * 40
            new.files.append(ArtifactFile(path=CODEC if art == codec else SMALL, size=1,
                                          sha256="b" * 64))
            session.commit()
    arts = _arts(client)
    assert arts["codec"]["follows"] == ["large", "small"] and arts["codec"]["id"] != codec
    for alias in ("small", "large"):
        kinds = _speech(client, arts[alias]["id"])
        assert kinds["codec"]["linked"] == {"id": arts["codec"]["id"], "label": "codec"}
    # The superseded talker keeps what it was served with, and no link of it changes.
    old = arts[f"small@{'a' * 8}"]
    assert _unlink(client, old["id"], arts["codec"]["id"]).status_code == 409
    assert _link(client, large, codec).status_code == 409         # a superseded codec


def test_an_update_of_the_codec_waits_while_a_talker_is_loaded(tmp_path):
    client, worker, hub, root = _make(tmp_path)
    codec = _install(hub, ("ssd", "flash"))                        # `m` is the codec here
    talker = _put("talker", SMALL, on=("ssd", "flash"))
    _linked(client, talker, codec)
    load_elsewhere(talker)
    hub.commit(REV2)
    _check(client)
    assert client.post(f"/api/catalog/artifacts/{codec}/update").status_code == 201
    _run(worker)
    assert _served(root, "ssd") == OLD_WEIGHTS == _served(root, "flash")   # as for a model
    unload_elsewhere()
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = None
        session.commit()
    _run(worker)
    assert _served(root, "ssd") == NEW_WEIGHTS


# ------------------------------------------------------------------ MCP
def test_an_mcp_client_links_reads_and_unlinks(env):  # noqa: F811
    client, _, token, _ = env
    talker, codec = _put("small", SMALL), _put("codec", CODEC)
    mcp = build(client)

    def refused(match, tool, **args):
        with pytest.raises(ToolError, match=match):
            asyncio.run(mcp.call_tool(tool, args))

    _front_door(client, token)
    refused("no longer offered", "link_speech_file", model="small", file="codec")
    rows = _call(mcp, "list_speech_files", model="small")
    assert [(r["kind"], r["linked"]) for r in rows] == [("codec", None), ("voice", None)]
    assert rows[0]["candidates"] == [{"alias": "codec", "named": True}] and rows[0]["warning"]
    # Where the codec lives is the user's to change: a link that does is theirs to make.
    _assign(client, talker, "ssd")
    refused("user links it in the Library", "link_speech_file", model="small", file="codec",
            anyway=True)
    assert _arts(client)["small"]["dependencies"] == []
    assert _arts(client)["codec"]["assigned_tier"] is None
    _assign(client, codec, "ssd")
    out = _call(mcp, "link_speech_file", model="small", file="codec", anyway=True)
    assert out == {"alias": "small", "dependencies": ["codec"]}
    assert _call(mcp, "unlink_speech_file", model="small", file="codec")["dependencies"] == []
    _assign(client, codec, "flash")
    _set(client, requests={"ui": "auto", "api": "auto", "agent": "auto", "mcp": "auto"})
    _call(mcp, "link_speech_file", model="small", file="codec", anyway=True)
    assert _arts(client)["codec"]["assigned_tier"] == "ssd"


# ------------------------------------------------------------------ the migration
def test_the_migration_lets_a_dependency_be_a_codec_or_a_voice(tmp_path):
    """From the version before it, with a link of an older kind in place."""
    from alembic import command

    engine = make_engine(database_url(tmp_path, "older"))
    with schema.exclusive(engine, foreign_keys=False) as conn:
        command.upgrade(schema.config(conn), "0010")
        conn.execute(Artifact.__table__.insert(), [
            {"id": n, "alias": f"a{n}", "repo": "org/a", "format": "gguf"} for n in (1, 2, 3, 4)])
        conn.execute(text("INSERT INTO dependency (id, artifact_id, requires_id, kind) "
                          "VALUES (1, 1, 2, 'draft')"))
    if on_postgresql():
        with engine.connect() as conn:
            [kinds] = [e["labels"] for e in inspect(conn).get_enums()
                       if e["name"] == "dependencykind"]
            assert "codec" not in kinds
    schema.upgrade(engine)
    with engine.begin() as conn:
        conn.execute(Dependency.__table__.insert(), [
            {"id": 2, "artifact_id": 1, "requires_id": 3, "kind": DependencyKind.codec},
            {"id": 3, "artifact_id": 1, "requires_id": 4, "kind": DependencyKind.voice}])
        assert conn.scalars(select(Dependency.kind).order_by(Dependency.id)).all() == [
            DependencyKind.draft, DependencyKind.codec, DependencyKind.voice]
    engine.dispose()

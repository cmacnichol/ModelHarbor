"""Engine support (issue 235; docs/host-agent.md, "Engine support"): what engines were seen to
load and what the user marked, in the Library and in the front door's inventory. Reports go in
through the agent's own route; no engine is contacted."""

from __future__ import annotations

import datetime as dt

import pytest
from databases import database_url, forget_version
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from test_api import _relock
from test_downloads import REV as COMMIT
from test_downloads import REV2, _start, _tiers
from test_downloads import _make as _make_download
from test_hold import _held, _newer
from test_host_agent import _berth, _report
from test_import import _make as _make_import
from test_notes import _arts, _patch
from test_ready import MTP, _add, _files, _inventory, _link, draft_pair, env  # noqa: F401
from test_tags import _removed, removal_env  # noqa: F401

from modelharbor.app import create_app
from modelharbor.catalog import engine_support
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact, ArtifactFile, Copy, CopyState, EngineEvidence, Tier
from modelharbor.config import Settings
from modelharbor.db import new_session

TYPES = {"llama-server", "omlx", "splash", "basalt", "mlx-serve", "lm-studio", "crispasr"}


@pytest.fixture(autouse=True)
def _no_draft_rule(request, monkeypatch):
    """Most tests here are about states in general, with splash as one of the types. The rule
    that Splash needs a linked draft has its own tests, marked `draft_rule`."""
    if "draft_rule" not in request.node.name:
        monkeypatch.setattr(engine_support, "lacks_draft", lambda artifact: False)


def _loaded(kind: str, folder: str, file: str | None = None, **kw) -> dict:
    return {"name": kind, "type": kind, "models": [
        {"model": "x", "tier": "ssd", "dir": folder, "file": file, "loaded": True, **kw}]}


def _states(client, label: str) -> dict[str, str]:
    """The Library's states, without the unknown ones."""
    rows = _arts(client)[label]["engine_support"]
    assert {r["type"] for r in rows} >= TYPES
    return {r["type"]: r["state"] for r in rows if r["state"] != "unknown"}


def _mark(client, label: str, *types: str) -> dict:
    r = _patch(client, _arts(client)[label], incompatible_engines=list(types))
    assert r.status_code == 200, r.text
    return r.json()


def _gguf(alias: str, *paths: str, folder: str | None = None) -> int:
    """A GGUF model on the serving tier; `folder` shares another one's library folder."""
    artifact = _add(alias, on=("ssd",))
    _files(artifact, *paths, format="gguf", folder=folder)
    return artifact


# ------------------------------------------------------------------ evidence
def test_a_reported_load_verifies_the_type_for_that_artifact_only(env):  # noqa: F811
    client, _, token, sc = env
    _add("m", on=("ssd",))
    _add("m-other-conversion", on=("ssd",))     # the same model by someone else
    before = dt.datetime.now(dt.UTC)
    _report(client, token, _loaded("splash", "hf/org/m"))
    assert _states(client, "m") == {"omlx": "compatible", "splash": "verified"}
    assert _states(client, "m-other-conversion") == {"omlx": "compatible"}
    seen = {r["type"]: r["last_seen"] for r in _arts(client)["m"]["engine_support"]}
    assert dt.datetime.fromisoformat(seen["splash"]) >= before and seen["omlx"] is None
    found = _inventory(sc)
    assert found["m"]["engines"] == ["omlx", "splash"]
    assert found["m-other-conversion"]["engines"] == ["omlx"]

    # It stays after the unload, and a later load moves only the time.
    _report(client, token, {"name": "splash", "type": "splash", "models": []})
    assert _states(client, "m")["splash"] == "verified"
    _report(client, token, _loaded("splash", "hf/org/m"))
    again = {r["type"]: r["last_seen"] for r in _arts(client)["m"]["engine_support"]}
    assert again["splash"] > seen["splash"]


def test_a_load_from_an_older_revisions_copy_does_not_verify_the_newer_one(env):  # noqa: F811
    client, _, token, sc = env
    old, new = _add("m", on=("ssd",)), _add("new")
    with new_session() as session:
        session.get(Artifact, old).superseded_by_id = new
        session.flush()
        current = session.get(Artifact, new)
        current.alias, current.repo, current.revision = "m", "org/m", "b" * 40
        session.commit()
    _report(client, token, _loaded("splash", "hf/org/m"))
    assert _states(client, "m@aaaaaaaa")["splash"] == "verified"
    assert _states(client, "m") == {"omlx": "compatible"}
    assert _inventory(sc)["m"]["engines"] == ["omlx"]


def test_a_registry_spelling_of_llama_server_is_one_type_with_its_reports(env):  # noqa: F811
    client, _, token, sc = env
    with new_session() as session:
        session.get(Artifact, _gguf("m", "m-Q4_K_M.gguf")).engines = ["llama-cpp", "splash"]
        session.commit()
    assert _states(client, "m") == {"llama-server": "compatible", "splash": "compatible"}
    _report(client, token, _loaded("llama-server", "hf/org/m", "m-Q4_K_M.gguf"))
    assert _states(client, "m") == {"llama-server": "verified", "splash": "compatible"}
    assert _inventory(sc)["m"]["engines"] == ["llama-server", "splash"]


def test_two_quantizations_in_one_folder_are_told_apart_by_the_file(env):  # noqa: F811
    client, _, token, _ = env
    _gguf("q4", "m-Q4_K_M.gguf", folder="hf/org/m")
    _gguf("q8", "m-Q8_0.gguf", folder="hf/org/m")
    _report(client, token, _loaded("omlx", "hf/org/m"))                   # which one?
    assert "omlx" not in _states(client, "q4") | _states(client, "q8")
    _report(client, token, _loaded("omlx", "hf/org/m", "m-Q8_0.gguf"))
    assert _states(client, "q8")["omlx"] == "verified"
    assert "omlx" not in _states(client, "q4")


@pytest.mark.parametrize("file", ["m-Q8_0.gguf", None, "mmproj-m.gguf"])
def test_a_file_the_artifact_does_not_have_verifies_nothing(env, file):  # noqa: F811
    """One artifact in the folder is enough for the in-use guard, not for evidence."""
    client, _, token, _ = env
    _gguf("m", "m-Q4_K_M.gguf", "mmproj-m.gguf")
    _report(client, token, _loaded("omlx", "hf/org/m", file))
    assert _arts(client)["m"]["loaded_on"] == ["omlx"]
    assert _states(client, "m") == {"llama-server": "compatible"}


def test_crispasr_is_a_type_like_the_others(env):  # noqa: F811
    client, _, token, sc = env
    _gguf("talker", "talker-q8_0.gguf")
    _report(client, token, _loaded("crispasr", "hf/org/talker", "talker-q8_0.gguf"))
    assert _states(client, "talker")["crispasr"] == "verified"
    _set(client, "talker", compatible_engines=["crispasr"])
    assert _inventory(sc)["talker"]["suggested_engines"] == ["crispasr"]
    _set(client, "talker", compatible_engines=None, incompatible_engines=["crispasr"])
    found = _inventory(sc)["talker"]
    assert found["incompatible_engines"] == ["crispasr"] and "crispasr" not in found["engines"]


def test_a_build_folder_is_verified_by_its_own_folder_only(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("build", on=("ssd",)), "mlx-8bit/config.json", "mlx-8bit/model.safetensors", *MTP)
    for elsewhere in ("hf/org/build", "hf/org/build/mlx-8bit-mtp"):   # the root; the draft
        _report(client, token, _loaded("splash", elsewhere))
        assert _states(client, "build") == {"omlx": "compatible"}
    _report(client, token, _loaded("splash", "hf/org/build/mlx-8bit"))
    assert _states(client, "build")["splash"] == "verified"


def test_an_image_model_with_every_file_in_a_folder_is_verified_by_its_own(env):  # noqa: F811
    client, _, token, _ = env
    _files(_add("flux", on=("ssd",)), "transformer/model.safetensors", "vae/model.safetensors",
           "text_encoder/config.json")
    _report(client, token, _loaded("mlx-serve", "hf/org/flux/vae"))
    assert _states(client, "flux") == {"omlx": "compatible"}
    _report(client, token, _loaded("mlx-serve", "hf/org/flux"))
    assert _states(client, "flux")["mlx-serve"] == "verified"


@pytest.mark.parametrize("change", [
    {"loading": True}, {"loaded": False}, {"tier": None}, {"dir": "hf/org/gone"},
    {"tier": None, "dir": None, "alias": "m"},      # an alias says nothing of the revision
])
def test_what_is_not_an_exact_finished_load_verifies_nothing(env, change):  # noqa: F811
    client, _, token, _ = env
    _add("m", on=("ssd",))
    _report(client, token, _loaded("splash", "hf/org/m", **change))
    assert _states(client, "m") == {"omlx": "compatible"}


def test_a_copy_that_is_not_verified_verifies_no_engine(env):  # noqa: F811
    client, _, token, _ = env
    _add("m", on=("ssd",))
    with new_session() as session:
        session.scalars(select(Copy)).one().state = CopyState.partial
        session.commit()
    _report(client, token, _loaded("splash", "hf/org/m"))
    assert _states(client, "m") == {"omlx": "compatible"}


@pytest.mark.parametrize("door_first", [True, False])
def test_a_load_berth_reports_too_counts_for_the_engine_that_ran_it(env, door_first):  # noqa: F811
    client, _, token, sc = env
    _add("m", on=("ssd",))
    door = _berth(loaded=[("m", f"m@{'a' * 40}")])
    door["models"][0]["backend"] = "splash"          # a name in Berth's config, not a type
    _report(client, token, door)
    assert _states(client, "m") == {"omlx": "compatible"}
    both = [door, _loaded("splash", "hf/org/m") | {"front_door": "berth"}]
    _report(client, token, *(both if door_first else both[::-1]))
    assert _states(client, "m") == {"omlx": "compatible", "splash": "verified"}
    assert _inventory(sc)["m"]["engines"] == ["omlx", "splash"]
    with new_session() as session:
        assert [e.engine_type for e in session.scalars(select(EngineEvidence))] == ["splash"]


def test_llama_swap_does_not_run_the_model_itself(env):  # noqa: F811
    client, _, token, sc = env
    _gguf("m", "m-Q4_K_M.gguf")
    _report(client, token, _loaded("llama-swap", "hf/org/m", "m-Q4_K_M.gguf"))
    assert _arts(client)["m"]["loaded_on"] == ["llama-swap"]
    assert _inventory(sc)["m"]["engines"] == ["llama-server"]


# ------------------------------------------------------------------ the user's mark
def test_a_mark_wins_over_evidence_and_clearing_it_brings_the_state_back(env):  # noqa: F811
    client, _, token, sc = env
    _add("m", on=("ssd",))
    _report(client, token, _loaded("splash", "hf/org/m"))
    marked = _mark(client, "m", "splash", "omlx")
    row = next(r for r in marked["engine_support"] if r["type"] == "splash")
    assert row["state"] == "incompatible" and row["last_seen"]
    assert _inventory(sc)["m"]["engines"] == []
    _report(client, token, _loaded("splash", "hf/org/m"))     # a report never lifts it
    assert _states(client, "m") == {"omlx": "incompatible", "splash": "incompatible"}
    _mark(client, "m", "omlx")
    assert _inventory(sc)["m"]["engines"] == ["splash"]
    _mark(client, "m")
    assert _states(client, "m") == {"omlx": "compatible", "splash": "verified"}


def test_a_mark_takes_the_type_out_of_a_drafts_hint(env, draft_pair):  # noqa: F811
    client, _, _, sc = env
    _link(draft_pair[0], _add("other-draft"))
    _mark(client, "matching-draft", "omlx")
    found = _inventory(sc)["target"]
    assert found["engines"] == ["omlx"]
    assert {d["alias"]: d["engines"] for d in found["drafts"]} == {
        "matching-draft": [], "other-draft": ["omlx"]}


def test_a_mark_takes_the_type_out_of_a_bundled_drafts_hint(env):  # noqa: F811
    client, _, token, sc = env
    build = _add("build", on=("ssd",))
    _files(build, "mlx-8bit/config.json", "mlx-8bit/model.safetensors", *MTP,
           folder="hf/build")      # within oMLX's reach
    _report(client, token, _loaded("splash", "hf/build/mlx-8bit"))
    found = _inventory(sc)["build"]
    assert found["engines"] == ["omlx", "splash"]
    assert found["drafts"][0]["engines"] == ["omlx"]     # the model's load proves nothing of it
    _mark(client, "build", "omlx")
    found = _inventory(sc)["build"]
    assert found["engines"] == ["splash"] and found["drafts"][0]["engines"] == []


def _set(client, label: str, **fields) -> dict:
    r = _patch(client, _arts(client)[label], **fields)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_type_the_user_sets_as_working_is_told_first(env):  # noqa: F811
    client, _, token, sc = env
    _add("m", on=("ssd",))
    row = next(r for r in _set(client, "m", compatible_engines=["basalt"])["engine_support"]
               if r["type"] == "basalt")
    assert (row["state"], row["works"], row["last_seen"]) == ("compatible", True, None)
    assert _inventory(sc)["m"]["engines"] == ["basalt", "omlx"]
    _report(client, token, _loaded("basalt", "hf/org/m"))      # evidence comes on top of it
    row = next(r for r in _arts(client)["m"]["engine_support"] if r["type"] == "basalt")
    assert row["state"] == "verified" and row["works"]
    _mark(client, "m", "omlx")
    assert _inventory(sc)["m"]["engines"] == ["basalt"]
    assert _inventory(sc)["m"]["suggested_engines"] == ["basalt"]
    _set(client, "m", compatible_engines=None, incompatible_engines=None)
    assert _inventory(sc)["m"]["engines"] == ["omlx", "basalt"]


def test_only_what_the_user_set_is_suggested(env):  # noqa: F811
    """What ModelHarbor works out itself is in `engines` alone, so the front door can tell the
    user's choice from a guess."""
    client, _, token, sc = env
    _add("m", on=("ssd",))
    _report(client, token, _loaded("splash", "hf/org/m"))
    found = _inventory(sc)["m"]
    assert found["engines"] == ["omlx", "splash"] and found["suggested_engines"] == []
    _set(client, "m", compatible_engines=["basalt", "splash"])
    found = _inventory(sc)["m"]
    assert found["suggested_engines"] == ["splash", "basalt"]       # no order of preference
    assert set(found["suggested_engines"]) <= set(found["engines"])
    _set(client, "m", compatible_engines=None)
    assert _inventory(sc)["m"]["suggested_engines"] == []


def _apart(entry: dict) -> set[str]:
    """The types an inventory entry says the user ruled out, which it names nowhere else."""
    ruled_out = set(entry["incompatible_engines"])
    assert not ruled_out & {*entry["engines"], *entry.get("suggested_engines", ())}
    return ruled_out


def test_the_front_door_is_told_which_types_do_not_work(env):  # noqa: F811
    """A type that is only left out of `engines` looks like one nobody knows anything about
    (issue 322). Only what the user set is told, also when it was seen loaded before."""
    client, _, token, sc = env
    _add("m", on=("ssd",))
    assert _inventory(sc)["m"]["incompatible_engines"] == []
    _mark(client, "m", "omlx")
    found = _inventory(sc)["m"]
    assert found["engines"] == [] and _apart(found) == {"omlx"}
    _report(client, token, _loaded("splash", "hf/org/m"))
    _mark(client, "m", "omlx", "splash", "mlx-serve")
    found = _inventory(sc)["m"]
    assert found["engines"] == [] and _apart(found) == {"omlx", "splash", "mlx-serve"}
    _set(client, "m", incompatible_engines=["splash"], compatible_engines=["omlx"])  # Works
    found = _inventory(sc)["m"]
    assert found["suggested_engines"] == ["omlx"] and _apart(found) == {"splash"}
    _mark(client, "m")                                                               # Automatic
    found = _inventory(sc)["m"]
    assert found["engines"] == ["omlx", "splash"] and _apart(found) == set()


def test_a_draft_is_told_apart_from_the_model_it_drafts_for(env, draft_pair):  # noqa: F811
    client, _, _, sc = env
    _link(draft_pair[0], _add("other-draft"))
    _mark(client, "target", "mlx-serve")
    _mark(client, "matching-draft", "omlx")
    found = _inventory(sc)["target"]
    assert _apart(found) == {"mlx-serve"}
    assert {d["alias"]: _apart(d) for d in found["drafts"]} == {
        "matching-draft": {"omlx"}, "other-draft": set()}
    assert all("suggested_engines" not in d for d in found["drafts"])


def test_a_bundled_draft_has_the_types_of_its_model(env):  # noqa: F811
    client, _, _, sc = env
    build = _add("build", on=("ssd",))
    _files(build, "mlx-8bit/config.json", "mlx-8bit/model.safetensors", *MTP,
           folder="hf/build")      # within oMLX's reach
    found = _inventory(sc)["build"]
    assert [_apart(e) for e in (found, *found["drafts"])] == [set(), set()]
    _mark(client, "build", "mlx-serve", "omlx")
    found = _inventory(sc)["build"]
    assert [_apart(e) for e in (found, *found["drafts"])] == [{"mlx-serve", "omlx"}] * 2


def test_a_newer_revision_is_told_with_the_types_it_inherits(env):  # noqa: F811
    client, _, _, sc = env
    old = _add("m")
    _mark(client, "m", "omlx")
    with new_session() as session:
        art = supersede(session, session.get(Artifact, old))
        art.revision = "b" * 40
        art.files.append(ArtifactFile(path="model.safetensors", size=1, sha256="b" * 64))
        tier = session.scalars(select(Tier).where(Tier.name == "flash")).one()
        session.add(Copy(artifact=art, tier=tier, path="hf/org/m", state=CopyState.verified))
        session.commit()
    found = _inventory(sc)["m"]
    assert found["revision"] == f"m@{'b' * 40}" and _apart(found) == {"omlx"}


def test_a_type_is_never_set_both_ways(client):
    client.post("/api/catalog/import/registry")
    _mark(client, "big", "omlx")
    r = _patch(client, _arts(client)["big"], compatible_engines=["omlx"])
    assert r.status_code == 422 and "one request" in r.json()["detail"]
    assert _states(client, "big") == {"omlx": "incompatible"}         # nothing was saved
    _set(client, "big", compatible_engines=["omlx"], incompatible_engines=[])
    assert _states(client, "big") == {"omlx": "compatible"}
    r = _patch(client, _arts(client)["big"], compatible_engines=["berth"])
    assert r.status_code == 422 and "'berth'" in r.json()["detail"]


def test_marks_and_evidence_survive_a_restart(tmp_path):
    s = Settings(database_url=database_url(tmp_path), tiers=_tiers(tmp_path))
    s.llm.enabled = False
    TestClient(create_app(s))
    with new_session() as session:
        art = Artifact(alias="m", repo="org/m", format="mlx", revision="a" * 40)
        art.files.append(ArtifactFile(path="model.safetensors", size=1))
        tier = session.scalars(select(Tier).where(Tier.role == "serving")).one()
        session.add(Copy(artifact=art, tier=tier, path="hf/org/m", state=CopyState.verified))
        session.commit()
        name = tier.name
    client = TestClient(create_app(s))
    token = client.post("/api/agents", json={"name": "ai-01"}).json()["token"]
    client.post("/api/agent/hello", json={"protocol": 5, "tiers": {}},
                headers={"Authorization": f"Bearer {token}"})
    _report(client, token, _loaded("splash", "hf/org/m", tier=name))
    _mark(client, "m", "omlx")
    client = TestClient(create_app(s))
    assert _states(client, "m") == {"omlx": "incompatible", "splash": "verified"}


def test_a_database_from_before_engine_support_is_upgraded_at_startup(settings):
    client = TestClient(create_app(settings))
    client.post("/api/catalog/import/registry")
    with new_session() as session:
        session.execute(text("DROP TABLE engine_evidence"))
        session.execute(text("ALTER TABLE artifact DROP COLUMN incompatible_engines"))
        session.execute(text("ALTER TABLE artifact DROP COLUMN compatible_engines"))
        forget_version(session)
        session.commit()
    client = TestClient(create_app(settings))
    with new_session() as session:
        assert inspect(session.get_bind()).has_table("engine_evidence")
    assert _states(client, "big") == {"omlx": "compatible"}
    _mark(client, "big", "omlx")
    assert _states(client, "big") == {"omlx": "incompatible"}


def test_marking_queues_nothing_and_unknown_types_are_refused(client):
    client.post("/api/catalog/import/registry")
    jobs = client.get("/api/jobs").json()
    _mark(client, "big", "omlx")
    assert client.get("/api/jobs").json() == jobs
    for kind in ("berth", "llama-swap", "nope"):
        r = _patch(client, _arts(client)["big"], incompatible_engines=[kind])
        assert r.status_code == 422 and repr(kind) in r.json()["detail"]
    assert _patch(client, _arts(client)["big"], note="x").status_code == 200
    assert _states(client, "big") == {"omlx": "incompatible"}
    assert _patch(client, _arts(client)["big"], incompatible_engines=None).status_code == 200
    assert _states(client, "big") == {"omlx": "compatible"}


# ------------------------------------------------------------------ revisions
def _seen(client, label: str, kind: str = "splash") -> None:
    """Records as a report would leave them, for an artifact without a serving copy."""
    from modelharbor.catalog import engine_support
    from modelharbor.catalog.models import utcnow

    with new_session() as session:
        engine_support.record(
            session, [(session.get(Artifact, _arts(client)[label]["id"]), kind)], utcnow())
        session.commit()
    assert _states(client, label)[kind] == "verified"


def test_a_new_revision_has_the_mark_and_no_evidence(tmp_path):
    client, worker, hub, _ = _make_download(tmp_path, _tiers(tmp_path))
    _start(client)
    worker.tick()
    _seen(client, "m-gguf-q4")
    _mark(client, "m-gguf-q4", "omlx")
    _set(client, "m-gguf-q4", compatible_engines=["basalt"])
    # Another quantization is another artifact: neither.
    assert _start(client, variant="Q8").status_code == 201
    assert _states(client, "m-gguf-q8") == {"llama-server": "compatible"}

    hub.revision = REV2
    assert _start(client).status_code == 201
    old = f"m-gguf-q4@{COMMIT[:8]}"
    assert _states(client, "m-gguf-q4") == {"llama-server": "compatible", "omlx": "incompatible",
                                            "basalt": "compatible"}
    assert _states(client, old)["splash"] == "verified"
    refused = _patch(client, _arts(client)[old], incompatible_engines=[])
    assert refused.status_code == 409 and "read-only" in refused.json()["detail"]
    assert _patch(client, _arts(client)[old], compatible_engines=[]).status_code == 409
    _mark(client, "m-gguf-q4")
    assert _states(client, old)["omlx"] == "incompatible"


def test_a_new_alias_beside_a_held_revision_starts_without_a_mark(tmp_path):
    held = _make_import(tmp_path)
    client, _, hub, _ = held
    _held(held)
    _mark(client, "m-gguf-q4", "omlx")
    _newer(hub)
    made = _start(client, new_alias=True).json()["artifact"]["label"]
    assert _states(client, "m-gguf-q4")["omlx"] == "incompatible"
    assert _states(client, made) == {"llama-server": "compatible"}


def test_a_removed_models_marks_cannot_be_changed_until_it_is_restored(removal_env):  # noqa: F811
    client = removal_env[0]
    _removed(removal_env)
    art = _arts(client)["m-gguf-q4"]
    assert _patch(client, art, incompatible_engines=["omlx"]).status_code == 409
    assert _start(client).status_code == 201     # restored
    _mark(client, "m-gguf-q4", "omlx")


def test_a_registry_import_keeps_marks_and_evidence_of_the_same_lock(client, provisioning_repo):
    client.post("/api/catalog/import/registry")
    _seen(client, "big")
    _mark(client, "big", "omlx")
    client.post("/api/catalog/import/registry")
    assert _states(client, "big") == {"omlx": "incompatible", "splash": "verified"}
    _relock(provisioning_repo, "big", "d" * 40)
    client.post("/api/catalog/import/registry")
    assert _states(client, "big") == {"omlx": "incompatible"}


def test_a_registry_import_that_changes_the_files_in_place_drops_the_evidence(
        client, provisioning_repo):
    """The same row and commit, but another variant's files: another exact artifact."""
    client.post("/api/catalog/import/registry")
    _seen(client, "big")
    lock = provisioning_repo / "storage" / "models.lock.json"
    lock.write_text(lock.read_text(encoding="utf-8").replace("model.saf", "other.saf"),
                    encoding="utf-8")
    client.post("/api/catalog/import/registry")
    assert _states(client, "big") == {"omlx": "compatible"}


@pytest.mark.parametrize("relocked", [True, False])
def test_an_alias_given_to_another_model_loses_the_mark(client, provisioning_repo, relocked):
    client.post("/api/catalog/import/registry")
    _mark(client, "big", "omlx")
    if relocked:
        _relock(provisioning_repo, "big", "d" * 40)
    registry = provisioning_repo / "storage" / "models.yml"
    registry.write_text(registry.read_text(encoding="utf-8").replace(
        "mlx-community/Big-4bit", "mlx-community/Bigger-4bit"), encoding="utf-8")
    client.post("/api/catalog/import/registry")
    assert _states(client, "big") == {"omlx": "compatible"}


def test_an_artifact_with_evidence_can_be_deleted(client):
    client.post("/api/catalog/import/registry")
    _seen(client, "big-draft")
    with new_session() as session:
        for table in ("dependency", "copy", "transfer_job"):
            session.execute(text(f"DELETE FROM {table}"))
        session.delete(session.scalars(
            select(Artifact).where(Artifact.alias == "big-draft")).one())
        session.commit()
        assert session.scalars(select(EngineEvidence)).all() == []


# ------------------------------------------------------------------ Splash needs its draft
def _draft(alias: str = "d", engines: tuple[str, ...] = ("splash",), **change) -> int:
    draft = _add(alias, on=("ssd",))
    with new_session() as session:
        art = session.get(Artifact, draft)
        art.format, art.role, art.engines = "safetensors", "draft", list(engines)
        for name, value in change.items():
            setattr(art, name, value)
        session.commit()
    return draft


def _splash(client) -> dict:
    return next(r for r in _arts(client)["m"]["engine_support"] if r["type"] == "splash")


def test_draft_rule_a_linked_draft_alone_marks_the_model_compatible(env):  # noqa: F811
    client, _, _, sc = env
    model = _add("m", on=("ssd",))
    _link(model, _draft())
    assert _states(client, "m") == {"omlx": "compatible", "splash": "compatible"}
    found = _inventory(sc)["m"]
    assert found["engines"] == ["omlx", "splash"] and found["suggested_engines"] == []

    _mark(client, "m", "splash")                  # Denied still wins
    assert _splash(client)["state"] == "incompatible"
    assert "splash" not in _inventory(sc)["m"]["engines"]


def test_draft_rule_splash_is_supported_only_with_a_linked_draft(env):  # noqa: F811
    client, _, token, sc = env
    model = _add("m", on=("ssd",))
    _report(client, token, _loaded("splash", "hf/org/m"))
    _set(client, "m", compatible_engines=["splash"])
    row, found = _splash(client), _inventory(sc)["m"]
    assert (row["state"], row["needs_draft"], row["works"]) == ("unknown", True, True)
    assert "splash" not in found["engines"] + found["suggested_engines"]
    assert "splash" not in found["incompatible_engines"]   # not offered is not ruled out

    _link(model, _draft())
    row, found = _splash(client), _inventory(sc)["m"]
    assert (row["state"], row["needs_draft"]) == ("verified", False)
    assert "splash" in found["engines"] and found["suggested_engines"] == ["splash"]


@pytest.mark.parametrize("change", [{"removed_at": dt.datetime.now(dt.UTC)}, {"format": "gguf"}])
def test_draft_rule_a_draft_splash_cannot_use_does_not_count(env, change):  # noqa: F811
    client = env[0]
    model = _add("m", on=("ssd",))
    _link(model, _draft(**change))
    _set(client, "m", compatible_engines=["splash"])
    assert _splash(client)["needs_draft"]


def test_draft_rule_another_engines_draft_does_not_count_and_a_draft_needs_none(env):  # noqa: F811
    client = env[0]
    model = _add("m", on=("ssd",))
    _link(model, _draft(engines=("llama-cpp",)))
    _set(client, "m", compatible_engines=["splash"])
    assert _splash(client)["needs_draft"]
    _set(client, "d", compatible_engines=["splash"])
    assert _states(client, "d")["splash"] == "compatible"


def test_draft_rule_says_nothing_of_a_model_nothing_names_splash_for(env):  # noqa: F811
    client = env[0]
    _add("m", on=("ssd",))
    assert not _splash(client)["needs_draft"]

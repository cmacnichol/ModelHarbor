"""One vision projector per GGUF variant (issue 280; docs/model-browser.md, "Variant
parsing"; docs/tiering.md, "Choosing one projector"): which one a variant is locked with, the
user's choice before a download, and the choice for an artifact locked with several, whose
other projector files agents then remove. Driven through the HTTP API with a fake source, the
local agent on temp folders, and a host agent with a front door that asks it."""

from __future__ import annotations

import datetime as dt
import json

import pytest
import yaml
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_changing_files import (  # noqa: F401  (door is a fixture)
    _claim,
    _state,
    door,
)
from test_companion_tables import Hub, _artifact, _call, _check, _lock, sha
from test_gguf import BOOL, header
from test_host_agent import world  # noqa: F401  (world is a fixture)

from modelharbor.agent import scan
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.sources.huggingface import _variant_info
from modelharbor.sources.variants import RepoFile, group_variants, projector_order
from modelharbor.tiers import automation as auto_settings
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq

REPO = "org/eye-GGUF"
FOLDER = "hf/org/eye-GGUF"
REV, REV2 = "a" * 40, "b" * 40
Q4, Q8 = "eye-Q4_K_M.gguf", "eye-Q8_0.gguf"
P16, P8, P32 = "mmproj-eye-F16.gguf", "mmproj-eye-Q8_0.gguf", "mmproj-eye-F32.gguf"
DATA = {Q4: b"4" * 3000, Q8: b"8" * 5000, P16: b"p" * 200, P8: b"q" * 120}


# ------------------------------------------------------------------ the default
@pytest.mark.parametrize(("names", "first"), [
    (["mmproj-m-Q8_0.gguf", "mmproj-m-F32.gguf", "mmproj-m-BF16.gguf", "mmproj-m-F16.gguf"],
     "mmproj-m-F16.gguf"),
    (["mmproj-m-F32.gguf", "mmproj-m-BF16.gguf", "mmproj-m-Q8_0.gguf"], "mmproj-m-BF16.gguf"),
    (["mmproj-m-Q8_0.gguf", "mmproj-m-F32.gguf"], "mmproj-m-F32.gguf"),
    # The precision before the model name, after it, and in the other spellings in use.
    (["mmproj-Q8_0-m.gguf", "mmproj-F16-m.gguf"], "mmproj-F16-m.gguf"),
    (["m.mmproj-Q8_0.gguf", "m.mmproj-f16.gguf"], "m.mmproj-f16.gguf"),
    (["mmproj-BF16.gguf", "mmproj-F32.gguf", "mmproj-F16.gguf"], "mmproj-F16.gguf"),
    (["mmproj-m-bf16.gguf", "mmproj-m-fp16.gguf"], "mmproj-m-fp16.gguf"),
])
def test_the_default_projector(names, first):
    files = [RepoFile(path=n, size=100) for n in names]
    assert projector_order(files)[0].path == first
    assert projector_order(files[::-1])[0].path == first   # whatever order they are listed in


def test_without_a_full_precision_projector_the_largest_is_the_default():
    files = [RepoFile(path="mmproj-m-Q4_0.gguf", size=50),
             RepoFile(path="mmproj-m-Q8_0.gguf", size=90),
             RepoFile(path="mmproj-m-Q6_K.gguf", size=70)]
    assert [f.path for f in projector_order(files)] == [
        "mmproj-m-Q8_0.gguf", "mmproj-m-Q6_K.gguf", "mmproj-m-Q4_0.gguf"]


def test_a_variant_counts_one_projector_and_offers_all():
    files = [RepoFile(path=p, size=len(d), sha256=sha(d)) for p, d in DATA.items()]
    q4 = next(v for v in (_variant_info(v, 96) for v in group_variants(REPO, files))
              if v.key == "Q4_K_M")
    assert [f.path for f in q4.dependencies] == [P16] and q4.projector == P16
    assert q4.include == [Q4, P16] and q4.total_bytes == 3200
    assert [(p.path, p.total_bytes) for p in q4.projectors] == [(P16, 3200), (P8, 3120)]
    other = q4.with_projector(P8)
    assert (other.projector, other.include, other.total_bytes) == (P8, [Q4, P8], 3120)
    assert q4.projector == P16   # the variant it came from is as it was
    with pytest.raises(KeyError):
        q4.with_projector("mmproj-none.gguf")


# ------------------------------------------------------------------ download
@pytest.fixture
def env(tmp_path):
    s = Settings(database_url=database_url(tmp_path), tiers=[
        TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n), budget_gb=1)
        for i, (n, r) in enumerate((("ssd", "serving"), ("flash", "ready"),
                                    ("cold", "archive")), start=1)])
    s.llm.enabled = False
    for t in s.tiers:
        t.local_agent = True
    hub = Hub()
    hub.repos = {REPO: {REV: dict(DATA)},
                 "org/one-GGUF": {REV: {"one-Q8_0.gguf": b"1" * 900, "mmproj-one-Q8_0.gguf":
                                        b"o" * 90}},
                 "org/text-GGUF": {REV: {"text-Q8_0.gguf": b"t" * 700}}}
    app = create_app(s)
    app.state.hf = hub
    with new_session() as session:   # these tests apply updates by hand
        auto_settings.save(session, auto_settings.Automation(update="off", idle="off"))
    return TestClient(app), Worker(s, fetch=hub.fetch, source=hub), hub, tmp_path


def _start(client, **body):
    return client.post("/api/downloads",
                       json={"repo": REPO, "variant": "Q4_K_M", "alias": "eye"} | body)


def _settle(worker, times: int = 8) -> None:
    for _ in range(times):
        worker.tick()


def test_a_download_brings_the_default_projector_alone(env):
    client, worker, hub, root = env
    r = _start(client)
    assert r.status_code == 201, r.text
    assert _lock(client, "eye") == [Q4, P16]
    assert r.json()["artifact"]["total_bytes"] == 3200 == r.json()["job"]["bytes_total"]
    _settle(worker)
    assert sorted(hub.fetched) == [Q4, P16]
    for tier in ("flash", "cold"):
        assert (root / tier / FOLDER / P16).is_file()
        assert not (root / tier / FOLDER / P8).exists()


def test_the_user_can_pick_another_projector_before_the_download(env):
    client, worker, hub, _ = env
    r = _start(client, projector=P8)
    assert r.status_code == 201, r.text
    assert _lock(client, "eye") == [Q4, P8]
    assert r.json()["artifact"]["total_bytes"] == 3120
    _settle(worker)
    assert sorted(hub.fetched) == [Q4, P8]


def test_a_projector_that_is_not_the_repositorys_is_refused(env):
    client, _, _, _ = env
    for path in ("mmproj-none.gguf", Q8):
        r = _start(client, projector=path)
        assert r.status_code == 422
        assert "is not a projector of" in r.json()["detail"] and P8 in r.json()["detail"]
    r = client.post("/api/downloads", json={"repo": "org/text-GGUF", "variant": "Q8_0",
                                            "projector": P16})
    assert r.status_code == 422 and "has no vision projector" in r.json()["detail"]
    assert client.get("/api/catalog/artifacts").json() == []


def test_a_repository_with_one_projector_or_none_is_as_before(env):
    client, _, _, _ = env
    for repo, files in (("org/one-GGUF", ["mmproj-one-Q8_0.gguf", "one-Q8_0.gguf"]),
                        ("org/text-GGUF", ["text-Q8_0.gguf"])):
        alias = repo[4:7]
        r = client.post("/api/downloads", json={"repo": repo, "variant": "Q8_0",
                                                "alias": alias})
        assert r.status_code == 201, r.text
        assert _lock(client, alias) == files
        assert _artifact(client, alias)["choose_projector"] == []


def test_another_projector_at_the_same_commit_is_refused(env):
    client, worker, _, _ = env
    assert _start(client).status_code == 201
    _settle(worker)
    r = _start(client, projector=P8)
    assert r.status_code == 409 and P16 in r.json()["detail"]
    assert _lock(client, "eye") == [Q4, P16]


def test_a_download_of_another_commit_keeps_the_projector_the_entry_has(env):
    client, worker, hub, _ = env
    assert _start(client, projector=P8).status_code == 201
    _settle(worker)
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000})
    assert _start(client).status_code == 201
    assert (_artifact(client, "eye")["revision"], _lock(client, "eye")) == (REV2, [Q4, P8])
    _settle(worker)
    hub.commit(REPO, "c" * 40, **{Q4: b"6" * 3000, P8: None})
    r = _start(client)
    assert r.status_code == 409 and P8 in r.json()["detail"] and P16 in r.json()["detail"]
    assert _start(client, projector=P16).status_code == 201   # named: the user's choice
    assert _lock(client, "eye") == [Q4, P16]


def test_mcp_lists_the_projectors_and_passes_the_one_asked_for(env):
    client, worker, hub, _ = env
    server = build(client)
    q4 = next(v for v in _call(server, "get_source_model", repo=REPO)["variants"]
              if v["key"] == "Q4_K_M")
    assert [p["path"] for p in q4["projectors"]] == [P16, P8]
    out = _call(server, "request_download", repo=REPO, variant="Q4_K_M", projector=P8,
                alias="asked")
    assert out["state"] == "proposed" and _lock(client, "asked") == [Q4, P8]
    worker.tick()
    assert hub.fetched == []   # nothing until the user approves


def test_the_page_starts_on_the_projector_for_images_and_a_download_brings_it(env):
    """Issue 467. The page names the projector it shows; a request without one keeps the
    default that costs no read, and so does everything that is not a model page."""
    client, worker, hub, _ = env
    ear, eye = "eye-audio-mmproj-F16.gguf", "eye-vision-mmproj-F16.gguf"
    hub.repos[REPO] = {REV: {Q4: b"4" * 3000,
                             ear: header([("clip.has_audio_encoder", BOOL, True)]),
                             eye: header([("clip.has_vision_encoder", BOOL, True)])}}
    reads = []

    def start(repo, revision, path, limit):
        reads.append(path)
        return hub.repos[repo][revision][path][:limit]

    hub.file_start = start
    [v] = client.get(f"/api/sources/hf/models/{REPO}").json()["variants"]
    assert [(p["path"], p["reads"]) for p in v["projectors"]] == [
        (eye, ["images"]), (ear, ["sound"])]
    assert v["projector"] == eye and [d["path"] for d in v["dependencies"]] == [eye]
    [q4] = _call(build(client), "get_source_model", repo=REPO)["variants"]
    assert [(p["path"], p["reads"]) for p in q4["projectors"]] == [
        (eye, ["images"]), (ear, ["sound"])]
    reads.clear()
    r = _start(client, projector=v["projector"])
    assert r.status_code == 201, r.text
    assert _lock(client, "eye") == [Q4, eye]
    assert r.json()["artifact"]["total_bytes"] == v["total_bytes"]
    assert not {ear, eye} & set(reads)
    _settle(worker)
    assert sorted(hub.fetched) == [Q4, eye]


def test_a_request_without_a_projector_keeps_the_default_and_reads_none(env):
    client, _, hub, _ = env
    ear, eye = "eye-audio-mmproj-F16.gguf", "eye-vision-mmproj-F16.gguf"
    hub.repos[REPO] = {REV: {Q4: b"4" * 3000, ear: b"e" * 10, eye: b"i" * 10}}
    reads = []
    hub.file_start = lambda repo, rev, path, limit: reads.append(path)
    assert _start(client).status_code == 201
    assert _lock(client, "eye") == [Q4, ear] and not {ear, eye} & set(reads)


# ------------------------------------------------------------------ updates
def test_an_update_keeps_the_chosen_projector(env):
    client, worker, hub, root = env
    assert _start(client, projector=P8).status_code == 201
    _settle(worker)
    # The projector that was not chosen changes, and another appears: no update.
    hub.commit(REPO, REV2, **{P16: b"P" * 200, P32: b"3" * 400})
    art = _check(hub, "eye")
    assert (art.update_state, art.update_files) == ("current", [])
    hub.commit(REPO, "c" * 40, **{Q4: b"5" * 3000, P8: b"Q" * 120})
    art = _check(hub, "eye")
    assert (art.update_state, sorted(art.update_files)) == ("available", [Q4, P8])
    r = client.post(f"/api/catalog/artifacts/{art.id}/update")
    assert r.status_code in (200, 201), r.text
    assert (_artifact(client, "eye")["revision"], _lock(client, "eye")) == ("c" * 40, [Q4, P8])
    hub.fetched.clear()
    _settle(worker)
    assert sorted(set(hub.fetched)) == [Q4, P8]
    assert not (root / "flash" / FOLDER / P16).exists()


def test_an_update_without_the_chosen_projector_says_so_and_switches_nothing(env):
    client, worker, hub, _ = env
    assert _start(client, projector=P8).status_code == 201
    _settle(worker)
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000, P8: None})
    art = _check(hub, "eye")
    assert art.update_state == "error"
    assert "no longer has the projector " + P8 in art.update_error and P16 in art.update_error
    r = client.post(f"/api/catalog/artifacts/{art.id}/update")
    assert r.status_code == 409, r.text
    assert (_artifact(client, "eye")["revision"], _lock(client, "eye")) == (REV, [Q4, P8])


def test_an_update_whose_projector_went_after_the_check_is_refused(env):
    client, worker, hub, _ = env
    assert _start(client, projector=P8).status_code == 201
    _settle(worker)
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000})
    art = _check(hub, "eye")
    assert art.update_state == "available"
    hub.repos[REPO][REV2].pop(P8)
    r = client.post(f"/api/catalog/artifacts/{art.id}/update")
    assert r.status_code == 409 and P8 in r.json()["detail"]
    assert _lock(client, "eye") == [Q4, P8]


@pytest.mark.parametrize("several", [False, True])
def test_a_download_of_a_commit_without_any_projector_is_refused(env, several):
    client, worker, hub, root = env
    assert _start(client).status_code == 201
    _settle(worker)
    if several:   # as a download before issue 280 locked it
        with new_session() as s:
            art = s.scalars(select(Artifact).where(Artifact.alias == "eye")).one()
            art.files.append(ArtifactFile(path=P8, size=120, sha256=sha(DATA[P8])))
            s.commit()
    locked = _lock(client, "eye")
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000, P16: None, P8: None})
    r = _start(client, revision=REV2)
    assert r.status_code == 409, r.text
    assert P16 in r.json()["detail"] and "no projector" in r.json()["detail"]
    assert (_artifact(client, "eye")["revision"], _lock(client, "eye")) == (REV, locked)
    _settle(worker)
    assert (root / "flash" / FOLDER / P16).is_file()


@pytest.mark.parametrize("left", [{P16: None, P8: None}, {P16: None}])
def test_a_held_entry_whose_projector_went_is_offered_a_new_alias(env, left):
    client, worker, hub, _ = env
    assert _start(client).status_code == 201
    _settle(worker)
    art = _artifact(client, "eye")
    assert client.patch(f"/api/catalog/artifacts/{art['id']}",
                        json={"held": True}).status_code == 200
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000, **left})
    r = _start(client, revision=REV2)
    assert r.status_code == 409 and r.json()["detail"]["held"]["alias"] == "eye", r.text
    r = _start(client, revision=REV2, alias="eye-new", new_alias=True)
    assert r.status_code == 201, r.text
    assert _lock(client, "eye-new") == ([Q4] if P8 in left else [Q4, P8])
    assert _lock(client, "eye") == [Q4, P16]


def test_a_removed_model_comes_back_at_a_commit_without_a_projector(env):
    client, worker, hub, _ = env
    assert _start(client).status_code == 201
    _settle(worker)
    art = _artifact(client, "eye")
    assert client.post(f"/api/catalog/artifacts/{art['id']}/remove",
                       json={"confirm": "eye"}).status_code == 200
    _settle(worker)
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000, P16: None, P8: None})
    r = _start(client, revision=REV2)
    assert r.status_code == 201, r.text   # no copy is left that would lose its projector
    assert _lock(client, "eye") == [Q4]


# ------------------------------------------------------------------ found models
def _put(root, tier: str, *paths: str) -> None:
    for p in paths:
        target = root / tier / FOLDER / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(DATA[p])


@pytest.mark.parametrize(("beside", "locked"), [((P8,), P8), ((P16, P8), P16)])
def test_a_found_model_is_imported_with_a_projector_that_is_there(env, beside, locked):
    client, worker, hub, root = env
    _put(root, "flash", Q4, *beside)
    tier = next(t["id"] for t in client.get("/api/tiers").json() if t["name"] == "flash")
    assert client.post("/api/scans", json={"tier_id": tier}).status_code == 201
    worker.tick()
    f = next(f for f in client.get("/api/found").json() if f["key"] == "Q4_K_M")
    r = client.post(f"/api/found/{f['id']}/import", json={"alias": "eye"})
    assert r.status_code == 201, r.text
    assert _lock(client, "eye") == [Q4, locked]
    _settle(worker)
    assert _artifact(client, "eye")["copies"][0]["state"] == "verified"
    assert hub.fetched == []
    for p in beside:   # what the lock does not list was not touched
        assert (root / "flash" / FOLDER / p).is_file()


def test_a_scan_reports_every_projector_beside_a_model():
    found = scan.recognise([(f"{FOLDER}/{p}", len(d)) for p, d in DATA.items()])
    assert {f.key: sorted(x.path for x in f.files) for f in found} == {
        "Q4_K_M": [Q4, P16, P8], "Q8_0": [Q8, P16, P8]}


# ------------------------------------------------------------------ a lock with several
def _legacy(put, tiers, alias="eye", weights=Q4, projectors=(P16, P8), **fields) -> int:
    """An artifact locked with several projectors, as every one was before issue 280, with
    verified copies on `tiers`."""
    paths = (weights, *projectors)
    with new_session() as session:
        art = Artifact(alias=alias, repo=REPO, format="gguf", revision=REV,
                       quantization=weights[4:-5], include=sorted(paths),
                       total_bytes=sum(len(DATA[p]) for p in paths), **fields)
        for p in paths:
            art.files.append(ArtifactFile(path=p, size=len(DATA[p]), sha256=sha(DATA[p])))
        for name in tiers:
            put(name, *paths)
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            session.add(Copy(artifact=art, tier=tier, path=FOLDER, bytes=art.total_bytes,
                             state=CopyState.verified))
        session.commit()
        return art.id


def _choose(client, art: int, keep=P16, remove=(P8,)):
    return client.post(f"/api/catalog/artifacts/{art}/projector",
                       json={"projector": keep, "remove": list(remove)})


def _trims(client) -> dict[str, str]:
    return {j["tier"]: j["state"] for j in client.get("/api/jobs").json()["jobs"]
            if j["op"] == "trim"}


def _present(folder) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


@pytest.fixture
def old(env):
    client, worker, hub, root = env
    return client, worker, hub, root, _legacy(lambda t, *p: _put(root, t, *p),
                                              ("ssd", "flash", "cold"))


def test_nothing_is_converted_by_itself(old):
    client, worker, hub, root, art = old
    hub.commit(REPO, REV2, **{"README.md": b"new"})
    assert _check(hub, "eye").update_state == "current"   # the update check follows both
    _settle(worker, 3)
    assert _lock(client, "eye") == [Q4, P16, P8]
    assert _present(root / "ssd" / FOLDER) == [Q4, P16, P8]
    a = _artifact(client, "eye")
    assert [p["path"] for p in a["choose_projector"]] == [P16, P8]   # preset: the default
    seen = client.get(f"/api/catalog/artifacts/{art}/projector").json()
    assert seen["allowed"] and [c["tier"] for c in seen["copies"]] == ["ssd", "flash", "cold"]
    assert client.get("/api/jobs").json()["jobs"] == []   # looking removes nothing


@pytest.mark.parametrize(("keep", "gone"), [(P16, P8), (P8, P16)])
def test_the_choice_leaves_one_projector_on_every_tier(old, keep, gone):
    client, worker, hub, root, art = old
    r = _choose(client, art, keep, (gone,))
    assert r.status_code == 200, r.text
    assert sorted(f["path"] for f in r.json()["files"]) == [Q4, keep]
    assert r.json()["total_bytes"] == len(DATA[Q4]) + len(DATA[keep])
    assert r.json()["choose_projector"] == []
    assert {c["tier"]: c["extra_files"] for c in r.json()["copies"]} == {
        t: [gone] for t in ("ssd", "flash", "cold")}
    # The request deleted nothing: jobs do, the archive copy's included.
    assert (root / "ssd" / FOLDER / gone).is_file()
    assert _trims(client) == {t: "queued" for t in ("ssd", "flash", "cold")}
    _settle(worker, 4)
    assert _trims(client) == {t: "done" for t in ("ssd", "flash", "cold")}
    for tier in ("ssd", "flash", "cold"):
        assert _present(root / tier / FOLDER) == sorted([Q4, keep])
    a = _artifact(client, "eye")
    assert {c["tier"]: (c["state"], c["extra_files"]) for c in a["copies"]} == {
        t: ("verified", []) for t in ("ssd", "flash", "cold")}
    assert hub.fetched == []   # nothing was downloaded again
    _settle(worker, 3)
    assert len(client.get("/api/jobs").json()["jobs"]) == 3   # and it is over


def test_only_the_files_the_user_was_shown_are_approved(old):
    client, _, _, _, art = old
    for keep, remove, status in ((P16, (), 422), (P16, (P8, Q4), 422), (P16, (P16,), 422),
                                 (Q4, (P16, P8), 422)):
        r = _choose(client, art, keep, remove)
        assert r.status_code == status, r.text
    assert _choose(client, 999).status_code == 404
    assert _lock(client, "eye") == [Q4, P16, P8]
    assert _trims(client) == {}


def test_a_projector_another_model_lists_is_never_removed(old):
    client, worker, _, root, art = old
    _legacy(lambda t, *p: _put(root, t, *p), ("flash",), alias="big", weights=Q8,
            projectors=(P8,))
    seen = client.get(f"/api/catalog/artifacts/{art}/projector").json()
    assert {c["tier"]: c["kept"] for c in seen["copies"]} == {"ssd": [], "flash": [P8],
                                                              "cold": []}
    assert _choose(client, art).status_code == 200
    _settle(worker, 6)
    assert _trims(client) == {"ssd": "done", "cold": "done"}
    assert (root / "flash" / FOLDER / P8).read_bytes() == DATA[P8]
    assert not (root / "ssd" / FOLDER / P8).exists()


def test_a_projector_another_model_took_since_the_choice_is_kept(old):
    """The other model came after the choice: checked again when the job is handed out."""
    client, worker, _, root, art = old
    assert _choose(client, art).status_code == 200
    _legacy(lambda t, *p: _put(root, t, *p), ("flash",), alias="big", weights=Q8,
            projectors=(P8,))
    _settle(worker, 6)
    assert (root / "flash" / FOLDER / P8).read_bytes() == DATA[P8]
    assert next(c for c in _artifact(client, "eye")["copies"]
                if c["tier"] == "flash")["extra_files"] == []


@pytest.mark.parametrize("fields", [{"protected": True}, {"job": "running"},
                                    {"job": "download"}])
def test_a_choice_that_cannot_be_made_now_says_why(env, fields):
    client, _, _, root = env
    art = _legacy(lambda t, *p: _put(root, t, *p), ("flash",),
                  protected=fields.get("protected", False))
    if "job" in fields:
        with new_session() as session:
            tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
            session.add(TransferJob(
                artifact_id=art, tier_id=tier.id, rule="assignment", reason="t",
                op="download" if fields["job"] == "download" else "copy",
                state=JobState.failed if fields["job"] == "download" else JobState.running))
            session.commit()
    seen = client.get(f"/api/catalog/artifacts/{art}/projector").json()
    assert not seen["allowed"] and seen["refusals"]
    r = _choose(client, art)
    assert r.status_code == 409 and r.json()["detail"] == "; ".join(seen["refusals"])
    assert _lock(client, "eye") == [Q4, P16, P8]


def test_the_removal_the_choice_approved_cannot_be_cancelled(old):
    client, _, _, _, art = old
    assert _choose(client, art).status_code == 200
    job = client.get("/api/jobs").json()["jobs"][0]
    r = client.post(f"/api/jobs/{job['id']}/cancel")
    assert r.status_code == 409 and "cannot be cancelled" in r.json()["detail"]


def test_a_model_removed_after_the_choice_takes_the_extra_files_with_it(old):
    client, worker, _, root, art = old
    assert _choose(client, art).status_code == 200
    r = client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "eye"})
    assert r.status_code == 200, r.text
    _settle(worker, 10)
    assert _artifact(client, "eye")["copies"] == []
    for tier in ("ssd", "flash", "cold"):
        assert not (root / tier / FOLDER / P8).exists()


def test_an_update_after_the_choice_replaces_the_extra_files_too(old):
    client, worker, hub, root, art = old
    assert _choose(client, art).status_code == 200
    hub.commit(REPO, REV2, **{Q4: b"5" * 3000})
    assert _check(hub, "eye").update_files == [Q4]
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code in (200, 201)
    _settle(worker, 16)
    for tier in ("ssd", "flash", "cold"):
        assert _present(root / tier / FOLDER) == [Q4, P16]
        assert (root / tier / FOLDER / Q4).read_bytes() == b"5" * 3000


# ------------------------------------------------------------------ host agent and front door
@pytest.fixture
def served(door):  # noqa: F811
    front, agent, client, settings, roots = door

    def put(tier, *paths):
        for p in paths:
            target = roots[tier] / FOLDER / p
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(DATA[p])

    return front, agent, client, settings, roots, _legacy(put, ("ssd", "flash"))


def _reconcile(settings) -> None:
    with new_session() as session:
        for job in session.scalars(select(TransferJob)):
            job.not_before = None
        session.commit()
        jobq.reconcile(session, settings.policy.idle_days)


def test_after_the_choice_the_front_door_is_offered_the_model(served):
    front, agent, client, settings, roots, art = served
    assert "files" not in front.poll().get("eye", {})
    assert front.prepare("eye").status_code not in (200, 202)
    assert _choose(client, art).status_code == 200
    listed = front.poll()["eye"]   # before the files are gone: the copy is whole
    assert listed["files"]["mmproj"].endswith(P16) and P8 not in str(listed)
    for _ in range(3):
        agent.once()
    assert _trims(client) == {"ssd": "done", "flash": "done"}
    r = front.prepare("eye")
    assert r.status_code == 200, r.text
    assert r.json()["files"]["mmproj"] == front.poll()["eye"]["files"]["mmproj"]
    assert (roots["ssd"] / FOLDER / P16).samefile(r.json()["files"]["mmproj"])
    assert _present(roots["ssd"] / FOLDER) == [Q4, P16]


def test_the_library_says_why_the_model_is_not_offered(served):
    front, agent, client, _, _, art = served
    agent.cfg.engines = [front.engine]
    agent.hello()
    why = _artifact(client, "eye")["not_offered"]
    assert "2 vision projectors" in why and "choose" in why
    assert _choose(client, art).status_code == 200
    assert _artifact(client, "eye")["not_offered"] is None


def test_an_agent_sees_a_removal_that_lists_only_the_extra_file(served):
    """An older agent knows no other op, and needs none."""
    _, agent, client, _, _, art = served
    assert _choose(client, art).status_code == 200
    assert agent.client.next_job()["op"] == "remove"
    spec = _claim(client, agent)
    assert spec["op"] == "remove" and [f["path"] for f in spec["files"]] == [P8]


@pytest.mark.parametrize("updated", [False, True])
def test_the_files_stay_on_the_serving_tier_while_the_model_is_in_use(
        served, monkeypatch, updated):
    from modelharbor.agent import runner

    front, agent, client, settings, roots, art = served
    if updated:   # the user's update may unload the model (issue 267), and this may not
        with new_session() as s:
            s.get_one(Artifact, art).updated_by_user = True
            s.commit()
    loads = [("eye", "eye@" + REV)]
    monkeypatch.setattr(runner.engine_io, "read_all", lambda *_a, **_k: [front.report(*loads)])
    agent.cfg.engines = [{"name": "berth", "type": "berth", "url": "http://127.0.0.1:8767"}]
    assert _choose(client, art).status_code == 200
    for _ in range(4):   # the serving tier's job is put off, and the other one runs
        agent.once()
    assert _present(roots["ssd"] / FOLDER) == [Q4, P16, P8]   # loaded: it waits
    assert _present(roots["flash"] / FOLDER) == [Q4, P16]     # nothing is served from there
    assert _trims(client).get("ssd") != "done"
    assert front.released == []   # nobody asked the front door to unload it
    loads.clear()
    _reconcile(settings)
    agent.once()
    assert _present(roots["ssd"] / FOLDER) == [Q4, P16]


def test_an_agent_that_is_away_leaves_the_copy_whole(served):
    front, agent, client, settings, roots, art = served
    assert _choose(client, art).status_code == 200
    _reconcile(settings)
    assert _trims(client) == {"ssd": "queued", "flash": "queued"}
    assert {t: _state(art, t) for t in ("ssd", "flash")} == {"ssd": "verified",
                                                             "flash": "verified"}
    assert front.prepare("eye").status_code == 200
    for _ in range(3):   # it is back
        agent.once()
    assert _present(roots["flash"] / FOLDER) == [Q4, P16]


def test_a_removal_that_was_interrupted_is_known_and_retried(served):
    front, agent, client, settings, roots, art = served
    assert _choose(client, art).status_code == 200
    spec = _claim(client, agent)
    with new_session() as session:
        dispatch.expire(session, settings,
                        utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == spec["job"])
    # It had not been told to go ahead, so it runs again by itself; Retry runs it at once.
    assert (job["state"], job["retry"]) == ("queued", 1) and "projector files" in job["detail"]
    a = _artifact(client, "eye")
    assert {c["state"] for c in a["copies"]} == {"verified"}
    assert [c["extra_files"] for c in a["copies"]] == [[P8], [P8]]
    assert _lock(client, "eye") == [Q4, P16]   # the lock and the copy still agree
    assert front.prepare("eye").status_code == 200
    assert client.post(f"/api/jobs/{spec['job']}/retry").status_code == 200
    for _ in range(4):
        agent.once()
    for tier in ("ssd", "flash"):
        assert _present(roots[tier] / FOLDER) == [Q4, P16]
    assert [c["extra_files"] for c in _artifact(client, "eye")["copies"]] == [[], []]


def test_two_models_that_share_both_projectors_choose_one_after_the_other(old):
    client, worker, _, root, art = old
    big = _legacy(lambda t, *p: _put(root, t, *p), ("flash",), alias="big", weights=Q8)
    assert _choose(client, art).status_code == 200
    _settle(worker, 4)
    assert (root / "flash" / FOLDER / P8).is_file()       # big still lists it
    assert _choose(client, big).status_code == 200
    _settle(worker, 8)
    assert _present(root / "flash" / FOLDER) == [Q4, Q8, P16]


# ------------------------------------------------------------------ registry import
def _provisioning(root, rev: str, projectors=(P16, P8)) -> None:
    paths = (Q4, *projectors)
    (root / "storage").mkdir(parents=True, exist_ok=True)
    (root / "storage" / "models.yml").write_text(yaml.safe_dump({"models": {"eye": {
        "repo": REPO, "format": "gguf", "include": ["*Q4_K_M*", *projectors]}}}), encoding="utf-8")
    (root / "storage" / "models.lock.json").write_text(json.dumps({"models": {"eye": {
        "repo": REPO, "revision": rev, "total_bytes": sum(len(DATA[p]) for p in paths),
        "files": [{"path": p, "size": len(DATA[p]), "sha256": sha(DATA[p])}
                  for p in paths]}}}), encoding="utf-8")


def test_a_registry_import_does_not_undo_the_choice(env, tmp_path):
    client, _, _, _ = env
    repo = tmp_path / "provisioning"
    _provisioning(repo, REV)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    a = _artifact(client, "eye")   # a lock with several is taken as it is, and asks
    assert [p["path"] for p in a["choose_projector"]] == [P16, P8]
    assert _choose(client, a["id"], P8, (P16,)).status_code == 200
    for rev in (REV, REV2):        # the same lock again, then a newer commit
        _provisioning(repo, rev)
        report = client.post("/api/catalog/import/registry").json()
        a = _artifact(client, "eye")
        assert (a["revision"], _lock(client, "eye"), a["total_bytes"]) == (rev, [Q4, P8], 3120)
        assert any(P16 in w and "kept the projector" in w for w in report["warnings"])

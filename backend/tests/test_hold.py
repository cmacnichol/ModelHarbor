"""Hold revision (issue 35): a held artifact refuses another commit from a download, an
import of a found model or a registry import, and offers it as a new alias, whose files live
in their own folder. Driven through the HTTP API and worker passes, with a fake source and
temporary tier folders."""

from __future__ import annotations

import json
import textwrap

import pytest
from databases import database_url, forget_version
from sqlalchemy import text
from test_downloads import (
    CONFIG,
    FOLDER,
    PROJECTOR,
    REV,
    REV2,
    WEIGHTS,
    _artifact,
    _copies,
    _jobs,
    _start,
    _tier_id,
    sha,
)
from test_import import Q4, Source, _found, _import, _make, _put, _scan, _tree

from modelharbor.agent import scan as scanner
from modelharbor.agent.local import Worker
from modelharbor.app import create_app
from modelharbor.catalog.models import Artifact
from modelharbor.catalog.registry import folder_for, new_alias_for
from modelharbor.db import init_db, new_session

REPO = "org/m-GGUF"
REV3, REV4 = "c" * 40, "d" * 40
NEW = b"n" * 1000   # the Q4 weights at REV2: another size, so no lock of REV agrees
HELD_FOLDER = f"hf/{REPO}"
NEW_FOLDER = f"hf/{REPO}@{REV2[:8]}"


def _labels(client) -> list[str]:
    return sorted(a["label"] for a in client.get("/api/catalog/artifacts").json())


def _hold(client, alias: str, value: bool = True):
    art = _artifact(client, alias)
    return client.patch(f"/api/catalog/artifacts/{art['id']}", json={"held": value})


def _newer(hub) -> None:
    """REV2 becomes the source's newest commit, with other Q4 weights; REV is the older."""
    hub.history, hub.at = [REV2, REV], {REV: dict(hub.content)}
    hub.revision, hub.content = REV2, hub.content | {"m-Q4.gguf": NEW}


def _held(env) -> None:
    """m-gguf-q4 downloaded at REV to flash (and its archive copy), then held."""
    client, worker, _, _ = env
    assert _start(client).status_code == 201
    worker.tick()
    assert _hold(client, "m-gguf-q4").json()["held"] is True


def _snapshot(client) -> tuple:
    arts = client.get("/api/catalog/artifacts").json()
    return _jobs(client), [(a["label"], a["revision"], a["held"], a["copies"]) for a in arts]


def env_(tmp_path):
    return _make(tmp_path)


# ------------------------------------------------------------------ the checkbox
def test_hold_is_set_and_cleared_and_changes_nothing_else(tmp_path):
    env = env_(tmp_path)
    client, worker, _, _ = env
    _start(client)
    worker.tick()
    before = _snapshot(client)
    r = _hold(client, "m-gguf-q4")
    assert r.status_code == 200 and r.json()["held"] is True
    assert r.json()["folder"] == HELD_FOLDER
    assert _jobs(client) == before[0]           # nothing queued
    r = _hold(client, "m-gguf-q4", False)
    assert r.status_code == 200 and r.json()["held"] is False
    assert _snapshot(client) == before


def test_the_hold_of_a_superseded_artifact_is_read_only(tmp_path):
    client, worker, hub, _ = env_(tmp_path)
    _start(client)
    worker.tick()
    _newer(hub)
    assert _start(client).status_code == 201     # not held: the newer commit supersedes
    old = f"m-gguf-q4@{REV[:8]}"
    r = _hold(client, old)
    assert r.status_code == 409 and "superseded" in r.json()["detail"]
    assert _artifact(client, old)["held"] is False


# ------------------------------------------------------------------ download
def test_a_download_of_a_newer_or_older_commit_of_a_held_artifact_is_refused(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    before = _snapshot(client)
    _newer(hub)
    for body in ({}, {"revision": REV2}, {"alias": "m-gguf-q4"}):
        r = _start(client, **body)
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["message"] == (f"m-gguf-q4 is held at {REV[:8]}: untick Hold revision "
                                     f"to update it, or add {REV2[:8]} as a new alias")
        assert detail["held"] == {"alias": "m-gguf-q4", "revision": REV, "requested": REV2,
                                  "suggested_alias": f"m-gguf-q4-{REV2[:8]}"}
    # An older commit than the held one is refused too.
    hub.revision = REV
    r = _start(client, revision=REV3)
    assert r.status_code == 409 and r.json()["detail"]["held"]["requested"] == REV3
    assert _snapshot(client) == before            # nothing queued, nothing changed
    worker.tick()
    assert (root / "flash").joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == WEIGHTS


def test_the_held_commit_itself_is_not_refused(tmp_path):
    env = env_(tmp_path)
    client, worker, _, root = env
    _held(env)
    r = _start(client, tier_id=_tier_id(client, "ssd"))   # a repeat download, another tier
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["revision"] == REV and r.json()["artifact"]["held"] is True
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"ssd": "verified", "flash": "verified",
                                            "archive": "verified"}


def test_add_as_a_new_alias_from_a_download_lands_in_its_own_folder(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    held_before = _artifact(client, "m-gguf-q4")
    _newer(hub)
    suggested = _start(client).json()["detail"]["held"]["suggested_alias"]
    r = _start(client, alias=suggested, new_alias=True)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["alias"], art["revision"], art["folder"], art["held"], art["superseded"]) == (
        suggested, REV2, NEW_FOLDER, False, False)
    worker.tick()
    # Its download, and the archive copy the click approved, land in the new folder.
    assert _copies(client, suggested) == {"flash": "verified", "archive": "verified"}
    for tier in ("flash", "archive"):
        assert (root / tier / NEW_FOLDER / "m-Q4.gguf").read_bytes() == NEW
        assert (root / tier / HELD_FOLDER / "m-Q4.gguf").read_bytes() == WEIGHTS
    held = _artifact(client, "m-gguf-q4")
    assert (held["revision"], held["held"], held["copies"]) == (
        REV, True, held_before["copies"])
    paths = {c["tier"]: c["path"] for c in _artifact(client, suggested)["copies"]}
    assert paths["flash"] == f"flash/hf/org/m-GGUF@{REV2[:8]}"   # under the tier's folder
    assert _labels(client) == ["m-gguf-q4", suggested]
    # A scan finds nothing: each folder is the copy of its own artifact.
    for tier in ("flash", "archive"):
        assert _scan(client, worker, tier)["found"] == 0
    assert _found(client, state="new") == []


def test_a_new_alias_needs_a_free_alias_and_another_commit(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, _ = env
    _held(env)
    taken = _start(client, alias="m-gguf-q4", new_alias=True)
    assert taken.status_code == 409          # the held commit is already in the registry
    _newer(hub)
    taken = _start(client, alias="m-gguf-q4", new_alias=True)
    assert taken.status_code == 409 and "taken" in taken.json()["detail"]
    assert _start(client, alias="Not OK!", new_alias=True).status_code == 422
    # The proposed alias skips one that is taken, by any variant.
    assert _start(client, variant="Q8", alias=f"m-gguf-q4-{REV2[:8]}").status_code == 201
    refusal = _start(client).json()["detail"]["held"]
    assert refusal["suggested_alias"] == f"m-gguf-q4-{REV2[:8]}-2"
    # Without an alias, the new entry takes the proposed one.
    r = _start(client, new_alias=True)
    assert r.status_code == 201 and r.json()["artifact"]["alias"] == f"m-gguf-q4-{REV2[:8]}-2"


def test_a_new_commit_goes_to_the_held_entry_and_is_refused_until_the_hold_is_cleared(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    _newer(hub)
    added = _start(client, new_alias=True).json()["artifact"]["alias"]
    worker.tick()
    # A third commit still meets the held entry first: refused, nothing moves.
    hub.revision, hub.content = REV3, hub.content | {"m-Q4.gguf": b"3" * 1000}
    assert _start(client).status_code == 409
    # Named, the new alias updates in place, in the folder it was given.
    r = _start(client, alias=added)
    assert r.status_code == 201 and r.json()["artifact"]["folder"] == NEW_FOLDER
    worker.tick()
    assert (root / "flash" / NEW_FOLDER / "m-Q4.gguf").read_bytes() == b"3" * 1000
    # A commit some entry already has goes to that entry, held or not.
    assert _hold(client, "m-gguf-q4", False).status_code == 200
    r = _start(client)
    assert r.status_code == 409 and added in r.json()["detail"]
    # Cleared, the formerly held entry takes a newer commit and supersedes as before.
    hub.revision, hub.content = REV4, hub.content | {"m-Q4.gguf": b"4" * 1000}
    r = _start(client)
    assert r.status_code == 201 and r.json()["artifact"]["alias"] == "m-gguf-q4"
    assert r.json()["artifact"]["revision"] == REV4
    assert r.json()["artifact"]["held"] is False and r.json()["artifact"]["folder"] == HELD_FOLDER
    assert f"m-gguf-q4@{REV[:8]}" in _labels(client)


def test_clearing_the_hold_lets_the_same_download_supersede(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    _newer(hub)
    assert _start(client).status_code == 409
    _hold(client, "m-gguf-q4", False)
    r = _start(client)
    assert r.status_code == 201 and r.json()["artifact"]["revision"] == REV2
    worker.tick()
    assert _labels(client) == ["m-gguf-q4", f"m-gguf-q4@{REV[:8]}"]
    assert (root / "flash").joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == NEW


# ------------------------------------------------------------------ import of a found model
def test_an_import_of_a_newer_commit_is_refused_and_can_be_added_as_a_new_alias(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    _newer(hub)
    _put(root, "ssd", HELD_FOLDER, Q4 | {"m-Q4.gguf": NEW})
    _scan(client, worker, "ssd")
    [f] = _found(client)
    assert (f["match"]["revision"], f["match"]["alias"]) == (REV2, "m-gguf-q4")
    before = _snapshot(client)
    r = _import(client, f["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["held"] == {"alias": "m-gguf-q4", "revision": REV,
                                          "requested": REV2,
                                          "suggested_alias": f"m-gguf-q4-{REV2[:8]}"}
    assert _snapshot(client) == before and _found(client)[0]["state"] == "new"

    r = _import(client, f["id"], alias="chat-next", new_alias=True)
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["alias"], r.json()["artifact"]["folder"]) == (
        "chat-next", NEW_FOLDER)
    worker.tick()
    assert _copies(client, "chat-next") == {"ssd": "verified"}
    assert {k for k in _tree(root / "ssd") if k.endswith(".gguf")} == {
        f"{NEW_FOLDER}/m-Q4.gguf", f"{NEW_FOLDER}/mmproj.gguf"}
    assert (root / "ssd" / NEW_FOLDER / "m-Q4.gguf").read_bytes() == NEW
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _scan(client, worker, "ssd")["found"] == 0


def test_an_import_of_an_older_commit_is_refused(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    hub.history, hub.at = [REV, REV2], {REV2: hub.content | {"m-Q4.gguf": NEW}}
    _held(env)
    _put(root, "ssd", HELD_FOLDER, Q4 | {"m-Q4.gguf": NEW})
    _scan(client, worker, "ssd")
    [f] = _found(client)
    assert f["match"]["revision"] == REV2
    r = _import(client, f["id"])
    assert r.status_code == 409 and r.json()["detail"]["held"]["requested"] == REV2
    assert _labels(client) == ["m-gguf-q4"]


def test_a_reimport_of_the_held_commit_is_not_refused(tmp_path):
    env = env_(tmp_path)
    client, worker, _, root = env
    _held(env)
    _put(root, "ssd", HELD_FOLDER, Q4)
    _scan(client, worker, "ssd")
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    worker.tick()
    assert _copies(client, "m-gguf-q4")["ssd"] == "verified"
    assert _import(client, f["id"], new_alias=True).status_code == 409  # nothing to add


def test_a_bulk_import_reports_the_hold(tmp_path):
    env = env_(tmp_path)
    client, worker, hub, root = env
    _held(env)
    _newer(hub)
    _put(root, "ssd", HELD_FOLDER, Q4 | {"m-Q4.gguf": NEW})
    _scan(client, worker, "ssd")
    [f] = _found(client)
    [item] = client.post("/api/found/import", json={"ids": [f["id"]]}).json()
    assert not item["ok"] and "held" in item["error"]


class SharedHub(Source):
    """Q8 needs the projector and config.json too: the two variants share those files."""

    def detail(self, repo, revision, memory_budget_gb):
        d = super().detail(repo, revision, memory_budget_gb)
        q8 = next(v for v in d.variants if v.key == "Q8")
        q8.dependencies = [self._file("mmproj.gguf"), self._file("config.json", hashed=False)]
        q8.total_bytes += len(PROJECTOR) + len(CONFIG)
        return d


def _shared(tmp_path):
    client, _, _, root = _make(tmp_path)
    hub = SharedHub()
    client.app.state.hf = hub
    return client, Worker(client.app.state.settings, fetch=hub.fetch, source=hub), hub, root


def test_a_new_alias_import_copies_the_files_another_copy_in_that_folder_needs(tmp_path):
    client, worker, hub, root = _shared(tmp_path)
    assert _start(client, tier_id=_tier_id(client, "ssd")).status_code == 201   # Q4 at REV
    worker.tick()
    assert _hold(client, "m-gguf-q4").status_code == 200
    assert _start(client, variant="Q8").status_code == 201    # Q8 on flash, same folder
    worker.tick()
    q8 = {"m-Q8.gguf": WEIGHTS * 2, "mmproj.gguf": PROJECTOR, "config.json": CONFIG}
    assert _copies(client, "m-gguf-q8")["flash"] == "verified"
    _newer(hub)
    _put(root, "flash", HELD_FOLDER, {"m-Q4.gguf": NEW})   # Q4 at REV2, beside Q8
    _scan(client, worker, "flash")
    [f] = _found(client)
    assert {x["path"] for x in f["files"]} >= {"m-Q4.gguf", "mmproj.gguf"}
    assert _import(client, f["id"]).status_code == 409           # held
    r = _import(client, f["id"], alias="chat-next", new_alias=True)
    assert r.status_code == 201, r.text
    worker.tick()
    assert _copies(client, "chat-next") == {"flash": "verified"}
    # The new alias has its own complete set ...
    new = root / "flash" / NEW_FOLDER
    assert {p.name: p.read_bytes() for p in new.iterdir()} == {
        "m-Q4.gguf": NEW, "mmproj.gguf": PROJECTOR, "config.json": CONFIG}
    # ... and the Q8 copy still has every file it lists, with the bytes its lock says.
    held = root / "flash" / HELD_FOLDER
    assert {name: sha((held / name).read_bytes()) for name in q8} == {
        name: sha(data) for name, data in q8.items()}
    assert not (held / "m-Q4.gguf").exists()          # its own weights moved
    assert _copies(client, "m-gguf-q8")["flash"] == "verified"
    assert _scan(client, worker, "flash")["found"] == 0


def _kept_import(tmp_path, plant):
    """A found model in hf/org/m-GGUF whose projector another copy needs: imported into the
    new alias's folder with the projector kept. `plant(part)` puts something at the
    temporary name the kept copy is written through, before the import runs."""
    from modelharbor.agent.transfer import FileSpec, import_verified

    root = tmp_path / "tier"
    src, dst = root / "hf" / "org" / "m-GGUF", root / NEW_FOLDER
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    (src / "m-Q4.gguf").write_bytes(NEW)
    (src / "mmproj.gguf").write_bytes(PROJECTOR)
    plant(dst / ".mmproj.gguf.modelharbor-copy")
    files = [FileSpec("m-Q4.gguf", len(NEW), sha(NEW)),
             FileSpec("mmproj.gguf", len(PROJECTOR), sha(PROJECTOR))]
    return src, dst, lambda: import_verified(src, dst, files, {}, root, keep={"mmproj.gguf"})


def test_a_link_at_the_kept_copys_temporary_name_never_changes_its_target(tmp_path):
    outside = tmp_path / "elsewhere" / "model.gguf"
    outside.parent.mkdir()
    outside.write_bytes(b"weights")

    def link(part):
        try:
            part.symlink_to(outside)
        except (OSError, NotImplementedError) as e:
            pytest.skip(f"this platform cannot create a symlink here: {e}")

    src, dst, run = _kept_import(tmp_path, link)
    run()
    assert outside.read_bytes() == b"weights"
    final = dst / "mmproj.gguf"
    assert not final.is_symlink() and final.read_bytes() == PROJECTOR
    assert (src / "mmproj.gguf").read_bytes() == PROJECTOR      # kept where it was
    assert sorted(p.name for p in dst.iterdir()) == ["m-Q4.gguf", "mmproj.gguf"]


def test_a_kept_copy_that_cannot_be_made_moves_nothing(tmp_path):
    from modelharbor.agent.transfer import TransferError

    src, dst, run = _kept_import(tmp_path, lambda part: part.mkdir())  # a folder in the way
    with pytest.raises((TransferError, OSError)):
        run()
    assert sorted(p.name for p in src.iterdir()) == ["m-Q4.gguf", "mmproj.gguf"]
    assert [p.name for p in dst.iterdir()] == [".mmproj.gguf.modelharbor-copy"]


def test_a_kept_import_reports_each_files_size_once(tmp_path):
    from modelharbor.agent.transfer import FileSpec, import_verified

    src, dst, _ = _kept_import(tmp_path, lambda part: None)
    files = [FileSpec("m-Q4.gguf", len(NEW), sha(NEW)),
             FileSpec("mmproj.gguf", len(PROJECTOR), sha(PROJECTOR))]
    counted: list[int] = []
    hashes = import_verified(src, dst, files, {}, tmp_path / "tier", progress=counted.append,
                             keep={"mmproj.gguf"})
    assert sum(counted) == len(NEW) + len(PROJECTOR)
    assert hashes == {"m-Q4.gguf": sha(NEW), "mmproj.gguf": sha(PROJECTOR)}
    assert {p.name: p.read_bytes() for p in dst.iterdir()} == {
        "m-Q4.gguf": NEW, "mmproj.gguf": PROJECTOR}
    assert [p.name for p in src.iterdir()] == ["mmproj.gguf"]


@pytest.mark.parametrize("changed", [
    pytest.param(lambda data: bytes([data[0] ^ 1]) + data[1:], id="altered"),
    pytest.param(lambda data: data[:-1], id="short"),
])
def test_a_kept_copy_that_comes_out_different_fails_the_import_and_moves_nothing(
        tmp_path, changed):
    """The kept file changes between its hash and its copy: the copy is hashed as it is
    written, so the import fails before any file is placed or moved."""
    from modelharbor.agent.transfer import FileSpec, TransferError, import_verified

    src, dst, _ = _kept_import(tmp_path, lambda part: None)
    altered = changed(PROJECTOR)
    files = [FileSpec("m-Q4.gguf", len(NEW), sha(NEW)),
             FileSpec("mmproj.gguf", len(PROJECTOR), sha(PROJECTOR))]

    def change_it():
        (src / "mmproj.gguf").write_bytes(altered)

    with pytest.raises(TransferError, match="mmproj.gguf"):
        import_verified(src, dst, files, {}, tmp_path / "tier", before_move=change_it,
                        keep={"mmproj.gguf"})
    assert {p.name: p.read_bytes() for p in src.iterdir()} == {
        "m-Q4.gguf": NEW, "mmproj.gguf": altered}     # the other copy's file as it stands
    assert list(dst.iterdir()) == []                   # nothing placed, no temporary file


def test_an_import_that_keeps_files_goes_to_an_agent_that_lists_imports():
    """Every connected agent speaks protocol 5, which runs `keep`: only its ops count. An
    agent below 5 is never connected (test_host_agent)."""
    from modelharbor.agent.spec import IMPORT, JobSpec, Place
    from modelharbor.catalog.models import Agent
    from modelharbor.tiers.dispatch import IMPORT_KEEP, supports

    ops = ["copy", "remove", "download", "scan", "import"]
    assert supports(Agent(ops=ops, protocol=5), IMPORT)
    assert supports(Agent(ops=ops, protocol=5), IMPORT_KEEP)
    assert not supports(Agent(ops=ops[:3], protocol=5), IMPORT_KEEP)
    spec = JobSpec(job=1, claim="c", op="import", dest=Place("flash", NEW_FOLDER), files=[],
                   keep=["mmproj.gguf"])
    assert JobSpec.from_dict(spec.to_dict()).keep == ["mmproj.gguf"]
    assert JobSpec.from_dict({**spec.to_dict(), "keep": None}).keep == []


# ------------------------------------------------------------------ registry import
def _provisioning(root, revision: str) -> None:
    (root / "storage").mkdir(parents=True, exist_ok=True)
    (root / "storage" / "models.yml").write_text(textwrap.dedent("""
        models:
          big:
            repo: mlx-community/Big-4bit
            format: mlx
            storage_policy: nas-only
            notes: first
          small:
            repo: mlx-community/Small-4bit
            format: mlx
            storage_policy: nas-only
            notes: first
    """), encoding="utf-8")
    lock = {"schema": 1, "models": {alias: {
        "repo": f"mlx-community/{alias.title()}-4bit", "revision": revision,
        "total_bytes": 10, "files": [{"path": "model.safetensors", "size": 10}]}
        for alias in ("big", "small")}}
    (root / "storage" / "models.lock.json").write_text(json.dumps(lock), encoding="utf-8")


def test_a_registry_import_skips_a_held_alias_and_applies_the_rest(tmp_path):
    client, _, _, _ = _make(tmp_path / "svc")
    repo = tmp_path / "provisioning"
    _provisioning(repo, REV)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    assert _hold(client, "big").status_code == 200
    _provisioning(repo, REV2)
    report = client.post("/api/catalog/import/registry").json()
    assert report["skipped"] == [f"big: held at {REV[:8]}; the lock has {REV2[:8]}. Untick "
                                 "Hold revision and import again to update it"]
    assert report["superseded"] == [f"small: {REV[:8]} -> {REV2[:8]}"]
    assert _artifact(client, "big")["revision"] == REV
    assert _artifact(client, "small")["revision"] == REV2
    assert _labels(client) == ["big", "small", f"small@{REV[:8]}"]   # never a new alias
    # The same commit is no refusal; cleared, the import updates the alias.
    _hold(client, "big", False)
    report = client.post("/api/catalog/import/registry").json()
    assert report["skipped"] == [] and report["superseded"] == [f"big: {REV[:8]} -> {REV2[:8]}"]


# ------------------------------------------------------------------ folders and upgrades
def test_a_library_folder_with_a_commit_is_read_as_its_repository():
    [f] = scanner.recognise([(f"{NEW_FOLDER}/m-Q4.gguf", 10)])
    assert (f.path, f.layout, f.repo, f.revision) == (NEW_FOLDER, "library", REPO, None)


def test_the_short_commit_grows_while_it_names_another_commits_folder(tmp_path):
    init_db(database_url(tmp_path, "f"))
    first, second = "abcdef01" + "1" * 32, "abcdef01" + "2" * 32
    with new_session() as session:
        assert folder_for(session, REPO, first) == f"hf/{REPO}@abcdef01"
        session.add(Artifact(alias="one", repo=REPO, revision=first, format="gguf",
                             folder=f"hf/{REPO}@abcdef01"))
        session.flush()
        assert folder_for(session, REPO, first) == f"hf/{REPO}@abcdef01"  # its own commit
        assert folder_for(session, REPO, second) == f"hf/{REPO}@abcdef012222"
        assert new_alias_for(session, "x" * 100, second) == f"{'x' * 91}-abcdef01"


@pytest.mark.parametrize("length", [95, 96, 97, 98, 99, 100])
def test_a_new_alias_cut_for_its_counter_is_never_a_taken_alias(tmp_path, length):
    """Issue 72: the name cut again to make room for -2, -3 ... no longer starts with the
    first name, and may be another artifact's alias, current or superseded."""
    init_db(database_url(tmp_path, f"n{length}"))
    held, revision = "a" * length, "abcdef01" + "9" * 32
    base = f"{'a' * 91}-abcdef01"   # cut to fit 100 characters
    with new_session() as session:
        def take(alias: str, newer: Artifact | None = None) -> Artifact:
            n = session.query(Artifact).count()
            art = Artifact(alias=alias, repo=f"other/r{n}", revision=f"{n:040d}", format="gguf",
                           superseded_by_id=newer.id if newer else None)
            session.add(art)
            session.flush()
            return art

        current = take(held)
        assert new_alias_for(session, held, revision) == base
        take(base)
        take(f"{base[:98]}-2", newer=current)   # superseded, and no prefix match on base
        take(f"{base[:98]}-3")
        name = new_alias_for(session, held, revision)
        assert name == f"{base[:98]}-4" and len(name) == 100
        for n in range(4, 10):
            take(f"{base[:98]}-{n}")
        name = new_alias_for(session, held, revision)
        assert name == f"{base[:97]}-10" and len(name) == 100


def test_an_existing_database_gets_the_columns_and_keeps_its_folders(tmp_path):
    client, worker, _, root = _make(tmp_path)
    _start(client)
    worker.tick()
    path = _artifact(client, "m-gguf-q4")["copies"][0]["path"]
    settings = client.app.state.settings
    with new_session() as session:   # as a version before Hold revision left it
        session.execute(text("ALTER TABLE artifact DROP COLUMN held"))
        session.execute(text("ALTER TABLE artifact DROP COLUMN folder"))
        forget_version(session)
        session.commit()
    from fastapi.testclient import TestClient

    app = create_app(settings)
    app.state.hf = client.app.state.hf
    again = TestClient(app)
    art = _artifact(again, "m-gguf-q4")
    assert (art["held"], art["folder"]) == (False, HELD_FOLDER)
    assert art["copies"][0]["path"] == path
    assert (root / "flash").joinpath(*FOLDER, "m-Q4.gguf").read_bytes() == WEIGHTS

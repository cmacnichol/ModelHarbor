"""Remove model (issue 30): the user removes an artifact from the library, every copy of it is
deleted by agents (the archive copy included, and last), and a later download or import
restores it under the same alias.

The first part drives the pure policy engine; the rest goes through the HTTP API and worker
passes, with a fake source and temporary tier folders holding real files."""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
import json

import pytest
from databases import forget_version
from fastapi.testclient import TestClient
from front_door import FrontDoor
from sqlalchemy import inspect, select, text
from test_downloads import (
    PROJECTOR,
    REV,
    REV2,
    WEIGHTS,
    _artifact,
    _copies,
    _jobs,
    _start,
    _tier_id,
)
from test_hold import NEW, NEW_FOLDER, _held, _hold, _newer, _provisioning
from test_import import Q4, Source, _found, _import, _make, _put, _scan, _tree

from modelharbor.agent import executor
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Dependency,
    DependencyKind,
    EngineProfile,
    EngineState,
    JobState,
    TransferJob,
)
from modelharbor.db import new_session
from modelharbor.mcp_server import build
from modelharbor.tiers.policy import (
    AUTOMATION_RULES,
    REMOVE_MODEL,
    ArtifactView,
    Move,
    TierSpec,
    Trigger,
    evaluate,
)

# ================================================================== the policy engine
GB = 1_000_000_000
NOW = dt.datetime(2026, 12, 12, tzinfo=dt.UTC)
SSD, FLASH, ARCHIVE = "mac-ssd", "nas-flash", "nas-archive"
TIERS = [TierSpec(SSD, 1, 100 * GB, 0.90, 0.75, "serving"),
         TierSpec(FLASH, 2, 800 * GB, 0.90, 0.80),
         TierSpec(ARCHIVE, 3, None, role="archive")]
EVERYWHERE = {SSD: "verified", FLASH: "verified", ARCHIVE: "verified"}
ALL_RULES = Trigger("automation", rules=frozenset(AUTOMATION_RULES))


def view(alias: str, copies: dict | None = None, gb: float = 10, **kw) -> ArtifactView:
    return ArtifactView(alias, int(gb * GB), kw.pop("policy", "cached"),
                        dict(EVERYWHERE if copies is None else copies), **kw)


def removals(p) -> list[tuple[str, str, str]]:
    return [(a.alias, a.tier, a.rule) for a in p.actions if a.op == "remove"]


def why(p, alias: str, tier: str) -> str | None:
    return next((b.reason for b in p.blocked
                 if b.op == "remove" and b.alias == alias and b.tier == tier), None)


def test_a_removed_artifact_loses_every_copy_and_the_archive_copy_goes_last():
    p = evaluate(TIERS, [view("gone", removed=True)], ALL_RULES, NOW)
    assert removals(p) == [("gone", SSD, REMOVE_MODEL), ("gone", FLASH, REMOVE_MODEL)]
    assert why(p, "gone", ARCHIVE) == \
        "the archive copy goes last, once the other copies are removed"
    # Once only the archive copy is left, it goes too: the last verified copy, on purpose.
    p = evaluate(TIERS, [view("gone", {ARCHIVE: "verified"}, removed=True)], ALL_RULES, NOW)
    assert removals(p) == [("gone", ARCHIVE, REMOVE_MODEL)]
    assert p.blocked == []


def test_the_removal_runs_in_every_background_evaluation_and_from_every_state():
    copies = {SSD: "partial", FLASH: "missing"}
    for trigger in (Trigger("assignment"), Trigger("automation"), ALL_RULES,
                    Trigger("schedule"), Trigger("manual")):
        p = evaluate(TIERS, [view("gone", copies, removed=True)], trigger, NOW)
        assert removals(p) == [("gone", SSD, REMOVE_MODEL), ("gone", FLASH, REMOVE_MODEL)]


@pytest.mark.parametrize("kw, reason", [
    ({"protected": True}, "protected: clear Protected first"),
    ({"in_use": True}, "in use"),
])
def test_a_removed_artifact_still_obeys_protected_and_in_use(kw, reason):
    p = evaluate(TIERS, [view("gone", removed=True, **kw)], ALL_RULES, NOW)
    assert removals(p) == []
    assert why(p, "gone", SSD) == why(p, "gone", FLASH) == reason


def test_a_removed_artifact_waits_while_a_copy_is_transferring():
    p = evaluate(TIERS, [view("gone", {SSD: "verified", FLASH: "transferring"}, removed=True)],
                 ALL_RULES, NOW)
    assert removals(p) == []
    assert why(p, "gone", SSD) == "a copy is transferring"


def test_a_removed_dependency_stays_while_a_model_in_the_library_needs_it():
    arts = [view("draft", removed=True),
            view("user", {SSD: "verified"}, deps=["draft"])]
    p = evaluate(TIERS, arts, ALL_RULES, NOW)
    assert ("draft", SSD, REMOVE_MODEL) not in removals(p)
    assert why(p, "draft", SSD) == f"required by user on {SSD}"
    assert ("draft", FLASH, REMOVE_MODEL) in removals(p)   # nothing needs it there
    # A user that is itself removed does not hold it back.
    arts[1].removed = True
    p = evaluate(TIERS, arts, ALL_RULES, NOW)
    assert ("draft", SSD, REMOVE_MODEL) in removals(p)
    # In use as the dependency of a model in use: kept, as on any other path.
    arts = [view("draft", removed=True), view("user", {}, deps=["draft"], in_use=True)]
    p = evaluate(TIERS, arts, ALL_RULES, NOW)
    assert why(p, "draft", SSD) == "in use as a dependency"


def test_no_rule_copies_promotes_or_archives_a_removed_artifact():
    """Pinned, assigned, archived, demand, a move request and the archive rules: none copies
    a removed artifact anywhere, even with a Download click's archive approval left over."""
    for policy, home in (("pinned", None), ("cached", None), ("nas-only", FLASH),
                         ("archived", None)):
        gone = view("gone", {FLASH: "missing"}, policy=policy, home=home, removed=True,
                    archive_approved=True, local=True)
        other = view("still-here", {FLASH: "verified"})
        trigger = Trigger("automation", aliases=("gone",), rules=frozenset(AUTOMATION_RULES),
                          moves=(Move("gone", SSD), Move("gone", ARCHIVE, True)))
        for t in (trigger, Trigger("schedule"), Trigger("assignment"),
                  Trigger("demand", ("gone",)), Trigger("manual", ("gone",), "promote")):
            p = evaluate(TIERS, [gone, other], t, NOW)
            assert not [a for a in p.actions if a.op == "copy" and a.alias == "gone"], (policy, t)


# Every way the engine could be asked to remove something, for an artifact that is not
# removed: every trigger kind, every assignment, and move requests in both directions.
def _situations():
    tiny = [TierSpec(SSD, 1, 1 * GB, 0.5, 0.1, "serving"),
            TierSpec(FLASH, 2, 1 * GB, 0.5, 0.1),
            TierSpec(ARCHIVE, 3, 1 * GB, 0.5, 0.1, role="archive", free_bytes=0,
                     total_bytes=GB)]
    old = NOW - dt.timedelta(days=400)
    for tiers, policy, home, superseded, protected in itertools.product(
            (TIERS, tiny), ("pinned", "cached", "nas-only", "archived"), (None, FLASH),
            (False, True), (False, True)):
        arts = [view("x", policy=policy, home=home, superseded=superseded,
                     protected=protected, last_used=old, hot_since=old),
                view("y", {SSD: "verified", ARCHIVE: "verified"}, gb=50, last_used=old)]
        moves = (Move("x", FLASH, True), Move("x", ARCHIVE, True), Move("x", SSD))
        for trigger in (
                Trigger("assignment"), Trigger("schedule"), Trigger("watermark"),
                Trigger("idle"), Trigger("demand", ("y",)),
                Trigger("manual"), Trigger("manual", ("x", "y"), "demote", ARCHIVE),
                Trigger("manual", ("x", "y"), "demote", FLASH),
                Trigger("automation", aliases=("y",), rules=frozenset(AUTOMATION_RULES),
                        moves=moves),
                Trigger("automation", rules=frozenset(AUTOMATION_RULES), evict=False)):
            yield tiers, arts, trigger


def test_no_other_path_removes_an_archive_copy():
    """ADR 0004: only Remove model deletes an archive copy. Nothing else does, whatever the
    assignment, trigger, move request or room on the tiers."""
    seen = 0
    for tiers, arts, trigger in _situations():
        p = evaluate(tiers, arts, trigger, NOW)
        assert not [a for a in p.actions if a.op == "remove" and a.tier == ARCHIVE], trigger
        assert REMOVE_MODEL not in {a.rule for a in p.actions}
        seen += 1
    assert seen > 300


def test_no_other_path_removes_a_last_verified_copy():
    """Removing a last verified copy is Remove model's narrow exception, tied to the
    artifact's removed mark: no rule, assignment or request does it for any other."""
    for tiers, _, trigger in _situations():
        for tier, policy in itertools.product((SSD, FLASH, ARCHIVE),
                                              ("cached", "pinned", "nas-only", "archived")):
            arts = [view("only", {tier: "verified"}, policy=policy, home=FLASH),
                    view("z", {FLASH: "partial"}, policy="archived")]
            p = evaluate(tiers, arts, trigger, NOW)
            gone = {(a.op, a.alias) for a in p.actions}
            assert ("remove", "only") not in gone and ("remove", "z") not in gone, trigger


# ================================================================== through the service
@pytest.fixture
def env(tmp_path):
    return _make(tmp_path)


Q4_FILES = ("m-Q4.gguf", "config.json", "mmproj.gguf")
FOLDER = "hf/org/m-GGUF"


def _id(client, label: str) -> int:
    return _artifact(client, label)["id"]


def _preview(client, label: str) -> dict:
    r = client.get(f"/api/catalog/artifacts/{_id(client, label)}/removal")
    assert r.status_code == 200, r.text
    return r.json()


def _remove(client, label: str, confirm: str | None = None):
    return client.post(f"/api/catalog/artifacts/{_id(client, label)}/remove",
                       json={"confirm": label if confirm is None else confirm})


def _files(root, tier: str, folder: str = FOLDER) -> set[str]:
    base = root / tier / folder
    return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()} \
        if base.exists() else set()


def _downloaded(env, *variants: str) -> None:
    """Each variant downloaded to flash, with the archive copy its click approved."""
    client, worker, _, _ = env
    for v in variants:
        assert _start(client, variant=v).status_code == 201
        worker.tick()
    for v in variants:
        assert _copies(client, f"m-gguf-{v.lower()}") == {"flash": "verified",
                                                          "archive": "verified"}


def _db(fn):
    with new_session() as session:
        out = fn(session)
        session.commit()
        return out


def _art_id(session, alias: str) -> int:
    return session.scalars(select(Artifact.id).where(Artifact.alias == alias,
                                                     Artifact.superseded_by_id.is_(None))).one()


# ------------------------------------------------------------------ the happy path
def test_remove_model_deletes_every_copy_and_leaves_the_neighbouring_variant(env):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    p = _preview(client, "m-gguf-q4")
    assert (p["artifact"], p["allowed"], p["refusals"], p["kept"]) == (
        "m-gguf-q4", True, [], [])
    [item] = p["going"]
    assert [(c["tier"], c["role"], c["state"]) for c in item["copies"]] == [
        ("flash", "ready", "verified"), ("archive", "archive", "verified")]
    assert all(c["bytes"] == item["total_bytes"] > 0 for c in item["copies"])

    r = _remove(client, "m-gguf-q4")
    assert r.status_code == 200, r.text
    art = _artifact(client, "m-gguf-q4")
    assert art["removed"] == "removing" and art["removed_at"]
    assert art["archive"] is None and art["assigned_tier"] is None
    assert all(_files(root, t) == {"m-Q4.gguf", "config.json", "mmproj.gguf", "m-Q8.gguf"}
               for t in ("flash", "archive"))   # the request deleted nothing

    worker.tick()
    art = _artifact(client, "m-gguf-q4")
    assert (art["removed"], art["copies"]) == ("removed", [])
    assert art["revision"] == REV and {f["path"] for f in art["files"]} == set(Q4_FILES)
    for tier in ("flash", "archive"):
        assert _files(root, tier) == {"m-Q8.gguf"}   # the other variant's file stays
    assert _copies(client, "m-gguf-q8") == {"flash": "verified", "archive": "verified"}
    # Both removals ran as jobs of rule remove-model, the archive copy after the other.
    assert _jobs(client)[-2:] == [("remove", "flash", REMOVE_MODEL, "done"),
                                  ("remove", "archive", REMOVE_MODEL, "done")]
    # Nothing comes back on later passes, with every rule automatic.
    client.put("/api/automation", json=client.get("/api/automation").json()["settings"] | {
        r: "auto" for r in AUTOMATION_RULES})
    worker.tick()
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {}
    assert _files(root, "flash") == {"m-Q8.gguf"}


def test_the_last_variant_out_prunes_empty_folders_but_never_the_tier_root(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    for tier in ("flash", "archive"):
        assert not (root / tier / "hf").exists()        # emptied folders are pruned
        assert (root / tier).is_dir()                   # the tier root stays
        assert (root / tier / ".modelharbor-tier").is_file()   # with its marker


def test_untracked_files_in_the_folder_are_never_deleted(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    (root / "flash" / FOLDER / "README.md").write_text("mine")
    (root / "flash" / FOLDER / "sub").mkdir()
    (root / "flash" / FOLDER / "sub" / "notes.txt").write_text("mine too")
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _files(root, "flash") == {"README.md", "sub/notes.txt"}


class Shared(Source):
    """Q8 lists the Q4 variant's config and projector too: files two variants share."""

    def detail(self, repo, revision, memory_budget_gb):
        d = super().detail(repo, revision, memory_budget_gb)
        q4, q8 = d.variants
        q8.files += [f for f in [*q4.files, *q4.dependencies] if f.path != "m-Q4.gguf"]
        q8.total_bytes = sum(f.size or 0 for f in q8.files)
        return d


def test_files_another_copy_on_the_tier_lists_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr("test_import.Source", Shared)
    env = _make(tmp_path)
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    for tier in ("flash", "archive"):
        assert _files(root, tier) == {"m-Q8.gguf", "config.json", "mmproj.gguf"}
        assert (root / tier / FOLDER / "mmproj.gguf").read_bytes() == PROJECTOR
    # The last of them out takes the shared files with it.
    assert _remove(client, "m-gguf-q8").status_code == 200
    worker.tick()
    assert _files(root, "flash") == _files(root, "archive") == set()


def test_a_name_another_copy_lists_in_other_case_is_kept(env):
    """A tier's filesystem may ignore case: two spellings of one name count as one file."""
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")

    def rename(session):
        q8 = session.get(Artifact, _art_id(session, "m-gguf-q8"))
        q8.files[0].path = "CONFIG.JSON"   # as if Q8's lock spelled Q4's config this way
    _db(rename)
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert "config.json" in _files(root, "flash")
    assert "m-Q4.gguf" not in _files(root, "flash")


def test_an_added_alias_in_its_own_folder_leaves_the_held_folder_alone(tmp_path):
    env = _make(tmp_path)
    client, worker, hub, root = env
    _held(env)
    _newer(hub)
    suggested = _start(client).json()["detail"]["held"]["suggested_alias"]
    assert _start(client, alias=suggested, new_alias=True).status_code == 201
    worker.tick()
    before = {t: _files(root, t) for t in ("flash", "archive")}
    assert _remove(client, suggested).status_code == 200
    worker.tick()
    for tier in ("flash", "archive"):
        assert not (root / tier / NEW_FOLDER).exists()
        assert _files(root, tier) == before[tier]   # the held entry's folder, untouched
        assert (root / tier / FOLDER / "m-Q4.gguf").read_bytes() == WEIGHTS
    assert NEW != WEIGHTS


# ------------------------------------------------------------------ refusals
def test_the_confirmation_must_name_the_model(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    for confirm in ("", "m-gguf-q8", "M-GGUF-Q4"):
        r = _remove(client, "m-gguf-q4", confirm)
        assert r.status_code == 422 and "m-gguf-q4" in r.json()["detail"]
    r = client.post(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}/remove", json={})
    assert r.status_code == 422
    assert _artifact(client, "m-gguf-q4")["removed"] is None
    assert client.post("/api/catalog/artifacts/999/remove",
                       json={"confirm": "x"}).status_code == 404


def test_remove_needs_the_admin_token_when_one_is_set(env, monkeypatch):
    client, worker, _, _ = env
    _downloaded(env, "Q4")
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "s3cret")
    r = _remove(client, "m-gguf-q4")
    assert r.status_code == 401 and _artifact(client, "m-gguf-q4")["removed"] is None
    r = client.post(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}/remove",
                    json={"confirm": "m-gguf-q4"}, headers={"X-Admin-Token": "s3cret"})
    assert r.status_code == 200


def _refused(client, worker, root, label: str, *expected: str) -> None:
    p = _preview(client, label)
    assert p["allowed"] is False and p["refusals"] == list(expected), p["refusals"]
    r = _remove(client, label)
    assert r.status_code == 409 and r.json()["detail"] == "; ".join(expected)
    worker.tick()
    assert _artifact(client, label)["removed"] is None
    assert "m-Q4.gguf" in _files(root, "flash")


def test_a_protected_model_is_refused(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    client.patch(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}", json={"protected": True})
    _refused(client, worker, root, "m-gguf-q4", "m-gguf-q4 is protected: clear Protected first")


@pytest.mark.parametrize("row, reason", [
    (lambda i: EngineState(engine="llama-server", model="m", artifact_id=i, loaded=True),
     "m-gguf-q4 is in use: loaded on llama-server"),
    (lambda i: EngineProfile(host="h", engine="llama-cpp", name="p", artifact_id=i,
                             active=True),
     "m-gguf-q4 is in use: the active engine profile llama-cpp/p points to it"),
])
def test_a_model_in_use_is_refused(env, row, reason):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    _db(lambda s: s.add(row(_art_id(s, "m-gguf-q4"))))
    _refused(client, worker, root, "m-gguf-q4", reason)


def test_a_model_pointed_to_by_a_workload_is_refused(env, monkeypatch):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    FrontDoor(monkeypatch, worker).report(("coding-default", "m-gguf-q4", None))
    _refused(client, worker, root, "m-gguf-q4",
             "workload coding-default points to m-gguf-q4: point it at another model first")


def test_a_model_that_is_a_dependency_of_one_in_use_is_refused(env, monkeypatch):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")

    def link(s):
        q4, q8 = _art_id(s, "m-gguf-q4"), _art_id(s, "m-gguf-q8")
        s.add(Dependency(artifact_id=q8, requires_id=q4, kind=DependencyKind.draft))
    _db(link)
    FrontDoor(monkeypatch, worker).report(("w", "m-gguf-q8", "m-gguf-q4"))
    _refused(client, worker, root, "m-gguf-q4",
             "m-gguf-q4 is a dependency of m-gguf-q8: remove that first, and m-gguf-q4 goes "
             "with the last model that uses it",
             "m-gguf-q4 is in use: a dependency of m-gguf-q8, which is in use")


def test_a_running_transfer_or_an_open_download_is_refused(env):
    client, worker, hub, root = env
    _downloaded(env, "Q4")
    job = _db(lambda s: s.scalars(select(TransferJob.id).where(
        TransferJob.op == "copy")).first())

    def state(value):
        def go(s):
            s.get(TransferJob, job).state = value
        return go
    _db(state(JobState.running))
    _refused(client, worker, root, "m-gguf-q4",
             "a copy of m-gguf-q4 on archive is running: wait for it to finish, or cancel it")
    _db(state(JobState.done))
    # A queued download (the user's click) is cancelled by the user, not by a removal.
    assert _start(client, tier_id=_tier_id(client, "ssd")).status_code == 201
    p = _preview(client, "m-gguf-q4")
    assert p["refusals"] == ["a download of m-gguf-q4 to ssd is queued: cancel it first"]
    # So is a failed one, which holds a partial copy and waits for Retry or Cancel.
    hub.fail = "m-Q4.gguf"
    worker.tick()
    p = _preview(client, "m-gguf-q4")
    assert p["refusals"] == ["a download of m-gguf-q4 to ssd is failed: cancel it first"]
    failed = next(j for j in client.get("/api/jobs").json()["jobs"] if j["state"] == "failed")
    assert client.post(f"/api/jobs/{failed['id']}/cancel").status_code == 200
    assert _preview(client, "m-gguf-q4")["allowed"] is True


def test_queued_and_proposed_copies_are_withdrawn_by_the_removal(env):
    client, worker, _, root = env
    archive = _tier_id(client, "archive")
    client.patch(f"/api/tiers/{archive}", json={"local_agent": False})   # no agent there
    assert _start(client).status_code == 201
    worker.tick()
    assert _jobs(client)[-1] == ("copy", "archive", "download", "queued")
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    jobs = _jobs(client)
    assert ("copy", "archive", "download", "cancelled") in jobs
    assert jobs[-1] == ("remove", "flash", REMOVE_MODEL, "done")
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"
    assert not (root / "archive" / FOLDER).exists()


def test_removing_twice_is_refused(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4")
    assert _remove(client, "m-gguf-q4").status_code == 200
    r = _remove(client, "m-gguf-q4")
    assert r.status_code == 409 and r.json()["detail"] == "m-gguf-q4 is being removed"
    worker.tick()
    assert _remove(client, "m-gguf-q4").json()["detail"] == "m-gguf-q4 is already removed"


def test_a_removed_model_takes_no_assignment_mark_hold_or_move(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4")
    assert _remove(client, "m-gguf-q4").status_code == 200
    i = _id(client, "m-gguf-q4")
    for body in ({"assigned_tier_id": _tier_id(client, "ssd")}, {"protected": True},
                 {"held": True}):
        r = client.patch(f"/api/catalog/artifacts/{i}", json=body)
        assert r.status_code == 409 and "removed from the library" in r.json()["detail"]
    r = client.patch(f"/api/catalog/artifacts/{i}", json={"note": "gone for now"})
    assert r.status_code == 200 and r.json()["note"] == "gone for now"   # the note stays the user's
    for source in ("ui", "api", "agent", "mcp"):
        r = client.post("/api/moves", json={"artifact": "m-gguf-q4", "tier": "ssd",
                                            "source": source})
        assert r.status_code == 409, r.text


def test_a_removal_job_cannot_be_cancelled(env):
    client, worker, _, _ = env
    flash = _tier_id(client, "flash")
    _downloaded(env, "Q4")
    client.patch(f"/api/tiers/{flash}", json={"local_agent": False})
    assert _remove(client, "m-gguf-q4").status_code == 200
    job = next(j for j in client.get("/api/jobs").json()["jobs"] if j["rule"] == REMOVE_MODEL)
    r = client.post(f"/api/jobs/{job['id']}/cancel")
    assert r.status_code == 409 and "cannot be cancelled" in r.json()["detail"]


# ------------------------------------------------------------------ dependencies
def _draft_of(session, user: str, draft: str) -> None:
    session.add(Dependency(artifact_id=_art_id(session, user),
                           requires_id=_art_id(session, draft), kind=DependencyKind.draft))


def test_a_dependency_goes_with_the_last_model_that_uses_it(env):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    p = _preview(client, "m-gguf-q4")
    assert [g["label"] for g in p["going"]] == ["m-gguf-q4", "m-gguf-q8"]
    assert [c["tier"] for c in p["going"][1]["copies"]] == ["flash", "archive"]
    assert _remove(client, "m-gguf-q4").status_code == 200
    assert _artifact(client, "m-gguf-q8")["removed"] == "removing"
    worker.tick()
    assert _files(root, "flash") == _files(root, "archive") == set()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"


def test_a_dependency_another_model_still_uses_stays(env):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")

    def other(s):
        s.add(Artifact(alias="other", repo="org/other", format="gguf", revision=REV2))
        s.flush()
        _draft_of(s, "m-gguf-q4", "m-gguf-q8")
        _draft_of(s, "other", "m-gguf-q8")
    _db(other)
    p = _preview(client, "m-gguf-q4")
    assert [g["label"] for g in p["going"]] == ["m-gguf-q4"]
    assert p["kept"] == [{"label": "m-gguf-q8", "used_by": ["other"]}]
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] is None
    assert _files(root, "flash") == {"m-Q8.gguf"}


def test_a_dependency_that_is_protected_or_in_use_refuses_the_removal(env):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    client.patch(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q8')}", json={"protected": True})
    _db(lambda s: s.add(EngineState(engine="e", model="m", loaded=True,
                                    artifact_id=_art_id(s, "m-gguf-q8"))))
    _refused(client, worker, root, "m-gguf-q4",
             "its dependency m-gguf-q8 is protected: clear Protected first",
             "its dependency m-gguf-q8 is in use: loaded on e")


# ------------------------------------------------------------------ superseded
def test_a_superseded_revision_with_copies_can_be_removed(env):
    client, worker, hub, root = env
    _downloaded(env, "Q4")
    _newer(hub)
    r = _start(client, tier_id=_tier_id(client, "ssd"))
    assert r.status_code == 201
    # The click approved replacing the older revision on flash too (rule 12); the user
    # withdrew that, so the older revision keeps its flash copy.
    _db(lambda s: setattr(s.get(Artifact, r.json()["artifact"]["id"]), "update_approved",
                          None))
    worker.tick()
    old = f"m-gguf-q4@{REV[:8]}"
    assert _copies(client, old) == {"flash": "verified"}   # the archive copy was replaced
    assert _copies(client, "m-gguf-q4") == {"ssd": "verified", "archive": "verified"}
    assert _remove(client, old).status_code == 200
    worker.tick()
    assert _artifact(client, old)["removed"] == "removed"
    assert _files(root, "flash") == set()
    assert (root / "ssd" / FOLDER / "m-Q4.gguf").read_bytes() == NEW
    assert (root / "archive" / FOLDER / "m-Q4.gguf").read_bytes() == NEW
    assert _artifact(client, "m-gguf-q4")["removed"] is None


def test_a_superseded_revision_with_no_copy_has_nothing_to_remove(env):
    client, worker, hub, _ = env
    _downloaded(env, "Q4")
    _newer(hub)
    _start(client)                      # to flash: replaces the old revision there in place
    worker.tick()
    old = f"m-gguf-q4@{REV[:8]}"
    assert _copies(client, old) == {}
    assert _preview(client, old)["refusals"] == [
        f"{old} is a superseded revision with no copies: there is nothing to remove"]


# ------------------------------------------------------------------ held
def test_a_held_model_can_be_removed_and_the_hold_is_cleared(env):
    client, worker, hub, root = env
    _held(env)
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    art = _artifact(client, "m-gguf-q4")
    assert (art["removed"], art["held"]) == ("removed", False)
    # Download again of the newer commit is not refused: it supersedes, as for any model.
    _newer(hub)
    r = _start(client)
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["revision"], r.json()["artifact"]["removed"]) == (REV2, None)
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _artifact(client, f"m-gguf-q4@{REV[:8]}")["removed"] == "removed"
    assert _hold(client, "m-gguf-q4").json()["held"] is True   # a hold can be set again


# ------------------------------------------------------------------ failure and retry
def test_a_failed_removal_keeps_its_record_and_is_retried_by_the_user(env, monkeypatch):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    real = executor.remove_files

    def broken(*a, **kw):
        raise OSError("device busy")
    monkeypatch.setattr(executor, "remove_files", broken)
    client.put("/api/automation", json=client.get("/api/automation").json()["settings"] | {
        r: "auto" for r in AUTOMATION_RULES})
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    worker.tick()
    art = _artifact(client, "m-gguf-q4")
    # Not removed while a copy record is left: the flash record stays (verified: no file was
    # deleted, issue 100), and the archive copy waits to go last. Nothing copies the model
    # back meanwhile.
    assert art["removed"] == "removing"
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    jobs = [j for j in client.get("/api/jobs").json()["jobs"] if j["artifact"] == "m-gguf-q4"]
    assert [(j["op"], j["tier"], j["state"]) for j in jobs if j["rule"] == REMOVE_MODEL] == [
        ("remove", "flash", "failed")]
    assert not [j for j in jobs if j["op"] == "copy" and j["state"] != "done"]
    waiting = client.get("/api/jobs").json()["waiting"]
    assert {"op": "remove", "artifact": "m-gguf-q4", "tier": "archive",
            "reason": "the archive copy goes last, once the other copies are removed"} in waiting
    # Download again is refused until the removal has finished.
    r = _start(client)
    assert r.status_code == 409 and "still being removed" in r.json()["detail"]

    monkeypatch.setattr(executor, "remove_files", real)
    failed = next(j for j in jobs if j["state"] == "failed")
    assert client.post(f"/api/jobs/{failed['id']}/retry").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"
    assert _files(root, "flash") == _files(root, "archive") == set()


def test_a_tier_with_no_agent_keeps_the_removal_waiting(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    archive = _tier_id(client, "archive")
    client.patch(f"/api/tiers/{archive}", json={"local_agent": False})
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removing"
    assert _copies(client, "m-gguf-q4") == {"archive": "verified"}
    assert _jobs(client)[-1] == ("remove", "archive", REMOVE_MODEL, "queued")
    assert _files(root, "archive") == set(Q4_FILES)
    client.patch(f"/api/tiers/{archive}", json={"local_agent": True})
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"


# ------------------------------------------------------------------ restore
def test_download_again_restores_the_model_under_its_alias_with_its_note(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    i = _id(client, "m-gguf-q4")
    client.patch(f"/api/catalog/artifacts/{i}", json={"note": "keep for later"})
    lock = _artifact(client, "m-gguf-q4")["files"]
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    r = _start(client)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["id"], art["alias"], art["revision"], art["note"], art["removed"]) == (
        i, "m-gguf-q4", REV, "keep for later", None)
    assert art["files"] == lock
    worker.tick()
    # The archive rule applies again: the click's archive copy follows the download.
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _files(root, "archive") == set(Q4_FILES)


def test_restoring_a_model_restores_the_dependencies_that_went_with_it(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _start(client).status_code == 201
    assert _artifact(client, "m-gguf-q8")["removed"] is None   # in the library, no copy yet
    assert _copies(client, "m-gguf-q8") == {}


def test_a_newer_commit_restores_the_dependencies_and_supersedes_the_removed_entry(env):
    """Download again at a newer commit makes a new artifact that keeps the dependency links:
    its removed dependencies come back with it. The removed revision stays a superseded,
    removed record: it no longer holds the alias."""
    client, worker, hub, _ = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    _newer(hub)
    r = _start(client)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["revision"], art["removed"], art["dependencies"]) == (REV2, None, ["m-gguf-q8"])
    assert _artifact(client, "m-gguf-q8")["removed"] is None
    old = _artifact(client, f"m-gguf-q4@{REV[:8]}")
    assert (old["superseded"], old["removed"], old["copies"]) == (True, "removed", [])
    assert [a["label"] for a in client.get("/api/catalog/artifacts").json()
            if a["alias"] == "m-gguf-q4" and not a["superseded"]] == ["m-gguf-q4"]
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    # The dependency is downloaded again like any model in the library.
    assert _start(client, variant="Q8").status_code == 201
    worker.tick()
    assert _copies(client, "m-gguf-q8") == {"flash": "verified", "archive": "verified"}


def test_importing_found_files_at_a_newer_commit_restores_the_dependencies(env):
    client, worker, hub, root = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    _newer(hub)
    _put(root, "flash", "org/m-GGUF", Q4 | {"m-Q4.gguf": NEW})
    _scan(client, worker)
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["revision"], r.json()["artifact"]["removed"]) == (REV2, None)
    assert _artifact(client, "m-gguf-q8")["removed"] is None
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def _removed_at_newer_commit(env) -> None:
    """m-gguf-q4 downloaded at REV2 (the source's newest) with a note, then removed; REV's
    files put back on flash by hand and found by a scan."""
    client, worker, hub, root = env
    _newer(hub)
    _downloaded(env, "Q4")
    client.patch(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}",
                 json={"note": "keep for later"})
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    _put(root, "flash", "org/m-GGUF", Q4)
    _scan(client, worker)


def test_importing_found_files_at_an_older_commit_restores_the_alias_at_that_commit(env):
    """Issue 62: the removed entry has no copies, so there is nothing newer to protect. The
    alias is current again at the imported commit, with its note and the dependency links
    the removed entry had; the removed revision stays a superseded, removed record."""
    client, worker, _, root = env
    _removed_at_newer_commit(env)
    [f] = _found(client)
    assert (f["match"]["revision"], f["match"]["alias"]) == (REV, "m-gguf-q4")
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["label"], art["revision"], art["superseded"], art["removed"], art["note"]) == (
        "m-gguf-q4", REV, False, None, "keep for later")
    old = _artifact(client, f"m-gguf-q4@{REV2[:8]}")
    assert (old["superseded"], old["removed"], old["copies"]) == (True, "removed", [])
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _files(root, "flash") == set(Q4_FILES)
    assert (root / "flash" / FOLDER / "m-Q4.gguf").read_bytes() == WEIGHTS


def test_an_older_commit_brings_back_the_dependencies_the_removed_entry_had(env):
    client, worker, hub, root = env
    _downloaded(env, "Q8")
    _newer(hub)
    _downloaded(env, "Q4")   # at REV2
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"
    _put(root, "flash", "org/m-GGUF", Q4)
    _scan(client, worker)
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["revision"], art["removed"], art["dependencies"]) == (REV, None, ["m-gguf-q8"])
    assert _artifact(client, "m-gguf-q8")["removed"] is None   # in the library, no copy yet


def test_an_older_revision_already_in_the_library_becomes_current_again(env):
    """The removed entry already had a superseded revision at the imported commit (the
    UniqueConstraint allows one row per alias and commit): that row is current again, with
    its own lock, the alias's note, and its own dependency, which was removed, restored.
    The newer entry never needed that dependency, which was removed on its own."""
    client, worker, hub, root = env
    _downloaded(env, "Q4")   # at REV
    rev_id, lock = _id(client, "m-gguf-q4"), _artifact(client, "m-gguf-q4")["files"]
    _newer(hub)
    assert _start(client).status_code == 201   # REV2 to flash: replaces REV there in place
    worker.tick()
    old = f"m-gguf-q4@{REV[:8]}"
    assert _copies(client, old) == {}
    _downloaded(env, "Q8")
    _db(lambda s: s.add(Dependency(artifact_id=rev_id, requires_id=_art_id(s, "m-gguf-q8"),
                                   kind=DependencyKind.draft)))
    assert _remove(client, "m-gguf-q8").status_code == 200   # no model in the library needs it
    client.patch(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}",
                 json={"note": "keep for later"})
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"
    assert _artifact(client, "m-gguf-q4")["dependencies"] == []
    _put(root, "flash", "org/m-GGUF", Q4)
    _scan(client, worker)
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["id"], art["label"], art["revision"], art["removed"], art["note"]) == (
        rev_id, "m-gguf-q4", REV, None, "keep for later")
    assert (art["files"], art["dependencies"]) == (lock, ["m-gguf-q8"])
    assert _artifact(client, "m-gguf-q8")["removed"] is None
    gone = _artifact(client, f"m-gguf-q4@{REV2[:8]}")
    assert (gone["superseded"], gone["removed"]) == (True, "removed")
    assert sorted(a["label"] for a in client.get("/api/catalog/artifacts").json()
                  if a["alias"] == "m-gguf-q4") == ["m-gguf-q4", f"m-gguf-q4@{REV2[:8]}"]
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}


def test_download_again_of_an_older_revision_already_in_the_library_restores_it(env):
    client, worker, hub, _ = env
    _downloaded(env, "Q4")   # at REV
    rev_id = _id(client, "m-gguf-q4")
    _newer(hub)
    assert _start(client).status_code == 201
    worker.tick()
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    hub.content = hub.at[REV]   # the fake serves its current content, whatever the commit
    r = _start(client, revision=REV)
    assert r.status_code == 201, r.text
    art = r.json()["artifact"]
    assert (art["id"], art["label"], art["revision"], art["removed"]) == (
        rev_id, "m-gguf-q4", REV, None)
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}


def _dependency_links(alias: str) -> list[tuple[str, bool]]:
    """The current artifact's dependency links: (label of what each requires, superseded)."""
    def read(s):
        art = s.get(Artifact, _art_id(s, alias))
        return [(d.requires.label, d.requires.superseded) for d in art.dependencies]
    return _db(read)


@pytest.mark.parametrize("removed", [False, True])
def test_a_revived_revision_follows_its_dependency_to_the_current_revision(env, removed):
    """A1 needs draft D1; A2 supersedes A1, D2 supersedes D1 (only A2's link follows). When
    the alias goes back to A1's commit, A1 needs D2, once, and not the superseded D1, which
    a promotion would refuse. After Remove model, D2 (removed with A2) comes back with it."""
    client, worker, hub, _ = env
    _downloaded(env, "Q4", "Q8")   # A1 and D1 at REV
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    _newer(hub)
    assert _start(client).status_code == 201                # A2
    worker.tick()
    assert _start(client, variant="Q8").status_code == 201  # D2
    worker.tick()
    assert _dependency_links("m-gguf-q4") == [("m-gguf-q8", False)]
    if removed:
        assert _remove(client, "m-gguf-q4").status_code == 200
        worker.tick()
        assert _artifact(client, "m-gguf-q8")["removed"] == "removed"
    hub.content = hub.at[REV]   # the fake serves its current content, whatever the commit
    r = _start(client, revision=REV)
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["revision"], r.json()["artifact"]["dependencies"]) == (
        REV, ["m-gguf-q8"])
    assert _dependency_links("m-gguf-q4") == [("m-gguf-q8", False)]
    assert _artifact(client, "m-gguf-q8")["removed"] is None


def test_a_revived_revision_never_links_to_its_own_alias(env):
    client, worker, hub, _ = env
    _downloaded(env, "Q4")   # A1 at REV
    rev_id = _id(client, "m-gguf-q4")
    _newer(hub)
    assert _start(client).status_code == 201   # A2
    worker.tick()
    _db(lambda s: s.add(Dependency(artifact_id=rev_id, requires_id=_art_id(s, "m-gguf-q4"),
                                   kind=DependencyKind.draft)))   # A1 -> A2: its own alias
    hub.content = hub.at[REV]
    r = _start(client, revision=REV)
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["id"], r.json()["artifact"]["dependencies"]) == (rev_id, [])


def test_an_older_commit_is_not_imported_while_the_removal_is_unfinished(env):
    client, worker, hub, root = env
    _newer(hub)
    _downloaded(env, "Q4")
    client.patch(f"/api/tiers/{_tier_id(client, 'archive')}", json={"local_agent": False})
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removing"
    _put(root, "flash", "org/m-GGUF", Q4)
    _scan(client, worker)
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 409 and "still being removed" in r.json()["detail"], r.text
    art = _artifact(client, "m-gguf-q4")
    assert (art["revision"], art["removed"]) == (REV2, "removing")
    assert [a["label"] for a in client.get("/api/catalog/artifacts").json()
            if a["alias"] == "m-gguf-q4"] == ["m-gguf-q4"]
    assert _found(client)[0]["state"] == "new"


def test_a_removed_entry_held_at_another_commit_still_refuses_an_older_import(env):
    """Remove model clears the hold, so this is a database an older version left: the hold
    still wins over the restore, as it does for any held entry."""
    client, worker, _, root = env
    _removed_at_newer_commit(env)
    _db(lambda s: setattr(s.get(Artifact, _art_id(s, "m-gguf-q4")), "held", True))
    [f] = _found(client)
    r = _import(client, f["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["held"]["requested"] == REV
    art = _artifact(client, "m-gguf-q4")
    assert (art["revision"], art["removed"]) == (REV2, "removed")


def test_a_new_alias_of_a_removed_variant_inherits_no_removed_dependency(env):
    client, worker, hub, _ = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    _newer(hub)
    r = _start(client, new_alias=True)
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["dependencies"], r.json()["artifact"]["removed"]) == ([], None)
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"


def test_a_model_another_model_needs_cannot_be_removed(env):
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    _refused(client, worker, root, "m-gguf-q8",
             "m-gguf-q8 is a dependency of m-gguf-q4: remove that first, and m-gguf-q8 goes "
             "with the last model that uses it")
    # Removing the model that uses it takes it along.
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"


def test_a_model_is_not_restored_while_a_dependency_of_it_is_still_being_removed(env):
    """An agent reports the draft loaded after the removal was confirmed: its removal waits
    (in use). Download again of the model that uses it is refused until the draft is gone,
    so the model never comes back needing a dependency that is half removed."""
    client, worker, _, root = env
    _downloaded(env, "Q4", "Q8")
    _db(lambda s: _draft_of(s, "m-gguf-q4", "m-gguf-q8"))
    assert _remove(client, "m-gguf-q4").status_code == 200
    # A host agent's report: the local agent drops reports of engines harbor.yml does not
    # list on each pass (issue 178), and this one lists none.
    def reported(s):
        agent = Agent(name="ai-01", token_sha256="0" * 64)
        s.add(agent)
        s.flush()
        s.add(EngineState(agent_id=agent.id, engine="e", model="m", loaded=True,
                          artifact_id=_art_id(s, "m-gguf-q8")))
    _db(reported)
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"
    assert _artifact(client, "m-gguf-q8")["removed"] == "removing"
    r = _start(client)
    assert r.status_code == 409, r.text
    assert "m-gguf-q8, a dependency of m-gguf-q4, is still being removed" in r.json()["detail"]
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"
    # Once the engine lets go, the removal finishes and Download again works.
    _db(lambda s: s.execute(text("DELETE FROM engine_state")))
    worker.tick()
    assert _artifact(client, "m-gguf-q8")["removed"] == "removed"
    assert _start(client).status_code == 201
    assert _artifact(client, "m-gguf-q8")["removed"] is None


def test_a_registry_import_never_makes_a_model_depend_on_a_removed_draft(tmp_path):
    client, _, _, _ = _make(tmp_path / "svc")
    repo = tmp_path / "provisioning"
    _provisioning(repo, REV)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    assert _remove(client, "small").status_code == 200   # no copies: removed at once
    models = repo / "storage" / "models.yml"
    models.write_text(models.read_text(encoding="utf-8").replace(
        "    storage_policy: nas-only\n", "    storage_policy: nas-only\n    draft: small\n", 1),
        encoding="utf-8")
    report = client.post("/api/catalog/import/registry").json()
    assert "big: draft small was removed from the library; download it again to link it" \
        in report["warnings"]
    assert _artifact(client, "big")["dependencies"] == []


def test_a_scan_finds_leftover_files_and_does_not_restore_the_model(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    _put(root, "flash", "org/m-GGUF", Q4)   # the same files, put back by hand
    _scan(client, worker)
    [f] = _found(client)
    assert (f["state"], f["path"]) == ("new", "org/m-GGUF")
    worker.tick()
    assert _artifact(client, "m-gguf-q4")["removed"] == "removed"
    # Importing them restores it, after the import hashed every file against its lock.
    r = _import(client, f["id"])
    assert r.status_code == 201, r.text
    assert r.json()["artifact"]["id"] == _id(client, "m-gguf-q4")
    worker.tick()
    art = _artifact(client, "m-gguf-q4")
    assert art["removed"] is None
    assert _copies(client, "m-gguf-q4") == {"flash": "verified"}
    assert _files(root, "flash") == set(Q4_FILES)
    # The archive rule applies to it again: its archive copy is proposed (the default mode).
    assert _jobs(client)[-1] == ("copy", "archive", "archive", "proposed")
    assert art["archive"]["state"] == "not archived yet"


def test_registry_rollback_skips_a_removed_superseded_revision(env, tmp_path):
    client, worker, _, _ = env
    _downloaded(env, "Q4")
    alias = "m-gguf-q4"
    repo = tmp_path / "provisioning"
    storage = repo / "storage"
    storage.mkdir(parents=True)
    client.app.state.settings.registry.repo = str(repo)
    entry = {"repo": "org/m-GGUF", "format": "gguf", "include": ["m-Q4.gguf"]}
    (storage / "models.yml").write_text(json.dumps({"models": {alias: entry}}), encoding="utf-8")

    def registry_import(revision):
        lock = {"models": {alias: {"repo": entry["repo"], "revision": revision}}}
        (storage / "models.lock.json").write_text(json.dumps(lock), encoding="utf-8")
        return client.post("/api/catalog/import/registry").json()

    assert registry_import(REV2)["superseded"]
    old = f"{alias}@{REV[:8]}"
    assert _remove(client, old).status_code == 200
    worker.tick()
    assert _artifact(client, old)["removed"] == "removed"
    report = registry_import(REV)
    assert report["skipped"] and not report["restored_held"]
    assert _artifact(client, alias)["revision"] == REV2
    assert _artifact(client, old)["removed"] == "removed"


def test_a_registry_import_never_restores_a_removed_model(tmp_path):
    client, _, _, _ = _make(tmp_path / "svc")
    repo = tmp_path / "provisioning"
    _provisioning(repo, REV)
    client.app.state.settings.registry.repo = str(repo)
    assert client.post("/api/catalog/import/registry").status_code == 200
    assert _remove(client, "big").status_code == 200   # no copies: removed at once
    for revision in (REV, REV2):
        _provisioning(repo, revision)
        report = client.post("/api/catalog/import/registry").json()
        assert report["skipped"] == ["big: removed from the library; download it again to "
                                     "restore it"]
        art = _artifact(client, "big")
        assert (art["removed"], art["revision"]) == ("removed", REV)
    assert _artifact(client, "small")["revision"] == REV2


# ------------------------------------------------------------------ who can remove
def test_only_the_remove_route_deletes_an_archive_copy(env):
    """A remove job for an archive copy that no removed model asks for, however it got into
    the queue, is cancelled when claimed: the files stay."""
    client, worker, _, root = env
    _downloaded(env, "Q4")

    def sneak(s):
        art = s.get(Artifact, _art_id(s, "m-gguf-q4"))
        tier = next(c.tier for c in art.copies if c.tier.role == "archive")
        s.add(TransferJob(op="remove", artifact=art, tier=tier, rule="request",
                          reason="sneaked in", state=JobState.queued))
    _db(sneak)
    worker.tick()
    assert _jobs(client)[-1] == ("remove", "archive", "request", "cancelled")
    assert _files(root, "archive") == set(Q4_FILES)
    # Assigning to the archive tier (retire) and moving there keep the archive copy too.
    i = _id(client, "m-gguf-q4")
    client.patch(f"/api/catalog/artifacts/{i}", json={"assigned_tier_id": _tier_id(client, "ssd")})
    worker.tick()
    client.patch(f"/api/catalog/artifacts/{i}",
                 json={"assigned_tier_id": _tier_id(client, "archive")})
    worker.tick()
    client.post("/api/moves", json={"artifact": "m-gguf-q4", "tier": "flash", "assign": True})
    worker.tick()
    assert _files(root, "archive") == set(Q4_FILES)
    assert _copies(client, "m-gguf-q4")["archive"] == "verified"


def test_mcp_has_no_way_to_remove_and_leaves_removed_models_out(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4", "Q8")
    server = build(client)
    tools = asyncio.run(server.list_tools())
    # delete_tag takes a label off models; no tool removes or deletes a model or a copy.
    assert not any("remov" in t.name or "delete" in t.name for t in tools if t.name != "delete_tag")
    for t in tools:
        params = set((t.input_schema or {}).get("properties", {}))
        assert not any("remov" in p or "delete" in p for p in params), (t.name, params)
    assert _remove(client, "m-gguf-q4").status_code == 200
    worker.tick()
    from test_automation import _call

    assert [m["alias"] for m in _call(server, "list_models")] == ["m-gguf-q8"]
    # The move request route has no field that removes: one is ignored, nothing is deleted.
    r = client.post("/api/moves", json={"artifact": "m-gguf-q8", "tier": "archive",
                                        "assign": True, "source": "mcp", "remove": True})
    assert r.status_code in (200, 201), r.text
    assert _artifact(client, "m-gguf-q8")["removed"] is None


def test_removed_models_are_left_out_of_the_library_lookup_and_the_assistant(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4", "Q8")
    client.patch(f"/api/catalog/artifacts/{_id(client, 'm-gguf-q4')}", json={"note": "n"})
    assert _remove(client, "m-gguf-q4").status_code == 200
    look = client.get("/api/catalog/lookup", params={"repos": "org/m-GGUF"}).json()
    assert [x["alias"] for x in look["org/m-GGUF"]] == ["m-gguf-q8"]
    # The model page still lists it, as removed, so Download again can bring it back.
    by_repo = {a["label"]: a["removed"] for a in
               client.get("/api/catalog/by-repo/org/m-GGUF").json()}
    assert by_repo == {"m-gguf-q4": "removing", "m-gguf-q8": None}
    from modelharbor.api.assistant import _notes

    with new_session() as session:
        assert _notes(session) == []


def test_an_existing_database_gains_the_column_and_nothing_is_removed(env):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    before = _tree(root)
    settings = client.app.state.settings
    with new_session() as session:   # as a version before Remove model left it
        session.execute(text("ALTER TABLE artifact DROP COLUMN removed_at"))
        forget_version(session)
        session.commit()
    client = TestClient(create_app(settings))   # the service starts again
    with new_session() as session:
        assert "removed_at" in {c["name"] for c in
                                inspect(session.get_bind()).get_columns("artifact")}
    assert _artifact(client, "m-gguf-q4")["removed"] is None
    worker.tick()
    assert _copies(client, "m-gguf-q4") == {"flash": "verified", "archive": "verified"}
    assert _tree(root) == before


def test_a_removed_local_artifact_comes_back_by_importing_the_same_files(env):
    client, worker, _, root = env
    mine = {"mine.gguf": b"z" * 300}
    _put(root, "flash", "loose", mine)
    _scan(client, worker)
    [f] = _found(client)
    r = _import(client, f["id"], local=True, name="mine")
    assert r.status_code == 201, r.text
    label, folder = r.json()["artifact"]["label"], r.json()["artifact"]["folder"]
    worker.tick()
    assert _remove(client, label).status_code == 200
    worker.tick()
    assert _files(root, "flash", folder) == set()
    _put(root, "flash", "loose", mine)
    _scan(client, worker)
    [f] = [x for x in _found(client) if x["state"] == "new"]
    r = _import(client, f["id"], local=True, name="mine")
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["label"], r.json()["artifact"]["removed"]) == (label, None)
    worker.tick()
    assert _copies(client, label) == {"flash": "verified"}
    assert _files(root, "flash", folder) == {"mine.gguf"}

"""Files missing from an entry at its own commit (issue 455; docs/tiering.md, "Files missing at
the same commit", rule 14): an older version left files of the variant out of the lock. The
update check finds them, the update rule or the user's click completes the entry, and each copy
gets those files alone. A stand-in source lists a file the lock lacks; the local agent works on
temp folders, and a host agent with a front door on its own."""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path

import pytest
from databases import database_url
from sqlalchemy import func, select
from test_apply_updates import (
    LOCAL_NIGHT,
    LOCAL_NOON,
    OLD,
    REV,
    REV2,
    _check,
    _copies,
    _current,
    _install,
    _jobs,
    _make,
    _rule,
    _run,
    _set,
    _tier,
    sha,
)
from test_apply_updates import Hub as OneVariant
from test_changing_files import (  # noqa: F401  (door is a fixture)
    _offered,
    _on_both,
    _state,
    _within_reach,
    door,
)
from test_host_agent import world  # noqa: F401  (world is a fixture)
from test_views import (  # noqa: F401  (host and links are fixtures)
    BUILD,
    _ask,
    _catalog,
    _seen,
    host,
    links,
)

from modelharbor.agent.transfer import TransferError
from modelharbor.catalog import engine_support, updates
from modelharbor.catalog.models import (
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    EngineEvidence,
    JobState,
    RevisionEvent,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.schema import upgrade
from modelharbor.sources.base import FileInfo, ModelDetail, ModelSummary, VariantInfo
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import store as tier_store
from modelharbor.tiers.automation import Automation
from modelharbor.tiers.policy import ArtifactView, TierSpec, Trigger, evaluate

MERGES = b"#version: 0.2\na b\n"
WEIGHTS = "m-Q4.gguf"


def blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Hub(OneVariant):
    """The variant lists every file its commit has, small ones by blob id alone."""

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[str] = []

    def _detail(self, repo, revision):
        rev = revision or list(self.commits)[-1]
        files = [FileInfo(path=p, size=len(d), sha256=sha(d) if p == WEIGHTS else None,
                          blob_id=hashlib.sha1(d).hexdigest())
                 for p, d in self.commits[rev].items()]
        return ModelDetail(summary=ModelSummary(repo=repo), revision=rev, license="mit", variants=[
            VariantInfo(key="Q4", format="gguf", quantization="Q4", fit="fits", files=files,
                        dependencies=[], include=[f.path for f in files],
                        total_bytes=sum(f.size for f in files))])

    def fetch(self, repo, revision, path, directory, progress):
        self.fetched.append(f"{revision[:1]}/{path}")
        super().fetch(repo, revision, path, directory, progress)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("test_apply_updates.Hub", Hub)
    return _make(tmp_path)


def _missing(hub: Hub, **files: bytes) -> None:
    """The source's variant lists these at the commit the entry has: the lock lacks them."""
    hub.commits[REV] |= files or {"merges.txt": MERGES}


def _lacking(hub: Hub, on=("ssd", "flash", "archive"), **fields) -> int:
    art = _install(hub, on, **fields)
    _missing(hub)
    return art


def _folder(root: Path, tier: str) -> Path:
    return root / tier / "hf" / "org" / "m-GGUF"


def _stat(root: Path, tier: str, name: str = WEIGHTS) -> tuple[int, int]:
    s = (_folder(root, tier) / name).stat()
    return s.st_ino, s.st_mtime_ns


def _whole(root: Path, *tiers: str) -> bool:
    return all((_folder(root, t) / "merges.txt").is_file()
               and (_folder(root, t) / "merges.txt").read_bytes() == MERGES for t in tiers)


def _none_lacks(client) -> bool:
    return not any(c["missing_files"] for c in _current(client)["copies"])


# ------------------------------------------------------------------ the whole way
def test_only_the_missing_file_is_transferred_and_the_weights_are_not_touched(env):
    client, worker, hub, root = env
    old = _lacking(hub)
    with new_session() as session:
        session.add(RevisionEvent(artifact_id=old, became_current=utcnow()))
        art = session.get(Artifact, old)
        session.add(EngineEvidence(artifact_id=old, engine_type="omlx", seen=utcnow(),
                                   lock=engine_support._lock_id(art)))
        art.incompatible_engines = ["splash"]
        session.commit()
    before = {t: (_stat(root, t), _stat(root, t, "config.json"))
              for t in ("ssd", "flash", "archive")}
    was = _current(client)
    dates = was["added"], was["updated"]
    _set(client, update="auto")
    worker.tick()   # checks, completes the entry and runs the jobs
    cur = _current(client)
    assert (cur["id"], cur["revision"], cur["update"]["state"]) == (old, REV, "current")
    assert [f["path"] for f in cur["files"]] == [WEIGHTS, "config.json", "merges.txt"]
    assert cur["files"][2]["sha256"] == sha(MERGES)   # read by the first download
    assert cur["total_bytes"] == len(OLD) + 8 + len(MERGES)
    assert _copies(client) == {"m": dict.fromkeys(("ssd", "flash", "archive"), "verified")}
    assert _whole(root, "ssd", "flash", "archive") and _none_lacks(client)
    # One download from the source, and the other tiers copied that file.
    assert hub.fetched == ["a/merges.txt"]
    jobs = client.get("/api/jobs").json()["jobs"]
    assert {(j["op"], j["tier"], j["rule"], j["state"], j["bytes_total"]) for j in jobs} == {
        ("repair", t, "update-files", "done", len(MERGES)) for t in ("ssd", "flash", "archive")}
    assert sorted((j["tier"], j["source_tier"]) for j in jobs) == [
        ("archive", "flash"), ("flash", "ssd"), ("ssd", None)]
    assert before == {t: (_stat(root, t), _stat(root, t, "config.json")) for t in before}
    assert (cur["added"], cur["updated"]) == dates
    with new_session() as session:
        assert session.scalar(select(func.count()).select_from(Artifact)) == 1
        assert session.scalar(select(func.count()).select_from(RevisionEvent)) == 1
        art = session.get(Artifact, old)
        states = {s.type: s.state.value for s in engine_support.support(art)}
        assert (states["omlx"], states["splash"]) == ("verified", "incompatible")
        assert art.include == [WEIGHTS, "merges.txt"]
    _check(client)
    worker.tick()
    assert _current(client)["update"]["state"] == "current" and len(_jobs(client)) == 3


def test_a_check_leaves_an_entry_that_lacks_nothing_alone(env):
    client, _, hub, _ = env
    _install(hub, ("flash",))
    _check(client)
    up = _current(client)["update"]
    assert (up["state"], up["files"], up["latest_revision"]) == ("current", [], REV)


def test_a_file_the_user_put_there_by_hand_does_not_stop_the_repair(env):
    client, worker, hub, root = env
    _lacking(hub)
    for tier, data in (("ssd", MERGES), ("flash", b"something else"), ("archive", b"")):
        (_folder(root, tier) / "merges.txt").write_bytes(data)
    _set(client, update="auto")
    worker.tick()
    assert _whole(root, "ssd", "flash", "archive") and _none_lacks(client)
    assert {j[-1] for j in _jobs(client)} == {"done"}


@pytest.mark.parametrize("change", ["weights", "gone", "both"])
def test_nothing_happens_when_something_else_differs_at_the_same_commit(env, change):
    client, worker, hub, root = env
    _install(hub, ("flash",))
    if change != "gone":
        hub.commits[REV] |= {WEIGHTS: b"x" * 3000, **(
            {"merges.txt": MERGES} if change == "both" else {})}
    else:
        del hub.commits[REV]["config.json"]
        _missing(hub)   # with none missing there is nothing to add, and no error
    _set(client, update="auto")
    _run(worker)
    up = _current(client)["update"]
    name = "config.json" if change == "gone" else WEIGHTS
    assert up["state"] == "error"
    assert "same commit" in up["error"] and name in up["error"], up["error"]
    assert "merges.txt" not in up["error"]
    assert _jobs(client) == [] and hub.fetched == []
    assert client.post(f"/api/catalog/artifacts/{_current(client)['id']}/update"
                       ).status_code == 409
    assert len(_current(client)["files"]) == 2


def test_an_include_filter_that_leaves_the_file_out_is_kept(env):
    client, _, hub, _ = env
    art = _lacking(hub, ("flash",))
    with new_session() as session:
        session.get(Artifact, art).include = ["*.gguf", "config.json"]
        session.commit()
    _check(client)
    assert _current(client)["update"]["state"] == "current"
    with new_session() as session:
        session.get(Artifact, art).include = ["*.gguf", "*.json", "*.txt"]
        session.commit()
    _check(client)
    assert _current(client)["update"]["files"] == ["merges.txt"]
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code == 201
    with new_session() as session:   # a pattern is not turned into paths
        assert session.get(Artifact, art).include == ["*.gguf", "*.json", "*.txt"]


# ------------------------------------------------------------------ who decides
def test_off_does_nothing_and_the_click_still_works(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash", "archive"))
    _run(worker)   # update="off"
    up = _current(client)["update"]
    assert (up["state"], up["files"], up["latest_revision"]) == ("available", ["merges.txt"], REV)
    assert _jobs(client) == [] and not _whole(root, "flash")
    r = client.post(f"/api/catalog/artifacts/{art}/update")
    assert r.status_code == 201, r.text
    assert (r.json()["artifact"]["id"], r.json()["job"]["op"]) == (art, "repair")
    assert [j[0::4] for j in _jobs(client)] == [("repair", "queued")] * 2
    assert {tuple(c["missing_files"]) for c in _current(client)["copies"]} == {("merges.txt",)}
    _run(worker)
    assert _whole(root, "flash", "archive") and _none_lacks(client)


def test_propose_waits_for_the_approval(env):
    client, worker, hub, root = env
    art = _lacking(hub)
    _set(client, update="propose")
    _run(worker)
    assert _jobs(client) == [("repair", "m", "ssd", "update", "proposed")]
    job = client.get("/api/jobs").json()["jobs"][0]
    assert "revision" not in job["reason"] and "this model lacks" in job["reason"]
    assert len(_current(client)["files"]) == 2 and hub.fetched == []
    assert client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    cur = _current(client)
    assert cur["id"] == art and len(cur["files"]) == 3
    _run(worker)
    assert _whole(root, "ssd", "flash", "archive") and _none_lacks(client)
    assert {j[-1] for j in _jobs(client)} == {"done"} and len(_jobs(client)) == 3


def test_a_dismissed_proposal_is_quiet_and_one_the_rule_no_longer_makes_is_withdrawn(env):
    client, worker, hub, _ = env
    _lacking(hub, ("flash",))
    _check(client)
    _set(client, update="propose", dismiss_days=7)
    assert _rule(hub) == [("repair", "update", "proposed")] and _rule(hub) == []
    job = client.get("/api/jobs").json()["jobs"][0]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["state"] == "cancelled"
    assert _rule(hub) == []
    _set(client, update="auto", dismiss_days=7)
    assert _rule(hub) == []
    _set(client, update="propose", dismiss_days=0)
    assert _rule(hub) == [("repair", "update", "proposed")]
    _set(client, update="off")
    assert _rule(hub) == [] and _jobs(client)[-1][-1] == "cancelled"


def test_automatic_waits_for_the_window_and_so_does_a_later_job(env):
    client, _, hub, _ = env
    _lacking(hub, ("flash",))
    _check(client)
    _set(client, update="auto", window_start="01:00", window_end="05:00")
    assert _rule(hub, LOCAL_NOON) == []
    assert _rule(hub, LOCAL_NIGHT) == [("repair", "update-files", "queued")]
    auto = Automation(update="auto", window_start="01:00", window_end="05:00")
    assert (auto.decide("update-files", LOCAL_NOON), auto.decide("update-files", LOCAL_NIGHT)
            ) == ("hold", "queue")
    assert Automation(update="off").decide("update-files") == "queue"   # approved by a click


@pytest.mark.parametrize("kind", ["embedding", None])
def test_a_type_that_asks_first_is_only_proposed(env, kind, monkeypatch):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash",))
    monkeypatch.setattr("modelharbor.catalog.artifact_type.SourceType.of",
                        lambda self, art: kind)
    monkeypatch.setattr("modelharbor.catalog.artifact_type.SourceType.record",
                        lambda self, art: None)
    with new_session() as session:
        session.get(Artifact, art).model_type = kind
        session.commit()
    _set(client, update="auto")
    _run(worker)
    assert _jobs(client) == [("repair", "m", "flash", "update", "proposed")]
    job = client.get("/api/jobs").json()["jobs"][0]
    assert "may have to be rebuilt" in job["reason"] and "revision" not in job["reason"]
    assert client.post(f"/api/jobs/{job['id']}/approve").status_code == 200
    _run(worker)
    assert _whole(root, "flash")


def test_a_held_entry_is_completed_and_stays_held(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash", "archive"), held=True)
    _set(client, update="auto")
    _run(worker)
    cur = _current(client)
    assert (cur["id"], cur["held"], cur["revision"]) == (art, True, REV)
    assert _whole(root, "flash", "archive")
    hub.commit(REV2)   # a newer commit is still the user's
    _check(client)
    assert _current(client)["update"]["state"] == "held"
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code == 409


def test_a_held_entry_behind_the_latest_commit_is_completed_at_its_own(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash", "archive"), held=True)
    weights = _stat(root, "flash")
    hub.commit(REV2)
    _set(client, update="auto")
    _run(worker)
    cur = _current(client)
    assert (cur["id"], cur["held"], cur["revision"]) == (art, True, REV)
    assert _whole(root, "flash", "archive") and _stat(root, "flash") == weights
    assert hub.fetched == ["a/merges.txt"]   # at the lock's commit, and nothing newer
    _check(client)
    assert _current(client)["update"]["state"] == "held"   # the newer commit shows again


def test_a_retired_entry_is_completed_by_the_click_alone(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("archive",))
    with new_session() as session:
        session.get(Artifact, art).assigned_tier = _tier(session, "archive")
        session.commit()
    _set(client, update="auto")
    _run(worker)
    assert _current(client)["update"]["state"] == "retired" and _jobs(client) == []
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code == 201
    _run(worker)
    assert _whole(root, "archive") and _copies(client) == {"m": {"archive": "verified"}}


def test_a_rate_limit_rests_the_source_and_records_nothing(env):
    from modelharbor.sources.base import SourceRateLimited

    client, worker, hub, root = env
    _lacking(hub, ("flash",))
    _check(client)
    _set(client, update="auto")
    real, reads = hub.repo_detail, []

    def limited(*a):
        reads.append(a)
        raise SourceRateLimited("the source answered 429", 60)

    hub.repo_detail = limited
    _run(worker)
    assert len(reads) == 1 and worker.source_resting() and _jobs(client) == []
    assert _current(client)["update"]["state"] == "available"
    hub.repo_detail, worker._source_rest_until = real, None
    _run(worker)
    assert _whole(root, "flash")


# ------------------------------------------------------------------ when a job goes wrong
def test_a_failed_job_leaves_a_verified_copy_and_retry_finishes_it(env):
    client, worker, hub, root = env
    _lacking(hub, ("ssd", "flash"))
    before = _stat(root, "ssd")

    def refuse():
        raise TransferError("the source refused")

    hub.on_fetch = refuse
    _set(client, update="auto", archive="off")
    _run(worker)
    assert {j[-1] for j in _jobs(client)} == {"failed"}
    assert _copies(client) == {"m": {"ssd": "verified", "flash": "verified"}}
    assert {tuple(c["missing_files"]) for c in _current(client)["copies"]} == {("merges.txt",)}
    # What it staged is cleaned up, as after a copy.
    assert not list((root / "ssd").rglob("job*")) and not list((root / "flash").rglob("job*"))
    hub.on_fetch = None
    for job in client.get("/api/jobs").json()["jobs"]:
        assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    _run(worker)
    assert {j[-1] for j in _jobs(client)} == {"done"} and _whole(root, "ssd", "flash")
    assert _stat(root, "ssd") == before
    assert not list((root / "ssd").rglob("job*")) and not list((root / "flash").rglob("job*"))


def test_a_cancelled_job_leaves_a_verified_copy_and_stays_quiet(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash",))
    _check(client)
    client.post(f"/api/catalog/artifacts/{art}/update")
    job = client.get("/api/jobs").json()["jobs"][0]
    assert client.post(f"/api/jobs/{job['id']}/cancel").json()["state"] == "cancelled"
    _run(worker)
    assert len(_jobs(client)) == 1 and not _whole(root, "flash")
    assert _copies(client) == {"m": {"flash": "verified"}}
    assert _current(client)["copies"][0]["missing_files"] == ["merges.txt"]
    _set(client, dismiss_days=0)   # the files are still wanted, once it is no longer quiet
    _run(worker)
    assert _whole(root, "flash")


def test_a_service_restart_during_a_repair_leaves_the_copy_verified(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash",))
    _check(client)
    client.post(f"/api/catalog/artifacts/{art}/update")
    with new_session() as session:
        job, spec = dispatch.claim(session, worker.settings)
        assert ([f.path for f in spec.files], spec.op, spec.delete_after) == (
            ["merges.txt"], "download", [])
        assert _state(art, "flash") == "verified"
        dispatch.begin_changes(session, job, job.claim_id)
        assert jobq.fail_interrupted(session) == 1
    assert _state(art, "flash") == "verified" and _jobs(client)[0][-1] == "failed"


def test_nothing_is_completed_while_a_transfer_runs_or_before_there_is_a_copy(env):
    client, worker, hub, root = env
    art = _lacking(hub, ())
    _check(client)
    r = client.post(f"/api/catalog/artifacts/{art}/update")
    assert r.status_code == 409 and "no verified copy" in r.json()["detail"]
    _set(client, update="auto")
    assert _rule(hub) == [] and len(_current(client)["files"]) == 2


def test_a_late_result_of_a_claim_given_the_old_lock_records_what_it_lacks(env):
    """A copy ran out of its lease; the entry was completed; then the copy says it is done."""
    client, worker, hub, root = env
    art = _lacking(hub, ("flash",))
    _check(client)
    with new_session() as session:
        session.get(Artifact, art).assigned_tier = _tier(session, "ssd")
        session.commit()
        jobq.reconcile(session)
        job, spec = dispatch.claim(session, worker.settings)
        assert (job.op, len(spec.files)) == ("copy", 2)
        claim = job.claim_id
        job.state, job.detail = JobState.failed, dispatch.LEASE_EXPIRED
        job.files = None   # one claimed by an older version did not record them
        session.commit()
    assert client.post(f"/api/catalog/artifacts/{art}/update").status_code == 201
    with new_session() as session:
        job = session.scalars(select(TransferJob).where(TransferJob.op == "copy")).one()
        dispatch.apply(session, job, claim, dispatch.JobResult("done"), worker.settings)
    assert {c["tier"]: c["missing_files"] for c in _current(client)["copies"]} == {
        "ssd": ["merges.txt"], "flash": ["merges.txt"]}


# ------------------------------------------------------------------ copies that lack files
def test_a_full_copy_from_a_copy_that_lacks_a_file_runs_and_records_it(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash",))
    _check(client)

    def refuse():
        raise TransferError("the source refused")

    hub.on_fetch = refuse
    client.post(f"/api/catalog/artifacts/{art}/update")
    _run(worker, 1)
    r = client.post("/api/moves", json={"artifact": "m", "tier": "ssd"})
    assert r.status_code == 201, r.text
    _run(worker)
    copies = {c["tier"]: (c["state"], c["missing_files"]) for c in _current(client)["copies"]}
    assert copies["ssd"] == ("verified", ["merges.txt"])
    assert (_folder(root, "ssd") / WEIGHTS).read_bytes() == OLD
    assert ("copy", "m", "ssd", "request", "done") in _jobs(client)
    hub.on_fetch = None
    for job in client.get("/api/jobs").json()["jobs"]:
        if job["state"] == "failed":
            client.post(f"/api/jobs/{job['id']}/retry")
    _run(worker)
    assert _whole(root, "ssd", "flash") and _none_lacks(client)


def test_a_model_whose_copies_lack_a_file_can_be_removed(env):
    client, worker, hub, root = env
    art = _lacking(hub, ("flash", "archive"))
    _check(client)
    client.post(f"/api/catalog/artifacts/{art}/update")
    r = client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "m"})
    assert r.status_code == 200, r.text
    _run(worker, 5)
    with new_session() as session:
        assert session.scalars(select(Copy)).all() == []
        assert {j.state for j in session.scalars(select(TransferJob).where(
            TransferJob.op == "repair"))} <= {JobState.cancelled}
    assert not (_folder(root, "flash") / WEIGHTS).exists()


TIERS = [TierSpec("ssd", 1, 10_000, role="serving"), TierSpec("flash", 2, 10_000),
         TierSpec("cold", 3, 10_000, role="archive")]


def _view(**kw) -> ArtifactView:
    return ArtifactView("m", 1000, copies=dict.fromkeys(("ssd", "flash", "cold"), "verified"),
                        **kw)


def test_the_planner_copies_a_missing_file_from_a_copy_that_has_it_else_downloads():
    def plan(lacks, no_copy=None):
        p = evaluate(TIERS, [_view(lacks=lacks)], Trigger("automation"), no_copy=no_copy)
        return [(a.op, a.tier, a.source_tier, a.bytes) for a in p.actions], p

    f = {"merges.txt": 10}
    all_, p = plan({"ssd": f, "flash": f, "cold": f})
    assert all_ == [("repair", t, None, 10) for t in ("ssd", "flash", "cold")]
    assert p.usage_before == dict.fromkeys(("ssd", "flash", "cold"), 990)
    assert plan({"ssd": f})[0] == [("repair", "ssd", "flash", 10)]
    assert plan({"ssd": f, "flash": f})[0] == [("repair", "ssd", "cold", 10),
                                               ("repair", "flash", "cold", 10)]
    assert plan({"ssd": f}, {("flash", "ssd"): "no agent"})[0] == [
        ("repair", "ssd", "cold", 10)]
    # The one there lacks another file: it still has this one.
    assert plan({"ssd": f, "flash": {"other": 5}, "cold": f})[0][0] == (
        "repair", "ssd", "flash", 10)
    # Nothing for a revision that was superseded.
    old = _view(lacks={"ssd": f}, superseded=True)
    assert evaluate(TIERS, [old], Trigger("automation")).actions == []


def test_a_copy_that_lacks_files_does_not_stand_for_one_that_has_them():
    f = {"merges.txt": 10}
    demote = Trigger("manual", ("m",), op="demote")

    def guard(lacks):
        p = evaluate(TIERS, [_view(lacks=lacks)], demote)
        return p.blocked[0].reason if p.blocked else None

    assert guard({}) is None and guard({"flash": f}) is None   # the archive copy is whole
    assert "still lacks files" in guard({"flash": f, "cold": f})
    assert guard({"ssd": f, "flash": f, "cold": f}) is None   # neither has it
    # A full copy takes the whole one, though the other is nearer.
    away = ArtifactView("m", 1000, copies={"flash": "verified", "cold": "verified"},
                        lacks={"flash": f})
    p = evaluate(TIERS, [away], Trigger("manual", ("m",), op="promote"))
    assert [(a.op, a.source_tier) for a in p.actions] == [("copy", "cold")]


def test_a_tier_is_not_removed_for_an_archive_copy_that_lacks_a_file(env):
    client, _, hub, _ = env
    art = _lacking(hub, ("flash", "archive"))
    _check(client)
    client.post(f"/api/catalog/artifacts/{art}/update")
    with new_session() as session:
        flash = _tier(session, "flash")
        tier_store._check_archive(session, flash)   # both lack it
        row = session.scalars(select(Copy).where(Copy.tier_id == flash.id)).one()
        row.missing_files = None
        session.flush()
        with pytest.raises(tier_store.TierError):
            tier_store._check_archive(session, flash)


def test_two_variants_that_share_the_missing_file_do_not_wait_for_each_other(env):
    client, worker, hub, root = env
    first = _lacking(hub, ("ssd",))
    with new_session() as session:   # another variant in the same folder, loaded, that has it
        art = Artifact(alias="m2", repo="org/m-GGUF", format="gguf", quantization="Q8",
                       revision=REV, total_bytes=10, include=["m-Q8.gguf"])
        merges = dict(size=len(MERGES), blob_id=hashlib.sha1(MERGES).hexdigest())
        art.files += [ArtifactFile(path="m-Q8.gguf", size=10, sha256="8" * 64),
                      ArtifactFile(path="merges.txt", sha256=sha(MERGES), **merges)]
        session.add(Copy(artifact=art, tier=_tier(session, "ssd"), path=art.library_folder,
                         state=CopyState.verified, verified_at=utcnow()))
        session.commit()
    _check(client)
    client.post(f"/api/catalog/artifacts/{first}/update")
    with new_session() as session:
        job = session.scalars(select(TransferJob)).one()
        assert dispatch.changed_copies(session, job) == []
        other = session.scalars(select(ArtifactFile).where(ArtifactFile.size == len(MERGES),
                                                           ArtifactFile.sha256.is_not(None))).one()
        other.blob_id, other.sha256 = "0" * 40, "0" * 64   # with other content it is changed
        session.flush()
        assert [c.artifact.alias for c in dispatch.changed_copies(session, job)] == ["m2"]


# ------------------------------------------------------------------ a host agent and a front door
def _complete(art: int, name: str = "merges.txt") -> None:
    """The entry was completed: its copies lack `name`."""
    from modelharbor.tiers import missing_files

    with new_session() as session:
        row = session.get(Artifact, art)
        missing_files.complete(session, row, [FileInfo(path=name, size=len(MERGES),
                                                       blob_id=blob(MERGES))])
        missing_files.queue(session, row, "test", None)
        session.commit()


@pytest.mark.parametrize("end", ["failed", "cancelled", "released", "lost", "done"])
def test_a_model_stays_offered_throughout_and_verified_whatever_the_end(door, end):  # noqa: F811
    front, agent, client, settings, roots = door
    art = _on_both(roots)
    assert _offered(front) == (200, True)
    _complete(art)
    assert _offered(front) == (200, True)
    claimed = agent.client.claim([])
    spec = claimed["spec"]
    # What an agent of today is given: a download of one file, with nothing to delete.
    assert (spec["op"], [f["path"] if isinstance(f, dict) else f[0] for f in spec["files"]],
            spec.get("delete_after") or []) == ("download", ["merges.txt"], [])
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        tier = job.tier.name
        assert dispatch.changing(session, _tier(session, "ssd")) == set()
    assert _offered(front) == (200, True) and _state(art, tier) == "verified"
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        if end == "lost":
            job.lease_until = utcnow() - dt.timedelta(seconds=1)
            job.bytes_done = job.bytes_total
            session.commit()
            dispatch.expire(session, settings)
            session.refresh(job)
            assert job.state == JobState.queued and job.retries == 1   # retried by itself
        else:
            if end == "cancelled":
                jobq.cancel(session, job)
            dispatch.apply(session, job, job.claim_id, dispatch.JobResult(
                end, "why", touched=True, hashes={"merges.txt": sha(MERGES)}), settings)
            assert job.state == (JobState.queued if end == "released" else JobState(end))
        row = session.scalars(select(Copy).join(Tier).where(
            Copy.artifact_id == art, Tier.name == tier)).one()
        assert (row.state, bool(row.missing_files)) == (CopyState.verified, end != "done")
    assert _offered(front) == (200, True)


def test_a_host_agent_adds_the_file(door):  # noqa: F811
    front, agent, client, settings, roots = door
    art = _on_both(roots)
    _complete(art)
    fetched = []

    def fetch(repo, revision, path, directory, progress):
        fetched.append((revision, path))
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(MERGES)
        progress(len(MERGES))

    agent.fetch = fetch
    with new_session() as session:
        change = _tier(session, "ssd").serving_change
    for _ in range(4):
        agent.once()
        assert _offered(front) == (200, True)
    assert fetched == [("a" * 40, "merges.txt")]
    assert all((roots[t] / "hf/org/m/merges.txt").read_bytes() == MERGES for t in roots)
    with new_session() as session:   # no engine is asked to list its models again
        assert _tier(session, "ssd").serving_change == change


def test_a_view_keeps_showing_the_build_and_gains_the_file(host):  # noqa: F811
    client, agent, settings, roots = host
    art = _catalog(roots, ("ssd", "flash"), files=BUILD)
    agent.once()
    status, said = _ask(agent)
    assert status == 200, said
    top = next(iter(BUILD)).partition("/")[0]
    _complete(art, f"{top}/merges.txt")
    with new_session() as session:   # a pass before the file is there still makes the view
        assert session.scalars(select(Copy)).first().lacking
    claimed = agent.client.claim([])
    assert claimed is not None and _ask(agent)[0] == 200
    with new_session() as session:
        job = session.get(TransferJob, claimed["spec"]["job"])
        dispatch.apply(session, job, job.claim_id, dispatch.JobResult("released", "x"), settings)
        session.refresh(job)
        job.not_before = None
        session.commit()

    def fetch(repo, revision, path, directory, progress):
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(MERGES)
        progress(len(MERGES))

    agent.fetch = fetch
    for _ in range(4):
        agent.once()
        assert _ask(agent)[0] == 200
    (_, shown), = _seen(roots["ssd"]).items()
    assert shown["merges.txt"] == MERGES


def test_the_check_names_only_files_that_were_added():
    art = Artifact(alias="m", repo="org/m", format="mlx", revision=REV)
    art.files = [ArtifactFile(path="a", size=1, sha256="1" * 64)]
    assert not updates.missing_at_commit(art)
    art.update_state, art.update_revision, art.update_files = "available", REV, ["b"]
    assert updates.missing_at_commit(art)
    art.update_revision = REV2
    assert not updates.missing_at_commit(art)


@pytest.mark.parametrize(("lock", "listed", "missing"), [
    (("a", "README.md", ".gitattributes"), ("a",), []),
    (("a", "README.md", ".gitattributes"), ("a", "merges.txt"), ["merges.txt"]),
    (("a", "b"), ("a",), []),            # the variant was grouped otherwise: nothing to add
    (("a", "b"), ("a", "c"), None),      # another set of files: not only one left out
])
def test_locked_files_the_variant_does_not_list(lock, listed, missing):
    art = Artifact(alias="m", repo="org/m", format="mlx", revision=REV)
    art.files = [ArtifactFile(path=p, size=1, sha256="1" * 64) for p in lock]
    v = VariantInfo(key="default", format="mlx", quantization=None, fit="fits", dependencies=[],
                    files=[FileInfo(path=p, size=1, sha256="1" * 64) for p in listed],
                    include=list(listed), total_bytes=len(listed))
    if missing is None:
        with pytest.raises(updates.LockDiffers):
            updates.files_to_add(art, v)
    else:
        assert [f.path for f in updates.files_to_add(art, v)] == missing


def test_the_columns_are_added_to_an_older_database(tmp_path):
    from sqlalchemy import create_engine, inspect

    engine = create_engine(database_url(tmp_path))
    upgrade(engine)
    assert "missing_files" in {c["name"] for c in inspect(engine).get_columns("copy")}
    assert "files" in {c["name"] for c in inspect(engine).get_columns("transfer_job")}

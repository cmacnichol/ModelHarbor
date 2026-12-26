"""Failed jobs and Remove model (issue 352): what is left to do for a removed model, what a
replaced failed download still holds back, and that no file is left without a copy record."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select
from test_downloads import _start, _tier_id
from test_host_agent import (
    _add_agent,
    _auth,
    _claimed,
    world,  # noqa: F401
)
from test_import import _make
from test_remove import (
    _art_id,
    _artifact,
    _copies,
    _db,
    _downloaded,
    _files,
    _id,
    _preview,
    _remove,
)

from modelharbor.agent import executor
from modelharbor.catalog.models import (
    Copy,
    JobState,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers.policy import REMOVE_MODEL

NAME = "m-gguf-q4"
GONE = "the model was removed from the library"


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path)


def _failed(client, op: str, tier: str, detail: str | None = "disk full", **kw) -> int:
    art, tier_id = _id(client, NAME), _tier_id(client, tier)

    def add(s) -> int:
        job = TransferJob(op=op, artifact_id=art, tier_id=tier_id, state=JobState.failed,
                          rule="assigned", reason="r", detail=detail, finished=utcnow(), **kw)
        s.add(job)
        s.flush()
        return job.id
    return _db(add)


def _job(client, job_id: int) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)


# ------------------------------------------------------------------ jobs of a removed model
def test_remove_model_withdraws_the_failed_jobs_that_have_nothing_left_to_do(env):
    client, worker, _, _ = env
    _downloaded(env, "Q4", "Q8")
    copy, trim = _failed(client, "copy", "ssd"), _failed(client, "trim", "flash", None)
    long = _failed(client, "copy", "archive", "x" * 500)
    assert _remove(client, NAME).status_code == 200
    # At once: Retry of any of them would only be refused.
    assert [(_job(client, i)["state"], _job(client, i)["detail"]) for i in (copy, trim)] == [
        ("cancelled", f"cancelled; disk full; {GONE}"), ("cancelled", f"cancelled; {GONE}")]
    assert _job(client, long)["detail"].endswith(f"xxx; {GONE}")   # the column's size holds
    worker.tick()
    assert _artifact(client, NAME)["removed"] == "removed"
    assert not [j for j in client.get("/api/jobs").json()["jobs"] if j["state"] == "failed"]
    # Brought back, it starts anew: the old failure does not hold its archive copy back.
    assert _start(client).status_code == 201
    worker.tick()
    assert _copies(client, NAME) == {"flash": "verified", "archive": "verified"}


def test_a_failed_removal_of_the_model_stays_and_is_retried(env, monkeypatch):
    client, worker, _, root = env
    _downloaded(env, "Q4")
    earlier = _failed(client, "remove", "flash")   # one a rule had started before
    assert _remove(client, NAME).status_code == 200
    worker.tick()
    assert _job(client, earlier)["state"] == "failed"
    assert _copies(client, NAME) == {"flash": "verified", "archive": "verified"}
    assert client.post(f"/api/jobs/{earlier}/retry").status_code == 200

    real = executor.remove_files

    def broken(*a, **kw):
        raise OSError("device busy")
    monkeypatch.setattr(executor, "remove_files", broken)
    worker.tick()
    worker.tick()
    assert (_job(client, earlier)["state"], _job(client, earlier)["detail"]) == (
        "failed", "removing from hf/org/m-GGUF: device busy")
    monkeypatch.setattr(executor, "remove_files", real)
    assert client.post(f"/api/jobs/{earlier}/retry").status_code == 200
    worker.tick()
    assert _artifact(client, NAME)["removed"] == "removed"
    assert _files(root, "flash") == _files(root, "archive") == set()


@pytest.mark.parametrize("serving", [True, False])
def test_failed_jobs_an_older_version_left_are_withdrawn_at_the_next_pass(env, serving):
    client, worker, _, _ = env
    _downloaded(env, "Q4", "Q8")
    assert _remove(client, NAME).status_code == 200
    worker.tick()
    assert _artifact(client, NAME)["removed"] == "removed"
    old = _failed(client, "copy", "ssd")
    other = _db(lambda s: _of_q8(s, _tier_id(client, "ssd")))   # of a model in the library
    if not serving:   # nothing is moved then, but this needs no tier
        _db(lambda s: setattr(s.scalars(select(Tier).where(Tier.name == "ssd")).one(),
                              "role", TierRole.ready))
    worker.tick()
    assert _job(client, old)["state"] == "cancelled"
    assert _job(client, other)["state"] == "failed"   # it waits for Retry as before
    ended = _job(client, old)["finished"]
    worker.tick()
    assert _job(client, old)["finished"] == ended


def _of_q8(session, tier_id: int) -> int:
    job = TransferJob(op="copy", artifact_id=_art_id(session, "m-gguf-q8"), tier_id=tier_id,
                      state=JobState.failed, rule="assigned", reason="r", detail="disk full")
    session.add(job)
    session.flush()
    return job.id


# ------------------------------------------------------------------ a replaced failed download
def test_a_failed_download_a_newer_one_replaced_does_not_block_remove_model(env):
    client, worker, hub, root = env
    _downloaded(env, "Q4")
    ssd = _tier_id(client, "ssd")
    staging = root / "ssd" / ".modelharbor-staging"
    hub.fail = "mmproj.gguf"
    failed = _start(client, tier_id=ssd).json()["job"]["id"]
    worker.tick()
    assert _preview(client, NAME)["refusals"] == [
        f"a download of {NAME} to ssd is failed: cancel it first"]   # it is the newest
    assert len(list(staging.iterdir())) == 1   # what it fetched is kept for a Retry
    done = _start(client, tier_id=ssd).json()["job"]["id"]
    assert _preview(client, NAME)["refusals"] == [
        f"a download of {NAME} to ssd is queued: cancel it first"]
    worker.tick()
    assert (_job(client, failed)["state"], _job(client, done)["state"]) == ("failed", "done")
    assert len(list(staging.iterdir())) == 1

    assert _preview(client, NAME)["allowed"] is True
    assert _remove(client, NAME).status_code == 200
    assert _job(client, failed)["state"] == "cancelled"
    worker.tick()
    assert _artifact(client, NAME)["removed"] == "removed"
    assert not staging.exists()   # nothing of it is left behind
    assert _files(root, "ssd") == _files(root, "flash") == _files(root, "archive") == set()


@pytest.mark.parametrize("op, tier", [("copy", "ssd"), ("download", "flash")])
def test_a_job_for_something_else_does_not_replace_a_failed_download(env, op, tier):
    client, *_ = env
    _downloaded(env, "Q4")
    failed = _failed(client, "download", "ssd")
    newer = _failed(client, op, tier)
    _db(lambda s: setattr(s.get_one(TransferJob, newer), "state", JobState.done))
    r = _remove(client, NAME)
    assert r.status_code == 409
    assert r.json()["detail"] == f"a download of {NAME} to ssd is failed: cancel it first"
    assert _job(client, failed)["state"] == "failed"


# ------------------------------------------------------------------ an agent heard again
def _expired(world) -> tuple:  # noqa: F811
    """A copy to `ssd` whose agent stopped reporting, then Remove model of its model."""
    client, settings, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    with new_session() as s:
        dispatch.expire(s, settings, utcnow() + dt.timedelta(
            seconds=settings.agents.lease_s + 1))
    assert _copies(client, "m") == {"flash": "verified", "ssd": "partial"}
    assert _remove(client, "m").status_code == 200
    assert _job(client, spec["job"])["state"] == "cancelled"

    def finish(**result):
        r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                        json={"claim": spec["claim"], "result": result})
        assert r.status_code == 200, r.text
    return client, finish


@pytest.mark.parametrize("touched", [True, False])
def test_a_late_failure_keeps_the_partial_copy_of_a_removed_model(world, touched):  # noqa: F811
    """Only its removal job knows that no file is left, so only that ends the record."""
    client, finish = _expired(world)
    finish(status="failed", reason="the share went away", touched=touched)
    assert _copies(client, "m") == {"flash": "verified", "ssd": "partial"}


def test_files_a_late_copy_placed_after_the_removal_are_recorded_and_removed(world):  # noqa: F811
    client, finish = _expired(world)
    with new_session() as s:   # the removal finished while the agent was away
        for job in s.scalars(select(TransferJob).where(TransferJob.rule == REMOVE_MODEL)):
            job.state, job.finished = JobState.done, utcnow()
        for row in s.scalars(select(Copy)):
            s.delete(row)
        s.commit()
    assert _artifact(client, "m")["removed"] == "removed"
    finish(status="done")
    assert _copies(client, "m") == {"ssd": "verified"}   # a record says the files are there
    assert _artifact(client, "m")["removed"] == "removing"

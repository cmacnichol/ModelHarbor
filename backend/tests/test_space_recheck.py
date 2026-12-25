"""Room made on a tier reaches the jobs that wait for it: an agent reports free space as it
moves, not only at the scheduled checks, and a job released for too little of it leaves its
back-off when a removal finishes there or a report shows room. Over the test client with the
real agent loop, as in test_tier_reach.py; only the disk's free bytes are made up."""

from __future__ import annotations

import datetime as dt
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from sqlalchemy import select
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _claimed,
    _host,
    _jobs,
    _markers,
    _reported,
    _tier_id,
    world,
)
from test_tier_reach import _counted, _local_world

from modelharbor.agent import executor
from modelharbor.agent.spec import SPACE_CHANGE_BYTES, lacked_space, space_needed
from modelharbor.catalog.models import TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.tiers import dispatch

GB = 10**9
NO_ROOM = "ssd has 0.0 MB free and this needs 2.1 MB with a 5% margin"
usage = namedtuple("usage", "total used free")


@pytest.fixture
def disk(monkeypatch):
    """Free bytes per tier folder's parent name; a tier not listed has 500 GB."""
    free: dict[str, int] = {}

    def disk_usage(path):
        left = next((n for name, n in free.items() if name in Path(path).parts), 500 * GB)
        return usage(1000 * GB, 1000 * GB - left, left)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    return free


@pytest.fixture
def host(world, disk):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _markers(client, token, roots)
    agent = _host(client, token, roots)
    agent.hello()
    return client, agent, roots, _counted(agent), token


def _row(op: str = "copy") -> TransferJob:
    with new_session() as session:
        return session.scalars(select(TransferJob).where(TransferJob.op == op)).one()


def _hold(reason: str = NO_ROOM, releases: int = 6) -> None:
    """Put the queued copy in the long back-off that repeated releases end in."""
    with new_session() as session:
        job = session.scalars(select(TransferJob).where(TransferJob.op == "copy")).one()
        job.not_before = utcnow() + dt.timedelta(minutes=15)
        job.releases, job.wait_reason = releases, reason
        session.commit()


# ------------------------------------------------------------------ what the agent reports
def test_space_freed_by_hand_is_reported_at_the_next_look(host, disk):
    client, agent, _, sent, _ = host
    disk["ssd"] = 30 * GB
    assert agent.access_pass() is True and _reported(client)["ssd"]["free"] == 30 * GB
    disk["ssd"] = 230 * GB
    assert agent.access_pass() is True and _reported(client)["ssd"]["free"] == 230 * GB
    assert agent.access_pass() is False and len(sent) == 2   # nothing moved since


def test_small_changes_add_up_before_they_are_reported(host, disk):
    client, agent, _, sent, _ = host
    start = 500 * GB
    disk["ssd"] = start - SPACE_CHANGE_BYTES + 1
    assert agent.access_pass() is False and sent == []
    disk["ssd"] = start - SPACE_CHANGE_BYTES
    assert agent.access_pass() is True
    assert _reported(client)["ssd"]["free"] == start - SPACE_CHANGE_BYTES


def test_a_look_for_space_runs_no_write_check(host, disk, monkeypatch):
    from modelharbor.agent import runner

    _, agent, *_ = host
    monkeypatch.setattr(runner, "write_probe", lambda *_: pytest.fail("wrote to the tier"))
    disk["ssd"] = 30 * GB
    assert agent.access_pass() is True


def test_a_finished_job_reports_any_change_at_once(host, disk, monkeypatch):
    """Smaller than a look would report: what is free now is what the next job is judged by."""
    client, agent, roots, sent, _ = host
    _assign(client, _artifact(roots), "ssd")
    real = executor.run

    def run(*a, **kw):
        result = real(*a, **kw)
        disk["ssd"] = 500 * GB - 1234
        return result
    monkeypatch.setattr(executor, "run", run)
    assert agent.once() is True
    assert _jobs(client)[0][2] == "done"
    assert len(sent) == 1 and _reported(client)["ssd"]["free"] == 500 * GB - 1234


# ------------------------------------------------------------------ what waits for it
def test_a_job_without_room_runs_as_soon_as_a_report_shows_room(host, disk):
    """The reported case: the agent's own check fails, the back-off grows, room is made."""
    client, agent, roots, _, _ = host
    disk["ssd"] = 0
    _assign(client, _artifact(roots), "ssd")
    assert agent.once() is True
    job = _row()
    assert job.state.value == "queued" and lacked_space(job.wait_reason), job.wait_reason
    _hold(job.wait_reason)
    agent.access_pass()
    assert agent.once() is False   # still no room: it stays in its back-off
    disk["ssd"] = 230 * GB
    assert agent.access_pass() is True   # the one-minute look
    assert (_row().not_before, _row().detail, _row().wait_reason) == (None, None, None)
    assert agent.once() is True and _jobs(client)[0][2] == "done"


def test_a_report_with_too_little_room_leaves_the_back_off(host, disk):
    client, agent, roots, _, token = host
    _assign(client, _artifact(roots), "ssd")
    _hold()
    need = space_needed(_row().bytes_total)
    for free, held in ((need - 1, True), (None, True), (need, False)):
        tiers = {n: {**i, "free": free if n == "ssd" else i["free"]}
                 for n, i in agent._reports.items()}
        r = client.post("/api/agent/access", json={"tiers": tiers}, headers=_auth(token))
        assert r.status_code == 200, r.text
        assert (_row().not_before is not None) is held, free


def test_room_does_not_end_a_back_off_with_another_reason(host, disk):
    client, agent, roots, _, _ = host
    _assign(client, _artifact(roots), "ssd")
    _hold("the engine is using it")
    disk["ssd"] = 400 * GB
    assert agent.access_pass() is True
    assert _row().not_before is not None and _row().releases == 6


def test_a_finished_removal_ends_the_back_off_without_a_report(world):  # noqa: F811
    """So it works with an agent from before this change, which reports every 30 minutes."""
    client, settings, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)
    client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                json={"claim": spec["claim"],
                      "result": {"status": "released", "reason": NO_ROOM}})
    _hold()
    for tier, status, held in (("flash", "done", True), ("ssd", "failed", True),
                               ("ssd", "done", False)):
        with new_session() as session:
            kept = session.get_one(TransferJob, spec["job"])
            job = TransferJob(op="remove", artifact_id=kept.artifact_id, rule="policy",
                              reason="test", bytes_total=1, state="running", claim_id="r1",
                              tier_id=_tier_id(client, tier))
            session.add(job)
            session.flush()
            dispatch.apply(session, job, "r1",
                           dispatch.JobResult(status), settings)
            session.delete(job)
            session.commit()
            assert (kept.not_before is not None) is held, (tier, status)
            assert kept.releases == (6 if held else 0)   # a fresh back-off if it fails again


def test_the_local_agent_looks_for_room_on_each_pass(world, disk, tmp_path):  # noqa: F811
    client, settings, roots = world
    _, agent = _local_world(client, settings, tmp_path)
    _assign(client, _artifact(roots), "ssd")
    _hold()
    with new_session() as session:
        disk["ssd"] = 0
        agent.check_space(session)
        assert _row().not_before is not None
        disk["ssd"] = 230 * GB
        agent.check_space(session)
        assert _row().not_before is None


def test_the_reason_of_an_agent_from_before_this_is_known():
    assert lacked_space("mac-ssd has 29.2 GB free and this needs 61.4 GB with a 5% margin")
    assert not lacked_space(None) and not lacked_space("the engine is using it")

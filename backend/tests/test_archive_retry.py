"""A copy to the archive tier that stopped part way (issue 331; docs/tiering.md, "A partial
archive copy"): the archive copy is `partial`, its failed job waits for Retry, Retry ends
with a verified copy, and one that no job stands for is wanted again."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select
from test_jobs import _add, _copies, _jobs, _tier_id, local  # noqa: F401

from modelharbor.agent import transfer
from modelharbor.agent.spec import JobResult
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.policy import REDOWNLOAD

# The three rules that ask for an archive copy of a current artifact.
RULES = ("archive", "retire", "download")


def _set(client, **changes) -> None:
    body = client.get("/api/automation").json()["settings"] | {"idle": "off"} | changes
    assert client.put("/api/automation", json=body).status_code == 200


def _want(client, rule: str) -> int:
    """An artifact on flash whose archive copy `rule` queues."""
    art = _add("m")
    if rule == "archive":
        _set(client, archive="auto")
    elif rule == "retire":
        r = client.patch(f"/api/catalog/artifacts/{art}",
                         json={"assigned_tier_id": _tier_id(client, "archive")})
        assert r.status_code == 200, r.text
    else:
        with new_session() as session:
            session.get(Artifact, art).archive_approved = True   # as the Download click does
            session.commit()
    return art


def _breaks(monkeypatch, tier: str = "archive"):
    """The tier's disk goes away while an agent places the files of a copy there."""
    real = transfer.place

    def place(staging, dst_dir, rels):
        if tier in dst_dir.parts:
            raise OSError("the disk went away")
        real(staging, dst_dir, rels)

    monkeypatch.setattr(transfer, "place", place)


def _archive_job(client) -> dict:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if j["tier"] == "archive")


def _archive_state(client) -> dict:
    return client.get("/api/catalog/artifacts").json()[0]["archive"]


@pytest.mark.parametrize("rule", RULES)
def test_retry_of_a_failed_archive_copy_ends_verified(local, monkeypatch, rule):  # noqa: F811
    client, worker, root = local
    _want(client, rule)
    with monkeypatch.context() as m:
        _breaks(m)
        worker.tick()
    job = _archive_job(client)
    assert (job["rule"], job["state"], job["attempts"]) == (rule, "failed", 1)
    assert _copies(client, "m") == {"flash": "verified", "archive": "partial"}

    # It waits for the user: no pass repeats it, though the disk is back. A retired
    # artifact's working copy stays meanwhile.
    for _ in range(3):
        worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "failed")]
    assert _archive_job(client)["attempts"] == 1
    assert _copies(client, "m") == {"flash": "verified", "archive": "partial"}
    state = _archive_state(client)
    assert state["state"] == "not archived yet"
    assert state["detail"] == ("the copy on archive is partial and does not count; "
                               "its copy failed: Retry it in Transfers")

    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    worker.tick()
    done = _archive_job(client)
    assert (done["id"], done["state"], done["attempts"]) == (job["id"], "done", 2)
    assert (root / "archive/hf/org/m/model.safetensors").read_bytes() == b"w" * 2048
    if rule == "retire":   # only now do its working copies go
        assert _copies(client, "m") == {"archive": "verified"}
        assert _jobs(client)[-1] == ("remove", "m", "flash", "done")
    else:
        assert _copies(client, "m") == {"flash": "verified", "archive": "verified"}
    assert _archive_state(client) == {"state": "archived", "detail": None}


def test_a_retry_that_fails_again_waits_again(local, monkeypatch):  # noqa: F811
    client, worker, _ = local
    _want(client, "archive")
    _breaks(monkeypatch)
    worker.tick()
    job = _archive_job(client)["id"]
    for attempt in (2, 3):
        client.post(f"/api/jobs/{job}/retry").raise_for_status()
        for _ in range(3):
            worker.tick()
        assert _jobs(client) == [("copy", "m", "archive", "failed")]
        assert _archive_job(client)["attempts"] == attempt


def test_a_failed_archive_copy_no_rule_asks_for_any_more_offers_no_retry(
        local, monkeypatch):  # noqa: F811
    client, worker, _ = local
    _want(client, "archive")
    with monkeypatch.context() as m:
        _breaks(m)
        worker.tick()
    _set(client, archive="off")
    assert _archive_state(client)["detail"] == (
        "the copy on archive is partial and does not count; the archive rule is off")
    client.post(f"/api/jobs/{_archive_job(client)['id']}/retry").raise_for_status()
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "cancelled")]


def _claimed(worker) -> TransferJob:
    """The archive copy, claimed by the local agent, which has not run it."""
    with new_session() as session:
        jobq.reconcile(session)
        job, _ = dispatch.claim(session, worker.settings)
        return job


def test_an_archive_copy_under_way_is_not_made_a_second_time(local):  # noqa: F811
    client, worker, _ = local
    _want(client, "archive")
    _claimed(worker)
    assert _copies(client, "m") == {"flash": "verified", "archive": "transferring"}
    with new_session() as session:
        out = jobq.reconcile(session)
        assert (out.queued, out.proposed, out.cancelled) == ([], [], [])
    assert _jobs(client) == [("copy", "m", "archive", "running")]


def test_a_released_archive_copy_stays_queued(local):  # noqa: F811
    """An agent that stops while it places the files leaves the copy partial and its job
    queued: the next pass must not withdraw it."""
    client, worker, _ = local
    _want(client, "archive")
    job = _claimed(worker)
    with new_session() as session:
        dispatch.apply(session, session.get(TransferJob, job.id), job.claim_id,
                       JobResult("released", "the agent stopped", touched=True), worker.settings)
        jobq.reconcile(session)
    assert _copies(client, "m")["archive"] == "partial"
    assert _jobs(client) == [("copy", "m", "archive", "queued")]


def _cancelled(client, worker, *, silent: bool = False) -> None:
    """The user cancels the archive copy while its files are placed: it stays partial.
    `silent`: its agent never answers, and the claim ends with its lease."""
    job = _claimed(worker)
    with new_session() as session:
        row = session.get(TransferJob, job.id)
        jobq.cancel(session, row)
        if silent:   # only a host agent's claim has a lease that runs out
            agent = Agent(name="nas-01", token_sha256="x")
            session.add(agent)
            session.flush()
            row.agent_id, row.lease_until = agent.id, utcnow() - dt.timedelta(minutes=5)
            session.commit()
            assert dispatch.expire(session, worker.settings) == [job.id]
        else:
            dispatch.apply(session, row, job.claim_id,
                           JobResult("cancelled", touched=True), worker.settings)
        assert row.state == JobState.cancelled
    assert _copies(client, "m") == {"flash": "verified", "archive": "partial"}


@pytest.mark.parametrize("silent", [False, True])
def test_a_partial_archive_copy_whose_job_was_cancelled_is_wanted_again(
        local, silent):  # noqa: F811
    client, worker, _ = local
    _want(client, "archive")
    _cancelled(client, worker, silent=silent)
    # Evaluate shows it at once; the rule keeps quiet for `dismiss_days`, as after any cancel.
    shown = client.post("/api/tiers/evaluate", json={"kind": "schedule"})
    assert shown.status_code == 200, shown.text
    assert [(a["op"], a["tier"]) for a in shown.json()["actions"]] == [("copy", "archive")]
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "cancelled")]
    assert _archive_state(client) == {
        "state": "not archived yet", "detail": "the copy on archive is partial and does not count"}
    with new_session() as session:
        session.scalars(select(TransferJob)).one().finished = utcnow() - dt.timedelta(days=8)
        session.commit()
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "cancelled"),
                             ("copy", "m", "archive", "done")]
    assert _copies(client, "m") == {"flash": "verified", "archive": "verified"}


def test_a_retired_artifacts_cancelled_archive_copy_is_made_again(local):  # noqa: F811
    """The assignment stands, so its copy is queued again, as on any assigned tier; the
    working copy stays until that one is verified."""
    client, worker, _ = local
    _want(client, "retire")
    _cancelled(client, worker)
    worker.tick()
    assert _jobs(client) == [("copy", "m", "archive", "cancelled"),
                             ("copy", "m", "archive", "done"), ("remove", "m", "flash", "done")]
    assert _copies(client, "m") == {"archive": "verified"}


def test_a_partial_archive_copy_is_replaced_by_a_download_when_no_agent_can_copy(
        local):  # noqa: F811
    client, _, _ = local
    art = _want(client, "archive")
    with new_session() as session:
        archive = session.scalars(select(Tier).where(Tier.name == "archive")).one()
        session.add(Copy(artifact_id=art, tier=archive, path="hf/org/m",
                         state=CopyState.partial))
        # No agent reads flash any more; the local agent still writes the archive.
        session.scalars(select(Tier).where(Tier.name == "flash")).one().local_agent = False
        session.commit()
        jobq.reconcile(session)
    job, = client.get("/api/jobs").json()["jobs"]
    assert (job["op"], job["rule"], job["state"]) == ("download", REDOWNLOAD, "proposed")
    r = client.post(f"/api/jobs/{job['id']}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "queued"
    assert _copies(client, "m")["archive"] == "transferring"

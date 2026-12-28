"""Transfer statistics (issue 246): how many transfer jobs were done and failed, how much
they moved, and how long and how fast they typically were, from the stored jobs only."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import select, text
from test_downloads import _make, _start, _tiers
from test_downloads import _tier_id as tier_id
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _auth,
    _claimed,
    world,
)
from test_import import Q4, REPO, _import, _one, _put
from test_import import _make as _make_import
from test_import_cleanup import _refuse
from test_remove import _remove

from modelharbor.agent.spec import JobResult
from modelharbor.catalog.models import Artifact, ArtifactFile, JobState, Tier, TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.tiers import dispatch
from modelharbor.tiers.transfer_stats import EndedJob, summarize, transfer_stats

MB = 1_000_000
T0 = dt.datetime(2026, 12, 1, 12, tzinfo=dt.UTC)


@pytest.fixture
def env(tmp_path):
    return _make(tmp_path, _tiers(tmp_path))


def _stats(client, days: int = 0) -> dict:
    r = client.get("/api/jobs/stats", params={"days": days})
    assert r.status_code == 200, r.text
    return r.json()


def _group(client, op: str, tier: str, source: str | None = None, days: int = 0) -> dict:
    return next(g for g in _stats(client, days)["groups"]
                if (g["op"], g["source_tier"], g["tier"]) == (op, source, tier))


def _job(op="copy", source="flash", tier="ssd", state=JobState.done, size=100 * MB,
         seconds: float | None = 10.0, finished: dt.datetime | None = T0, attempts=1,
         **more) -> None:
    """One stored job, as it would be left by a run of `seconds` in one claim."""
    with new_session() as session:
        ids = {t.name: t.id for t in session.scalars(select(Tier))}
        art = session.scalars(select(Artifact)).first()
        if art is None:
            art = Artifact(alias="m", repo="org/m", format="mlx", revision="a" * 40)
            session.add(art)
            session.flush()
        session.add(TransferJob(**{
            "op": op, "artifact_id": art.id, "tier_id": ids[tier],
            "source_tier_id": ids[source] if source else None, "state": state,
            "rule": "assign", "reason": "a test", "bytes_total": size, "attempts": attempts,
            "started": None if seconds is None else finished - dt.timedelta(seconds=seconds),
            "finished": finished, "claim_id": "c1", "lease_until": finished} | more))
        session.commit()


def _set(job_id: int, **values) -> None:
    with new_session() as session:
        job = session.get(TransferJob, job_id)
        for name, value in values.items():
            setattr(job, name, value)
        session.commit()


# ------------------------------------------------------------------ the figures
def test_no_jobs_gives_no_groups(env):
    client, *_ = env
    out = _stats(client)
    assert out["groups"] == [] and out["days"] == 0 and out["since"] is None


def test_one_very_slow_job_does_not_distort_the_medians(env):
    client, *_ = env
    for seconds in (9, 10, 11, 12, 100_000):
        _job(seconds=seconds)
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["failed"], g["timed"], g["bytes"]) == (5, 0, 5, 500 * MB)
    assert g["median_seconds"] == 11
    assert g["median_bytes_per_s"] == pytest.approx(100 * MB / 11)


def test_operations_and_pairs_of_tiers_are_kept_apart(env):
    client, *_ = env
    _job("remove", source=None, tier="ssd")
    _job("copy", "archive", "flash")
    _job("copy", "flash", "ssd")
    _job("copy", "archive", "ssd")
    _job("import", None, "flash")
    _job("download", None, "archive")
    _job("download", None, "flash")
    assert [(g["op"], g["source_tier"], g["tier"]) for g in _stats(client)["groups"]] == [
        ("download", None, "flash"), ("download", None, "archive"), ("import", None, "flash"),
        ("copy", "flash", "ssd"), ("copy", "archive", "ssd"), ("copy", "archive", "flash"),
        ("remove", None, "ssd")]


def test_a_period_takes_the_jobs_that_ended_in_it(env):
    client, *_ = env
    now = utcnow()
    _job(finished=now - dt.timedelta(days=1), seconds=5)
    # Began before the period and ended in it.
    _job(finished=now - dt.timedelta(days=6), seconds=5 * 86_400)
    _job(finished=now - dt.timedelta(days=20), seconds=7)
    assert [_group(client, "copy", "ssd", "flash", days)["done"] for days in (2, 7, 30, 0)] == [
        1, 2, 3, 3]
    r = client.get("/api/jobs/stats").json()
    assert r["days"] == 30
    asked = dt.datetime.fromisoformat(r["until"]) - dt.datetime.fromisoformat(r["since"])
    assert asked == dt.timedelta(days=30)
    for bad in (-1, 3651, "week"):
        assert client.get("/api/jobs/stats", params={"days": bad}).status_code == 422


def test_open_and_cancelled_jobs_are_in_no_figure(env):
    client, *_ = env
    for state in (JobState.proposed, JobState.queued, JobState.running, JobState.cancelling,
                  JobState.cancelled):
        _job(state=state)
    assert _stats(client)["groups"] == []


# ------------------------------------------------------------------ not available, never zero
def test_what_cannot_be_known_is_null_not_zero(env):
    client, *_ = env
    _job(size=0, seconds=None)                           # neither size nor start known
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["failed"], g["timed"]) == (1, 0, 0)
    assert (g["bytes"], g["median_seconds"], g["median_bytes_per_s"]) == (None, None, None)

    _job(size=3 * MB, seconds=2)                         # one of two sizes known
    g = _group(client, "copy", "ssd", "flash")
    assert (g["bytes"], g["bytes_at_least"]) == (3 * MB, True)
    assert (g["median_seconds"], g["median_bytes_per_s"]) == (2, 1.5 * MB)

    _job("copy", "archive", "ssd", state=JobState.failed)   # nothing done: no time, no speed
    g = _group(client, "copy", "ssd", "archive")
    assert (g["done"], g["failed"], g["bytes"], g["timed"]) == (0, 1, 0, 0)
    assert g["median_seconds"] is None and g["median_bytes_per_s"] is None

    _job("remove", None, "ssd", seconds=1)               # a removal moves no data
    g = _group(client, "remove", "ssd")
    assert g["median_seconds"] == 1 and g["median_bytes_per_s"] is None


def test_times_that_cannot_be_right_are_not_used(env):
    client, *_ = env
    _job(seconds=-5)                 # the clock was set back while it ran
    _job(seconds=0)                  # too short to give a speed
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["timed"], g["median_seconds"]) == (2, 1, 0)
    assert g["median_bytes_per_s"] is None


# ------------------------------------------------------------------ real job histories
def test_a_resumed_download_counts_once_and_is_not_timed(env):
    client, worker, hub, _ = env
    hub.fail = "mmproj.gguf"          # fetched last: the retry fetches only this file
    job = _start(client).json()["job"]
    worker.tick()
    g = _group(client, "download", "flash")
    assert (g["done"], g["failed"], g["bytes"]) == (0, 1, 0)

    # The user retries a day later.
    _set(job["id"], started=utcnow() - dt.timedelta(days=1))
    hub.fetched.clear()
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
    assert not any(g["op"] == "download" for g in _stats(client)["groups"])   # open again
    worker.tick()
    assert hub.fetched == ["mmproj.gguf"]
    g = _group(client, "download", "flash")
    assert (g["done"], g["failed"], g["bytes"]) == (1, 0, job["bytes_total"])
    assert (g["timed"], g["median_seconds"], g["median_bytes_per_s"]) == (0, None, None)

    # A download done in one go is timed, and only it.
    assert _start(client, variant="Q8").status_code == 201
    worker.tick()
    g = _group(client, "download", "flash")
    assert (g["done"], g["timed"]) == (2, 1)
    assert 0 <= g["median_seconds"] < 3600


def test_a_cancelled_download_counts_neither_as_done_nor_as_failed(env):
    client, worker, hub, _ = env
    hub.fail = "m-Q4.gguf"
    job = _start(client).json()["job"]
    worker.tick()
    assert _group(client, "download", "flash")["failed"] == 1
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200   # given up
    assert _stats(client)["groups"] == []


def _agent_copy(world):   # noqa: F811
    """A copy a host agent has just claimed, and how to end it and claim it again."""
    client, settings, roots = world
    _, token = _add_agent(client)
    spec = _claimed(client, token, roots)

    def finish(claim: str, status: str, at: dt.datetime) -> None:
        with new_session() as session:
            dispatch.apply(session, session.get(TransferJob, spec["job"]), claim,
                           JobResult(status), settings, at)

    def claim_again() -> str:
        _set(spec["job"], not_before=None)
        r = client.post("/api/agent/jobs/claim", json={}, headers=_auth(token))
        return r.json()["spec"]["claim"]

    return client, settings, spec, finish, claim_again


def test_a_host_agent_job_done_in_one_claim_is_timed(world):   # noqa: F811
    client, _, spec, finish, _ = _agent_copy(world)
    _set(spec["job"], started=T0)
    finish(spec["claim"], "done", T0 + dt.timedelta(seconds=8))
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["timed"], g["median_seconds"]) == (1, 1, 8)
    assert g["median_bytes_per_s"] == g["bytes"] / 8


def test_a_released_job_claimed_again_is_not_timed(world):   # noqa: F811
    client, _, spec, finish, claim_again = _agent_copy(world)
    _set(spec["job"], started=T0)
    finish(spec["claim"], "released", T0 + dt.timedelta(seconds=5))
    assert _stats(client)["groups"] == []                 # waits for its next claim
    second = claim_again()
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        assert (job.attempts, job.started) == (2, T0)     # the first claim's time stays
    finish(second, "done", utcnow())
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["failed"], g["timed"], g["median_seconds"]) == (1, 0, 0, None)
    assert g["bytes"] > 0 and g["median_bytes_per_s"] is None


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_result_after_the_lease_ran_out_is_not_timed(world, cancelled):   # noqa: F811
    client, settings, spec, finish, _ = _agent_copy(world)
    if cancelled:
        r = client.post(f"/api/jobs/{spec['job']}/cancel")
        assert r.json()["state"] == "cancelling"
    lost = utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1)
    with new_session() as session:
        assert dispatch.expire(session, settings, lost) == [spec["job"]]
    assert _stats(client)["groups"] == []   # cancelled, or waiting for an automatic retry
    finish(spec["claim"], "done", lost + dt.timedelta(days=1))   # the host came back
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["failed"], g["timed"], g["median_seconds"]) == (1, 0, 0, None)


def test_a_job_an_older_version_finished_late_is_not_timed(env):
    client, *_ = env
    _job(detail=dispatch.FINISHED_LATE)   # its expired lease was still on it
    g = _group(client, "copy", "ssd", "flash")
    assert (g["done"], g["timed"]) == (1, 0)


def test_failed_imports_that_left_no_job_are_not_reported_as_zero(tmp_path, monkeypatch):
    client, worker, _, root = _make_import(tmp_path)
    _put(root, "flash", f"hf/{REPO}", Q4)
    found = _one(client, worker)
    _refuse(monkeypatch)
    assert _import(client, found["id"]).status_code == 201
    worker.tick()      # fails, and its job goes with the registry entry it wrote
    monkeypatch.undo()
    assert _import(client, found["id"]).status_code == 201
    worker.tick()
    g = _group(client, "import", "flash")
    assert (g["done"], g["failed"], g["failed_at_least"]) == (1, None, False)
    _job("import", None, "flash", state=JobState.failed)   # one whose entry was there before
    g = _group(client, "import", "flash")
    assert (g["failed"], g["failed_at_least"]) == (1, True)


# ------------------------------------------------------------------ gone tiers and models
def test_a_deleted_tier_takes_its_jobs_and_leaves_the_other_figures(env):
    client, *_ = env
    _job("copy", "archive", "flash")
    _job("copy", "flash", "ssd")
    _job("download", None, "archive")
    before = _group(client, "copy", "ssd", "flash")
    r = client.delete(f"/api/tiers/{tier_id(client, 'archive')}")
    assert r.status_code == 204, r.text
    assert _stats(client)["groups"] == [before]


def test_a_renamed_tier_shows_its_name_now(env):
    client, *_ = env
    _job()
    r = client.patch(f"/api/tiers/{tier_id(client, 'ssd')}", json={"name": "fast"})
    assert r.status_code == 200, r.text
    assert _group(client, "copy", "fast", "flash")["done"] == 1


def test_jobs_that_name_a_tier_that_is_gone_still_count():
    """An SQLite database from before foreign keys were enforced can hold such rows."""
    jobs = [EndedJob("copy", 8, 9, True, 10 * MB, 2.0), EndedJob("copy", 1, 9, False, MB, None)]
    groups = summarize(jobs, {1: ("flash", 2)})
    assert [(g.source_tier_id, g.source_tier, g.tier_id, g.tier, g.done, g.failed)
            for g in groups] == [(1, "flash", 9, None, 0, 1), (8, None, 9, None, 1, 0)]
    assert groups[1].median_bytes_per_s == 5 * MB


def test_a_removed_model_keeps_its_place_in_the_figures(env):
    client, worker, _, _ = env
    assert _start(client).status_code == 201
    worker.tick()
    before = _group(client, "download", "flash")
    assert before["done"] == 1
    art = client.get("/api/catalog/artifacts").json()[0]
    assert _remove(client, art["label"]).status_code == 200
    for _ in range(3):
        worker.tick()
    with new_session() as session:
        assert session.scalars(select(Artifact)).one().removed
    assert _group(client, "download", "flash") == before
    assert _group(client, "remove", "flash")["done"] == 1


# ------------------------------------------------------------------ what does not come back
def test_nothing_but_figures_and_tier_names_comes_back(env):
    client, *_ = env
    marker = "PLANTED-MARKER-246"
    _job(state=JobState.failed, reason=marker, detail=marker, rule=marker, wait_reason=marker,
         staging=marker, revision=marker, claim_id=marker[:16])
    _job(reason=marker, detail=marker)
    with new_session() as session:
        art = session.scalars(select(Artifact)).one()
        art.alias, art.repo, art.note = marker, f"org/{marker}", marker
        art.files.append(ArtifactFile(path=f"{marker}.gguf", size=1, sha256="0" * 64))
        session.commit()
    assert marker in client.get("/api/jobs").text       # the marker is there to be found
    r = client.get("/api/jobs/stats", params={"days": 0})
    assert marker not in r.text and marker[:16] not in r.text
    assert set(json.loads(r.text)) == {"days", "since", "until", "groups"}
    assert set(r.json()["groups"][0]) == {
        "op", "source_tier_id", "source_tier", "tier_id", "tier", "done", "failed",
        "failed_at_least", "bytes", "bytes_at_least", "timed", "median_seconds",
        "median_bytes_per_s"}


def test_reading_the_figures_changes_nothing(env):
    client, *_ = env
    _job()
    with new_session() as session:
        before = session.execute(text("SELECT * FROM transfer_job")).all()
        transfer_stats(session, 30)
        assert not session.new and not session.dirty
        assert session.execute(text("SELECT * FROM transfer_job")).all() == before

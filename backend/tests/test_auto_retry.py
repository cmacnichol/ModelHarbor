"""A job that failed for a temporary reason is queued again by itself (issue 422;
docs/tiering.md, "Automatic retries")."""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import sys

import httpx
import pytest
from source_stand_in import standing_in
from test_host_agent import (  # noqa: F401
    _add_agent,
    _assign,
    _auth,
    _claimed,
    _copies,
    _jobs,
    _tier_id,
    world,
)

import modelharbor.agent
from modelharbor.agent import executor
from modelharbor.agent.fetch import client_errors, hf_fetcher
from modelharbor.agent.spec import JobResult
from modelharbor.agent.transfer import TransferError, network_error
from modelharbor.catalog.models import TransferJob, utcnow
from modelharbor.db import new_session
from modelharbor.tiers import dispatch, retries
from modelharbor.tiers import jobs as jobq

REV = "a" * 40
TIMEOUT = {"status": "failed", "reason": "the source answered 503", "temporary": True}


def _finish(client, token, spec, **result):
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": result})
    assert r.status_code == 200, r.text
    return r.json()["state"]


def _job(client) -> dict:
    (job,) = client.get("/api/jobs").json()["jobs"]
    return job


def _claim(client, token):
    return client.post("/api/agent/jobs/claim", json={"cleaned": []}, headers=_auth(token))


def _due(job: int) -> None:
    """The wait is over."""
    with new_session() as session:
        session.get(TransferJob, job).not_before = utcnow() - dt.timedelta(seconds=1)
        session.commit()


def _wait_s(client) -> float:
    at = dt.datetime.fromisoformat(_job(client)["retry_at"])
    return (at - utcnow()).total_seconds()


def _reconcile() -> None:
    with new_session() as session:
        jobq.reconcile(session)


@pytest.fixture
def claimed(world):  # noqa: F811
    """A copy to the serving tier, claimed by a host agent."""
    client, settings, roots = world
    _, token = _add_agent(client)
    return client, settings, token, _claimed(client, token, roots)


def test_a_temporary_failure_is_retried_three_times_with_growing_waits(claimed):
    client, _, token, spec = claimed
    for n, wait in enumerate(retries.WAITS_S, start=1):
        assert _finish(client, token, spec, **TIMEOUT) == "queued"
        job = _job(client)
        assert (job["retry"], job["retry_limit"], job["detail"]) == (n, 3, TIMEOUT["reason"])
        assert job["agent"] is None and job["finished"] is None
        assert wait - 10 < _wait_s(client) <= wait
        _reconcile()   # still wanted: it stays, and no second job is made
        assert _claim(client, token).status_code == 204
        _due(spec["job"])
        r = _claim(client, token)
        assert r.status_code == 200, r.text
        spec = r.json()["spec"]
        assert _job(client)["retry"] == n and _job(client)["retry_at"] is None
    assert _finish(client, token, spec, **TIMEOUT) == "failed"
    job = _job(client)
    assert (job["retry"], job["retry_at"], job["attempts"]) == (3, None, 4)
    _reconcile()
    assert [j[2] for j in _jobs(client)] == ["failed"]


@pytest.mark.parametrize("result", [
    {"status": "failed", "reason": "the source refused access"},
    {"status": "failed", "reason": "an older agent says no more"},
    {"status": "failed", "reason": "broke off", "temporary": True, "touched": True},
])
def test_a_lasting_failure_or_one_after_files_changed_waits_for_retry(claimed, result):
    client, _, token, spec = claimed
    assert _finish(client, token, spec, **result) == "failed"
    assert _job(client)["retry"] == 0 and _job(client)["retry_at"] is None


@pytest.mark.parametrize(("asked", "waited"), [(900, 900), (5, 60), (10**9, 86400),
                                               (-1, 60), ("soon", 60)])
def test_the_wait_a_source_asks_for_is_obeyed(claimed, asked, waited):
    client, _, token, spec = claimed
    _finish(client, token, spec, **TIMEOUT, retry_after=asked)
    assert waited - 10 < _wait_s(client) <= waited


def test_the_user_retries_at_once_with_the_attempts_counted_anew(claimed):
    client, _, token, spec = claimed
    _finish(client, token, spec, **TIMEOUT)
    r = client.post(f"/api/jobs/{spec['job']}/retry")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["retry"], r.json()["retry_at"]) == ("queued", 0, None)
    assert _claim(client, token).status_code == 200
    # A queued job that waits for no automatic retry cannot be retried.
    assert client.post(f"/api/jobs/{spec['job']}/retry").status_code == 409


def test_the_user_cancels_a_coming_retry(claimed):
    client, _, token, spec = claimed
    _finish(client, token, spec, **TIMEOUT)
    r = client.post(f"/api/jobs/{spec['job']}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert r.json()["retry_at"] is None
    assert _claim(client, token).status_code == 204


def test_a_coming_retry_nobody_wants_any_more_is_withdrawn(claimed):
    client, _, token, spec = claimed
    _finish(client, token, spec, **TIMEOUT)
    art = client.get("/api/catalog/artifacts").json()[0]["id"]
    _assign(client, art, "flash")
    _reconcile()
    assert _job(client)["state"] == "cancelled"


# ------------------------------------------------------------------ a lost agent
def _expire(settings) -> list[int]:
    with new_session() as session:
        return dispatch.expire(session, settings,
                               utcnow() + dt.timedelta(seconds=settings.agents.lease_s + 1))


def test_a_lost_agent_is_retried_and_its_job_claimed_again(claimed):
    client, settings, token, spec = claimed
    assert _expire(settings) == [spec["job"]]
    job = _job(client)
    assert (job["state"], job["retry"]) == ("queued", 1)
    assert job["detail"].startswith(dispatch.LEASE_EXPIRED)
    assert _copies(client)["ssd"] == "partial"
    _reconcile()
    assert _job(client)["state"] == "queued"
    _due(spec["job"])
    r = _claim(client, token)
    assert r.status_code == 200 and r.json()["spec"]["claim"] != spec["claim"], r.text
    # The old claim's result is refused now that the job was claimed again.
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": {"status": "done"}})
    assert r.status_code == 409


def test_a_late_finish_during_the_wait_is_accepted(claimed):
    client, settings, token, spec = claimed
    _expire(settings)
    assert _finish(client, token, spec, status="done") == "done"
    assert _copies(client)["ssd"] == "verified"
    assert _job(client)["retry_at"] is None


@pytest.mark.parametrize("status", ["done", "failed"])
def test_a_late_finish_after_the_coming_retry_was_cancelled_is_taken_once(claimed, status):
    client, settings, token, spec = claimed
    _expire(settings)
    client.post(f"/api/jobs/{spec['job']}/cancel").raise_for_status()
    _finish(client, token, spec, status=status)
    r = client.post(f"/api/agent/jobs/{spec['job']}/finish", headers=_auth(token),
                    json={"claim": spec["claim"], "result": {"status": status}})
    assert r.status_code == 409


@pytest.mark.parametrize(("temporary", "state", "retry"), [(True, "queued", 1),
                                                          (False, "failed", 0)])
def test_a_late_failure_replaces_the_pending_retry(claimed, temporary, state, retry):
    client, settings, token, spec = claimed
    _expire(settings)
    assert _finish(client, token, spec, status="failed", temporary=temporary) == state
    assert _job(client)["retry"] == retry   # one attempt ended: counted once


def test_a_lost_agent_is_retried_no_more_than_three_times(claimed):
    client, settings, token, spec = claimed
    for _ in range(3):
        _expire(settings)
        _due(spec["job"])
        spec = _claim(client, token).json()["spec"]
    _expire(settings)
    assert (_job(client)["state"], _job(client)["retry"]) == ("failed", 3)


@pytest.mark.parametrize("told", ["every byte", "go-ahead"])
def test_a_lost_agent_that_may_have_placed_files_waits_for_retry(claimed, told):
    client, settings, _, spec = claimed
    with new_session() as session:
        job = session.get(TransferJob, spec["job"])
        if told == "every byte":
            job.untouched, job.bytes_done = None, job.bytes_total
        else:
            job.untouched = False
        session.commit()
    _expire(settings)
    assert (_job(client)["state"], _job(client)["retry"]) == ("failed", 0)


# ------------------------------------------------------------------ what agents report
def test_network_errors_are_told_from_others():
    assert network_error(TimeoutError()) and network_error(ConnectionResetError())
    assert network_error(OSError(errno.ENETUNREACH, "no route"))
    assert not network_error(PermissionError(errno.EACCES, "no"))
    assert not network_error(OSError(errno.ENOSPC, "full"))
    assert not network_error(ValueError())


@pytest.mark.parametrize(("status", "temporary", "asked"), [
    (500, True, None), (429, True, 7.0), (503, True, 7.0),
    (401, False, None), (403, False, None), (404, False, None)])
def test_the_fetcher_classes_what_the_source_answers(monkeypatch, tmp_path, status,
                                                     temporary, asked):
    with standing_in(monkeypatch) as source:
        headers = {"Retry_After": "7"} if asked else {}
        source.answer = lambda h: source.send_json(h, {}, status, **headers)
        with pytest.raises(TransferError) as e:
            hf_fetcher(source.url, None)("org/m", REV, "model.safetensors", tmp_path,
                                         lambda n: None)
    assert (e.value.temporary, e.value.retry_after) == (temporary, asked), str(e.value)


def test_a_source_that_cannot_be_reached_is_temporary(monkeypatch, tmp_path):
    with standing_in(monkeypatch) as source:
        url = source.url
    with pytest.raises(TransferError, match="could not be reached") as e:
        hf_fetcher(url, None)("org/m", REV, "model.safetensors", tmp_path, lambda n: None)
    assert e.value.temporary


def test_the_fetcher_starts_with_a_hub_that_uses_plain_httpx(monkeypatch):
    """huggingface_hub 1.0 uses httpx: neither httpx2 nor requests is there."""
    hf_fetcher(None, None)   # the library imports its own client before the names are blocked
    for name in ("httpx2", "requests", "modelharbor.agent.hubnet"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delattr(modelharbor.agent, "hubnet", raising=False)
    hf_fetcher(None, None)
    assert httpx.NetworkError in client_errors()


@pytest.mark.parametrize(("error", "temporary"), [
    (TransferError("busy", temporary=True, retry_after=30), True),
    (TransferError("gated"), False),
    (TimeoutError("timed out"), True),
    (PermissionError(errno.EACCES, "no"), False),
])
def test_a_download_result_says_whether_to_try_again(tmp_path, error, temporary):
    data = b"w"

    def fetch(*args):
        raise error

    result = executor.run(_spec(data), {"ssd": tmp_path}, _Report(), fetch)
    assert isinstance(result, JobResult)
    assert (result.status, result.temporary, result.touched) == ("failed", temporary, False)
    assert result.retry_after == getattr(error, "retry_after", None)
    assert JobResult.from_dict(result.to_dict()) == result


def _spec(data: bytes):
    from modelharbor.agent.spec import FetchFrom, JobSpec, Place
    from modelharbor.agent.transfer import FileSpec

    return JobSpec(job=1, claim="c", op="download", dest=Place("ssd", "hf/org/m"),
                   files=[FileSpec("m.bin", len(data), hashlib.sha256(data).hexdigest())],
                   fetch=FetchFrom("org/m", REV), staging=".modelharbor-staging/job1-c")


class _Report:
    def progress(self, n):
        pass

    def status(self, text):
        pass

    def checkpoint(self):
        pass

    def confirm(self):
        return True

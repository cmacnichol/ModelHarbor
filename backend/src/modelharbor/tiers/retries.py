"""Automatic retries of a transfer job that failed for a temporary reason (docs/tiering.md,
"Automatic retries"). The job goes back to queued under the approval it has and waits in
`not_before`, so it is withdrawn like any queued job when nobody wants it any more.

Such a job is queued with `retries` above 0, a `not_before` and no `wait_reason` (which a
released job has). It keeps its claim id only when its agent was lost, so that a late
result is still taken (dispatch.apply)."""

from __future__ import annotations

import datetime as dt

from modelharbor.catalog.models import JobState, TransferJob

WAITS_S = (60, 300, 1800)    # before the first, second and third automatic attempt
LIMIT = len(WAITS_S)
MAX_SOURCE_WAIT_S = 24 * 3600    # the longest wait a source can ask for and get


def pending(job: TransferJob) -> bool:
    """Whether the job waits for an automatic retry."""
    return (job.state == JobState.queued and bool(job.retries)
            and job.not_before is not None and job.wait_reason is None)


def schedule(job: TransferJob, now: dt.datetime, retry_after: float | None = None) -> bool:
    """Queue the job again after a wait. False when it had its attempts, and for an import,
    which is started again from the found models list. The caller settles the records."""
    done = job.retries or 0
    if job.op == "import" or done >= LIMIT:
        return False
    wait = max(WAITS_S[done], min(retry_after or 0, MAX_SOURCE_WAIT_S))
    job.retries = done + 1
    job.state, job.finished = JobState.queued, None
    job.not_before = now + dt.timedelta(seconds=wait)
    job.lease_until = job.wait_reason = None
    job.releases = 0
    return True

"""Transfer job endpoints. Jobs are run by agents, never by a request."""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.catalog import codecs, drafts
from modelharbor.catalog.found import found_entries
from modelharbor.catalog.models import TransferJob
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.sources.base import Source
from modelharbor.tiers import dispatch, retries
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.policy import UPDATE
from modelharbor.tiers.store import list_tiers
from modelharbor.tiers.transfer_stats import DEFAULT_DAYS, TransferStats, transfer_stats

router = APIRouter(prefix="/api/jobs", tags=["jobs"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


class JobOut(BaseModel):
    id: int
    op: str
    artifact: str
    artifact_id: int
    tier: str
    source_tier: str | None
    state: str
    rule: str
    reason: str
    detail: str | None
    bytes_total: int
    bytes_done: int
    attempts: int
    retry: int      # automatic retries after temporary failures, the pending one included
    retry_limit: int
    retry_at: dt.datetime | None    # set while the job waits for an automatic retry
    started: dt.datetime | None
    finished: dt.datetime | None
    has_agent: bool  # an agent that can run it exists; otherwise it waits for a host agent
    agent: str | None = None    # the agent running it ("local" for the local agent)
    waits_for: str | None = None  # for a queued job no agent takes: what it waits for


class WaitingOut(BaseModel):
    op: str
    artifact: str
    tier: str
    reason: str


class JobsOut(BaseModel):
    jobs: list[JobOut]
    waiting: list[WaitingOut]
    warnings: list[str]
    local_agent: str | None  # the tiers the built-in local agent works on, if any


def has_agent(job: TransferJob, cfg: Settings) -> bool:
    return dispatch.has_runner(job, cfg)


def _out(job: TransferJob, cfg: Settings) -> JobOut:
    return JobOut(
        id=job.id, op=job.op, artifact=job.artifact.label, artifact_id=job.artifact_id,
        tier=job.tier.name,
        source_tier=job.source_tier.name if job.source_tier else None, state=job.state.value,
        rule=job.rule, reason=job.reason, detail=job.detail, bytes_total=job.bytes_total,
        bytes_done=job.bytes_done, attempts=job.attempts, has_agent=has_agent(job, cfg),
        retry=job.retries or 0, retry_limit=retries.LIMIT,
        retry_at=job.not_before if retries.pending(job) else None,
        started=job.started, finished=job.finished,
        agent=None if job.state.value == "queued" else (
            job.agent.name if job.agent else ("local" if job.claim_id else None)),
        waits_for=dispatch.agent_wait(job, cfg) if job.state.value == "queued" else None,
    )


def wake(request: Request) -> None:
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.wake()


@router.get("", response_model=JobsOut)
def jobs(session: SessionDep, cfg: SettingsDep, limit: int = 50) -> JobsOut:
    """The transfer jobs, newest first, and the actions a guard holds back (`waiting`). Every
    job that is proposed, queued, running, cancelling or failed is listed, however old.
    `limit` counts only the others: it gives the newest that are done or cancelled, and with
    them a failed job that a newer job for the same operation, model and tier replaced."""
    proposal = jobq.current_proposal(session, cfg.policy.idle_days)
    blocked = proposal.blocked if proposal else []
    found = found_entries(session) if any(
        b.reason.startswith("no verified source") for b in blocked) else {}

    def reason(b) -> str:
        tiers = found.get(b.alias)
        if not tiers or not b.reason.startswith("no verified source"):
            return b.reason
        return (f"{b.reason}; a scan found its files on {', '.join(tiers)}: import them in "
                "the Library to make a verified copy")

    return JobsOut(
        jobs=[_out(j, cfg) for j in jobq.list_jobs(session, limit)],
        waiting=[WaitingOut(op=b.op, artifact=b.alias, tier=b.tier, reason=reason(b))
                 for b in blocked],
        warnings=(proposal.warnings if proposal
                  else ["no serving tier: nothing is moved"]),
        local_agent=", ".join(t.name for t in list_tiers(session) if t.local_agent) or None,
    )


@router.get("/stats", response_model=TransferStats)
def stats(session: SessionDep,
          days: Annotated[int, Query(ge=0, le=3650)] = DEFAULT_DAYS) -> TransferStats:
    """Transfer statistics per operation and pair of tiers, for the jobs that ended in the
    last `days` days (0: every stored job). Null is "not available"; docs/tiering.md,
    "Transfer statistics", says what each figure covers. Reads only."""
    return transfer_stats(session, days)


def _get(session: Session, job_id: int) -> TransferJob:
    job = session.get(TransferJob, job_id)
    if job is None:
        raise HTTPException(404, f"no job {job_id}")
    return job


@router.post("/{job_id}/cancel", response_model=JobOut)
def cancel(job_id: int, request: Request, session: SessionDep, cfg: SettingsDep) -> JobOut:
    job = _get(session, job_id)
    before = _out(job, cfg)
    try:
        jobq.cancel(session, job)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    wake(request)  # the agent clears a cancelled download's staging folder
    if inspect(job).was_deleted:
        # An import that took the registry entry it wrote with it (jobq.drop_import_entry):
        # its record is gone, so the answer is the job as it ended.
        return before.model_copy(update={"state": job.state.value, "detail": job.detail,
                                         "waits_for": None})
    return _out(job, cfg)


@router.post("/{job_id}/approve", response_model=JobOut)
def approve(job_id: int, request: Request, session: SessionDep, cfg: SettingsDep,
            src: Annotated[Source, Depends(deps.hf_source)]) -> JobOut:
    """Approve a job an automation rule proposed. Dismiss one with /cancel. A proposed update
    (rule `update`) reads the variant at its commit from the source and moves the alias, as
    a click on Update does; the job then downloads the new artifact, or adds the files its
    entry lacked at its own commit."""
    job = _get(session, job_id)
    if job.rule == UPDATE and job.op in (jobq.DOWNLOAD, jobq.REPAIR) \
            and job.state.value == "proposed":
        from modelharbor.api.sources import reading_source
        from modelharbor.tiers import apply_update as au

        try:
            with reading_source():
                au.approve(session, src, job)
        except au.UpdateError as e:
            raise HTTPException(e.status, e.detail) from e
        wake(request)
        return _out(job, cfg)
    requested = job.op == jobq.DOWNLOAD and job.rule == jobq.DOWNLOAD_REQUEST
    try:
        jobq.approve(session, job, cfg.policy.idle_days)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    if requested:   # approving it is the Download click, which brings the draft and the codec
        drafts.add(session, src, job.artifact, job.tier)
        codecs.add(session, src, job.artifact, job.tier)
    wake(request)
    return _out(job, cfg)


@router.post("/{job_id}/retry", response_model=JobOut)
def retry(job_id: int, request: Request, session: SessionDep, cfg: SettingsDep) -> JobOut:
    job = _get(session, job_id)
    try:
        jobq.retry(session, job, cfg.policy.idle_days)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    wake(request)
    return _out(job, cfg)

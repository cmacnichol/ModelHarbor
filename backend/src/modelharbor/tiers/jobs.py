"""Transfer jobs: turn tier assignments into queued file actions for agents.

Assigning an artifact to a tier is the user's approval for moving that artifact, so the
actions the assignment rules produce are queued without a further step. Everything else the
policy engine proposes (idle, pressure, protected) still waits for manual approval.

Nothing here touches a file. Agents run the jobs (see modelharbor.agent).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.tiers.policy import Action, Blocked, Proposal, Trigger, evaluate
from modelharbor.tiers.state import artifact_views, tier_specs


@dataclass
class Reconciled:
    queued: list[TransferJob] = field(default_factory=list)
    cancelled: list[TransferJob] = field(default_factory=list)
    waiting: list[Blocked] = field(default_factory=list)  # guarded for now; retried later
    warnings: list[str] = field(default_factory=list)


Key = tuple[str, int, int]  # (op, artifact id, tier id)


def assignment_proposal(session: Session, idle_days: int = 14) -> Proposal | None:
    """What the current tier assignments ask for, or None when no tier serves."""
    specs = tier_specs(session)
    if not any(t.role == "serving" for t in specs):
        return None
    return evaluate(specs, artifact_views(session), Trigger("assignment"), idle_days=idle_days)


def _ids(session: Session) -> tuple[dict[str, int], dict[str, int]]:
    arts = {a.label: a.id for a in session.scalars(select(Artifact))}
    tiers = {t.name: t.id for t in session.scalars(select(Tier))}
    return arts, tiers


def _key(action: Action | Blocked, arts: dict[str, int], tiers: dict[str, int]) -> Key:
    return (action.op, arts[action.alias], tiers[action.tier])


def wanted(session: Session, idle_days: int = 14) -> tuple[dict[Key, Action], Proposal | None]:
    """Actions the assignments call for right now, keyed for matching against jobs."""
    proposal = assignment_proposal(session, idle_days)
    if proposal is None:
        return {}, None
    arts, tiers = _ids(session)
    return {_key(a, arts, tiers): a for a in proposal.actions}, proposal


def reconcile(session: Session, idle_days: int = 14) -> Reconciled:
    """Queue a job for each wanted action that has none, and cancel queued jobs that are
    no longer wanted (the assignment changed, or a guard now blocks the action)."""
    out = Reconciled()
    actions, proposal = wanted(session, idle_days)
    if proposal is None:
        out.warnings.append("no serving tier: assignments are not carried out")
        return out
    out.waiting, out.warnings = proposal.blocked, proposal.warnings
    _, tiers = _ids(session)

    jobs = session.scalars(select(TransferJob).order_by(TransferJob.id)).all()
    latest: dict[Key, TransferJob] = {(j.op, j.artifact_id, j.tier_id): j for j in jobs}
    for job in jobs:
        key = (job.op, job.artifact_id, job.tier_id)
        if job.state == JobState.queued and key not in actions:
            job.state, job.finished = JobState.cancelled, utcnow()
            job.detail = "no longer needed, or blocked by a guard"
            out.cancelled.append(job)

    for key, action in actions.items():
        last = latest.get(key)
        if last is not None and last.state in OPEN_JOB_STATES:
            continue
        if last is not None and last.state == JobState.failed:
            continue  # a failed job is retried by the user, not in a loop
        job = TransferJob(
            op=action.op, artifact_id=key[1], tier_id=key[2],
            source_tier_id=tiers.get(action.source_tier) if action.source_tier else None,
            rule=action.rule, reason=action.reason, bytes_total=action.bytes,
        )
        session.add(job)
        out.queued.append(job)
    session.commit()
    return out


def list_jobs(session: Session, limit: int = 50) -> list[TransferJob]:
    return list(session.scalars(
        select(TransferJob)
        .options(selectinload(TransferJob.artifact), selectinload(TransferJob.tier),
                 selectinload(TransferJob.source_tier))
        .order_by(TransferJob.id.desc()).limit(limit)
    ))


def cancel(session: Session, job: TransferJob) -> None:
    if job.state != JobState.queued:
        raise ValueError(f"a {job.state.value} job cannot be cancelled")
    job.state, job.finished, job.detail = JobState.cancelled, utcnow(), "cancelled by the user"
    session.commit()


def retry(session: Session, job: TransferJob) -> None:
    if job.state != JobState.failed:
        raise ValueError(f"a {job.state.value} job cannot be retried")
    job.state, job.detail, job.finished, job.bytes_done = JobState.queued, None, None, 0
    session.commit()


def fail_interrupted(session: Session) -> int:
    """Jobs left running by a stopped service did not finish; mark them failed."""
    stuck = session.scalars(select(TransferJob).where(TransferJob.state == JobState.running)).all()
    for job in stuck:
        job.state, job.finished = JobState.failed, utcnow()
        job.detail = "interrupted: the service stopped while this job was running"
    session.commit()
    return len(stuck)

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
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import GB
from modelharbor.tiers.policy import OCCUPYING, Action, Blocked, Proposal, Trigger, evaluate
from modelharbor.tiers.state import artifact_views, tier_specs


@dataclass
class Reconciled:
    queued: list[TransferJob] = field(default_factory=list)
    cancelled: list[TransferJob] = field(default_factory=list)
    waiting: list[Blocked] = field(default_factory=list)  # guarded for now; retried later
    warnings: list[str] = field(default_factory=list)


Key = tuple[str, int, int]  # (op, artifact id, tier id)

# A download is approved by the user's click on Download, not by an assignment, so the
# assignment rules neither queue nor cancel it.
DOWNLOAD = "download"


def free_bytes(session: Session, tier: Tier, excluding: int | None = None) -> int | None:
    """Room left on a tier under its high-water mark, by catalog arithmetic (the same limit
    promotion uses). None when the tier has no budget. `excluding` leaves one artifact's own
    copy out of the count."""
    if tier.budget_gb is None:
        return None
    used = sum(
        c.artifact.total_bytes or 0
        for c in session.scalars(select(Copy).where(Copy.tier_id == tier.id))
        if c.state.value in OCCUPYING and c.artifact_id != excluding
    )
    return int(tier.budget_gb * GB * tier.high_water) - used


def replaced_copies(session: Session, artifact: Artifact, tier: Tier) -> list[Copy]:
    """Copies on `tier` of older revisions of the artifact's alias. They share its folder
    (the layout has no revision), so a new copy there replaces them in place."""
    return list(session.scalars(
        select(Copy).join(Artifact, Copy.artifact_id == Artifact.id).where(
            Copy.tier_id == tier.id, Artifact.alias == artifact.alias,
            Artifact.repo == artifact.repo, Artifact.id != artifact.id,
            Artifact.superseded_by_id.is_not(None))
    ))


def download_blocked(session: Session, job: TransferJob) -> str | None:
    """Why a queued download must wait, or None when it may start."""
    from modelharbor.tiers.state import in_use_ids

    busy = in_use_ids(session)
    if any(c.artifact_id in busy for c in replaced_copies(session, job.artifact, job.tier)):
        return (f"waiting: the older revision on {job.tier.name} is in use, and this "
                "download replaces it in place")
    free = free_bytes(session, job.tier, excluding=job.artifact_id)
    if free is not None and job.bytes_total > free:
        return (f"waiting: {job.tier.name} has {max(free, 0) / GB:.1f} GB free under its "
                f"budget and this needs {job.bytes_total / GB:.1f} GB")
    return None


def _copy_row(session: Session, job: TransferJob) -> Copy | None:
    return session.scalars(select(Copy).where(Copy.artifact_id == job.artifact_id,
                                              Copy.tier_id == job.tier_id)).first()


def _mark_transferring(session: Session, artifact: Artifact, tier: Tier,
                       row: Copy | None) -> None:
    from modelharbor.agent.local import copy_dir  # the one layout rule lives with the agent

    path = str(copy_dir(tier, artifact))
    if row is None:
        session.add(Copy(artifact=artifact, tier=tier, path=path,
                         state=CopyState.transferring))
    else:
        row.state, row.path = CopyState.transferring, path


def queue_download(session: Session, artifact: Artifact, tier: Tier,
                   row: Copy | None) -> TransferJob:
    """Queue a download of `artifact` to `tier` and mark its copy there as transferring.
    The caller has checked that no download is open and no verified copy exists."""
    _mark_transferring(session, artifact, tier, row)
    job = TransferJob(op=DOWNLOAD, artifact=artifact, tier=tier, rule="download",
                      reason="Download requested in the model browser",
                      bytes_total=artifact.total_bytes or 0)
    session.add(job)
    session.flush()
    return job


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
        if job.op != DOWNLOAD and job.state == JobState.queued and key not in actions:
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
    """Cancel a queued job. A download may also be cancelled while running (its agent stops
    at the next file and cleans up) or after it failed (which gives up its partial copy)."""
    allowed = ((JobState.queued, JobState.running, JobState.failed) if job.op == DOWNLOAD
               else (JobState.queued,))
    if job.state not in allowed:
        raise ValueError(f"a {job.state.value} job cannot be cancelled")
    if job.op == DOWNLOAD and job.state != JobState.running:
        # Only the record goes here. Staged files are deleted by the agent, never a request.
        row = _copy_row(session, job)
        if row is not None and row.state != CopyState.verified:
            session.delete(row)
    job.state, job.finished, job.detail = JobState.cancelled, utcnow(), "cancelled by the user"
    session.commit()


def retry(session: Session, job: TransferJob) -> None:
    if job.state != JobState.failed:
        raise ValueError(f"a {job.state.value} job cannot be retried")
    if job.op == DOWNLOAD:
        row = _copy_row(session, job)
        if row is not None and row.state == CopyState.verified:
            raise ValueError(f"{job.tier.name} already has a verified copy")
        _mark_transferring(session, job.artifact, job.tier, row)
    job.state, job.detail, job.finished, job.bytes_done = JobState.queued, None, None, 0
    session.commit()


def fail_interrupted(session: Session) -> int:
    """Jobs left running by a stopped service did not finish; mark them failed."""
    stuck = session.scalars(select(TransferJob).where(TransferJob.state == JobState.running)).all()
    for job in stuck:
        job.state, job.finished = JobState.failed, utcnow()
        job.detail = "interrupted: the service stopped while this job was running"
        if job.op == DOWNLOAD:
            row = _copy_row(session, job)
            if row is not None and row.state == CopyState.transferring:
                row.state = CopyState.partial
    session.commit()
    return len(stuck)

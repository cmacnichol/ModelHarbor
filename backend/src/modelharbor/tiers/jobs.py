"""Transfer jobs: turn tier assignments into queued file actions for agents.

Assigning an artifact to a tier is the user's approval for moving that artifact, so the
actions the assignment rules produce are queued without a further step. Everything else the
policy engine proposes (idle, pressure, protected) still waits for manual approval.

Nothing here touches a file. Agents run the jobs (see modelharbor.agent).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    JobState,
    Tier,
    TransferJob,
    UsageEvent,
    utcnow,
)
from modelharbor.config import GB
from modelharbor.tiers import automation as auto
from modelharbor.tiers import moves
from modelharbor.tiers.paths import native_relative
from modelharbor.tiers.policy import OCCUPYING, Action, Blocked, Proposal, Trigger, evaluate
from modelharbor.tiers.state import artifact_views, tier_specs


@dataclass
class Reconciled:
    queued: list[TransferJob] = field(default_factory=list)
    proposed: list[TransferJob] = field(default_factory=list)  # wait for the user's approval
    cancelled: list[TransferJob] = field(default_factory=list)
    waiting: list[Blocked] = field(default_factory=list)  # guarded for now; retried later
    warnings: list[str] = field(default_factory=list)


Key = tuple[str, int, int]  # (op, artifact id, tier id)

# A download is approved by the user's click on Download, not by an assignment, so the
# assignment rules neither queue nor cancel it.
DOWNLOAD = "download"
# An import is approved by the user's click on Import: an agent hashes a found model's files
# where they are, then moves them into the library layout on the same tier.
IMPORT = "import"
USER_OPS = (DOWNLOAD, IMPORT)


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


def blocked(session: Session, job: TransferJob) -> str | None:
    """Why a queued download or copy must wait, or None when it may start."""
    from modelharbor.tiers.state import in_use_ids

    busy = in_use_ids(session)
    if any(c.artifact_id in busy for c in replaced_copies(session, job.artifact, job.tier)):
        return (f"waiting: the older revision on {job.tier.name} is in use, and this "
                f"{job.op} replaces it in place")
    if job.op != DOWNLOAD:
        # A copy that needed room waits for the removals that make it.
        making_room = session.scalar(select(func.count()).select_from(TransferJob).where(
            TransferJob.op == "remove", TransferJob.tier_id == job.tier_id,
            TransferJob.artifact_id != job.artifact_id,
            TransferJob.state.in_(OPEN_JOB_STATES)))
        return f"waiting: making room on {job.tier.name}" if making_room else None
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


def demand_aliases(session: Session, settings: auto.Automation,
                   now: dt.datetime | None = None) -> tuple[str, ...]:
    """Automatic artifacts used often enough lately to be wanted on the serving tier."""
    since = (now or utcnow()) - dt.timedelta(days=settings.demand_days)
    counts = session.execute(
        select(UsageEvent.artifact_id, func.count()).where(UsageEvent.at >= since)
        .group_by(UsageEvent.artifact_id)
    ).all()
    wanted_ids = {i for i, n in counts if n >= settings.demand_uses}
    if not wanted_ids:
        return ()
    arts = session.scalars(select(Artifact).where(
        Artifact.id.in_(wanted_ids), Artifact.superseded_by_id.is_(None),
        Artifact.assigned_tier_id.is_(None)))
    return tuple(sorted(a.label for a in arts))


def current_proposal(session: Session, idle_days: int = 14,
                     now: dt.datetime | None = None) -> Proposal | None:
    """Everything that should happen in the background right now: the tier assignments,
    approved move requests and the automation rules that are not off. None when no tier
    serves. `idle_days` is the config default, used until the user saves their own."""
    specs = tier_specs(session)
    if not any(t.role == "serving" for t in specs):
        return None
    settings = auto.load(session)
    rules = settings.enabled()
    trigger = Trigger(
        "automation",
        aliases=demand_aliases(session, settings, now) if "demand" in rules else (),
        rules=rules,
        moves=tuple(m for _, m in moves.approved_moves(session)),
        evict=settings.may_evict(),
    )
    return evaluate(specs, artifact_views(session), trigger, now=now,
                    idle_days=settings.idle_days or idle_days)


def _ids(session: Session) -> tuple[dict[str, int], dict[str, int]]:
    arts = {a.label: a.id for a in session.scalars(select(Artifact))}
    tiers = {t.name: t.id for t in session.scalars(select(Tier))}
    return arts, tiers


def _key(action: Action | Blocked, arts: dict[str, int], tiers: dict[str, int]) -> Key:
    return (action.op, arts[action.alias], tiers[action.tier])


def wanted(session: Session, idle_days: int = 14) -> tuple[dict[Key, Action], Proposal | None]:
    """Actions wanted right now, keyed for matching against jobs. Whether each may run
    without the user is a separate question (Automation.decide)."""
    proposal = current_proposal(session, idle_days)
    if proposal is None:
        return {}, None
    arts, tiers = _ids(session)
    return {_key(a, arts, tiers): a for a in proposal.actions}, proposal


def _snoozed(last: TransferJob | None, settings: auto.Automation, rule: str) -> bool:
    """The user dismissed or cancelled this rule's last job recently: leave it alone."""
    if last is None or rule in auto.APPROVED_RULES or last.state != JobState.cancelled:
        return False
    if not (last.detail or "").endswith("by the user") or last.finished is None:
        return False
    return utcnow() - last.finished < dt.timedelta(days=settings.dismiss_days)


def reconcile(session: Session, idle_days: int = 14) -> Reconciled:
    """Bring the job list in line with what is wanted: propose or queue a job for each
    wanted action that has none, and withdraw proposed and queued jobs nobody wants any
    more (the assignment changed, a rule was switched off, or a guard now blocks them)."""
    out = Reconciled()
    moves.settle(session)
    session.flush()
    actions, proposal = wanted(session, idle_days)
    if proposal is None:
        out.warnings.append("no serving tier: nothing is moved")
        session.commit()
        return out
    out.waiting, out.warnings = proposal.blocked, proposal.warnings
    settings = auto.load(session)
    _, tiers = _ids(session)

    arts, _ = _ids(session)
    jobs = session.scalars(select(TransferJob).order_by(TransferJob.id)).all()
    latest: dict[Key, TransferJob] = {(j.op, j.artifact_id, j.tier_id): j for j in jobs}

    def decide(action: Action) -> str:
        """queue, propose or hold. A removal that only makes room for a promotion follows
        that promotion's job: it is not approved before the promotion is."""
        if action.enables is None:
            return settings.decide(action.rule)
        parent = latest.get(("copy", arts.get(action.enables), tiers.get(action.tier)))
        if parent is None:
            return "hold"
        if parent.state in OPEN_JOB_STATES:
            return "queue"
        return "propose" if parent.state == JobState.proposed else "hold"

    for job in jobs:
        if job.op in USER_OPS or job.state not in (JobState.queued, JobState.proposed):
            continue
        action = actions.get((job.op, job.artifact_id, job.tier_id))
        decision = decide(action) if action is not None else None
        if action is None or (action.enables is not None and decision == "hold"):
            job.state, job.finished = JobState.cancelled, utcnow()
            job.detail = ("no longer needed, or blocked by a guard" if action is None else
                          f"the promotion of {action.enables} it made room for is not going ahead")
            out.cancelled.append(job)
        elif job.state == JobState.proposed and decision == "queue":
            job.state = JobState.queued  # the rule is now automatic, or the promotion approved
            out.queued.append(job)

    # Promotions before the removals that make room for them, so those can follow them.
    for key, action in sorted(actions.items(), key=lambda kv: kv[1].enables is not None):
        last = latest.get(key)
        if last is not None and last.state in (*OPEN_JOB_STATES, JobState.proposed):
            continue
        if last is not None and last.state == JobState.failed:
            continue  # a failed job is retried by the user, not in a loop
        decision = decide(action)
        if decision == "hold" or _snoozed(last, settings, action.rule):
            continue
        job = TransferJob(
            op=action.op, artifact_id=key[1], tier_id=key[2],
            source_tier_id=tiers.get(action.source_tier) if action.source_tier else None,
            rule=action.rule, reason=action.reason, bytes_total=action.bytes,
            state=JobState.queued if decision == "queue" else JobState.proposed,
        )
        session.add(job)
        latest[key] = job
        (out.queued if decision == "queue" else out.proposed).append(job)
    session.commit()
    return out


def queue_import(session: Session, artifact: Artifact, tier: Tier, found: FoundModel,
                 row: Copy | None) -> TransferJob:
    """Queue the import of a found model as a copy of `artifact` on the tier it is on. The
    caller has checked that the artifact has no verified copy there."""
    _mark_transferring(session, artifact, tier, row)
    found.state, found.artifact = FoundState.importing.value, artifact
    where = native_relative(tier.root, found.path) or "the tier folder"
    job = TransferJob(op=IMPORT, artifact=artifact, tier=tier, rule="import",
                      reason=f"Import of the files found in {where}",
                      bytes_total=sum(f.size for f in artifact.files))
    session.add(job)
    session.flush()
    return job


def importing(session: Session, job: TransferJob) -> FoundModel | None:
    """The found model an import job is working on."""
    return session.scalars(select(FoundModel).where(
        FoundModel.artifact_id == job.artifact_id, FoundModel.tier_id == job.tier_id,
        FoundModel.state == FoundState.importing.value)).first()


def release_import(session: Session, job: TransferJob) -> None:
    """An import did not finish: nothing was moved, so no copy exists and the found model
    waits for the user again."""
    row = _copy_row(session, job)
    if row is not None and row.state != CopyState.verified:
        session.delete(row)
    found = importing(session, job)
    if found is not None:
        found.state = FoundState.new.value


def approve(session: Session, job: TransferJob) -> None:
    """The user approves a proposed job; an agent may now run it."""
    if job.state != JobState.proposed:
        raise ValueError(f"a {job.state.value} job cannot be approved")
    job.state, job.detail = JobState.queued, None
    session.commit()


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
    allowed = {DOWNLOAD: (JobState.queued, JobState.running, JobState.failed),
               IMPORT: (JobState.queued, JobState.running)}.get(
                   job.op, (JobState.queued, JobState.proposed))
    if job.state not in allowed:
        raise ValueError(f"a {job.state.value} job cannot be cancelled")
    dismissed = job.state == JobState.proposed
    if job.op == DOWNLOAD and job.state != JobState.running:
        # Only the record goes here. Staged files are deleted by the agent, never a request.
        row = _copy_row(session, job)
        if row is not None and row.state != CopyState.verified:
            session.delete(row)
    if job.op == IMPORT and job.state != JobState.running:
        release_import(session, job)
    job.state, job.finished = JobState.cancelled, utcnow()
    job.detail = "dismissed by the user" if dismissed else "cancelled by the user"
    session.commit()


def retry(session: Session, job: TransferJob) -> None:
    if job.state != JobState.failed:
        raise ValueError(f"a {job.state.value} job cannot be retried")
    if job.op == IMPORT:
        raise ValueError("a failed import is started again from the found models list")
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
        if job.op == IMPORT:
            release_import(session, job)
            continue
        row = _copy_row(session, job)
        if row is not None and row.state == CopyState.transferring:
            if job.op == DOWNLOAD:
                row.state = CopyState.partial  # staging is kept, so a retry resumes
            else:
                session.delete(row)  # nothing was renamed into place: no copy exists
    session.commit()
    return len(stuck)

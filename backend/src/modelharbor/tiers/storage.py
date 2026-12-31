"""A tier whose storage was replaced or emptied (issue 459; docs/tiering.md, "Storage that was
replaced"): its copies are marked missing, so that the rules put the models back.

Only the user starts it. Nothing here touches a file. `plan` is the preview: it writes
nothing, and works out the next worker pass as `jobs.reconcile` would run it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from dataclasses import dataclass, field, replace

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Copy,
    CopyState,
    JobState,
    Scan,
    ScanState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.tiers import automation as auto
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.automatic import Caused, next_pass
from modelharbor.tiers.policy import UPDATE, ArtifactView
from modelharbor.tiers.store import TierError

ENDED = "the storage of the tier was replaced"


@dataclass
class Lost:
    """One copy that is marked missing."""

    copy: Copy
    state: str                    # as it was before
    others: list[str]             # tiers with a verified copy of it, hottest first
    back: Caused | None = None    # the copy or download that brings it back, if a rule makes one
    waits: str | None = None      # why a rule that wants it back cannot have it now


@dataclass
class Plan:
    tier: Tier
    refusals: list[str] = field(default_factory=list)
    copies: list[Lost] = field(default_factory=list)      # those with no other copy first
    ended: list[TransferJob] = field(default_factory=list)
    ended_text: list[str] = field(default_factory=list)   # what they were
    # Names what the user was shown: a confirmation of another plan is refused.
    token: str = ""

    @property
    def bytes_back(self) -> int:
        """What is copied back with no further approval."""
        return sum(x.back.action.bytes for x in self.copies
                   if x.back is not None and x.back.start == "now" and x.back.action.op == "copy")


def as_lost(view: ArtifactView, tier: str, labels: Collection[str]) -> ArtifactView:
    """The view of an artifact once the copies on `tier` of those in `labels` are missing."""
    def off(values: dict) -> dict:
        return {t: v for t, v in values.items() if t != tier}

    # No older revision's file is left there either, to replace or to keep.
    view = replace(view, older_on=[t for t in view.older_on if t != tier], kept=off(view.kept))
    if view.alias not in labels:
        return view
    return replace(view, copies=view.copies | {tier: "missing"},
                   extras=off(view.extras), lacks=off(view.lacks))


def _refusals(session: Session, tier: Tier) -> list[str]:
    out = [f"job {j.id} ({j.op} of {j.artifact.label}) is {j.state.value} on {tier.name}: wait "
           "for it to end, or cancel it"
           for j in session.scalars(select(TransferJob).where(
               or_(TransferJob.tier_id == tier.id, TransferJob.source_tier_id == tier.id),
               TransferJob.state.in_(CLAIMED_JOB_STATES)).order_by(TransferJob.id))]
    if session.scalars(select(Scan.id).where(
            Scan.tier_id == tier.id, Scan.state == ScanState.running.value)).first() is not None:
        out.append(f"a scan of {tier.name} is running: wait for it to end, or cancel it")
    return out


def _ends(job: TransferJob) -> bool:
    """Whether a job on the tier works on files that are gone, or a failed one would keep the
    rules from making the copy again (they leave it to the user's Retry)."""
    if job.rule == UPDATE:   # the update of a model, not work on this copy
        return False
    if job.op == jobq.IMPORT:
        return job.state == JobState.queued
    if job.op == "copy":
        return job.state == JobState.failed
    return job.op in ("remove", jobq.TRIM, jobq.REPAIR) and job.state in (
        JobState.queued, JobState.proposed, JobState.failed)


def plan(session: Session, tier: Tier, idle_days: int = 14) -> Plan:
    """What confirming would do now, or why it is refused."""
    with session.no_autoflush:
        p = Plan(tier, _refusals(session, tier))
        jobs = session.scalars(select(TransferJob).order_by(TransferJob.id).options(
            selectinload(TransferJob.artifact), selectinload(TransferJob.tier))).all()
        newest = {(j.op, j.artifact_id, j.tier_id): j for j in jobs}
        p.ended = [j for j in newest.values() if j.tier_id == tier.id and _ends(j)]
        # A queued job of the same kind before the newest one, should there be any.
        p.ended += [j for j in jobs if j.tier_id == tier.id and j not in p.ended
                    and j.state in (JobState.queued, JobState.proposed) and _ends(j)]
        # A queued download still brings its files, and an import's record goes with its job.
        coming = {j.artifact_id for j in jobs if j.tier_id == tier.id
                  and j.op in jobq.USER_OPS and j.state == JobState.queued}
        for copy in session.scalars(select(Copy).where(
                Copy.tier_id == tier.id, Copy.state != CopyState.missing).order_by(Copy.id)):
            if copy.state == CopyState.transferring and copy.artifact_id in coming:
                continue
            others = sorted((c.tier for c in copy.artifact.copies if c.tier_id != tier.id
                             and c.state == CopyState.verified and not c.path_mismatch),
                            key=lambda t: t.level)
            p.copies.append(Lost(copy, copy.state.value, [t.name for t in others]))
        p.copies.sort(key=lambda x: (bool(x.others) or x.copy.artifact.removed,
                                     x.copy.artifact.label))
        p.ended_text = [f"{j.state.value} {j.op} of {j.artifact.label}" for j in p.ended]
        seen = [f"{x.copy.id}:{x.state}:{','.join(x.others)}" for x in p.copies]
        seen += [f"job {j.id}:{j.state.value}" for j in p.ended]
        p.token = hashlib.sha256("\n".join([str(tier.id), *seen]).encode()).hexdigest()
        _next(session, p, jobs, idle_days)
    return p


def _next(session: Session, p: Plan, jobs: list[TransferJob], idle_days: int) -> None:
    """What the next worker pass brings back of the lost copies."""
    propose = jobq.proposer(session, idle_days)
    if propose is None:
        return   # no serving tier: nothing is moved
    name = p.tier.name
    lost = {x.copy.artifact.label for x in p.copies}
    proposal = propose((), lambda v: as_lost(v, name, lost))
    caused = next_pass(jobs, proposal, auto.load(session), *jobq.ids(session),
                       ended={j.id for j in p.ended}).caused
    for x in p.copies:
        x.back = next((c for op in ("copy", jobq.DOWNLOAD)
                       if (c := caused.get((op, x.copy.artifact_id, p.tier.id)))), None)
        if x.back is None:
            x.waits = next((b.reason for b in proposal.blocked if b.op == "copy"
                            and b.tier == name and b.alias == x.copy.artifact.label), None)


def _lock(session: Session, tier: Tier) -> None:
    """Keep agents from claiming work on the tier until this is committed. SQLite ignores FOR
    UPDATE, so a write that changes nothing takes its lock. A claim that waited reads the
    copies as they are after it (dispatch.describe)."""
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Tier).where(False).values(name=Tier.name))
    session.scalars(select(Tier).where(Tier.id == tier.id).with_for_update()
                    .execution_options(populate_existing=True)).all()
    session.scalars(select(TransferJob).where(
        or_(TransferJob.tier_id == tier.id, TransferJob.source_tier_id == tier.id),
        TransferJob.state.in_((JobState.queued, *CLAIMED_JOB_STATES)))
        .order_by(TransferJob.id).with_for_update()
        .execution_options(populate_existing=True)).all()
    session.scalars(select(Scan).where(Scan.tier_id == tier.id).with_for_update()
                    .execution_options(populate_existing=True)).all()
    session.scalars(select(Copy).order_by(Copy.id)
                    .execution_options(populate_existing=True)).all()


def replaced(session: Session, tier: Tier, token: str, idle_days: int = 14) -> Plan:
    """The user confirmed that the tier's storage was replaced or emptied: mark its copies
    missing. Every assignment stays, and so do the marker's id and the record that it was
    written, so no agent works in a folder that does not hold it. The caller commits and
    reconciles. Raises TierError when refused, or when `token` names another plan."""
    _lock(session, tier)
    p = plan(session, tier, idle_days)
    if p.refusals:
        raise TierError("; ".join(p.refusals), conflict=True)
    if not p.copies and not p.ended:
        return p
    if token != p.token:
        raise TierError(f"what is on {tier.name} changed since it was shown: look again and "
                        "confirm", conflict=True)
    # A result of an agent that went silent is about the storage that is gone.
    session.execute(
        update(TransferJob)
        .where(TransferJob.tier_id == tier.id, TransferJob.claim_id.is_not(None),
               TransferJob.state.in_((JobState.queued, JobState.failed, JobState.cancelled)))
        .values(claim_id=None).execution_options(synchronize_session="fetch"))
    for x in p.copies:
        row = x.copy
        row.state, row.bytes = CopyState.missing, None
        # `verified_at` stays: it says there was a copy (catalog/serving.listed). A path outside
        # the tier's folder goes, since it would hold up the job that brings the copy back.
        row.path, row.path_mismatch = row.artifact.library_folder, None
        row.missing_files = row.extra_files = row.views = row.discovery_id = None
    tier.views_claim = tier.views_until = None   # a report of the views there is refused
    # Never written by what is known: then the local agent would write it by itself, in an
    # empty folder that may be one where nothing is mounted.
    tier.marker_written = tier.marker_written or utcnow()
    session.flush()
    for job in p.ended:
        if job.op == jobq.IMPORT:
            jobq.release_import(session, job, ENDED)
        job.state, job.finished, job.detail = JobState.cancelled, utcnow(), ENDED
        jobq.drop_import_entry(session, job)
    session.flush()
    return p

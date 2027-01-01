"""Applying an update (docs/tiering.md, "Updates", "Applying an update"; rule 11).

An update is applied by the user's click on Update (`POST /api/catalog/artifacts/<id>/update`),
by the user approving the update rule's proposal, or by the update rule set to automatic.
Each does the same: read the variant at the commit the update check found, supersede the
artifact there as a Download of that commit would (`registry.resolve_entry`), approve the
update's copies (`update_approved`, rule 12) and its archive copy (rule 9), and queue the
download to the landing tier. Metadata calls only; an agent fetches the files.

A proposed update is a `download` job with rule `update` on the current artifact, recording
the commit (`TransferJob.revision`). It moves no alias until the user approves it; approving
it re-points the job to the new artifact and queues it. Dismissed, it keeps that commit quiet
for `dismiss_days`; failed, that commit is not raised again while its job exists.

Set to automatic, the rule still only proposes the update of an embedding model, and of a
model whose type the source could not settle (`asks_first`), with a warning that indexes may
have to be rebuilt (`_proposal_reason`). An empty type is read from the source before the
rule decides.

Files missing from the entry at its own commit (`updates.missing_at_commit`) go the same way:
the click, the approval and the rule in each mode. Nothing is superseded then; the lock is
completed and jobs add those files to every copy (tiers/missing_files.py). Being held does not
matter, since the commit stays. Its proposal is a `repair` job.

Either way only the entry's own separate model files are followed (`updates.own_files`): another
one the source has in the variant is never fetched here. Only a Download adds it.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog import limits, updates
from modelharbor.catalog.artifact_type import SourceType, asks_first
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    JobState,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.catalog.registry import (
    EntryError,
    check_held,
    check_source,
    resolve_entry,
    variant_entries,
)
from modelharbor.sources.base import (
    ModelDetail,
    Source,
    SourceError,
    SourceRateLimited,
    VariantInfo,
    no_waiting,
)
from modelharbor.tiers import automation as auto
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import missing_files
from modelharbor.tiers.policy import UPDATE
from modelharbor.tiers.store import default_tier, list_tiers

log = logging.getLogger("modelharbor.updates")

# Update states that can be applied: `available`, and `retired` (only by a click, which
# downloads to the archive tier).
APPLICABLE = ("available", "retired")

# What the proposed update of an embedding model warns of. ModelHarbor tracks no indexes.
REBUILD = ("indexes built with the older revision may have to be rebuilt, even when the "
           "vector size is the same")
REBUILD_FILES = ("the added files can change how text is split into tokens, so indexes built "
                 "without them may have to be rebuilt")


class UpdateError(Exception):
    """The update cannot be applied now. `status` is the HTTP status that fits; `detail` the
    error detail (the message, or a held entry's payload)."""

    def __init__(self, status: int, detail: Any):
        super().__init__(detail if isinstance(detail, str) else detail.get("message", ""))
        self.status, self.detail = status, detail


class NothingToApply(UpdateError):
    """The source, read again, has no change of the entry's own files: the recorded update is
    from before only those counted, or a file went away meanwhile (`gone`). The rule corrects
    the record, so that it does not read the source for it on every pass."""

    def __init__(self, art: Artifact, others: list[dict],
                 gone: updates.FilesGone | None = None):
        super().__init__(409, str(gone) if gone else
                         f"{art.label} has no update to apply: none of its own files changed "
                         "on the source. Check for updates again")
        self.others, self.gone = others, gone

    def record(self, art: Artifact) -> None:
        now = art.update_checked_at or utcnow()
        if self.gone is not None:
            updates.record_gone(art, self.gone, now)
        else:
            updates.record_current(art, art.update_revision, now, self.others)


def _own(art: Artifact, v: VariantInfo, detail: ModelDetail) -> tuple[VariantInfo, list[dict]]:
    """The variant as the entry has it: its own projector and its own model files, never
    others in their place. With the model files it leaves out."""
    try:
        return updates.own_files(art, updates.own_projectors(art, v), detail)
    except updates.ProjectorGone as e:
        raise UpdateError(409, str(e)) from e
    except updates.FilesGone as e:
        raise NothingToApply(art, e.others, e) from e


class AsksFirst(Exception):
    """The update rule may not apply this update: the source just read says that it is an
    embedding model, or settles no type. `kind` is that read. Nothing is written."""

    def __init__(self, kind: SourceType):
        super().__init__("the update waits for the user's approval")
        self.kind = kind


def _short(commit: str | None) -> str:
    return (commit or "?")[:8]


def check(session: Session, art: Artifact) -> str:
    """The commit the artifact's recorded update goes to, or UpdateError: removed or
    superseded, held at its commit, or no update recorded."""
    if art.removed:
        raise UpdateError(409, f"{art.label} was removed from the library")
    if art.superseded:
        raise UpdateError(409, f"{art.label} is superseded: only the current artifact is "
                               "updated")
    commit = art.update_revision
    if art.held and commit and commit != art.revision:
        try:
            check_held(session, art, commit)
        except EntryError as e:   # the same payload a Download of that commit answers
            raise UpdateError(e.status, e.payload()) from e
    if art.update_state not in APPLICABLE or not commit or (
            commit == art.revision and not updates.missing_at_commit(art)):
        raise UpdateError(409, f"{art.label} has no update to apply: check for updates first")
    return commit


def landing_tier(session: Session, art: Artifact) -> Tier | None:
    """Where the update's download lands: the archive tier for a retired artifact; else the
    hottest ready tier holding a verified copy of the older revision; else the default
    download tier (the hottest ready tier, or the serving tier)."""
    tiers = list_tiers(session)
    if updates.retired(art):
        return art.assigned_tier
    held = {c.tier_id for c in art.copies if c.state == CopyState.verified}
    ready = next((t for t in tiers if t.role == TierRole.ready and t.id in held), None)
    return ready or default_tier(tiers)


def _open_download(session: Session, alias: str) -> TransferJob | None:
    """An open download of any revision of the alias: they share one folder per tier."""
    return session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == alias, TransferJob.op == jobq.DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()


def _may_apply(session: Session, art: Artifact) -> tuple[str, Tier]:
    """The commit the update goes to and the tier it lands on, or UpdateError."""
    commit = check(session, art)
    tier = landing_tier(session, art)
    if tier is None:
        raise UpdateError(422, "there is no tier to download to")
    busy = _open_download(session, art.alias)
    if busy is not None:
        raise UpdateError(409, f"{art.alias} is already downloading to {busy.tier.name}")
    return commit, tier


def apply(session: Session, source: Source, art: Artifact, reason: str,
          job: TransferJob | None = None, *,
          by_user: bool = False) -> tuple[Artifact, TransferJob]:
    """Apply the artifact's recorded update now: supersede it at the update's commit and
    queue the download. `by_user`: the user clicked Update or approved the proposal, so the
    front door may be asked to unload the older revision (tiers/release.py); without it, the
    update rule applies it, and AsksFirst is raised for a model it may only propose. With
    `job`, a proposed update of this artifact: it is re-pointed to the new artifact and
    queued. Flushes; the caller commits, or rolls back on UpdateError, AsksFirst or
    SourceError (raised before anything is written, but for an entry the source refuses).
    For files missing at the entry's own commit, `_complete` does it, on the same artifact."""
    if updates.missing_at_commit(art):
        return _complete(session, source, art, reason, job, by_user)
    commit, tier = _may_apply(session, art)
    detail = updates.repo_detail(source, art.repo, commit)
    v = updates.variant_for(art, detail.variants)
    if v is None:
        raise UpdateError(409, updates.no_variant(art, detail, _short(commit)))
    revision = v.revision or detail.revision or commit
    v, others = _own(art, v, detail)
    # An imported entry's include filter carries over: the update locks and downloads only
    # the files the artifact had selected, not every file of the variant.
    v = updates.filtered_variant(art, v)
    kind = SourceType(source, detail)
    kind.ask(art)
    # The last source read. They can take long, and what the user did meanwhile counts
    # (issue 349): the rows are read again and everything is checked once more.
    session.expire_all()
    now_at, tier = _may_apply(session, art)
    if (now_at != commit or not by_user and not _wanted(art)
            or job is not None and job.state != JobState.proposed):
        raise UpdateError(409, f"{art.label} changed while the source was read")
    if art.files and not updates.changed_files(art, v):
        raise NothingToApply(art, others)
    checked_at = art.update_checked_at
    if not by_user and asks_first(kind.of(art)):
        raise AsksFirst(kind)
    # The source may label the artifact's variant differently now (another variant took its
    # label): the entry is still found under the label it has, and takes the new one.
    label = v.quantization
    try:
        stored = v.model_copy(update={"quantization": art.quantization})
        new = resolve_entry(session, art.repo, stored, revision, detail.license, art.alias)
    except EntryError as e:
        raise UpdateError(e.status, e.payload()) from e
    if new.id == art.id or not new.files:
        raise UpdateError(409 if new.id == art.id else 422,
                          f"{art.label} is already at {_short(revision)}" if new.id == art.id
                          else "the source lists no files for this variant")
    _without_others(new, v)
    if not any(e.id != new.id and e.folder == new.folder
               for e in variant_entries(session, new.repo, new.format, label)):
        new.quantization = label   # else it keeps its own: the label is another entry's
    kind.record(new)
    session.flush()
    row = session.scalars(select(Copy).where(Copy.artifact_id == new.id,
                                             Copy.tier_id == tier.id)).first()
    if row is not None and row.state == CopyState.verified:
        raise UpdateError(409, f"{new.alias} already has a verified copy on {tier.name}")
    # The approval covers the copies that replace the older revision on every other tier
    # (rule 12) and, as a Download click, the archive copy once the download verifies
    # (rule 9). A retired artifact lands on the archive tier itself.
    new.update_approved = True
    new.updated_by_user = by_user or None
    archive = next((t for t in list_tiers(session) if t.role == TierRole.archive), None)
    if archive is not None and tier.id != archive.id:
        new.archive_approved = True
    # Current at its own commit, as the check that found it saw the source.
    new.update_state, new.update_revision, new.update_files = "current", revision, []
    new.update_error, new.update_checked_at = None, checked_at
    new.update_others = others or None
    if job is None:
        job = jobq.queue_download(session, new, tier, row, rule=UPDATE, reason=reason)
    else:
        jobq._mark_transferring(session, new, tier, row)
        job.artifact, job.tier, job.revision = new, tier, revision
        job.state, job.detail, job.finished = JobState.queued, None, None
        job.bytes_total = new.total_bytes or 0
        job.reason = limits.cut(reason, TransferJob.reason)
        session.flush()
    return new, job


def _without_others(new: Artifact, v: VariantInfo) -> None:
    """A commit the alias had before comes back with the lock it had then, which can list
    model files the entry no longer follows. With no copy of it left, they go."""
    wanted = {f.path for f in [*v.files, *v.dependencies]}
    extra = [f for f in new.files
             if f.path not in wanted and f.path.lower().endswith(".gguf")]
    if not extra or new.copies or not wanted <= {f.path for f in new.files}:
        return
    gone = {f.path for f in extra}
    new.include = [p for p in new.include or [] if p not in gone] or None
    if new.total_bytes is not None:
        new.total_bytes = max(0, new.total_bytes - sum(f.size or 0 for f in extra))
    for f in extra:
        new.files.remove(f)


def _may_complete(session: Session, art: Artifact) -> None:
    """UpdateError when the missing files cannot be added to the entry now."""
    check(session, art)
    if why := missing_files.wait(session, art):
        raise UpdateError(409, why)


def _complete(session: Session, source: Source, art: Artifact, reason: str,
              job: TransferJob | None, by_user: bool) -> tuple[Artifact, TransferJob]:
    """`apply` for files missing at the lock's own commit: read the variant there, add the
    files to the entry and queue the jobs that bring them to each copy. The artifact stays
    the same, and so do its commit and every file it had."""
    _may_complete(session, art)
    revision = art.revision
    detail = updates.repo_detail(source, art.repo, revision)
    v = updates.variant_for(art, detail.variants)
    if v is None:
        raise UpdateError(409, updates.no_variant(art, detail, _short(revision)))
    kind = SourceType(source, detail)
    kind.ask(art)
    session.expire_all()   # what the user did during the reads counts (issue 349)
    if (not updates.missing_at_commit(art) or art.revision != revision
            or not by_user and not _wanted(art)
            or job is not None and job.state != JobState.proposed):
        raise UpdateError(409, f"{art.label} changed while the source was read")
    _may_complete(session, art)
    if not by_user and asks_first(kind.of(art)):
        raise AsksFirst(kind)
    v, others = _own(art, v, detail)
    try:
        files = updates.files_to_add(art, v)
        check_source(art.repo, v, revision or "")
    except updates.LockDiffers as e:
        raise UpdateError(409, str(e)) from e
    except EntryError as e:
        raise UpdateError(e.status, e.payload()) from e
    if not files:
        raise NothingToApply(art, others)
    missing_files.complete(session, art, files)
    kind.record(art)
    session.flush()
    return art, missing_files.queue(session, art, reason, job)


def approve(session: Session, source: Source, job: TransferJob) -> Artifact:
    """The user approves a proposed update: apply it, and commit. Raises UpdateError or
    SourceError, having rolled back."""
    if job.state != JobState.proposed or job.rule != UPDATE:
        raise UpdateError(409, f"a {job.state.value} job cannot be approved")
    art = job.artifact
    if job.revision and art.update_revision != job.revision:
        raise UpdateError(409, f"{art.label}'s update to {_short(job.revision)} is no longer "
                               "the latest: check for updates again")
    try:
        new, _ = apply(session, source, art,
                       "Missing files approved by the user" if job.op == jobq.REPAIR else
                       f"Update to {_short(job.revision)} approved by the user", job,
                       by_user=True)
    except (UpdateError, SourceError):
        session.rollback()
        raise
    session.commit()
    return new


# ------------------------------------------------------------------ rule 11
def _wanted(art: Artifact) -> bool:
    """A current artifact the rule may update: an update available, not held, retired or
    removed; or files missing at its own commit, held or not."""
    return (updates.checkable(art) and art.update_state == "available"
            and not updates.retired(art) and bool(art.update_revision)
            and (updates.missing_at_commit(art)
                 or art.update_revision != art.revision and not art.held))


def _jobs_for(session: Session, art: Artifact, commit: str) -> list[TransferJob]:
    return list(session.scalars(select(TransferJob).where(
        TransferJob.artifact_id == art.id, TransferJob.rule == UPDATE,
        TransferJob.op == (jobq.REPAIR if commit == art.revision else jobq.DOWNLOAD),
        TransferJob.revision == commit).order_by(TransferJob.id)))


def _quiet(last: TransferJob, settings: auto.Automation, now: dt.datetime) -> bool:
    """The commit's last update job keeps it from being raised again: a failed one while
    it exists (the user retries it), a dismissed or cancelled one for `dismiss_days`."""
    if last.state == JobState.failed:
        return True
    if last.state != JobState.cancelled:
        return False
    if not (last.detail or "").endswith("by the user") or last.finished is None:
        return False
    return now - last.finished < dt.timedelta(days=settings.dismiss_days)


def _withdraw(job: TransferJob, why: str, now: dt.datetime) -> None:
    job.state, job.finished, job.detail = JobState.cancelled, now, why


def _proposal_reason(art: Artifact, commit: str, automatic: bool) -> str:
    """What a proposed update says, with the warning for an embedding model. `automatic`:
    the rule is, and an empty type is the reason it asks: the source did not settle it."""
    files = len(art.update_files or [])
    many, rebuild = "" if files == 1 else "s", REBUILD
    text = f"Update to {_short(commit)}: {files} file{many} changed on the source"
    if commit == art.revision:
        rebuild = REBUILD_FILES
        text = (f"Add {files} file{many} of the source this model lacks. Its commit and its "
                "other files stay")
    if art.model_type == "embedding":
        text += f". Embedding model: {rebuild}"
    elif automatic and art.model_type is None:
        text += (". The source did not settle the model type, so the update rule asks first. "
                 f"For an embedding model, {rebuild}")
    return limits.cut(text, TransferJob.reason)


def _propose(session: Session, art: Artifact, commit: str, pending: TransferJob | None,
             automatic: bool) -> TransferJob | None:
    """Leave the update as a proposal, and commit. One that already waits stays as it is but
    for its reason, which the model type or the rule's mode may have changed. Returns a new
    proposal only; none without a tier to download to."""
    reason = _proposal_reason(art, commit, automatic)
    if pending is not None:
        if pending.reason != reason:
            pending.reason = reason
            session.commit()
        return None
    repair = commit == art.revision
    tier = missing_files.first_tier(session, art) if repair else landing_tier(session, art)
    if tier is None:
        return None
    # How much is missing is read from the source when it is approved.
    job = TransferJob(op=jobq.REPAIR if repair else jobq.DOWNLOAD, artifact=art, tier=tier,
                      rule=UPDATE, revision=commit, state=JobState.proposed,
                      bytes_total=0 if repair else art.total_bytes or 0, reason=reason)
    session.add(job)
    session.commit()
    return job


def _record_type(session: Session, kind: SourceType | None, art: Artifact, commit: str,
                 pending: TransferJob | None) -> bool:
    """Record the type a source read gave (`kind`; None: it failed), and commit. The user may
    have acted during the read, so the rows are read again first: False, with nothing
    recorded, when the update or its proposal is not the rule's any more."""
    if kind is not None:
        kind.ask(art)   # a source read, if any is left: before the rows are read again
    session.refresh(art)
    if pending is not None:
        session.refresh(pending)
        if pending.state != JobState.proposed:
            return False
    if not _wanted(art) or art.update_revision != commit:
        return False
    if kind is not None:
        kind.record(art)
        session.commit()
    return True


def _read_type(session: Session, source: Source, art: Artifact, commit: str,
               pending: TransferJob | None) -> bool:
    """Ask the source for the type of an artifact without one, at the update's commit, and
    record it. It stays empty when the source cannot be read or settles nothing. Returns
    what `_record_type` does; raises SourceRateLimited, having recorded nothing."""
    session.commit()   # no transaction stays open while the source is read
    kind = None
    try:
        with no_waiting():
            kind = SourceType(source, updates.repo_detail(source, art.repo, commit))
    except SourceRateLimited:
        raise
    except SourceError as e:
        log.info("the model type of %s was not read: %s", art.label, e)
    return _record_type(session, kind, art, commit, pending)


def run(session: Session, source: Source, now: dt.datetime | None = None,
        clock: dt.datetime | None = None, read_source: bool = True) -> list[TransferJob]:
    """Rule 11 on a worker pass. For each current artifact with an update available (not
    held, retired or removed): automatic (inside the housekeeping window when one is set)
    applies it; propose leaves a proposed update job, and so does automatic for a model that
    `asks_first`, at any time. Proposed jobs nobody wants any more (the rule switched off,
    the update gone or moved on) are withdrawn. `clock` is the local time for the window
    (tests); `now` the UTC time. Commits. Returns the jobs it queued or proposed.

    With the rule on automatic, an empty model type is read from the source before anything
    is decided, once: a proposal that says the source did not settle it waits for the user,
    or for the update check to record a type.

    Applying, and that read, do not wait out a rate limit (issue 155). With `read_source`
    False (the source is resting after a 429) both wait for a later pass; proposals, which
    read nothing, are still made. A 429 rolls the application back, records nothing, and
    raises `SourceRateLimited` after committing what was done, so the worker rests the
    source and the update is decided or applied after the rest."""
    now = now or utcnow()
    settings = auto.load(session)
    mode = settings.update
    automatic = mode == "auto"
    for job in session.scalars(select(TransferJob).where(
            TransferJob.rule == UPDATE, TransferJob.state == JobState.proposed)):
        art = job.artifact
        if mode == "off" or not _wanted(art) or art.update_revision != job.revision:
            _withdraw(job, "no longer needed: the update rule is off or the update changed",
                      now)
    session.commit()
    if mode == "off":
        return []
    out: list[TransferJob] = []
    rows = session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.removed_at.is_(None),
        Artifact.update_state == "available").order_by(Artifact.id)).all()
    for art in rows:
        if not _wanted(art):
            continue
        commit = art.update_revision
        assert commit is not None
        mine = _jobs_for(session, art, commit)
        last = mine[-1] if mine else None
        pending = last if last is not None and last.state == JobState.proposed else None
        if pending is None and last is not None and (
                last.state in OPEN_JOB_STATES or _quiet(last, settings, now)):
            continue
        if _open_download(session, art.alias) is not None:
            continue   # another download of the alias is open: one at a time
        repair = updates.missing_at_commit(art)
        if repair and missing_files.wait(session, art) is not None:
            continue   # looked at again on a later pass
        if automatic and art.model_type is None and (
                pending is None
                or pending.reason != _proposal_reason(art, commit, automatic)):
            if not read_source:
                continue   # asked on a pass after the source's rest
            if not _read_type(session, source, art, commit, pending):
                continue
        decision = "propose" if automatic and asks_first(art.model_type) \
            else settings.decide(UPDATE, clock)
        if decision == "hold":
            continue
        if decision == "propose":
            proposed = _propose(session, art, commit, pending, automatic)
            if proposed is not None:
                out.append(proposed)
            continue
        if not read_source:
            continue   # applied on a pass after the source's rest
        try:
            with no_waiting():
                _, job = apply(session, source, art,
                               "Missing files: the update rule is automatic" if repair else
                               f"Update to {_short(commit)}: the update rule is automatic",
                               pending)
        except SourceRateLimited:
            session.rollback()
            raise
        except AsksFirst as e:   # the source gives another type now than the one recorded
            session.rollback()
            if _record_type(session, e.kind, art, commit, pending):
                proposed = _propose(session, art, commit, pending, automatic)
                if proposed is not None:
                    out.append(proposed)
            continue
        except (UpdateError, SourceError) as e:
            session.rollback()
            if isinstance(e, NothingToApply) and _wanted(art) \
                    and art.update_revision == commit:
                e.record(art)
                session.commit()
            log.warning("update of %s to %s not applied: %s", art.label, _short(commit), e)
            continue
        session.commit()
        out.append(job)
    return out

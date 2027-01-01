"""Files missing from an entry at its own commit (docs/tiering.md, "Files missing at the same
commit"; rule 14).

An older version could leave a file of the variant out of the lock, so no copy has it either.
Once the update check has found that, and nothing else is different, the entry is completed: the
files join the lock, and each verified copy records those it does not have yet
(`Copy.missing_files`). That record is the approval of the transfer jobs rule `update-files`
makes, one for each such copy, which add those files and touch no other.

The artifact stays the same row at the same commit. A copy stays verified all the while, and
whatever becomes of its job: it has every file it had, and is served as before.

Only apply_update decides that an entry is completed, and a Download click (`add`) that it gets
the separate model files the source has beside its own. Nothing here touches a file.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog import context_length, engine_support, limits
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    OPEN_JOB_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
)
from modelharbor.tiers.jobs import DOWNLOAD, IMPORT, REPAIR, TRIM, free_bytes
from modelharbor.tiers.policy import UPDATE_FILES, size_text


def _verified(art: Artifact) -> list[Copy]:
    """The artifact's verified copies, the hottest tier first."""
    return sorted((c for c in art.copies if c.state == CopyState.verified),
                  key=lambda c: c.tier.level)


def first_tier(session: Session, art: Artifact) -> Tier | None:
    """The tier a proposal to complete the entry names: that of its hottest verified copy."""
    return next((c.tier for c in _verified(art)), None)


def running(session: Session, art: Artifact) -> str | None:
    """Why the lock cannot get another file now, or None: a transfer under way was given the
    lock as it was."""
    job = session.scalars(select(TransferJob).where(
        TransferJob.artifact_id == art.id, TransferJob.op != TRIM,
        TransferJob.state.in_(CLAIMED_JOB_STATES))).first()
    if job is not None:
        return (f"a transfer of {art.label} on {job.tier.name} is running: wait for it to "
                "finish, or cancel it")
    return None


def wait(session: Session, art: Artifact) -> str | None:
    """Why the entry cannot be completed now, or None: a transfer runs (`running`), or there
    is no verified copy to add files to."""
    if why := running(session, art):
        return why
    if not _verified(art):
        return (f"{art.label} has no verified copy: its missing files are added once it has "
                "one")
    return None


def complete(session: Session, art: Artifact, files: Sequence[Any]) -> None:
    """Add `files`, as the source lists them at the artifact's own commit, to its lock. Every
    other file, the commit and the dates stay, and what was recorded for the lock counts on."""
    before, old = engine_support._lock_id(art), [f.path for f in art.files]
    new = [ArtifactFile(path=f.path, size=f.size or 0, sha256=f.sha256, blob_id=f.blob_id)
           for f in files]
    # A claim that ended without a result may still report late that it is done: it was given
    # the lock as it was.
    for job in session.scalars(select(TransferJob).where(
            TransferJob.artifact_id == art.id, TransferJob.claim_id.is_not(None),
            TransferJob.op.in_((DOWNLOAD, IMPORT, "copy")),
            TransferJob.state != JobState.done)):
        if job.files is None:
            job.files = old
    art.files.extend(new)
    if art.include and not any(set("*?[") & set(p) for p in art.include):
        art.include = [*art.include, *(f.path for f in new if f.path not in art.include)]
    if art.total_bytes is not None:
        art.total_bytes += sum(f.size for f in new)
    for copy in art.copies:
        if copy.state == CopyState.verified:   # any other one gets the whole lock anyway
            copy.missing_files = [*(copy.missing_files or ()),
                                  *({"path": f.path, "size": f.size} for f in new)]
    for job in session.scalars(select(TransferJob).where(
            TransferJob.artifact_id == art.id, TransferJob.op.in_((DOWNLOAD, "copy")),
            TransferJob.state.in_((JobState.proposed, JobState.queued, JobState.failed)))):
        job.bytes_total = art.total_bytes or 0
    engine_support.files_added(art, before)
    if art.context_length == context_length.NONE:
        art.context_length = None   # a file added now may state it
    if art.context_bytes_per_token == context_length.NONE:
        art.context_bytes_per_token = None
    art.update_state, art.update_files, art.update_error = "current", [], None
    session.flush()


def add(session: Session, art: Artifact, files: Sequence[Any]) -> TransferJob | None:
    """The user's Download adds `files`, other model files of the variant at the artifact's own
    commit, to the entry and to every verified copy. Returns the first job, None without such
    a copy. Raises ValueError, before anything is written, with why it cannot be now: unlike
    the small files an older version left out, these can be larger than a tier's room."""
    if why := running(session, art):
        raise ValueError(why)
    if session.scalars(select(TransferJob.id).where(
            TransferJob.artifact_id == art.id, TransferJob.op == REPAIR,
            TransferJob.state.in_(OPEN_JOB_STATES)).limit(1)).first() is not None:
        raise ValueError(f"files are still being added to the copies of {art.label}")
    need = sum(f.size or 0 for f in files)
    for copy in _verified(art):
        free = free_bytes(session, copy.tier)
        if free is not None and need > free:
            raise ValueError(
                f"{copy.tier.name} has {size_text(max(free, 0))} free under its budget, and "
                f"adding these files to the copy there needs {size_text(need)}")
    was = art.update_state, art.update_files, art.update_error
    complete(session, art, files)
    if art.update_revision != art.revision:   # found at another commit: it still stands
        art.update_state, art.update_files, art.update_error = was
    have = {f.path for f in art.files}
    art.update_others = [o for o in art.update_others or () if o["path"] not in have] or None
    if not _verified(art):
        return None
    return queue(session, art, f"Download adds {len(files)} model "
                 f"file{'' if len(files) == 1 else 's'} this model did not have", None)


def queue(session: Session, art: Artifact, reason: str,
          proposed: TransferJob | None) -> TransferJob:
    """Queue the job of every verified copy that lacks files, now that it is approved, and
    return the first. `proposed`, the proposal approved, becomes one of them. Where each takes
    the files from is decided when it is claimed (rule 14)."""
    copies = [c for c in _verified(art) if c.lacking]
    open_on = set(session.scalars(select(TransferJob.tier_id).where(
        TransferJob.artifact_id == art.id, TransferJob.op == REPAIR,
        TransferJob.rule == UPDATE_FILES, TransferJob.state.in_(OPEN_JOB_STATES))))
    out = []
    for i, copy in enumerate(c for c in copies if c.tier_id not in open_on):
        job = proposed if i == 0 and proposed is not None else TransferJob(op=REPAIR)
        job.artifact, job.tier, job.source_tier = art, copy.tier, None
        job.rule, job.state, job.detail, job.finished = (
            UPDATE_FILES, JobState.queued, None, None)
        job.reason = limits.cut(reason, TransferJob.reason)
        job.bytes_total = sum(copy.lacking.values())
        session.add(job)
        out.append(job)
    session.flush()
    return out[0]

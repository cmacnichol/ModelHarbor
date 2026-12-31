"""Choosing one vision projector (issue 280; docs/tiering.md, "Choosing one projector").

A GGUF model is served with one projector. An artifact locked before ModelHarbor picked one
may list several, and is not offered to the front door until the user chooses. The choice
takes the other projectors out of the lock at once, so the lock lists only files every copy
has, and records on each copy the files it still has beyond it (`Copy.extra_files`). That
record is the approval of the transfer jobs rule `projector` makes; an agent deletes the
files. Whatever happens to such a job, and however long its agent is away, the copies stay
verified and the files stay recorded until they are gone.

Only the user's confirmed choice reaches `choose`: no rule, agent, MCP tool or assistant
output does. Nothing here touches a file.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    TransferJob,
)
from modelharbor.catalog.serving import projectors_to_choose
from modelharbor.tiers import dispatch
from modelharbor.tiers.jobs import REPAIR, TRIM, USER_OPS


class ChoiceError(Exception):
    """The choice cannot be made now. `status` is the HTTP status that fits."""

    def __init__(self, detail: str, status: int = 409):
        super().__init__(detail)
        self.detail, self.status = detail, status


@dataclass
class Plan:
    """What keeping one projector would do: the files that go, on which copies, and why it
    is refused now (empty: allowed)."""

    artifact: Artifact
    projectors: list[ArtifactFile] = field(default_factory=list)   # in the lock, default first
    # copy -> the projectors another artifact's lock on that tier lists: they stay there
    shared: dict[int, set[str]] = field(default_factory=dict)
    refusals: list[str] = field(default_factory=list)


def held(art: Artifact) -> list[Copy]:
    """The copies that have files: one marked missing has none to remove."""
    return [c for c in art.copies if c.state != CopyState.missing]


def plan(session: Session, art: Artifact) -> Plan:
    p = Plan(art, projectors_to_choose(art))
    if art.removed:
        p.refusals.append(f"{art.label} was removed from the library")
    elif art.superseded:
        p.refusals.append(f"{art.label} is superseded: only the current artifact is served")
    elif not p.projectors:
        p.refusals.append(f"{art.label} does not have several projectors to choose from")
    if p.refusals:
        return p
    if art.protected:
        p.refusals.append(f"{art.label} is protected: clear Protected first")
    for copy in held(art):
        if problem := dispatch.copy_filename_problem(copy):
            p.refusals.append(f"cannot safely remove files on {copy.tier.name}: {problem}")
        p.shared[copy.id] = dispatch.listed_elsewhere(session, copy)
    for job in session.scalars(select(TransferJob).where(TransferJob.artifact_id == art.id)):
        # A transfer under way works from the lock as it was when it was claimed.
        if job.state in CLAIMED_JOB_STATES:
            p.refusals.append(f"a transfer of {art.label} on {job.tier.name} is running: wait "
                              "for it to finish, or cancel it")
        elif job.op in USER_OPS and job.state in (JobState.queued, JobState.failed):
            p.refusals.append(f"the {job.op} of {art.label} to {job.tier.name} is "
                              f"{job.state.value}: let it finish, or cancel it first")
    p.refusals = list(dict.fromkeys(p.refusals))
    return p


def choose(session: Session, art: Artifact, path: str, remove: list[str]) -> Plan:
    """The user confirmed keeping the projector at `path` and removing the files `remove`:
    exactly the other projectors in the lock, or it is refused. The caller commits and
    reconciles. Raises ChoiceError when refused."""
    p = plan(session, art)
    if p.refusals:
        raise ChoiceError("; ".join(p.refusals))
    names = [f.path for f in p.projectors]
    if path not in names:
        raise ChoiceError(f"{path} is not a projector in the lock of {art.label}. Choose one "
                          f"of: {', '.join(names)}", 422)
    gone = [f for f in p.projectors if f.path != path]
    if set(remove) != {f.path for f in gone}:
        raise ChoiceError(f"confirm the files that are removed: "
                          f"{', '.join(f.path for f in gone)}", 422)
    for copy in held(art):
        _give_up(copy, gone, p.shared[copy.id])
    paths = {f.path for f in gone}
    if any(i in paths for i in art.include or ()):   # a download's exact paths, not a pattern
        art.include = [i for i in art.include or () if i not in paths]
    for f in gone:
        art.files.remove(f)
    if art.total_bytes is not None:
        art.total_bytes = max(0, art.total_bytes - sum(f.size or 0 for f in gone))
    _forget_changes(art, paths)
    for job in session.scalars(select(TransferJob).where(
            TransferJob.artifact_id == art.id, TransferJob.op.not_in(("remove", TRIM, REPAIR)),
            TransferJob.state.in_((JobState.proposed, JobState.queued, JobState.failed)))):
        job.bytes_total = art.total_bytes or 0
    session.flush()
    return p


def _give_up(copy: Copy, gone: list[ArtifactFile], shared: set[str]) -> None:
    """Record the files this copy has beyond its lock, but for those another artifact's copy
    on the tier lists: they stay, as that copy's own."""
    have = {f["path"]: f for f in copy.extra_files or ()}
    have |= {f.path: {"path": f.path, "size": f.size or 0} for f in gone
             if f.path not in shared and f.path not in copy.lacking}
    copy.extra_files = list(have.values()) or None


def _forget_changes(art: Artifact, paths: set[str]) -> None:
    """The files given up are no part of an update any more."""
    if art.update_state in ("available", "held", "retired"):
        art.update_files = [f for f in art.update_files or () if f not in paths]
        if not art.update_files:
            art.update_state = "current"

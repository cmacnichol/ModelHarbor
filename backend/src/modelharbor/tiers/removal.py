"""Remove model (CONTEXT.md, **Remove model**; docs/tiering.md, "Removing a model").

The user removes an artifact from the library in the Library, after a confirmation that names
every copy. This module decides whether that is allowed now (the service is the authority:
the Library shows these refusals), marks the artifact and the dependencies that go with it
as removed, and restores them when a download or import brings the files back. Nothing here
touches a file: rule `remove-model` in the policy engine turns the removed mark into removal
jobs, and agents run them.

Only the user starts a removal: the HTTP route that calls `remove` is the one way in. No
automation rule, move request, agent, MCP tool or assistant output reaches it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    Dependency,
    JobState,
    MoveRequest,
    MoveState,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.tiers import engines, release
from modelharbor.tiers.state import InUse, in_use_reasons, unknown_load, with_dependencies
from modelharbor.tiers.unwatched import Unwatched, serving_tier

USER_OPS = ("download", "import")


class RemovalError(Exception):
    """The artifact cannot be removed, or restored, now. `status` is the HTTP status."""

    def __init__(self, detail: str, status: int = 409):
        super().__init__(detail)
        self.detail, self.status = detail, status


@dataclass
class Plan:
    """What Remove model would do to one artifact: the artifacts that go (it first, then the
    dependencies no other artifact in the library uses), the dependencies that stay and who
    uses them, and why it is refused now (empty: allowed)."""

    artifact: Artifact
    going: list[Artifact] = field(default_factory=list)
    kept: list[tuple[Artifact, list[str]]] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    # what confirming also does, or what is not known
    notes: list[str] = field(default_factory=list)


def _a(op: str) -> str:
    """A job's kind with its article: "a download", "an import"."""
    return f"{'an' if op[:1] in 'aeiou' else 'a'} {op}"


def _in_use_text(r: InUse) -> str:
    return {"loaded": f"loaded on {r.name}",
            "profile": f"the active engine profile {r.name} points to it",
            "workload": f"workload {r.name} points to it",
            "dependency": f"a dependency of {r.name}, which is in use"}[r.kind]


def held(a: Artifact) -> list[Copy]:
    """The copies that have files to delete: one marked missing has none, and its record goes
    with the removal."""
    return [c for c in a.copies if c.state != CopyState.missing]


def users(session: Session, dep: Artifact) -> list[Artifact]:
    """Artifacts still in the library that need `dep`: not removed, and current or holding a
    copy (a superseded revision with copies still needs its draft)."""
    rows = session.scalars(select(Artifact).join(
        Dependency, Dependency.artifact_id == Artifact.id).where(
        Dependency.requires_id == dep.id, Artifact.id != dep.id,
        Artifact.removed_at.is_(None)))
    return sorted((a for a in rows if not a.superseded or held(a)), key=lambda a: a.label)


def use_unknown(a: Artifact, found: Unwatched | None, in_use: dict[int, list[InUse]]) -> bool:
    """`a` has files on a serving tier nothing watches, and nothing known has it in use
    (`in_use`, dependencies included)."""
    return found is not None and not in_use.get(a.id) and any(
        c.tier.name == found.tier and c.state != CopyState.missing for c in a.copies)


def plan(session: Session, art: Artifact, cfg: Settings) -> Plan:
    """What removing `art` would delete, and every reason it is refused now."""
    from modelharbor.tiers.dispatch import copy_filename_problem

    p = Plan(artifact=art)
    if art.removed:
        p.refusals.append(f"{art.label} is already removed" if not art.copies
                          else f"{art.label} is being removed")
        return p
    if art.superseded and not art.copies:
        p.refusals.append(f"{art.label} is a superseded revision with no copies: there is "
                          "nothing to remove")
        return p
    # A dependency another model in the library still needs goes with the last of them, not
    # on its own: removing it would leave that model unable to serve, and its copies held
    # by the dependency guard wherever the model has one, so the removal would never end.
    needed_by = [u.label for u in users(session, art)]
    if needed_by:
        p.refusals.append(f"{art.label} is a dependency of {', '.join(needed_by)}: remove "
                          f"{'that' if len(needed_by) == 1 else 'those'} first, and "
                          f"{art.label} goes with the last model that uses it")
    # The dependencies that go: those no artifact staying in the library needs.
    p.going = [art]
    stack = [d.requires for d in art.dependencies]
    while stack:
        dep = stack.pop(0)
        if dep in p.going or dep.removed or any(k is dep for k, _ in p.kept):
            continue
        needed = [u.label for u in users(session, dep) if u not in p.going]
        if needed:
            p.kept.append((dep, needed))
            continue
        p.going.append(dep)
        stack.extend(d.requires for d in dep.dependencies)

    serving = any(c.tier.role == TierRole.serving for g in p.going for c in held(g))
    if serving and (why := unknown_load(session) or engines.others_unknown(session)):
        p.refusals.append(why)
    # Every copy goes, so this holds without one on the serving tier too (ADR 0007).
    if why := engines.front_door_silent(session, cfg.agents.engine_interval_s):
        p.refusals.append(why)
    direct = in_use_reasons(session)
    reasons = with_dependencies(session, direct)
    # In use only because a front door has it loaded: the removal of the serving copy has it
    # released first (issue 267), so that is no refusal.
    releasable = (release.front_door_only(session, direct)
                  if any(c.tier.role == TierRole.serving for c in held(art)) else set())
    for g in p.going:
        who = g.label if g is art else f"its dependency {g.label}"
        for copy in held(g):
            if problem := copy_filename_problem(copy):
                p.refusals.append(f"cannot safely remove {who} on {copy.tier.name}: {problem}")
        if g.protected:
            p.refusals.append(f"{who} is protected: clear Protected first")
        if g.id in releasable:
            if why := release.refusal(session, g.alias, busy=False):
                p.refusals.append(f"{who} is in use: {why}")
            p.notes += [f"{who} is loaded on {r.name}, which is asked to unload it first. "
                        "While it does not, for example because it is answering requests, "
                        "nothing is deleted" for r in reasons[g.id] if r.kind == "loaded"]
        for r in reasons.get(g.id, []) if g.id not in releasable else ():
            if r.kind == "workload":
                p.refusals.append(f"workload {r.name} points to {who}: point it at another "
                                  "model first")
            else:
                p.refusals.append(f"{who} is in use: {_in_use_text(r)}")
        jobs = session.scalars(select(TransferJob).where(
            TransferJob.artifact_id == g.id).order_by(TransferJob.id)).all()
        newest = {(job.op, job.tier_id): job for job in jobs}
        for job in jobs:
            if job.state in CLAIMED_JOB_STATES:
                p.refusals.append(f"{_a(job.op)} of {who} on {job.tier.name} is running: wait "
                                  "for it to finish, or cancel it")
            elif (job.op == "download" and job.state == JobState.failed
                    and newest[job.op, job.tier_id] is not job):
                # A newer download to the tier stands for it, also in the list of jobs, where
                # the user may not find this one to cancel it. The removal withdraws it.
                continue
            elif job.op in USER_OPS and job.state in (JobState.queued, JobState.failed):
                # The user's own click approved it, and it holds a copy record: the user
                # cancels it, rather than a removal doing so behind their back.
                p.refusals.append(f"{_a(job.op)} of {who} to {job.tier.name} is "
                                  f"{job.state.value}: cancel it first")
    # Said, never refused: a host may run no engine at all (issue 309).
    found = serving_tier(session, cfg)
    if blind := [g.label for g in p.going if use_unknown(g, found, reasons)]:
        p.notes.append(f"It is not known whether {', '.join(blind)} "
                       f"{'is' if len(blind) == 1 else 'are'} in use: {found.reason}. "
                       "Removing goes ahead without that check")
    # Never refuse twice for the same thing (a reason shared by an artifact and its draft).
    p.refusals = list(dict.fromkeys(p.refusals))
    return p


def remove(session: Session, art: Artifact, cfg: Settings) -> Plan:
    """The user confirmed Remove model: mark the artifact, and the dependencies that go with
    it, removed. That is the approval of the removal jobs rule `remove-model` makes; the
    caller reconciles. Proposed and queued copies and removals of them are withdrawn by that
    reconcile, as jobs nobody wants; open move requests for them are cancelled here.

    Each artifact keeps its row, lock, note and alias. Its assignment goes back to automatic
    and its hold is cleared: there are no files left to hold, and Download again is the
    user's explicit choice of commit. Raises RemovalError when refused."""
    p = plan(session, art, cfg)
    if p.refusals:
        raise RemovalError("; ".join(p.refusals))
    now = utcnow()
    for g in p.going:
        g.removed_at = now
        g.assigned_tier_id = g.retired_by_user = g.updated_by_user = None
        if "assigned_tier" in g.__dict__:
            g.assigned_tier = None
        g.archive_approved = None
        g.held = False
        for req in session.scalars(select(MoveRequest).where(
                MoveRequest.artifact_id == g.id,
                MoveRequest.state.in_((MoveState.pending.value, MoveState.approved.value)))):
            req.state, req.finished = MoveState.cancelled.value, now
            req.detail = "the model was removed from the library"
    session.flush()
    return p


def check_restorable(session: Session, alias: str) -> None:
    """Refuse a download or import under `alias` while a removal of it is still deleting
    copies: the two would work in the same folder. Raises RemovalError."""
    for a in session.scalars(select(Artifact).where(Artifact.alias == alias,
                                                    Artifact.removed_at.is_not(None))):
        if a.copies:
            raise RemovalError(f"{a.label} is still being removed: {len(a.copies)} "
                               "copy record(s) left. Download or import it again once its "
                               "removal has finished")


def restore(session: Session, art: Artifact) -> bool:
    """A download or import of `art` brings it, and every removed dependency it needs
    (transitively), back into the library: `art` under the same alias with its lock and note
    when it was the removed entry itself; dependencies with no copy until they are downloaded
    too. Called for every artifact a download or import lands on, removed or not: another
    commit of a removed model, newer or older, is the alias's current artifact again and
    keeps the removed one's dependency links (resolve_entry).

    Refused, before anything changes, while any of them still has copy records (its removal
    is not finished): the model would come back needing a dependency that is half removed.
    True when `art` itself was removed. Call check_restorable first."""
    back: list[Artifact] = []
    seen: set[int] = set()
    stack = [art]
    while stack:
        a = stack.pop()
        if a.id in seen:
            continue
        seen.add(a.id)
        if a.removed:
            if a.copies:
                who = a.label if a is art else f"{a.label}, a dependency of {art.label},"
                raise RemovalError(f"{who} is still being removed: {len(a.copies)} copy "
                                   "record(s) left. Download or import it again once its "
                                   "removal has finished")
            back.append(a)
        stack.extend(d.requires for d in a.dependencies)
    for a in back:
        a.removed_at = None
    return art in back

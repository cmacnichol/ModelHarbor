"""Move requests: one way for anything to ask that an artifact be moved to a tier.

The UI, an API client, an agent and the MCP server all call `request_move`. What happens
next depends on the mode the user gave that kind of requester (tiers/automation.py):
"auto" approves the request at once, "propose" leaves it pending for the user, "off"
refuses it. An approved request is carried out by transfer jobs like an assignment is.
Nothing here touches a file.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog import limits
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    DependencyKind,
    JobState,
    MoveRequest,
    MoveState,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.tiers import automation as auto
from modelharbor.tiers.policy import (
    OCCUPYING,
    Action,
    Blocked,
    Move,
    MoveStatus,
    SourceWait,
    blocked_step,
    job_step,
    leaving_dependencies,
    move_status,
)

if TYPE_CHECKING:
    from modelharbor.config import Settings
    from modelharbor.tiers.policy import Proposal

OPEN = (MoveState.pending.value, MoveState.approved.value)
COPIES = ("copy", "download")   # the job kinds of a step that puts a copy on a tier
REMOVES = ("remove",)           # and of one that takes it off


class MoveError(ValueError):
    """A request that cannot be accepted. `status` is the HTTP status it maps to."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def find_artifact(session: Session, ref: str | int) -> Artifact:
    """An artifact by id, or the current artifact of an alias."""
    art = None
    if isinstance(ref, int) or str(ref).isdigit():
        art = session.get(Artifact, int(ref))
    if art is None:
        art = session.scalars(select(Artifact).where(
            Artifact.alias == str(ref), Artifact.superseded_by_id.is_(None))).first()
    if art is None:
        raise MoveError(f"no artifact {ref!r}", 404)
    return art


def find_tier(session: Session, ref: str | int) -> Tier:
    tier = None
    if isinstance(ref, int) or str(ref).isdigit():
        tier = session.get(Tier, int(ref))
    if tier is None:
        tier = session.scalars(select(Tier).where(Tier.name == str(ref))).first()
    if tier is None:
        raise MoveError(f"no tier {ref!r}", 404)
    return tier


def closure(session: Session, art: Artifact, optional: bool = True) -> list[Artifact]:
    """`art` and every artifact it needs to serve, dependencies of dependencies included:
    what must be on a tier for the artifact to be served from it. `optional`: with its voice
    file, which comes along and is not waited for."""
    out, todo, seen = [], [art], {art.id}
    while todo:
        a = todo.pop(0)
        out.append(a)
        for d in a.dependencies:
            if d.kind == DependencyKind.voice and not optional:
                continue
            dep = session.get(Artifact, d.requires_id)
            if dep is not None and dep.id not in seen:
                seen.add(dep.id)
                todo.append(dep)
    return out


def request_members(session: Session, art: Artifact,
                    members: list[int] | None) -> list[Artifact]:
    if members is None:
        return closure(session, art)
    return [art, *(dep for i in members if (dep := session.get(Artifact, i)) is not None)]


def missing_on(session: Session, art: Artifact, tier: Tier,
               members: list[int] | None = None) -> list[Artifact]:
    """What a move of `art` to `tier` still has to bring there, `art` first: on the serving
    tier, every member of its closure without a verified copy (a model is served with its
    dependencies, and a promotion brings them); on any other tier, `art` itself."""
    if tier.role != TierRole.serving:
        candidates = [art]
    elif members is None:
        candidates = closure(session, art, optional=False)
    else:
        candidates = request_members(session, art, members)
    return [a for a in candidates
            if session.scalar(select(Copy.id).where(
                Copy.artifact_id == a.id, Copy.tier_id == tier.id,
                Copy.state == CopyState.verified)) is None]


def on_hotter(session: Session, art: Artifact, tier: Tier) -> bool:
    """Whether `art` has a copy on a tier hotter than `tier`."""
    return session.scalars(
        select(Copy.id).join(Tier, Copy.tier_id == Tier.id)
        .where(Copy.artifact_id == art.id, Tier.level < tier.level,
               Copy.state.in_(OCCUPYING)).limit(1)).first() is not None


def removes_hotter(session: Session, req: MoveRequest) -> bool:
    """Whether the request takes copies off hotter tiers, which the user is to know before
    approving it. An assignment removes what is hotter when it is approved, so while it
    waits this is read from the copies there are now. A one-time move keeps the answer it
    was given when it was made: that is what it does."""
    if req.assign and req.tier is not None and req.state == MoveState.pending.value:
        return on_hotter(session, req.artifact, req.tier)
    return req.remove_hotter


def _serving_copy(session: Session, art: Artifact) -> bool:
    """Files of `art` are on the serving tier."""
    return session.scalar(select(Copy.id).join(Tier).where(
        Copy.artifact_id == art.id, Tier.role == TierRole.serving,
        Copy.state.in_(OCCUPYING))) is not None


def dependencies_left(session: Session, req: MoveRequest) -> list[Artifact]:
    """The dependencies `req` still has to take off the serving tier, after the artifact
    (policy.leaving_dependencies, which the policy engine plans their removals by)."""
    from modelharbor.tiers.state import artifact_views, tier_specs

    if req.off_serving is None:
        return []
    names = leaving_dependencies(
        req.artifact.label, {a.alias: a for a in artifact_views(session)}, tier_specs(session),
        tuple(m for _, m in approved_moves(session)))
    return [a for a in closure(session, req.artifact) if a.label in names]


def _finish(req: MoveRequest, state: MoveState, detail: str) -> None:
    req.state, req.detail, req.finished = state.value, detail, utcnow()


def _replace(session: Session, req: MoveRequest, states: tuple[str, ...]) -> None:
    """Cancel the artifact's other requests in `states`: `req` takes their place, and the
    queued jobs of an approved one go with it unless `req` needs them (`_withdraw_jobs`)."""
    for old in session.scalars(select(MoveRequest).where(
            MoveRequest.artifact_id == req.artifact_id, MoveRequest.id != req.id,
            MoveRequest.state.in_(states))).all():
        if (req.members is not None
                and (old.members is None or old.members != req.members
                     or old.agent_id != req.agent_id or old.tier_id != req.tier_id)):
            continue
        approved = old.state == MoveState.approved.value
        _finish(old, MoveState.cancelled, "replaced by a newer request")
        if approved and old.off_serving is not None and req.tier.role != TierRole.serving:
            req.off_serving = True   # the dependencies `old` had left are now `req`'s
        if approved:   # only an approval replaces an approved request
            _withdraw_jobs(session, old, req)


def _needs(session: Session, new: MoveRequest | None, job: TransferJob) -> bool:
    """Whether the approved request `new` wants the action `job` does: a copy to its tier
    (the artifact's, or on the serving tier a dependency's), or, for a move or an assignment
    to a colder tier, the removal of a copy on a hotter one (the artifact's, or on the
    serving tier a dependency's)."""
    if new is None:
        return False
    if job.op == "remove" and job.artifact_id != new.artifact_id:
        return (new.off_serving is not None and job.tier.role == TierRole.serving
                and job.artifact_id in {a.id for a in closure(session, new.artifact)})
    if job.op == "remove":
        return (new.assign or new.remove_hotter) and job.tier.level < new.tier.level
    return (job.tier_id == new.tier_id and job.artifact_id in
            {a.id for a in request_members(session, new.artifact, new.members)})


def _withdraw_jobs(session: Session, old: MoveRequest, new: MoveRequest | None = None) -> None:
    """The queued jobs of `old`, an approved one-time move just cancelled or replaced by
    `new`, go with it (issue 106). Jobs are not linked to requests: these are the queued
    `request` jobs of its artifact, and on the serving tier of the dependencies it brings
    or takes off.
    A running job is left to finish. A job `new` wants is kept and carries `new`'s reason
    from now on, and so is a dependency's copy another approved request still brings, or its
    removal when another one takes it off too."""
    arts = {a.id for a in request_members(session, old.artifact, old.members)}
    jobs = session.scalars(select(TransferJob).where(
        TransferJob.artifact_id.in_(arts), TransferJob.rule == "request",
        TransferJob.state == JobState.queued)).all()
    others = session.scalars(select(MoveRequest).where(
        MoveRequest.state == MoveState.approved.value,
        MoveRequest.id != old.id)).all()
    for job in jobs:
        if (job.artifact_id != old.artifact_id and job.tier_id != old.tier_id
                and not (job.op == "remove" and old.off_serving is not None)):
            continue   # a dependency's job this request did not ask for
        if _needs(session, new, job):
            if new is not None and not new.assign:
                _while_queued(session, job, reason=limits.cut(
                    f"move requested by {new.source}" if new.source else "move requested",
                    TransferJob.reason))
            continue
        if any(_needs(session, other, job) for other in others):
            continue
        _while_queued(session, job, state=JobState.cancelled, finished=utcnow(),
                      detail=("its move request was replaced by a newer request"
                              if new is not None else "its move request was cancelled"))


def _while_queued(session: Session, job: TransferJob, **values: object) -> None:
    """Write `values` to `job` only while it is still queued, in one conditional UPDATE: an
    agent that claimed it since it was read (dispatch.claim, the same compare-and-set) keeps
    it running, and it is left to finish."""
    session.execute(update(TransferJob)
                    .where(TransferJob.id == job.id, TransferJob.state == JobState.queued)
                    .values(**values).execution_options(synchronize_session=False))
    session.expire(job)


def _apply(session: Session, req: MoveRequest) -> None:
    """Approve a request. It replaces every other open request for the artifact. An
    assignment is done at once (its transfers follow from the assignment rules); a
    one-time move stays approved until its copies are in place. Back to automatic placement
    is done at once too, but leaves a move the user approved in place: it moves nothing."""
    if req.tier is None:
        _replace(session, req, (MoveState.pending.value,))
        if req.artifact.assigned_tier is not None:
            req.artifact.assign(None, by_user=req.source == "ui")
        _finish(req, MoveState.done, "set to automatic placement")
        return
    _replace(session, req, OPEN)
    if req.assign:
        req.remove_hotter = on_hotter(session, req.artifact, req.tier)
        # Another client's request stays that client's, also once the user approved it.
        req.artifact.assign(req.tier, by_user=req.source == "ui")
        _finish(req, MoveState.done, f"assigned to {req.tier.name}")
    else:
        req.state = MoveState.approved.value
        if req.remove_hotter and _serving_copy(session, req.artifact):
            req.off_serving = False


def request_move(session: Session, artifact: str | int, tier: str | int, source: auto.Source,
                 assign: bool = False, note: str | None = None, *,
                 members: list[int] | None = None, agent_id: int | None = None) -> MoveRequest:
    """Ask for `artifact` to be moved to `tier`.

    assign=False is a one-time move: the artifact is copied to the tier, and if the tier is
    colder than a tier that holds it, those hotter copies are removed once the new copy is
    verified, and with a serving copy those of the dependencies nothing else there needs
    (`dependencies_left`). assign=True assigns the artifact to the tier, which lasts; it
    removes the artifact's hotter copies in the same way. `remove_hotter` says so for both
    (`removes_hotter`).
    """
    mode = _mode(session, source)
    art, dest = find_artifact(session, artifact), find_tier(session, tier)
    _check_movable(session, art)
    if assign:
        if art.assigned_tier_id == dest.id:
            raise MoveError(f"{art.alias} is already assigned to {dest.name}")
    else:
        if dest.role == TierRole.archive:
            raise MoveError("moving to the archive tier retires the artifact: "
                            "ask for an assignment (assign) instead", 422)
        if art.assigned_tier is not None and (
                members is None or art.assigned_tier_id != dest.id):
            raise MoveError(f"{art.alias} is assigned to {art.assigned_tier.name}; a one-time "
                            "move would be undone. Ask for an assignment (assign) instead")
    hotter = on_hotter(session, art, dest)
    # Already there means with every dependency: a missing one is what the move brings.
    if not assign and not hotter and not missing_on(session, art, dest, members):
        raise MoveError(f"{art.alias} is already on {dest.name}")

    req = MoveRequest(artifact=art, tier=dest, source=source, assign=assign,
                      remove_hotter=hotter, members=members, agent_id=agent_id,
                      note=limits.cut(note, MoveRequest.note) or None)  # the requester's text
    return _submit(session, req, mode)


def request_automatic(session: Session, artifact: str | int, source: auto.Source,
                      note: str | None = None) -> MoveRequest:
    """Ask for `artifact` to be set back to automatic placement, where the automation rules
    may move or remove its copies again. It follows the source's mode like a move."""
    mode = _mode(session, source)
    art = find_artifact(session, artifact)
    _check_movable(session, art)
    if art.assigned_tier_id is None:
        raise MoveError(f"{art.alias} is already on automatic placement")
    return _submit(session, MoveRequest(artifact=art, tier=None, source=source, assign=True,
                                        note=limits.cut(note, MoveRequest.note) or None), mode)


def _mode(session: Session, source: auto.Source) -> str:
    mode = getattr(auto.load(session).requests, source)
    if mode == "off":
        raise MoveError(f"move requests from {source} are turned off in Settings", 403)
    return mode


def _check_movable(session: Session, art: Artifact) -> None:
    """Refuse an artifact whose assignment nobody may change."""
    if art.superseded:
        raise MoveError(f"{art.label} is superseded by a newer revision")
    if art.removed:
        raise MoveError(f"{art.label} was removed from the library")
    using = dependents(session).get(art.id)
    if using:
        names = ", ".join(sorted(u.label for u in using))
        raise MoveError(f"{art.alias} is a dependency and follows {names}: "
                        "ask to move the model that uses it", 409)


def _submit(session: Session, req: MoveRequest, mode: str) -> MoveRequest:
    session.add(req)
    session.flush()
    if mode == "auto":
        _apply(session, req)
    else:
        # A request that waits for the user replaces only other waiting ones. A move the
        # user already approved stands until this one is approved too.
        _replace(session, req, (MoveState.pending.value,))
    session.commit()
    return req


def approve(session: Session, req: MoveRequest) -> None:
    if req.state != MoveState.pending.value:
        raise MoveError(f"a {req.state} request cannot be approved")
    if req.tier is None:   # it may have become a dependency or been superseded since
        _check_movable(session, req.artifact)
    _apply(session, req)
    session.commit()


def cancel(session: Session, req: MoveRequest) -> None:
    if req.state not in OPEN:
        raise MoveError(f"a {req.state} request cannot be cancelled")
    approved = req.state == MoveState.approved.value
    _finish(req, MoveState.cancelled, "cancelled by the user")
    if approved:
        _withdraw_jobs(session, req)
    session.commit()


def withdraw(session: Session, req: MoveRequest) -> None:
    """An MCP client takes back its own request while it still waits for the user."""
    if req.source != "mcp":
        raise MoveError(f"request {req.id} was not made over MCP: only the user cancels it", 403)
    # One conditional UPDATE: a request the user approved in the same moment is left alone.
    got = session.execute(
        update(MoveRequest)
        .where(MoveRequest.id == req.id, MoveRequest.state == MoveState.pending.value)
        .values(state=MoveState.cancelled.value, finished=utcnow(),
                detail="withdrawn by the MCP client that asked for it")
        .execution_options(synchronize_session=False))
    session.refresh(req)
    if got.rowcount != 1:
        raise MoveError(f"a {req.state} request cannot be withdrawn: only one that still waits "
                        "for the user's approval")
    session.commit()


def approved_moves(session: Session) -> list[tuple[MoveRequest, Move]]:
    """One-time moves in progress, as the policy engine reads them."""
    rows = session.scalars(
        select(MoveRequest).where(MoveRequest.state == MoveState.approved.value)
        .options(selectinload(MoveRequest.artifact), selectinload(MoveRequest.tier))
        .order_by(MoveRequest.id)
    ).all()
    return [(r, Move(r.artifact.label, r.tier.name, r.remove_hotter, r.source,
                     tuple(a.label for a in request_members(session, r.artifact, r.members)
                           if a.id != r.artifact_id) if r.members is not None else None,
                     r.off_serving))
            for r in rows]


def _voice_coming(session: Session, req: MoveRequest) -> bool:
    """A voice file this request brings has an open copy. The model does not wait for it, but
    the request does: closing it would withdraw that copy."""
    if req.members is not None or req.tier.role != TierRole.serving:
        return False
    voices = {d.requires_id for a in closure(session, req.artifact) for d in a.dependencies
              if d.kind == DependencyKind.voice}
    return session.scalar(select(TransferJob.id).where(
        TransferJob.artifact_id.in_(voices), TransferJob.tier_id == req.tier_id,
        TransferJob.op == "copy", TransferJob.state.in_((JobState.queued, JobState.running)),
    ).limit(1)) is not None


def settle(session: Session) -> None:
    """Close approved one-time moves whose copies are now where they were asked to be."""
    for req, _ in approved_moves(session):
        art = req.artifact
        reassigned = (art.assigned_tier_id is not None
                      and (req.members is None or art.assigned_tier_id != req.tier_id))
        invalid_members = req.members is not None and (
            len(request_members(session, art, req.members)) != len(req.members) + 1
            or any(d.removed or d.superseded
                   for d in request_members(session, art, req.members)[1:]))
        if art.superseded or reassigned or art.removed or invalid_members:
            _finish(req, MoveState.cancelled,
                    "the artifact was superseded, assigned or removed since")
            continue
        there = (not missing_on(session, art, req.tier, req.members)
                 and not _voice_coming(session, req))
        if req.off_serving is False and not _serving_copy(session, art):
            req.off_serving = True
        copies = session.scalars(select(Copy).where(Copy.artifact_id == art.id)
                                 .options(selectinload(Copy.tier))).all()
        if there and not _to_remove(req, copies) and not dependencies_left(session, req):
            _finish(req, MoveState.done, f"on {req.tier.name}")


def _to_remove(req: MoveRequest, copies: Sequence[Copy]) -> list[Copy]:
    """The artifact's copies `req` still has to remove: those on hotter tiers. Not one on
    the serving tier after `req` took it off there: that copy came back since."""
    return [c for c in copies if req.remove_hotter and c.tier.level < req.tier.level
            and c.state.value in OCCUPYING
            and not (req.off_serving and c.tier.role == TierRole.serving)]


def list_moves(session: Session, limit: int = 30) -> list[MoveRequest]:
    """Newest first: every open request (pending or approved), however old, and the newest
    `limit` of the closed ones."""
    is_open = MoveRequest.state.in_(OPEN)
    closed = (select(MoveRequest.id).where(~is_open).order_by(MoveRequest.id.desc())
              .limit(limit).correlate(None))
    return list(session.scalars(
        select(MoveRequest).where(or_(is_open, MoveRequest.id.in_(closed)))
        .options(selectinload(MoveRequest.artifact), selectinload(MoveRequest.tier))
        .order_by(MoveRequest.id.desc())
    ))


# ------------------------------------------------------------------ following a request
def status(session: Session, req: MoveRequest, settings: Settings,
           proposal: Proposal | None, now: dt.datetime | None = None) -> MoveStatus:
    """What a move request is doing now (docs/tiering.md, "Following a request"), computed
    from the request, its transfer jobs and `proposal` (jobs.current_proposal, read once
    for a list). Changes nothing."""
    if req.state == MoveState.pending.value:
        return MoveStatus("pending", "waits for the user's approval")
    if req.state == MoveState.done.value:
        return MoveStatus("done", req.detail)
    if req.state == MoveState.cancelled.value:
        return MoveStatus("cancelled", req.detail)
    art = req.artifact
    gone = ("was removed from the library" if art.removed else
            "is superseded by a newer revision" if art.superseded else
            f"was assigned to {art.assigned_tier.name}" if art.assigned_tier and (
                req.members is None or art.assigned_tier_id != req.tier_id) else None)
    if gone:   # settle cancels it at the next worker pass
        return MoveStatus("blocked", f"{art.label} {gone}: this request is cancelled at the "
                                     "next worker pass")
    if proposal is None:
        return MoveStatus("blocked", "no serving tier: nothing is moved")
    now = now or utcnow()
    copies = session.scalars(select(Copy).where(Copy.artifact_id == art.id)
                             .options(selectinload(Copy.tier))).all()
    jobs = session.scalars(select(TransferJob).where(TransferJob.artifact_id == art.id)
                           .order_by(TransferJob.id)).all()
    missing = missing_on(session, art, req.tier, req.members)
    if missing:   # the copies to the tier, the artifact's and its dependencies'
        steps = _steps(session, art, missing, req.tier, COPIES, settings, proposal, now)
    else:
        steps = [_step(session, art.label, c.tier, REMOVES, jobs, settings, proposal, now)
                 for c in _to_remove(req, copies)]
        if left := dependencies_left(session, req):
            serving = session.scalars(select(Tier).where(Tier.role == TierRole.serving)).one()
            steps += _steps(session, art, left, serving, REMOVES, settings, proposal, now)
    return move_status(steps)


def copy_status(session: Session, art: Artifact, tier: Tier, settings: Settings,
                proposal: Proposal | None, now: dt.datetime | None = None) -> MoveStatus:
    """How the copy of `art` to `tier` is going when no move request asked for it (an
    artifact assigned to the tier), in the phases of a move request. Changes nothing."""
    if proposal is None:
        return MoveStatus("blocked", "no serving tier: nothing is moved")
    return move_status(_steps(session, art, missing_on(session, art, tier), tier, COPIES,
                              settings, proposal, now or utcnow()))


def _steps(session: Session, main: Artifact, arts: list[Artifact], tier: Tier,
           ops: tuple[str, ...], settings: Settings, proposal: Proposal,
           now: dt.datetime) -> list[MoveStatus]:
    """One step on `tier` of each of `arts` (`main` and its dependencies): the copy there of
    those it is missing, or the removal of those that leave it, each read from its own jobs.
    A dependency's reason names it."""
    steps = []
    for a in arts:
        jobs = session.scalars(select(TransferJob).where(TransferJob.artifact_id == a.id)
                               .order_by(TransferJob.id)).all()
        st = _step(session, a.label, tier, ops, jobs, settings, proposal, now)
        if a.id != main.id:
            st = replace(st, reason=f"dependency {a.label}: {st.reason or st.phase}")
        steps.append(st)
    return steps


def _step(session: Session, label: str, tier: Tier, ops: tuple[str, ...],
          jobs: list[TransferJob], settings: Settings, proposal: Proposal,
          now: dt.datetime) -> MoveStatus:
    """One step of an approved move: its latest open, proposed or failed job, else what
    the policy engine says of the action (blocked, or wanted and queued at the next worker
    pass). A failed job stays the step's state: the user retries it, nothing else does. A job
    only the in-use guard holds passes by itself, unless the policy engine blocks the action
    too, or what keeps the model in use does not end without somebody (engines.needs_user).
    It is `unload` when its agent could also start it now: that one is idle, and nobody else
    holds its folders or tiers.
    Where the next worker pass will change the job, the policy engine's answer counts, not the
    job as it was left (`_outdated`)."""
    from modelharbor.tiers import dispatch, engines

    def planned(plans: Sequence[Action | Blocked]) -> Action | Blocked | None:
        return next((p for p in plans
                     if p.alias == label and p.tier == tier.name and p.op in ops), None)

    blocked, action = planned(proposal.blocked), planned(proposal.actions)
    block = blocked_step(blocked) if blocked is not None else None
    job = next((j for j in reversed(jobs) if j.tier_id == tier.id and j.op in ops), None)
    if job is not None and _outdated(job, blocked or action):
        job = None
    if job is not None and job.state not in (JobState.done, JobState.cancelled):
        queued = job.state == JobState.queued
        who, no_runner = dispatch.runner(job, settings, now) if queued else (None, None)
        wait = dispatch.hand_out_wait(session, job, now) if queued else None
        if wait is not None and wait[0] == "in_use":
            if block is not None and block.phase == "blocked":
                return block
            if engines.needs_user(session, job, settings.agents.engine_interval_s, now):
                wait = "guard", wait[1]
        elif wait is None and (busy := dispatch.local_turn(session, who)) is not None:
            wait = "turn", busy
        step = job_step(
            job.state.value, wait, no_runner,
            job.detail, job.reason, job.bytes_done or 0, job.bytes_total or 0)
        return replace(step, unload=step.passes and block is None and who is not None
                       and dispatch.running(session, who) is None
                       and not dispatch.on_hold(job, dispatch.held_folders(session)))
    if block is not None:
        if isinstance(blocked, SourceWait) and (why := _failed_download(jobs)) is not None:
            return replace(block, reason=why)
        return block
    if action is not None:
        return MoveStatus("queued", "waiting: the next worker pass queues its job")
    return MoveStatus("queued", None)


def _failed_download(jobs: list[TransferJob]) -> str | None:
    """Why an artifact has no copy to make another from, when that is because its latest
    download failed: nothing but a retry of that one brings it (issue 368)."""
    job = next((j for j in reversed(jobs) if j.op == "download"), None)
    if job is None or job.state != JobState.failed or any(
            c.state == CopyState.verified for c in job.artifact.copies):
        return None
    return (f"its download to {job.tier.name} failed: {job.detail or 'no reason given'}; "
            "the user retries it")


def _outdated(job: TransferJob, plan: Action | Blocked | None) -> bool:
    """Whether the state of `job`, one step of an approved move, no longer says what the step
    waits for (issue 351):

    - A rule proposed it, and the move approves the same action: the next worker pass queues
      it, or withdraws it for now. A download is only ever approved by the user.
    - It has no source for now: `plan` says whether one is coming."""
    from modelharbor.tiers.jobs import USER_OPS

    if job.state == JobState.proposed:
        return job.op not in USER_OPS and (plan is None or plan.rule in auto.APPROVED_RULES)
    return (job.state == JobState.queued and job.op == "copy" and job.source_tier is None
            and plan is not None and plan.op == "copy")

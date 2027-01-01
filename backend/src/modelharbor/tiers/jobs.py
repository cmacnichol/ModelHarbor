"""Transfer jobs: turn what the policy engine wants into proposed or queued file actions.

Every worker pass evaluates the tier assignments, approved move requests and the automation
rules that are not off (docs/tiering.md, "Automation"). An assignment or an approved move
request is the user's approval, so its actions are queued at once. An automation rule's
actions are queued when the user set the rule to automatic, and otherwise left as proposed
jobs for the user to approve or dismiss. Downloads and imports are queued by the user's
click, and so is the copy to the archive tier that follows a download (rule `download`).
A download from the source in place of a copy no configured agent can make (rule
`redownload`) is only ever proposed: the user's approval of that job is the only approval.
Jobs nobody wants any more are withdrawn.

Nothing here touches a file. Agents run the jobs (see modelharbor.agent).
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import and_, func, inspect, or_, select, text, update
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog import limits
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    JobState,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import GB
from modelharbor.tiers import automation as auto
from modelharbor.tiers import moves, release, retries, reuse
from modelharbor.tiers.policy import (
    OCCUPYING,
    PROJECTOR,
    REDOWNLOAD,
    REMOVE_MODEL,
    UPDATE,
    UPDATE_COPY,
    Action,
    ArtifactView,
    Blocked,
    JobWait,
    Proposal,
    SourceWait,
    TierSpec,
    Trigger,
    archive_room,
    archive_wait,
    evaluate,
    size_text,
    waits_for_transfer,
)
from modelharbor.tiers.state import artifact_views, as_automatic, copy_routing, tier_specs

log = logging.getLogger("modelharbor.jobs")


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
# Remove the projector files a copy has beyond its lock; the copy stays (rule `projector`).
TRIM = "trim"
# Add the files of its lock a copy lacks, and touch nothing else of it (rule `update-files`,
# tiers/missing_files.py): a copy from another tier or, without a source tier, a download.
REPAIR = "repair"
# A download an MCP or API client asked for (POST /api/downloads/requests): only ever
# proposed, and the user's approval of it is the Download click.
DOWNLOAD_REQUEST = "download-request"


def _room(session: Session, tier: Tier,
          excluding: int | None = None) -> tuple[int, str] | None:
    """Room left on a tier and what limits it, by catalog arithmetic: under its high-water
    mark (the same limit promotion uses), or for the archive tier the copies' limit, up to
    its budget and the free space an agent reports (`policy.archive_room`). None when nothing
    limits it. `excluding` leaves one artifact's own copy out of the count. The files an
    update on its way shares with the older revision it replaces there count once: otherwise
    two updates that wait on a tier would each keep the other from starting."""
    def shared(c: Copy) -> int:
        if c.state == CopyState.verified or c.artifact.superseded:
            return 0
        return reuse.unchanged_bytes(c.artifact, replaced_copies(session, c.artifact, tier))

    used = sum(
        (c.artifact.total_bytes or 0) + sum(f["size"] for f in c.extra_files or ())
        - sum(c.lacking.values()) - shared(c)
        for c in session.scalars(select(Copy).where(Copy.tier_id == tier.id))
        if c.state.value in OCCUPYING and c.artifact_id != excluding
    )
    budget = int(tier.budget_gb * GB) if tier.budget_gb is not None else None
    if tier.role == TierRole.archive:
        from modelharbor.tiers.state import reported_space

        free, total = reported_space(session, tier)
        spec = TierSpec(tier.name, tier.level, budget, tier.high_water, tier.low_water,
                        "archive", free_bytes=free, total_bytes=total)
        return archive_room(spec, used)
    if budget is None:
        return None
    return int(budget * tier.high_water) - used, "high water"


def free_bytes(session: Session, tier: Tier, excluding: int | None = None) -> int | None:
    """Room left on a tier (see `_room`); None when nothing limits it."""
    room = _room(session, tier, excluding)
    return room[0] if room is not None else None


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
    """Why a queued transfer must wait, or None when it may start."""
    w = wait(session, job)
    return w[1] if w is not None else None


def wait(session: Session, job: TransferJob) -> tuple[JobWait, str] | None:
    """`blocked` with what kind of wait it is (policy.JobWait): "room" only while removals
    on the tier are queued or running, which is what the job then waits for; "in_use" when
    the in-use guard holds it and no other guard does; "guard" when nothing queued clears it."""
    from modelharbor.tiers import dispatch, engines
    from modelharbor.tiers.state import unknown_load

    serving = job.tier.role == TierRole.serving
    removes = job.op in ("remove", TRIM)
    changed = [] if removes else dispatch.changed_copies(session, job)
    replaced = [c for c in changed if c.artifact.alias == job.artifact.alias]
    shared = [c for c in changed if c not in replaced]   # another model lists the same file
    if (serving and (removes or changed) and (why := unknown_load(session))):
        return "guard", f"waiting: {why}"
    if (serving and (removes or changed)
            and (why := engines.front_door_silent(session))):
        return "guard", f"waiting: {why}"   # the fresh read would release the job
    if (serving and (removes or changed) and (why := engines.others_unknown(session))):
        return "turn", f"waiting: {why}"    # so would it here, and a coming report ends it
    if removes:
        return None  # the planner checks the remaining removal guards at claim time
    why = _in_use(session, job, replaced, shared if serving else [])
    in_use: tuple[JobWait, str] | None = ("in_use", f"waiting: {why}") if why else None
    if job.op in (IMPORT, REPAIR):   # a few small files wait for no room to be made
        return in_use
    making_room = session.scalar(select(func.count()).select_from(TransferJob).where(
        TransferJob.op == "remove", TransferJob.tier_id == job.tier_id,
        TransferJob.artifact_id != job.artifact_id,
        TransferJob.state.in_(OPEN_JOB_STATES)))
    if job.op != DOWNLOAD:
        # A copy that needed room waits for the removals that make it.
        return in_use or (
            ("room", f"waiting: making room on {job.tier.name}") if making_room else None)
    room = _room(session, job.tier, excluding=job.artifact_id)
    # The unchanged files of an older revision stay where they are (the agent checks them).
    need = max(0, job.bytes_total - reuse.unchanged_bytes(
        job.artifact, replaced_copies(session, job.artifact, job.tier)))
    if room is None or need <= room[0] or (in_use and making_room):
        return in_use
    # A download does not wait for removals; it starts once there is room. Removals queued
    # on the tier may make it, so it is a wait for room; with none, nothing queued will, and
    # that is said before the in-use guard, which ends by itself.
    kind: JobWait = "room" if making_room else "guard"
    if job.tier.role == TierRole.archive:
        return kind, archive_wait(job.tier.name, room, need)
    return kind, (f"waiting: {job.tier.name} has {size_text(max(room[0], 0))} free under "
                  f"its budget and this needs {size_text(need)}")


def _in_use(session: Session, job: TransferJob, replaced: list[Copy],
            shared: list[Copy]) -> str | None:
    """Why the in-use guard holds a job that writes a copy, or None: an older revision it
    replaces in place is in use, or a model that lists one of the files it writes is loaded."""
    from modelharbor.tiers.state import in_use_ids, in_use_reasons

    held = {c.artifact_id for c in replaced} & (in_use_ids(session) if replaced else set())
    if held and release.by_user(job) and held <= release.front_door_only(session):
        # On the serving tier the front door is asked for it just before the files change
        # (issue 267). No engine reads any other tier, so nothing is unloaded for those.
        if job.tier.role == TierRole.serving and (
                why := release.refusal(session, job.artifact.alias)):
            return why
    elif held:
        return (f"the older revision on {job.tier.name} is in use, and this {job.op} "
                "replaces it in place")
    uses = in_use_reasons(session) if shared else {}
    for c in shared:
        if any(r.kind == "loaded" for r in uses.get(c.artifact_id, ())):
            return (f"{c.artifact.label} is loaded, and this {job.op} replaces a file it "
                    "shares")
    return None


def _copy_row(session: Session, job: TransferJob) -> Copy | None:
    return session.scalars(select(Copy).where(Copy.artifact_id == job.artifact_id,
                                              Copy.tier_id == job.tier_id)).first()


def _mark_transferring(session: Session, artifact: Artifact, tier: Tier,
                       row: Copy | None) -> None:
    path = artifact.library_folder
    if row is None:
        session.add(Copy(artifact=artifact, tier=tier, path=path,
                         state=CopyState.transferring))
    else:
        row.state, row.path, row.path_mismatch = CopyState.transferring, path, None


def queue_download(session: Session, artifact: Artifact, tier: Tier,
                   row: Copy | None, rule: str = "download",
                   reason: str = "Download requested in the model browser") -> TransferJob:
    """Queue a download of `artifact` to `tier` and mark its copy there as transferring.
    The caller has checked that no download is open and no verified copy exists."""
    _mark_transferring(session, artifact, tier, row)
    job = TransferJob(op=DOWNLOAD, artifact=artifact, tier=tier, rule=rule,
                      reason=limits.cut(reason, TransferJob.reason),
                      bytes_total=artifact.total_bytes or 0)
    session.add(job)
    session.flush()
    return job


def propose_download(session: Session, artifact: Artifact, tier: Tier, reason: str,
                     wrote_entry: bool, requester: str) -> TransferJob:
    """Leave a proposed download of `artifact` to `tier` (rule `download-request`) for the
    user to approve or dismiss. No copy is marked and nothing is fetched until approval.
    `wrote_entry`: the request added the registry entry, so a dismissal takes it away."""
    job = TransferJob(op=DOWNLOAD, artifact=artifact, tier=tier, rule=DOWNLOAD_REQUEST,
                      state=JobState.proposed, reason=limits.cut(reason, TransferJob.reason),
                      bytes_total=artifact.total_bytes or 0, wrote_entry=wrote_entry,
                      requester=requester)
    session.add(job)
    session.flush()
    return job


def _demanded(session: Session, settings: auto.Automation,
              now: dt.datetime) -> list[Artifact]:
    """Current artifacts used often enough lately to be wanted on the serving tier while they
    are automatic."""
    from modelharbor.tiers.engines import requests_since

    since = now - dt.timedelta(days=settings.demand_days)
    counts = requests_since(session, since)  # engine reports and client usage reports
    wanted_ids = {i for i, n in counts.items() if n >= settings.demand_uses}
    if not wanted_ids:
        return []
    return list(session.scalars(select(Artifact).where(
        Artifact.id.in_(wanted_ids), Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None))))


def current_proposal(session: Session, idle_days: int = 14,
                     now: dt.datetime | None = None) -> Proposal | None:
    """Everything that should happen in the background right now: the tier assignments,
    approved move requests and the automation rules that are not off. None when no tier
    serves. `idle_days` is the config default, used until the user saves their own."""
    propose = proposer(session, idle_days, now)
    return propose(()) if propose is not None else None


def proposer(session: Session, idle_days: int = 14, now: dt.datetime | None = None,
             ) -> Callable[..., Proposal] | None:
    """`current_proposal` in two steps: this reads everything once, and the function it returns
    evaluates it as if the artifacts with the given labels were automatic, and with each view
    put through `change` when given. That one reads and writes nothing, so two of its proposals
    differ by that alone."""
    specs = tier_specs(session)
    if not any(t.role == "serving" for t in specs):
        return None
    now = now or utcnow()
    settings = auto.load(session)
    rules = settings.enabled()
    used = [(a.label, a.assigned_tier_id is None) for a in _demanded(session, settings, now)
            ] if "demand" in rules else []
    approved = tuple(m for _, m in moves.approved_moves(session))
    evict = settings.may_evict()
    routes, no_copy = copy_routing(session)
    views = artifact_views(session)

    def propose(automatic: Collection[str],
                change: Callable[[ArtifactView], ArtifactView] = lambda v: v) -> Proposal:
        trigger = Trigger(
            "automation", rules=rules, moves=approved, evict=evict,
            aliases=tuple(sorted(x for x, free in used if free or x in automatic)))
        return evaluate(specs, [change(as_automatic(v) if v.alias in automatic else v)
                                for v in views],
                        trigger, now=now, idle_days=settings.idle_days or idle_days,
                        no_copy=no_copy, copy_routes=routes)

    return propose


def ids(session: Session) -> tuple[dict[str, int], dict[str, int]]:
    arts = {a.label: a.id for a in session.scalars(select(Artifact))}
    tiers = {t.name: t.id for t in session.scalars(select(Tier))}
    return arts, tiers


def key_of(action: Action | Blocked, arts: dict[str, int], tiers: dict[str, int]) -> Key:
    return (action.op, arts[action.alias], tiers[action.tier])


def wanted(session: Session, idle_days: int = 14) -> tuple[dict[Key, Action], Proposal | None]:
    """Actions wanted right now, keyed for matching against jobs. Whether each may run
    without the user is a separate question (Automation.decide)."""
    proposal = current_proposal(session, idle_days)
    if proposal is None:
        return {}, None
    arts, tiers = ids(session)
    return {key_of(a, arts, tiers): a for a in proposal.actions}, proposal


def snoozed(last: TransferJob | None, settings: auto.Automation, rule: str) -> bool:
    """The user dismissed or cancelled this rule's last job recently: leave it alone."""
    if last is None or rule in auto.APPROVED_RULES or last.state != JobState.cancelled:
        return False
    said = last.detail or ""
    # "cancelled; ...": the user cancelled it, and its agent went silent before it stopped
    # (dispatch.expire).
    if not said.endswith("by the user") and not said.startswith("cancelled; "):
        return False
    if last.finished is None:
        return False
    return utcnow() - last.finished < dt.timedelta(days=settings.dismiss_days)


Decision = Literal["queue", "propose", "hold"]


def decide(action: Action, parent: JobState | None, settings: auto.Automation) -> Decision:
    """What a pass does with a wanted action. A removal that only makes room for a promotion
    follows that promotion's job, in state `parent`: it is not approved before the promotion
    is."""
    if action.enables is None:
        return settings.decide(action.rule)
    if parent in OPEN_JOB_STATES:
        return "queue"
    return "propose" if parent == JobState.proposed else "hold"


def parent_key(action: Action, arts: dict[str, int], tiers: dict[str, int]) -> Key | None:
    """The copy that a removal made only to fit it follows (`Action.enables`)."""
    return ("copy", arts[action.enables], tiers[action.tier]) if action.enables else None


def reviewed(job: TransferJob) -> bool:
    """Whether each pass asks again if the job is still wanted: one nothing runs yet, unless
    the user's click, or approval of a download in place of a copy, stands behind it."""
    if job.op == REPAIR and job.state == JobState.proposed:
        return False   # the update rule's: apply_update.run withdraws it
    return job.state in (JobState.queued, JobState.proposed) and (
        job.op not in USER_OPS or (job.rule == REDOWNLOAD and job.state == JobState.proposed))


def unwanted(action: Action | None, decision: Decision | None) -> bool:
    """A job nothing runs yet is withdrawn: no rule wants its action, or the promotion it
    makes room for is not going ahead."""
    return action is None or (action.enables is not None and decision == "hold")


def change_open(session: Session, job: TransferJob, **values) -> bool:
    """Change a job nothing runs yet, unless its state changed since it was read: an agent
    may have claimed it, or the user approved or cancelled it, in the same moment. One
    conditional UPDATE, so a job that runs is never ended here. The job is read again."""
    got = session.execute(
        update(TransferJob)
        .where(TransferJob.id == job.id, TransferJob.state == job.state)
        .values(**values).execution_options(synchronize_session=False))
    session.refresh(job)
    return got.rowcount == 1


def reconcile(session: Session, idle_days: int = 14) -> Reconciled:
    """Bring the job list in line with what is wanted: propose or queue a job for each
    wanted action that has none, and withdraw proposed and queued jobs nobody wants any
    more (the assignment changed, a rule was switched off, or a guard now blocks them)."""
    out = Reconciled()
    # One at a time: a worker pass and a request in the same moment would each make a job for
    # the same action. The write holds the row (on SQLite, the database) until the commit.
    session.execute(update(Tier).where(Tier.role == TierRole.serving).values(id=Tier.id)
                    .execution_options(synchronize_session=False))
    moves.settle(session)
    out.cancelled += _withdraw_failed_of_removed(session)
    _forget_missing_of_removed(session)
    session.flush()
    # Read before the actions, since an agent may end a job in between: that one then still
    # counts as open here, and is not made a second time from copies read before it ended.
    jobs = session.scalars(select(TransferJob).order_by(TransferJob.id)).all()
    actions, proposal = wanted(session, idle_days)
    if proposal is None:
        out.warnings.append("no serving tier: nothing is moved")
        session.commit()
        return out
    out.waiting, out.warnings = proposal.blocked, proposal.warnings
    settings = auto.load(session)
    arts, tiers = ids(session)
    latest: dict[Key, TransferJob] = {(j.op, j.artifact_id, j.tier_id): j for j in jobs}

    def decision_on(action: Action) -> Decision:
        parent = latest.get(parent_key(action, arts, tiers))
        return decide(action, parent.state if parent is not None else None, settings)

    for job in jobs:
        if not reviewed(job):
            continue
        action = actions.get((job.op, job.artifact_id, job.tier_id))
        if job.op == "copy" and refresh_source(session, job, action, proposal):
            continue  # still wanted, but no verified source
        decision = decision_on(action) if action is not None else None
        if unwanted(action, decision):
            why = ("no longer needed, or blocked by a guard" if action is None else
                   f"the promotion of {action.enables} it made room for is not going ahead")
            if change_open(session, job, state=JobState.cancelled, finished=utcnow(),
                           detail=limits.cut(why, TransferJob.detail)):
                out.cancelled.append(job)
            continue
        if job.state == JobState.proposed and decision == "queue" and change_open(
                session, job, state=JobState.queued):
            out.queued.append(job)   # the rule is now automatic, or the promotion approved

    # Promotions before the removals that make room for them, so those can follow them.
    for key, action in sorted(actions.items(), key=lambda kv: kv[1].enables is not None):
        last = latest.get(key)
        if last is not None and last.state in (*OPEN_JOB_STATES, JobState.proposed):
            continue
        if last is not None and last.state == JobState.failed:
            continue  # it stays for the user's Retry: no pass makes it again
        decision = decision_on(action)
        if decision == "hold" or snoozed(last, settings, action.rule):
            continue
        job = TransferJob(
            op=action.op, artifact_id=key[1], tier_id=key[2],
            source_tier_id=tiers.get(action.source_tier) if action.source_tier else None,
            rule=action.rule, reason=limits.cut(action.reason, TransferJob.reason),
            bytes_total=action.bytes,
            state=JobState.queued if decision == "queue" else JobState.proposed,
        )
        session.add(job)
        latest[key] = job
        (out.queued if decision == "queue" else out.proposed).append(job)
    session.commit()
    return out


def _forget_missing_of_removed(session: Session) -> None:
    """A copy marked missing has no file to delete, so the removal of its model is done there:
    the record goes without a job (docs/tiering.md, "Storage that was replaced")."""
    for row in session.scalars(select(Copy).join(Artifact).where(
            Copy.state == CopyState.missing, Artifact.removed_at.is_not(None))).all():
        row.artifact.copies.remove(row)   # delete-orphan


def _withdraw_failed_of_removed(session: Session) -> list[TransferJob]:
    """Cancel the failed jobs of models removed from the library: nothing but a removal runs
    for one (`_not_removed`), so none of them can be retried. A failed removal stays, for the
    user's Retry finishes it. On every pass, so jobs an older version left go as well.

    No copy record changes here: what a job left on its tier goes with the removal of that
    copy, and what a download fetched, kept for a Retry, goes on the cleanup list. The reason
    it failed is kept behind "cancelled; ", as for a claim that ran out while cancelling, so a
    late result is still taken (dispatch.apply) and files it placed get a copy record."""
    from modelharbor.tiers import dispatch

    why = "; the model was removed from the library"
    room = limits.size(TransferJob.detail) - len(why)
    jobs = list(session.scalars(
        select(TransferJob).join(Artifact, TransferJob.artifact_id == Artifact.id).where(
            TransferJob.state == JobState.failed, TransferJob.op != "remove",
            Artifact.removed_at.is_not(None))))
    out = []
    for job in jobs:
        detail = "; ".join(filter(None, ("cancelled", job.detail)))[:room] + why
        # A late result may end it in the same moment (dispatch.apply): that one stands.
        if not change_open(session, job, state=JobState.cancelled, finished=utcnow(),
                           detail=detail):
            continue
        if job.op == DOWNLOAD:
            dispatch._cleanup(session, job.tier_id, job.staging)
        out.append(job)
    return out


def queue_import(session: Session, artifact: Artifact, tier: Tier, found: FoundModel,
                 row: Copy | None) -> TransferJob:
    """Queue the import of a found model as a copy of `artifact` on the tier it is on. The
    caller has checked that the artifact has no verified copy there."""
    _mark_transferring(session, artifact, tier, row)
    found.state, found.artifact = FoundState.importing.value, artifact
    found.import_error = None
    where = found.path or "the tier folder"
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


def release_import(session: Session, job: TransferJob, error: str | None = None) -> None:
    """An import did not finish: nothing was moved, so no copy exists and the found model
    waits for the user again, with `error` as the reason when it failed."""
    row = _copy_row(session, job)
    if row is not None and row.state != CopyState.verified:
        session.delete(row)
    found = importing(session, job)
    if found is not None:
        found.state = FoundState.new.value
        found.import_error = limits.cut(error, FoundModel.import_error)


def _in_use_elsewhere(session: Session, artifact_id: int, job_id: int) -> bool:
    """Anything but this one job refers to the artifact: a copy record, another job, a
    newer or older revision, a dependency link to it, an engine profile or report, a move
    request, or usage. A front door's workload names an alias, not a row."""
    from modelharbor.catalog.models import (
        Dependency,
        EngineProfile,
        EngineState,
        MoveRequest,
        UsageEvent,
        UsageHour,
    )

    checks = [
        select(Copy.id).where(Copy.artifact_id == artifact_id),
        select(TransferJob.id).where(TransferJob.artifact_id == artifact_id,
                                     TransferJob.id != job_id),
        select(Artifact.id).where(Artifact.superseded_by_id == artifact_id,
                                  Artifact.id != artifact_id),
        select(Dependency.id).where(Dependency.requires_id == artifact_id),
        select(EngineProfile.id).where(EngineProfile.artifact_id == artifact_id),
        select(EngineState.id).where(EngineState.artifact_id == artifact_id),
        select(MoveRequest.id).where(MoveRequest.artifact_id == artifact_id),
        select(UsageEvent.id).where(UsageEvent.artifact_id == artifact_id),
        select(UsageHour.id).where(UsageHour.artifact_id == artifact_id),
    ]
    return any(session.scalars(q.limit(1)).first() is not None for q in checks)


def _old_workload_row(session: Session, artifact_id: int) -> str | None:
    """Why the artifact's row cannot be deleted: a row of the `workload` table points to it.
    Older versions made that table and nothing reads it any more (ADR 0007), but one still in
    the database keeps its foreign key. It is never changed here, so the reason names the
    manual step (docs/architecture.md, "The old workload table")."""
    if not inspect(session.connection()).has_table("workload"):
        return None
    row = session.execute(text("SELECT id FROM workload WHERE artifact_id = :id LIMIT 1"),
                          {"id": artifact_id}).first()
    if row is None:
        return None
    return ("its registry entry stays: a row of the unused workload table, left by an older "
            "version, points to it. Drop that table by hand "
            '(docs/architecture.md, "The old workload table")')


def drop_import_entry(session: Session, job: TransferJob) -> bool:
    """An import that ended with no copy (failed, refused by the agent, or cancelled) takes
    the registry entry it wrote with it, so a found model that was not imported leaves no
    entry behind and its name stays free (issue 113). Only an entry this import wrote
    (`wrote_entry`), and only while nothing else refers to it (`_in_use_elsewhere`); an
    artifact that was in the registry before the import is never deleted, nor a removed
    one. The job record goes too: it cannot outlive its artifact. The found model keeps
    what a failed import read (`hashes`, `import_error`). True when the entry went."""
    if job.op != IMPORT or not job.wrote_entry:
        return False
    return _drop_entry(session, job)


def _drop_entry(session: Session, job: TransferJob) -> bool:
    """Delete the registry entry `job` wrote, and the job, unless anything else refers to
    the entry or it was removed. True when it went."""
    art = job.artifact
    session.flush()
    if art.removed or _in_use_elsewhere(session, art.id, job.id):
        return False
    if why := _old_workload_row(session, art.id):
        log.warning("job %s, %s: %s", job.id, art.label, why)
        room = limits.size(TransferJob.detail) - len(why) - 2   # a long error is what is cut
        job.detail = f"{(job.detail or '')[:room]}; {why}"
        return False
    for found in session.scalars(select(FoundModel).where(FoundModel.artifact_id == art.id)):
        found.artifact = None
    session.expire(art, ["copies"])   # a copy record deleted above may still be listed
    session.delete(job)
    session.delete(art)
    session.flush()
    return True


def _not_removed(job: TransferJob) -> None:
    """Nothing but its removal runs for an artifact removed from the library."""
    if job.op != "remove" and job.artifact.removed:
        raise ValueError(f"{job.artifact.label} was removed from the library: download it "
                         "again to restore it")


def source_wait(job: TransferJob, action: Action | None,
                proposal: Proposal | None) -> str | None:
    """Why a copy job still wanted waits for a source, or None."""
    if proposal is None or (action is not None and action.source_tier):
        return None
    # A download proposal cannot spend an existing copy approval. Keep that
    # approval while the route is missing, until a download actually starts.
    if job.state == JobState.queued and any(
        a.rule == REDOWNLOAD and a.alias == job.artifact.label and a.tier == job.tier.name
        for a in proposal.actions
    ):
        return "waiting: no agent can copy from a verified source"
    return next((b.reason for b in proposal.blocked
                 if b.op == "copy" and b.alias == job.artifact.label
                 and b.tier == job.tier.name
                 and (isinstance(b, SourceWait) or waits_for_transfer(b))), None)


def refresh_source(session: Session, job: TransferJob, action: Action | None,
                   proposal: Proposal | None) -> bool:
    """Use the current policy route before choosing an agent. True if waiting for a source.
    A policy pass may race a claim, so never rewrite a running job's source."""
    detail = None
    if action is not None and action.source_tier:
        if job.source_tier and job.source_tier.name == action.source_tier:
            return False
        source_id = session.scalars(select(Tier.id).where(Tier.name == action.source_tier)).one()
    else:
        detail = source_wait(job, action, proposal)
        if detail is None:
            return False
        source_id = None
        if job.source_tier_id is None and job.detail == detail:
            return True
    session.execute(update(TransferJob)
                    .where(TransferJob.id == job.id, TransferJob.state == job.state)
                    .values(source_tier_id=source_id, detail=detail)
                    .execution_options(synchronize_session=False))
    session.refresh(job)
    return source_id is None


def refresh_repair(session: Session, job: TransferJob, action: Action) -> None:
    """Where a queued repair takes its files from now: another copy may have got them since,
    or lost them. None is the source. Never rewrites a job that was claimed meanwhile."""
    source = session.scalars(select(Tier.id).where(
        Tier.name == action.source_tier)).one() if action.source_tier else None
    if (job.source_tier_id, job.bytes_total) != (source, action.bytes):
        change_open(session, job, source_tier_id=source, bytes_total=action.bytes)


def _refresh_copy(session: Session, job: TransferJob, idle_days: int) -> None:
    """Approval and Retry keep the exact artifact and destination, not the source."""
    if job.op != "copy":
        return
    actions, proposal = wanted(session, idle_days)
    action = actions.get((job.op, job.artifact_id, job.tier_id))
    refresh_source(session, job, action, proposal)


def approve(session: Session, job: TransferJob, idle_days: int = 14) -> None:
    """The user approves a proposed job; an agent may now run it. A download in place of a
    copy (rule `redownload`) then downloads the artifact's locked commit, like a Download
    click: its copy on the tier is marked transferring."""
    if job.state != JobState.proposed:
        raise ValueError(f"a {job.state.value} job cannot be approved")
    _not_removed(job)
    if job.rule == UPDATE and job.op in (DOWNLOAD, REPAIR):
        # Approved through apply_update.approve, which reads the source and moves the alias or
        # completes the lock.
        raise ValueError("an update is approved with POST /api/jobs/<id>/approve")
    if job.op == DOWNLOAD and job.rule == DOWNLOAD_REQUEST:
        _check_request(session, job)
        _mark_transferring(session, job.artifact, job.tier, _copy_row(session, job))
        archive = session.scalars(select(Tier).where(Tier.role == TierRole.archive)).first()
        if archive is not None and job.tier_id != archive.id:
            # Approving it is the Download click, which also approves the copy to the
            # archive tier once the download verifies (docs/tiering.md, rule 9).
            job.artifact.archive_approved = True
    elif job.op == DOWNLOAD:
        _check_redownload(session, job)
        _mark_transferring(session, job.artifact, job.tier, _copy_row(session, job))
    job.state, job.detail = JobState.queued, None
    _refresh_copy(session, job, idle_days)
    session.commit()


def _check_request(session: Session, job: TransferJob) -> None:
    """A requested download is still one a Download click could start: its artifact is
    current, no other download of the alias is open and the tier has no copy of it."""
    art = job.artifact
    if art.superseded:
        raise ValueError(f"{art.label} is superseded by a newer revision")
    busy = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op == DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if busy is not None:
        raise ValueError(f"{art.alias} is already downloading to {busy.tier.name}")
    row = _copy_row(session, job)
    if row is not None and row.state != CopyState.missing:
        raise ValueError(f"{job.tier.name} already has a copy of {art.label} ({row.state.value})")


def _check_redownload(session: Session, job: TransferJob) -> None:
    """A proposed download is still one the source can serve as locked."""
    art = job.artifact
    if art.superseded:
        raise ValueError(f"{art.label} is superseded by a newer revision")
    if art.source == "local":
        raise ValueError(f"{art.label} is a local artifact: it has no source to download from")
    if not art.revision or not art.files or not all(f.sha256 for f in art.files):
        raise ValueError(f"{art.label}'s lock lacks a commit or a file's sha256")
    # Every revision of an alias shares one folder per tier, so one download at a time, as
    # for a Download click (api/downloads.py).
    busy = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op == DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if busy is not None:
        raise ValueError(f"{art.alias} is already downloading to {busy.tier.name}")
    row = _copy_row(session, job)
    # A partial copy is what the download is to replace, as a copy would have been.
    if row is not None and row.state not in (CopyState.missing, CopyState.partial):
        raise ValueError(f"{job.tier.name} already has a copy of {art.label} ({row.state.value})")


def list_jobs(session: Session, limit: int = 50) -> list[TransferJob]:
    """Newest first: every job that waits for an agent or for the user (proposed, queued,
    running, cancelling or failed), however old, and the newest `limit` of the others, which
    are done or cancelled. A failed job with a newer one for the same operation, artifact and
    tier counts with those others: the newer one stands for the action now, as in `reconcile`,
    so the old failure leaves the list as a finished job does.

    The table only grows and the Transfers page polls, so only the jobs listed are loaded."""
    query = select(TransferJob).options(
        selectinload(TransferJob.artifact), selectinload(TransferJob.tier),
        selectinload(TransferJob.source_tier))
    latest = select(func.max(TransferJob.id)).group_by(
        TransferJob.op, TransferJob.artifact_id, TransferJob.tier_id).correlate(None)
    waiting = session.scalars(query.where(or_(
        TransferJob.state.in_((*OPEN_JOB_STATES, JobState.proposed)),
        and_(TransferJob.state == JobState.failed, TransferJob.id.in_(latest))))).all()
    # By id, not by state: a job that ends between the two reads is listed once, not lost.
    others = session.scalars(query.where(TransferJob.id.not_in([j.id for j in waiting]))
                             .order_by(TransferJob.id.desc()).limit(limit)).all()
    return sorted((*waiting, *others), key=lambda j: j.id, reverse=True)


def cancel(session: Session, job: TransferJob) -> None:
    """Cancel a queued job. A copy, download or import may also be cancelled while
    running: it becomes cancelling, and the agent running it stops, cleans up and reports,
    which makes it cancelled. A failed download may be cancelled to give up its partial
    copy, and a failed import to dismiss it (issue 103): it is not retried, and while it
    stands Remove model is refused. An import that ends here with no copy takes the
    registry entry it wrote with it (`drop_import_entry`), its job record included."""
    allowed = {DOWNLOAD: (JobState.queued, JobState.proposed, JobState.running,
                          JobState.failed),
               IMPORT: (JobState.queued, JobState.running, JobState.failed),
               REPAIR: (JobState.queued, JobState.proposed, JobState.running),
               "copy": (JobState.queued, JobState.proposed, JobState.running)}.get(
                   job.op, (JobState.queued, JobState.proposed))
    if job.state == JobState.cancelling:
        return
    if job.rule == REMOVE_MODEL:
        # The user's confirmed Remove model approved it, and the artifact stays removed:
        # cancelled, it would be queued again. Download again restores the model instead.
        raise ValueError("a removal that Remove model started cannot be cancelled")
    if job.rule == PROJECTOR:
        # The lock lists one projector already; the choice approved removing these files.
        raise ValueError("the removal of projector files a choice gave up cannot be cancelled")
    if job.state not in allowed:
        raise ValueError(f"a {job.state.value} job cannot be cancelled")
    proposed_update = job.rule == UPDATE and job.state == JobState.proposed
    # A proposed download request approved nothing, so dismissing it revokes nothing.
    proposed_request = job.rule == DOWNLOAD_REQUEST and job.state == JobState.proposed
    if (job.op == DOWNLOAD and job.rule != REDOWNLOAD and not proposed_update
            and not proposed_request) or (job.op == "copy" and job.rule == "download"):
        # The user gave up the download, or the archive copy its click approved: from now on
        # the archive rule proposes that copy, by its own mode. A cancelled archive copy
        # also counts as a dismissal of it. (A proposed update is on the older revision,
        # which keeps its own approval; dismissing it snoozes that commit, apply_update.)
        job.artifact.archive_approved = None
    if job.op == "copy" and job.rule == UPDATE_COPY:
        # The user gave up replacing the older revision: rule 12 copies no further, and the
        # older copies stay until a rule or the user removes them.
        job.artifact.update_approved = None
    if job.op != "remove" and release.by_user(job):
        # Nor is a loaded model unloaded for a later job of that update.
        job.artifact.updated_by_user = None
    if job.state == JobState.running:
        job.state = JobState.cancelling
        job.detail = "cancelling: waiting for the agent to stop"
        session.commit()
        return
    dismissed = job.state == JobState.proposed
    if job.op == DOWNLOAD and job.state not in (JobState.running, JobState.proposed):
        # Only the record goes here. Staged files are deleted by an agent, never a request:
        # the folder goes on the cleanup list.
        row = _copy_row(session, job)
        if row is not None and row.state != CopyState.verified:
            session.delete(row)
        if job.staging:
            from modelharbor.catalog.models import StagingCleanup

            session.add(StagingCleanup(tier_id=job.tier_id, folder=job.staging))
    if job.op == IMPORT and job.state == JobState.queued:
        release_import(session, job)
    # A failed import already put its found model back and left a copy record only where
    # files moved (partial): that record stays, for Remove model to clear.
    job.state, job.finished = JobState.cancelled, utcnow()
    job.detail = "dismissed by the user" if dismissed else "cancelled by the user"
    drop_import_entry(session, job)
    if dismissed and job.rule == DOWNLOAD_REQUEST and job.wrote_entry:
        # A dismissed download request leaves no registry entry behind, as an import that
        # ends with no copy does.
        _drop_entry(session, job)
    session.commit()


def retry(session: Session, job: TransferJob, idle_days: int = 14) -> None:
    if job.state != JobState.failed and not retries.pending(job):   # pending: at once
        raise ValueError(f"a {job.state.value} job cannot be retried")
    if job.op == IMPORT:
        raise ValueError("a failed import is started again from the found models list; "
                         "cancel it to dismiss it")
    _not_removed(job)
    if job.op == DOWNLOAD:
        row = _copy_row(session, job)
        if row is not None and row.state == CopyState.verified:
            raise ValueError(f"{job.tier.name} already has a verified copy")
        _mark_transferring(session, job.artifact, job.tier, row)
    job.state, job.detail, job.finished, job.bytes_done = JobState.queued, None, None, 0
    # A new claim id is given at the next claim, so a late result of the old one is refused.
    job.claim_id = job.lease_until = job.not_before = job.wait_reason = None
    job.agent_id, job.releases, job.retries = None, 0, None
    _refresh_copy(session, job, idle_days)
    session.commit()


def fail_interrupted(session: Session, staging_dir: str = ".modelharbor-staging",
                     running: Collection[str] | None = None) -> int:
    """End the jobs and scans the local agent had claimed and nothing runs any more: a job as
    failed (one the user cancelled, as cancelled), a scan as failed. `running` is None at the
    start of the service, when none of them runs; between its jobs the agent passes the
    claims it still has in hand, and those are left alone (LocalAgent.settle). A copy record
    a job had begun to change files of is unconfirmed, as after a lost host agent. Host
    agents' jobs and scans keep their lease (docs/host-agent.md). Returns how many ended."""
    from modelharbor.catalog.models import (
        CLAIMED_JOB_STATES,
        Scan,
        ScanState,
        StagingCleanup,
    )
    from modelharbor.tiers import dispatch

    mine = running or ()
    ended = 0
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state.in_(CLAIMED_JOB_STATES), TransferJob.agent_id.is_(None))).all():
        if job.claim_id in mine:
            continue
        cancelling = job.state == JobState.cancelling
        # A conditional UPDATE, so a claim that ends or is cancelled meanwhile stays as it is.
        got = session.execute(
            update(TransferJob)
            .where(TransferJob.id == job.id, TransferJob.state == job.state,
                   TransferJob.claim_id == job.claim_id)
            .values(state=JobState.cancelled if cancelling else JobState.failed,
                    finished=utcnow(), detail=(
                        "cancelled by the user" if cancelling else
                        "interrupted: the service stopped while this job was running"
                        if running is None else
                        "interrupted: the local agent ended this job early, and how it ended "
                        "could not be saved"))
            .execution_options(synchronize_session=False))
        if got.rowcount != 1:
            continue
        session.refresh(job)
        ended += 1
        begun = job.untouched is False   # to delete, replace or move files
        if begun or job.op == "remove":
            # A removal claimed by an older version did not record it, so its files may be gone.
            dispatch.unconfirm(session, job)
        if job.op == IMPORT:
            _end_import(session, job, begun, None if cancelling else job.detail)
            continue
        row = _copy_row(session, job)
        if job.op in ("copy", REPAIR) or (job.op == DOWNLOAD and cancelling):
            # A copy does not resume, nor does a cancelled download: its staging goes.
            folder = job.staging or f"{staging_dir}/job{job.id}"
            if session.scalar(select(StagingCleanup).where(
                    StagingCleanup.tier_id == job.tier_id,
                    StagingCleanup.folder == folder)) is None:
                session.add(StagingCleanup(tier_id=job.tier_id, folder=folder))
        if row is not None and row.state == CopyState.transferring \
                and job.op not in (TRIM, REPAIR):
            if job.op == DOWNLOAD and not cancelling:
                row.state = CopyState.partial  # staging is kept, so a retry resumes
            else:
                session.delete(row)  # nothing was renamed into place: no copy exists
    for scan in session.scalars(select(Scan).where(
            Scan.state == ScanState.running.value, Scan.agent_id.is_(None))).all():
        if scan.claim_id in mine:
            continue
        # It changed no file, so nothing is unconfirmed; the user scans again.
        why = ("the service stopped while this scan was running" if running is None else
               "the local agent ended this scan early, or its result could not be saved")
        got = session.execute(
            update(Scan)
            .where(Scan.id == scan.id, Scan.state == ScanState.running.value,
                   Scan.claim_id == scan.claim_id)
            .values(state=ScanState.failed.value, finished=utcnow(),
                    detail=f"interrupted: {why}; nothing was recorded: scan again")
            .execution_options(synchronize_session=False))
        session.refresh(scan)
        ended += got.rowcount
    session.commit()
    return ended


def _end_import(session: Session, job: TransferJob, begun: bool, error: str | None) -> None:
    """An import nothing runs any more. Once it had begun to move files, some may be in the
    library folder: `dispatch.unconfirm` left its copy record there as partial."""
    if begun:
        found = session.scalars(select(FoundModel).where(
            FoundModel.artifact_id == job.artifact_id, FoundModel.tier_id == job.tier_id,
            FoundModel.state == FoundState.new.value)).first()
        if found is not None:
            found.import_error = limits.cut(error, FoundModel.import_error)
    else:
        release_import(session, job, error)
    drop_import_entry(session, job)

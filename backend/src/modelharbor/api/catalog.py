"""Catalog endpoints."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session, selectinload

from modelharbor.api import deps
from modelharbor.api.jobs import JobOut, wake
from modelharbor.api.jobs import _out as job_out
from modelharbor.catalog import (
    draft_links,
    engine_support,
    library_dates,
    limits,
    serving,
    speech_files,
    updates,
)
from modelharbor.catalog import tags as tagging
from modelharbor.catalog.artifact_type import asks_first
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.importer import import_registry
from modelharbor.catalog.models import (
    NOTE_MAX,
    OPEN_JOB_STATES,
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    DependencyKind,
    JobState,
    RevisionEvent,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.sources.base import OtherFile, Source
from modelharbor.sources.model_type import ModelType
from modelharbor.tiers import automatic, projectors, removal, roots, unwatched
from modelharbor.tiers import automation as auto
from modelharbor.tiers.dispatch import copy_filename_problem
from modelharbor.tiers.jobs import reconcile
from modelharbor.tiers.state import InUse, in_use_reasons, with_dependencies

router = APIRouter(prefix="/api/catalog", tags=["catalog"])
SessionDep = Annotated[Session, Depends(get_session)]


class CopyOut(BaseModel):
    tier: str
    state: str
    path: str  # the copy's folder in the tier's own style
    filename_problem: str | None = None
    path_mismatch: bool = False  # recorded outside the tier root: no job runs on it
    # Projector files it still has beyond the lock, until a transfer job has removed them
    # (docs/tiering.md, "Choosing one projector").
    extra_files: list[str] = []
    # Files of the lock it does not have yet, until a transfer job has added them
    # (docs/tiering.md, "Files missing at the same commit").
    missing_files: list[str] = []


class FileOut(BaseModel):
    path: str
    size: int
    sha256: str | None


class ArchiveOut(BaseModel):
    """Whether the artifact has its archive copy (docs/tiering.md, "Archive tier")."""

    state: Literal["archived", "not archived yet", "waiting"]
    detail: str | None = None  # what the copy is doing, or why it waits


class InUseOut(BaseModel):
    """One reason the artifact is in use; the in-use guard reads the same rows."""

    kind: Literal["loaded", "profile", "workload", "dependency"]
    name: str  # the engine, "engine/profile", the workload, or the model that needs it


class EngineSupportOut(BaseModel):
    """Whether the artifact works with one engine type (docs/host-agent.md, "Engine
    support"). The hint the front door reads lists the verified and compatible types."""

    type: str
    state: Literal["incompatible", "verified", "compatible", "unknown"]
    last_seen: str | None  # when an engine of the type last reported it loaded
    works: bool = False    # the user set the type as working with it
    needs_draft: bool = False  # splash only: not offered until the model has a linked draft


class UpdateOut(BaseModel):
    """The last update check (docs/tiering.md, "Updates")."""

    state: Literal["current", "available", "held", "retired", "error"]
    latest_revision: str | None  # the latest commit seen; kept from before on an error
    files: list[str]             # the paths that differ from the lock
    checked_at: str
    error: str | None = None     # the source's reason, with state "error"
    # Separate model files the source has in this variant and the model does not: no update,
    # and only a Download adds them (docs/tiering.md, "An entry's own model files").
    other_files: list[OtherFile] = []
    # With the update rule on automatic, this update still waits for the user's approval: an
    # embedding model, or a model type the source has not settled.
    asks_first: bool = False


class ArtifactOut(BaseModel):
    id: int
    alias: str
    label: str  # alias, or alias@revision when superseded
    superseded: bool
    superseded_by: str | None  # label of the newer artifact
    protected: bool
    held: bool  # Hold revision: another commit is refused and offered as a new alias
    folder: str  # its folder on every tier, relative to the tier root, with `/`
    repo: str
    revision: str | None
    format: str
    quantization: str | None
    model_type: ModelType = "unknown"  # what it produces, as its source says; a hint
    role: str
    total_bytes: int | None
    # When the alias was added to the library and when it moved to its current revision
    # (catalog/library_dates.py), the same for every revision of the alias. None: not known.
    added: str | None = None
    updated: str | None = None
    storage_policy: str  # derived from the assigned tier
    assigned_tier: str | None  # None: automatic placement
    assigned_tier_id: int | None
    personal_use: bool
    engines: list[str]
    purpose: list[str]
    copies: list[CopyOut]
    dependencies: list[str]
    follows: list[str]  # the models whose tier this dependency takes; empty for others
    files: list[FileOut]  # the lock
    note: str | None  # the user's own text; read-only on a superseded artifact
    tags: list[str] = []  # the user's own tags; read-only on a superseded artifact
    last_used: str | None = None   # last time an engine or client reported it used
    requests_30d: int = 0          # requests over 30 days (estimates included)
    loaded_on: list[str] = []      # engines that report it loaded now
    in_use: list[InUseOut] = []    # why it is in use; empty when it is not, or not known
    # Why its use is not known: it has a copy on a serving tier whose engines nothing
    # watches, and nothing else puts it in use. None: `in_use` says all there is.
    in_use_unknown: str | None = None
    # None with no archive tier, for a superseded artifact without an archive copy, and for
    # a removed one
    archive: ArchiveOut | None = None
    # Remove model: "removing" while copy records remain (their removal jobs are queued,
    # running, waiting or failed), "removed" once none does; None while in the library.
    removed: Literal["removing", "removed"] | None = None
    removed_at: str | None = None
    update: UpdateOut | None = None  # None until the update check has looked at it
    # Why the front door is not offered it: its assignment, or its files or dependencies
    # (docs/host-agent.md, "Front door hooks"). None too while no agent lists a front door.
    not_offered: str | None = None
    # The vision projectors to choose one of, the default first; empty when its lock has none
    # or one (docs/tiering.md, "Choosing one projector").
    choose_projector: list[FileOut] = []
    # A speech model: "codec" while it needs one and none is linked, "more" when nothing says
    # that its own files are all it needs.
    needs: Literal["codec", "more"] | None = None
    engine_support: list[EngineSupportOut] = []  # every engine type, with its state


def update_out(a: Artifact) -> UpdateOut | None:
    if a.update_checked_at is None or a.update_state is None:
        return None
    return UpdateOut(state=a.update_state, latest_revision=a.update_revision,
                     files=list(a.update_files or []),
                     checked_at=a.update_checked_at.isoformat(), error=a.update_error,
                     other_files=[OtherFile(**o) for o in a.update_others or []],
                     asks_first=asks_first(a.model_type))


def _offered_from(session: Session) -> Tier | None:
    """The serving tier, when an agent lists a front door that could be offered its models."""
    from modelharbor.tiers.engines import front_doors

    return session.scalars(select(Tier).where(
        Tier.role == TierRole.serving)).first() if front_doors(session) else None


def _front_door_roles(session: Session) -> frozenset[str]:
    """The roles a front door knew when it last asked, for the reasons shown here."""
    from modelharbor.tiers.engines import front_doors

    agents = [session.get(Agent, i) for i, _ in front_doors(session) if i is not None]
    return serving.BASE_ROLES.union(*(a.front_door_roles or () for a in agents if a))


@dataclass
class Usage:
    requests: dict[int, int]
    loaded: dict[int, list[str]]
    in_use: dict[int, list[InUse]]
    offered_from: Tier | None = None   # the serving tier, when an agent lists a front door
    unwatched: unwatched.Unwatched | None = None
    settings: Settings | None = None
    roles: frozenset[str] = serving.BASE_ROLES   # those the front door knows

    @classmethod
    def read(cls, session: Session, cfg: Settings) -> Usage:
        from modelharbor.catalog.models import EngineState
        from modelharbor.tiers.engines import counted, requests_since

        loaded: dict[int, list[str]] = {}
        for row in session.scalars(select(EngineState).where(
                EngineState.loaded.is_(True), counted(EngineState.agent_id))):
            if row.artifact_id is not None:
                loaded.setdefault(row.artifact_id, []).append(row.engine)
        since = utcnow() - dt.timedelta(days=30)
        return cls(requests=requests_since(session, since), loaded=loaded,
                   in_use=with_dependencies(session, in_use_reasons(session)),
                   offered_from=_offered_from(session),
                   unwatched=unwatched.serving_tier(session, cfg), settings=cfg,
                   roles=_front_door_roles(session))

    def unknown(self, a: Artifact) -> str | None:
        return self.unwatched.reason if removal.use_unknown(
            a, self.unwatched, self.in_use) else None


_JOB_WORDS = {"proposed": "copy proposed: waits for your approval", "queued": "copy queued",
              "running": "copying", "cancelling": "copy being cancelled"}
# A download from the source in place of a copy (rule redownload, docs/tiering.md).
_DOWNLOAD_WORDS = {"proposed": "download from the source proposed in place of a copy: waits "
                               "for your approval", "queued": "download queued",
                   "running": "downloading", "cancelling": "download being cancelled"}


def archive_states(session: Session, rows: list[Artifact], idle_days: int = 14,
                   cfg: Settings | None = None) -> dict[int, ArchiveOut]:
    """Each artifact's archive state: archived (its archive copy is verified), not archived
    yet (a copy is proposed, queued or running, or nothing plans one), or waiting with the
    reason a guard gives. The detail says when the copy there is only partial, and when its
    failed job waits for Retry. Empty with no archive tier."""
    archive = session.scalars(select(Tier).where(Tier.role == TierRole.archive)).first()
    if archive is None:
        return {}
    out: dict[int, ArchiveOut] = {}
    jobs = {j.artifact_id: j for j in session.scalars(
        select(TransferJob).where(
            TransferJob.tier_id == archive.id, TransferJob.op.in_(("copy", "download")),
            TransferJob.state.in_((*OPEN_JOB_STATES, JobState.proposed)))
        .order_by(TransferJob.id))}
    rest: list[Artifact] = []
    for a in rows:
        if a.removed:
            continue   # no archive copy is wanted; the copies are being removed
        copy = next((c for c in a.copies if c.tier_id == archive.id), None)
        if copy is not None and copy.state == CopyState.verified:
            out[a.id] = ArchiveOut(state="archived")
        elif a.superseded:
            continue
        elif a.id in jobs:
            job = jobs[a.id]
            waits = job.wait_reason
            if waits is None and cfg is not None and job.state == JobState.queued:
                from modelharbor.tiers import dispatch

                waits = dispatch.runner(job, cfg)[1]
            if waits:
                out[a.id] = ArchiveOut(state="waiting", detail=waits)
            else:
                out[a.id] = ArchiveOut(state="not archived yet",
                                       detail=(_DOWNLOAD_WORDS if job.op == "download"
                                               else _JOB_WORDS).get(job.state.value,
                                                                    job.state.value))
        else:
            rest.append(a)
    if rest:
        from modelharbor.tiers.jobs import current_proposal

        proposal = current_proposal(session, idle_days)
        why = {b.alias: b.reason for b in (proposal.blocked if proposal else [])
               if b.op == "copy" and b.tier == archive.name}
        planned = {x.alias for x in (proposal.actions if proposal else [])
                   if x.op == "copy" and x.tier == archive.name}
        rule = auto.load(session).archive
        partial = {a.id for a in rest if any(
            c.tier_id == archive.id and c.state == CopyState.partial for c in a.copies)}
        failed = _failed_ops(session, archive, partial)
        for a in rest:
            state: Literal["not archived yet", "waiting"] = "not archived yet"
            detail = None
            if a.label in why:
                state, detail = "waiting", why[a.label]
            elif failed.get(a.id) == "download" or (a.id in failed and a.label in planned):
                # A failed copy no rule asks for any more would be withdrawn, not run.
                detail = f"its {failed[a.id]} failed: Retry it in Transfers"
            elif not any(c.state == CopyState.verified for c in a.copies):
                detail = "no verified copy to archive yet"
            elif rule == "off" and a.label not in planned:
                detail = "the archive rule is off"
            if a.id in partial:
                detail = "; ".join(filter(None, (
                    f"the copy on {archive.name} is partial and does not count", detail)))
            out[a.id] = ArchiveOut(state=state, detail=detail)
    return out


def _failed_ops(session: Session, tier: Tier, ids: set[int]) -> dict[int, str]:
    """Of the artifacts in `ids`, those whose last copy or download to `tier` failed and so
    waits for the user's Retry, with which of the two it was."""
    if not ids:
        return {}
    last = {j.artifact_id: j for j in session.scalars(select(TransferJob).where(
        TransferJob.tier_id == tier.id, TransferJob.op.in_(("copy", "download")),
        TransferJob.artifact_id.in_(ids)).order_by(TransferJob.id))}
    return {i: j.op for i, j in last.items() if j.state == JobState.failed}


def _out(a: Artifact, labels: dict[int, str], users: dict[int, list[Artifact]],
         usage: Usage | None = None,
         archive: dict[int, ArchiveOut] | None = None,
         dates: dict[str, library_dates.LibraryDates] | None = None) -> ArtifactOut:
    had = (dates or {}).get(a.alias)
    return ArtifactOut(
        id=a.id, alias=a.alias, label=a.label, superseded=a.superseded,
        superseded_by=labels.get(a.superseded_by_id) if a.superseded_by_id else None,
        protected=a.protected, held=bool(a.held), folder=a.library_folder, repo=a.repo,
        revision=a.revision, format=a.format,
        quantization=a.quantization, model_type=a.model_type or "unknown",
        role=a.role, total_bytes=a.total_bytes,
        added=had.added.isoformat() if had else None,
        updated=had.updated.isoformat() if had and had.updated else None,
        storage_policy=a.storage_policy.value,
        assigned_tier=a.assigned_tier.name if a.assigned_tier else None,
        assigned_tier_id=a.assigned_tier_id, personal_use=a.personal_use,
        engines=a.engines or [], purpose=a.purpose or [],
        copies=[CopyOut(tier=c.tier.name, state=c.state.value,
                        path=roots.shown(c.tier, c.path),
                        filename_problem=copy_filename_problem(c),
                        path_mismatch=bool(c.path_mismatch),
                        extra_files=[f["path"] for f in c.extra_files or ()],
                        missing_files=sorted(c.lacking))
                for c in a.copies],
        dependencies=[labels.get(d.requires_id, "?") for d in a.dependencies],
        follows=[] if a.superseded or a.removed
        else sorted(u.label for u in users.get(a.id, [])),
        files=[FileOut(path=f.path, size=f.size, sha256=f.sha256) for f in a.files],
        note=a.user_note, tags=list(a.tags or []),
        last_used=a.last_used.isoformat() if a.last_used else None,
        requests_30d=usage.requests.get(a.id, 0) if usage else 0,
        loaded_on=sorted(set(usage.loaded.get(a.id, []))) if usage else [],
        in_use=[InUseOut(kind=r.kind, name=r.name)
                for r in (usage.in_use.get(a.id, []) if usage else [])],
        in_use_unknown=usage.unknown(a) if usage else None,
        archive=(archive or {}).get(a.id),
        removed=("removing" if a.copies else "removed") if a.removed else None,
        removed_at=a.removed_at.isoformat() if a.removed_at else None,
        update=update_out(a),
        not_offered=serving.withheld(a, usage.offered_from, users.get(a.id, []),
                                     usage.settings, usage.roles)
        if usage and usage.offered_from and usage.settings else None,
        choose_projector=[] if a.superseded or a.removed else [
            FileOut(path=f.path, size=f.size, sha256=f.sha256)
            for f in serving.projectors_to_choose(a)],
        needs=speech_files.needs(a),
        engine_support=[EngineSupportOut(
            type=s.type, state=s.state.value,
            last_seen=s.last_seen.isoformat() if s.last_seen else None, works=s.works,
            needs_draft=s.needs_draft)
            for s in engine_support.support(a)],
    )


def out_one(a: Artifact, cfg: Settings) -> ArtifactOut:
    """One artifact on its own, with the labels of its dependencies looked up."""
    session = object_session(a)
    users = dependents(session) if session is not None else {}
    usage = Usage.read(session, cfg) if session is not None else None
    archive = archive_states(session, [a]) if session is not None else None
    dates = library_dates.of_aliases(session, [a.alias]) if session is not None else None
    return _out(a, {d.requires_id: d.requires.label for d in a.dependencies}, users, usage,
                archive, dates)


@router.get("/artifacts", response_model=list[ArtifactOut])
def artifacts(session: SessionDep,
              cfg: Annotated[Settings, Depends(deps.settings)]) -> list[ArtifactOut]:
    rows = session.scalars(
        select(Artifact)
        .options(selectinload(Artifact.copies), selectinload(Artifact.dependencies),
                 selectinload(Artifact.engine_evidence))
        .order_by(Artifact.alias, Artifact.superseded_by_id.is_not(None), Artifact.id)
    ).all()
    labels = {a.id: a.label for a in rows}
    users = dependents(session)
    usage = Usage.read(session, cfg)
    archive = archive_states(session, list(rows), cfg.policy.idle_days, cfg)
    dates = library_dates.of_aliases(session, [a.alias for a in rows])
    return [_out(a, labels, users, usage, archive, dates) for a in rows]


ENGINE_FIELDS = {"compatible_engines", "incompatible_engines"}   # of ArtifactPatch


class ArtifactPatch(BaseModel):
    assigned_tier_id: int | None = None  # send null for automatic placement
    protected: bool | None = None
    held: bool | None = None  # Hold revision in the Library
    note: str | None = None  # the user's note; empty or null clears it
    # Every tag the model is to have, in place of those it has; empty or null clears them.
    tags: list[str] | None = None
    # Every engine type the user marks as not working with the model, in place of those
    # marked before; empty or null clears them.
    incompatible_engines: list[str] | None = None
    # The same for the types the user sets as working with it. These are suggested to the
    # front door. A type is in one of the two lists at most.
    compatible_engines: list[str] | None = None
    # What the model is: a draft is served only with a model it is linked to.
    role: Literal["target", "draft"] | None = None


class RevisionOut(BaseModel):
    revision: str | None
    became_current: dt.datetime | None


@router.get("/artifacts/{artifact_id}/history")
def revision_history(artifact_id: int, session: SessionDep) -> list[RevisionOut]:
    """Alias history, including undated revisions known only from the catalog."""
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    rows = session.execute(
        select(Artifact.revision, RevisionEvent.became_current)
        .outerjoin(RevisionEvent)
        .where(Artifact.alias == art.alias)
        .order_by(RevisionEvent.id.desc().nulls_last(),
                  Artifact.superseded_by_id.is_(None).desc(), Artifact.id.desc())
    )
    return [RevisionOut(revision=rev, became_current=date) for rev, date in rows]


@router.patch("/artifacts/{artifact_id}", response_model=ArtifactOut)
def change_artifact(
    artifact_id: int, body: ArtifactPatch, request: Request, session: SessionDep,
    cfg: Annotated[Settings, Depends(deps.settings)],
) -> ArtifactOut:
    """Assign an artifact to a tier (or to automatic placement), set protected, or write
    the user's note, tags or engine types.

    The assignment is the approval for moving this artifact: the transfers it needs are
    queued at once and run in the background when no guard (such as in use) blocks them.
    A note and a tag are only text: writing one changes no assignment and queues nothing.
    Setting or clearing the hold (Hold revision) changes nothing else either. The engine
    types set here change only what the front door is told.
    """
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    if art.removed and (body.model_fields_set & {"assigned_tier_id", "protected", "held",
                                                  *ENGINE_FIELDS}):
        raise HTTPException(409, f"{art.label} was removed from the library: download it "
                            "again to restore it first")
    if "assigned_tier_id" in body.model_fields_set:
        if why := automatic.assignment_refusal(art, dependents(session)):
            raise HTTPException(409, why)
        tier = (session.get(Tier, body.assigned_tier_id)
                if body.assigned_tier_id is not None else None)
        if body.assigned_tier_id is not None and tier is None:
            raise HTTPException(404, f"no tier {body.assigned_tier_id}")
        art.assign(tier, by_user=True)
    if body.protected is not None and body.protected != art.protected:
        if art.superseded:
            raise HTTPException(409, "the protected mark of a superseded artifact is read-only")
        art.protected = body.protected
    if body.held is not None and body.held != art.held:
        if art.superseded:
            raise HTTPException(409, "the hold of a superseded artifact is read-only")
        if body.held and not art.revision:
            raise HTTPException(409, f"{art.alias} is not locked to a commit: there is no "
                                "revision to hold")
        art.held = body.held   # changes nothing else: no copy, assignment or job
    if "note" in body.model_fields_set:
        if art.superseded:
            raise HTTPException(409, "the note of a superseded artifact is read-only")
        note = (body.note or "").strip()
        if len(note) > NOTE_MAX:
            raise HTTPException(
                422, f"a note is at most {NOTE_MAX} characters; this one has {len(note)}")
        art.user_note = note or None
    if "tags" in body.model_fields_set:
        if art.superseded:
            raise HTTPException(409, "the tags of a superseded artifact are read-only")
        try:
            art.tags = tagging.normalise(session, body.tags or []) or None
        except tagging.TagError as e:
            raise HTTPException(422, str(e)) from e
    if body.role is not None:
        try:
            draft_links.set_role(session, art, body.role)
        except draft_links.LinkError as e:
            raise HTTPException(e.status, e.detail) from e
    if ENGINE_FIELDS & body.model_fields_set:
        if art.superseded:
            raise HTTPException(409, "the engine types of a superseded artifact are read-only")
        known = [s.type for s in engine_support.support(art)]
        for name in sorted(ENGINE_FIELDS & body.model_fields_set):
            chosen = set(getattr(body, name) or [])
            if chosen - set(known):
                raise HTTPException(422, "unknown engine type "
                                    f"{sorted(chosen - set(known))[0]!r}; the types are "
                                    f"{', '.join(known)}")
            setattr(art, name, [t for t in known if t in chosen] or None)
        both = set(art.compatible_engines or []) & set(art.incompatible_engines or [])
        if both:
            session.rollback()
            raise HTTPException(422, f"{sorted(both)[0]} is set both as working and as not "
                                "working: change both lists in one request")
    session.commit()
    session.expire_all()
    if body.model_fields_set - {"note", "tags", "held", "role", *ENGINE_FIELDS}:
        reconcile(session, cfg.policy.idle_days)
        wake(request)
    return _reread(session, cfg, artifact_id)


def _reread(session: Session, cfg: Settings, artifact_id: int) -> ArtifactOut:
    rows = session.scalars(select(Artifact).options(selectinload(Artifact.copies))).all()
    labels = {a.id: a.label for a in rows}
    art = session.get(Artifact, artifact_id)
    return _out(art, labels, dependents(session), Usage.read(session, cfg),
                archive_states(session, [art], cfg.policy.idle_days, cfg),
                library_dates.of_aliases(session, [art.alias]))


class AutomaticModelOut(BaseModel):
    id: int
    label: str
    assigned_tier: str | None


class CausedOut(BaseModel):
    """One action setting the models to automatic causes, for one of them or another model."""

    op: str
    artifact: str
    tier: str
    source_tier: str | None
    bytes: int
    rule: str
    reason: str
    # now: queued at once; approval: proposed, and the user approves it; later: no job yet
    start: Literal["now", "approval", "later"]
    note: str | None  # why it does not start, with `later`


class CausedBlockOut(BaseModel):
    op: str
    artifact: str
    tier: str
    rule: str
    reason: str


class WithdrawnOut(BaseModel):
    op: str
    artifact: str
    tier: str
    state: Literal["queued", "proposed"]


class AutomaticOut(BaseModel):
    """What setting several models to automatic would do in the next evaluation, or why it is
    refused (docs/tiering.md, "Setting several to automatic"). Things may change before the
    user confirms."""

    allowed: bool
    refusals: list[str]
    models: list[AutomaticModelOut]
    dependencies: list[str]       # they follow the models, and become automatic too
    actions: list[CausedOut]
    blocked: list[CausedBlockOut]
    withdrawn: list[WithdrawnOut]  # jobs that wait now and are no longer wanted
    warnings: list[str]
    archive_only: list[str]       # the models whose only verified copy is on the archive tier
    updates: list[str]            # retired until now, with an update the update rule left alone
    pressure: auto.Mode
    window: bool                  # a housekeeping window is set


class AutomaticIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)  # the models the user was shown


class AutomaticDoneOut(BaseModel):
    models: list[str]  # the labels of the models set to automatic


@router.get("/automatic", response_model=AutomaticOut)
def automatic_preview(ids: Annotated[list[int], Query(min_length=1, max_length=1000)],
                      session: SessionDep,
                      cfg: Annotated[Settings, Depends(deps.settings)]) -> AutomaticOut:
    """What setting these models to automatic would copy and remove, from the policy engine.
    Changes nothing."""
    p = automatic.preview(session, ids, cfg.policy.idle_days)
    serving_tier = _offered_from(session)
    roles = _front_door_roles(session)
    kept_back = [f"Automatic alone does not offer {a.label} to the front door: {why}"
                 for a in p.models if not p.refusals and serving_tier is not None
                 and (why := serving.refusal(a, serving_tier, cfg, roles)) is not None]
    return AutomaticOut(
        allowed=not p.refusals, refusals=p.refusals,
        models=[AutomaticModelOut(id=a.id, label=a.label, assigned_tier=(
            a.assigned_tier.name if a.assigned_tier else None)) for a in p.models],
        dependencies=p.dependencies,
        actions=[CausedOut(op=c.action.op, artifact=c.action.alias, tier=c.action.tier,
                           source_tier=c.action.source_tier, bytes=c.action.bytes,
                           rule=c.action.rule, reason=c.action.reason, start=c.start,
                           note=c.note) for c in p.caused],
        blocked=[CausedBlockOut(op=b.op, artifact=b.alias, tier=b.tier, rule=b.rule,
                                reason=b.reason) for b in p.blocked],
        withdrawn=[WithdrawnOut(op=j.op, artifact=j.artifact.label, tier=j.tier.name,
                                state=j.state.value) for j in p.withdrawn],
        warnings=[*p.warnings, *kept_back],
        archive_only=automatic.archive_only(p.models),
        updates=automatic.updates_due(p.models, p.settings), pressure=p.settings.pressure,
        window=bool(p.settings.window_start and p.settings.window_end))


@router.post("/automatic", response_model=AutomaticDoneOut)
def set_automatic(body: AutomaticIn, request: Request, session: SessionDep,
                  cfg: Annotated[Settings, Depends(deps.settings)]) -> AutomaticDoneOut:
    """Set several models to automatic, all of them or, when one is refused, none. The rules
    are evaluated once, after all are changed."""
    arts, refusals = automatic.find(session, body.ids)
    if refusals:
        raise HTTPException(409, "nothing was changed: " + "; ".join(refusals))
    for art in arts:
        art.assign(None, by_user=True)
    out = AutomaticDoneOut(models=[a.label for a in arts])
    session.commit()
    session.expire_all()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return out


class DraftRef(BaseModel):
    id: int
    label: str


class DraftsOut(BaseModel):
    linked: list[DraftRef]      # the drafts the model depends on
    candidates: list[DraftRef]  # the drafts that could be linked to it


class DraftIn(BaseModel):
    draft_id: int


def _artifact(session: Session, artifact_id: int) -> Artifact:
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    return art


def _ref(a: Artifact) -> DraftRef:
    return DraftRef(id=a.id, label=a.label)


@router.get("/artifacts/{artifact_id}/drafts", response_model=DraftsOut)
def model_drafts(artifact_id: int, session: SessionDep) -> DraftsOut:
    art = _artifact(session, artifact_id)
    return DraftsOut(linked=[_ref(d) for d in draft_links.linked(art)],
                     candidates=[_ref(d) for d in draft_links.candidates(session, art)])


@router.post("/artifacts/{artifact_id}/drafts", response_model=ArtifactOut)
def link_draft(artifact_id: int, body: DraftIn, request: Request, session: SessionDep,
               cfg: Annotated[Settings, Depends(deps.settings)]) -> ArtifactOut:
    """Link a draft to the model. The draft then follows the model's tier, and the click
    approves the transfers that takes, as an assignment does."""
    art = _artifact(session, artifact_id)
    draft = _artifact(session, body.draft_id)
    try:
        draft_links.link(session, art, draft)
    except draft_links.LinkError as e:
        raise HTTPException(e.status, e.detail) from e
    session.commit()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return _reread(session, cfg, artifact_id)


@router.delete("/artifacts/{artifact_id}/drafts/{draft_id}", response_model=ArtifactOut)
def unlink_draft(artifact_id: int, draft_id: int, session: SessionDep,
                 cfg: Annotated[Settings, Depends(deps.settings)]) -> ArtifactOut:
    """Take the link away. Both keep their copies and assignments."""
    try:
        draft_links.unlink(session, _artifact(session, artifact_id), draft_id)
    except draft_links.LinkError as e:
        raise HTTPException(e.status, e.detail) from e
    session.commit()
    return _reread(session, cfg, artifact_id)


class SpeechFileRef(DraftRef):
    named: bool  # its file is named as one of this kind; false: it may be another model


class SpeechFileOut(BaseModel):
    """The codec or the voice file of a model, and what could be linked as one."""

    kind: Literal["codec", "voice"]
    linked: DraftRef | None
    candidates: list[SpeechFileRef]  # empty while one is linked
    # What linking one would take away, to be said before: the front door does not know the role.
    warning: str | None


class SpeechFileIn(BaseModel):
    file_id: int
    kind: Literal["codec", "voice"]
    anyway: bool = False  # link it although `warning` says what that takes away
    source: Literal["api", "mcp"] = "api"


def _speech_warning(session: Session, art: Artifact, kind: DependencyKind) -> str | None:
    roles = _front_door_roles(session) if _offered_from(session) is not None else None
    return speech_files.warning(art, kind, roles)


@router.get("/artifacts/{artifact_id}/speech-files", response_model=list[SpeechFileOut])
def model_speech_files(artifact_id: int, session: SessionDep) -> list[SpeechFileOut]:
    """The codec and the voice file of a speech model, and those that could be linked to it."""
    art = _artifact(session, artifact_id)
    out = []
    for kind in speech_files.KINDS:
        has = speech_files.linked(art, kind)
        out.append(SpeechFileOut(
            kind=kind.value, linked=_ref(has) if has else None,
            candidates=[SpeechFileRef(id=c.artifact.id, label=c.artifact.label, named=c.named)
                        for c in speech_files.candidates(session, art, kind)],
            warning=None if has else _speech_warning(session, art, kind)))
    return out


@router.post("/artifacts/{artifact_id}/speech-files", response_model=ArtifactOut)
def link_speech_file(artifact_id: int, body: SpeechFileIn, request: Request,
                     session: SessionDep,
                     cfg: Annotated[Settings, Depends(deps.settings)]) -> ArtifactOut:
    """Link a codec or a voice file to a speech model. It then follows the model's tier, and
    the click approves the transfers that takes, as an assignment does. An MCP client's link
    approves none: unless the user lets its move requests run, one that would change the
    file's assignment is refused."""
    art = _artifact(session, artifact_id)
    file = _artifact(session, body.file_id)
    kind = DependencyKind(body.kind)
    had, before = speech_files.linked(art, kind), file.assigned_tier_id
    try:
        speech_files.link(session, art, file, kind)
    except draft_links.LinkError as e:
        raise HTTPException(e.status, e.detail) from e
    if had is None and not body.anyway and (
            why := _speech_warning(session, art, kind)) is not None:
        session.rollback()
        raise HTTPException(409, f"nothing was linked: {why}. Send `anyway` to link it all "
                            "the same")
    session.flush()
    if (body.source == "mcp" and file.assigned_tier_id != before
            and auto.load(session).requests.mcp != "auto"):
        to = file.assigned_tier.name if file.assigned_tier else "automatic placement"
        session.rollback()
        raise HTTPException(409, f"nothing was linked: {file.label} would follow {art.label} to "
                            f"{to}, which the user has to approve: the user links it in the "
                            "Library")
    session.commit()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return _reread(session, cfg, artifact_id)


@router.delete("/artifacts/{artifact_id}/speech-files/{file_id}", response_model=ArtifactOut)
def unlink_speech_file(artifact_id: int, file_id: int, session: SessionDep,
                       cfg: Annotated[Settings, Depends(deps.settings)]) -> ArtifactOut:
    """Take the link away. Both keep their copies and assignments."""
    try:
        speech_files.unlink(session, _artifact(session, artifact_id), file_id)
    except draft_links.LinkError as e:
        raise HTTPException(e.status, e.detail) from e
    session.commit()
    return _reread(session, cfg, artifact_id)


class TagRenameIn(BaseModel):
    tag: str
    to: str


class TagChangeOut(BaseModel):
    tag: str | None  # the name as stored now; None once deleted
    models: int      # the artifacts it changed, superseded and removed ones included


@router.post("/tags/rename", response_model=TagChangeOut)
def rename_tag(body: TagRenameIn, session: SessionDep) -> TagChangeOut:
    """Rename a tag on every model that carries it. The name of another tag merges the two.
    The one way, with deleting it, that a superseded artifact's tags change."""
    try:
        name, count = tagging.rename(session, body.tag, body.to)
    except tagging.UnknownTag as e:
        raise HTTPException(404, str(e)) from e
    except tagging.TagError as e:
        raise HTTPException(422, str(e)) from e
    session.commit()
    return TagChangeOut(tag=name, models=count)


@router.delete("/tags", response_model=TagChangeOut)
def delete_tag(tag: str, session: SessionDep) -> TagChangeOut:
    """Take a tag off every model that carries it. Deletes no model, copy or note."""
    try:
        count = tagging.delete(session, tag)
    except tagging.UnknownTag as e:
        raise HTTPException(404, str(e)) from e
    session.commit()
    return TagChangeOut(tag=None, models=count)


class RemovalCopyOut(BaseModel):
    tier: str
    role: str
    state: str
    bytes: int | None
    path: str


class RemovalItemOut(BaseModel):
    label: str
    total_bytes: int | None
    copies: list[RemovalCopyOut]


class KeptOut(BaseModel):
    label: str
    used_by: list[str]  # the models in the library that still need it


class RemovalOut(BaseModel):
    """What Remove model would delete, and why it is refused now (docs/tiering.md,
    "Removing a model"). The Library's confirmation shows exactly this."""

    artifact: str
    allowed: bool
    refusals: list[str]
    # what confirming also does (a front door unloads the model), or that use is not known
    notes: list[str]
    going: list[RemovalItemOut]  # the model first, then the dependencies that go with it
    kept: list[KeptOut]          # its dependencies that stay, and why


class RemoveIn(BaseModel):
    # The label of the artifact being removed, as the confirmation showed it: a request that
    # names another (or none) is refused, so nothing removes a model by a stray id.
    confirm: str


def _removal_out(p: removal.Plan) -> RemovalOut:
    def item(a: Artifact) -> RemovalItemOut:
        return RemovalItemOut(label=a.label, total_bytes=a.total_bytes, copies=[
            RemovalCopyOut(tier=c.tier.name, role=c.tier.role, state=c.state.value,
                           bytes=c.bytes or a.total_bytes,
                           path=roots.shown(c.tier, c.path))
            for c in sorted(removal.held(a), key=lambda c: c.tier.level)])

    return RemovalOut(artifact=p.artifact.label, allowed=not p.refusals, refusals=p.refusals,
                      notes=[] if p.refusals else p.notes,
                      going=[item(a) for a in p.going],
                      kept=[KeptOut(label=a.label, used_by=u) for a, u in p.kept])


@router.get("/artifacts/{artifact_id}/removal", response_model=RemovalOut)
def removal_preview(artifact_id: int, session: SessionDep,
                    cfg: Annotated[Settings, Depends(deps.settings)]) -> RemovalOut:
    """What Remove model would delete: every copy of the artifact on every tier, the
    archive copy included, and the dependencies that go with it; or why it is refused."""
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    return _removal_out(removal.plan(session, art, cfg))


@router.post("/artifacts/{artifact_id}/remove", response_model=RemovalOut)
def remove_model(artifact_id: int, body: RemoveIn, request: Request, session: SessionDep,
                 cfg: Annotated[Settings, Depends(deps.settings)]) -> RemovalOut:
    """Remove model: the user confirmed deleting every copy of this artifact, the archive
    copy included. The artifact (and the dependencies that go with it) is marked removed,
    which approves the removal jobs; agents delete the files. Nothing is deleted here.
    Needs the admin token when one is set, like every route that is not a read."""
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    if body.confirm != art.label:
        raise HTTPException(422, f"confirm with the model's name, {art.label}")
    try:
        p = removal.remove(session, art, cfg)
    except removal.RemovalError as e:
        session.rollback()
        raise HTTPException(e.status, e.detail) from e
    out = _removal_out(p)
    session.commit()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return out


class ProjectorCopyOut(BaseModel):
    tier: str
    role: str
    state: str
    # Of the projectors in the lock, those another model's copy on this tier lists too: they
    # stay on it, whatever is chosen.
    kept: list[str]


class ProjectorChoiceOut(BaseModel):
    """What choosing one projector would remove, and why it is refused now (docs/tiering.md,
    "Choosing one projector"). The Library's confirmation shows exactly this."""

    artifact: str
    allowed: bool
    refusals: list[str]
    projectors: list[FileOut]       # in the lock, the default first
    copies: list[ProjectorCopyOut]  # every copy, hottest first, the archive copy included


class ProjectorIn(BaseModel):
    projector: str = Field(max_length=limits.size(ArtifactFile.path))  # the one to keep
    # The files the confirmation named: every other projector in the lock. A request that
    # names others is refused, so nothing is removed that the user was not shown.
    remove: list[str] = Field(max_length=100)


@router.get("/artifacts/{artifact_id}/projector", response_model=ProjectorChoiceOut)
def projector_preview(artifact_id: int, session: SessionDep) -> ProjectorChoiceOut:
    """The projectors an artifact is locked with and the copies that hold them, for one that
    has several; or why no choice can be made now."""
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    p = projectors.plan(session, art)
    paths = {f.path for f in p.projectors}
    return ProjectorChoiceOut(
        artifact=art.label, allowed=not p.refusals, refusals=p.refusals,
        projectors=[FileOut(path=f.path, size=f.size, sha256=f.sha256) for f in p.projectors],
        copies=[ProjectorCopyOut(tier=c.tier.name, role=c.tier.role, state=c.state.value,
                                 kept=sorted(paths & p.shared.get(c.id, set())))
                for c in sorted(projectors.held(art), key=lambda c: c.tier.level)])


@router.post("/artifacts/{artifact_id}/projector", response_model=ArtifactOut)
def choose_projector(artifact_id: int, body: ProjectorIn, request: Request,
                     session: SessionDep,
                     cfg: Annotated[Settings, Depends(deps.settings)]) -> ArtifactOut:
    """The user confirmed which vision projector an artifact locked with several keeps. The
    lock lists that one from now on, and the click approves removing the others' files from
    every copy, the archive copy included; agents delete them. Nothing is deleted here, and
    nothing is downloaded."""
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    try:
        projectors.choose(session, art, body.projector, body.remove)
    except projectors.ChoiceError as e:
        session.rollback()
        raise HTTPException(e.status, e.detail) from e
    session.commit()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return out_one(art, cfg)


@router.get("/by-repo/{repo:path}", response_model=list[ArtifactOut])
def by_repo(repo: str, session: SessionDep,
            cfg: Annotated[Settings, Depends(deps.settings)]) -> list[ArtifactOut]:
    """Artifacts in the catalog that come from one source repository (model detail page)."""
    rows = session.scalars(
        select(Artifact)
        .where(Artifact.repo == repo)
        .options(selectinload(Artifact.copies), selectinload(Artifact.dependencies))
        .order_by(Artifact.superseded_by_id.is_not(None), Artifact.alias)
    ).all()
    wanted = {a.id for a in rows} | {d.requires_id for a in rows for d in a.dependencies} \
        | {a.superseded_by_id for a in rows if a.superseded_by_id}
    labels = {a.id: a.label
              for a in session.scalars(select(Artifact).where(Artifact.id.in_(wanted)))}
    users = dependents(session)
    usage = Usage.read(session, cfg)
    dates = library_dates.of_aliases(session, [a.alias for a in rows])
    return [_out(a, labels, users, usage, dates=dates) for a in rows]


class UpdateCheckIn(BaseModel):
    artifact_id: int | None = None  # one artifact; unset: every artifact with a source
    # The current artifacts of these repositories (a model page's); with artifact_id unset
    repos: list[str] | None = None


class UpdateCheckOut(BaseModel):
    checked: list[ArtifactOut]       # with the result just recorded, a source error included
    rate_limited: bool = False       # the source refused a read for too many requests (429)
    # Not looked at because of that: each keeps its previous result and stays due if it was.
    not_reached: list[ArtifactOut] = []
    retry_after: float | None = None  # seconds the source asked to wait, when it said so


class UpdateStatusOut(BaseModel):
    last_check_at: str | None   # the most recent check of any artifact
    check_hours: float          # the update interval in effect; 0: only when asked


@router.post("/updates/check", response_model=UpdateCheckOut)
def check_updates(session: SessionDep, cfg: Annotated[Settings, Depends(deps.settings)],
                  src: Annotated[Source, Depends(deps.hf_source)],
                  body: UpdateCheckIn | None = None) -> UpdateCheckOut:
    """Check now (Check now in the Library): every current artifact with a source, or the
    one named. Reads the source and records what it found; queues nothing. Returns the
    artifacts checked. Stops at the source's first rate limit: the results before it are
    kept, and the artifacts not reached are returned as they were."""
    if body is not None and body.artifact_id is not None:
        art = session.get(Artifact, body.artifact_id)
        if art is None:
            raise HTTPException(404, f"no artifact {body.artifact_id}")
        reason = updates.why_not(art)
        if reason is not None:
            raise HTTPException(409, reason)
        rows = [art]
    else:
        q = select(Artifact).where(
            Artifact.superseded_by_id.is_(None), Artifact.removed_at.is_(None))
        if body is not None and body.repos is not None:
            q = q.where(Artifact.repo.in_(body.repos[:50]))
        rows = [a for a in session.scalars(q.order_by(Artifact.id))
                if body is None or body.repos is None or updates.checkable(a)]
    done = updates.check_now(session, src, rows, utcnow())   # commits per repository
    if not done.artifacts and not done.not_reached:   # nothing to check
        return UpdateCheckOut(checked=[])
    ids, left = {a.id for a in done.artifacts}, set(done.not_reached)
    all_rows = session.scalars(
        select(Artifact)
        .options(selectinload(Artifact.copies), selectinload(Artifact.dependencies))
        .order_by(Artifact.alias, Artifact.id)).all()
    labels = {a.id: a.label for a in all_rows}
    shown = [a for a in all_rows if a.id in ids | left]
    users = dependents(session)
    usage = Usage.read(session, cfg)
    archive = archive_states(session, shown, cfg.policy.idle_days, cfg)
    dates = library_dates.of_aliases(session, [a.alias for a in shown])
    out = {a.id: _out(a, labels, users, usage, archive, dates) for a in shown}
    return UpdateCheckOut(
        checked=[o for i, o in out.items() if i in ids],
        not_reached=[o for i, o in out.items() if i in left],
        rate_limited=done.limited is not None,
        retry_after=done.limited.retry_after if done.limited is not None else None)


@router.get("/updates/status", response_model=UpdateStatusOut)
def update_status(session: SessionDep,
                  cfg: Annotated[Settings, Depends(deps.settings)]) -> UpdateStatusOut:
    """When the update check last ran, and the interval in effect."""
    last = session.scalar(select(func.max(Artifact.update_checked_at)))
    if last is not None and last.tzinfo is None:   # an aggregate skips the column's type
        last = last.replace(tzinfo=dt.UTC)
    return UpdateStatusOut(
        last_check_at=last.isoformat() if last is not None else None,
        check_hours=updates.interval_hours(cfg, auto.load(session)))


class UpdateAppliedOut(BaseModel):
    artifact: ArtifactOut  # the current artifact: the one the alias moved to, if it moved
    job: JobOut            # its download to the landing tier, or the first of its repairs


@router.post("/artifacts/{artifact_id}/update", response_model=UpdateAppliedOut,
             status_code=201)
def apply_update(artifact_id: int, request: Request, session: SessionDep,
                 cfg: Annotated[Settings, Depends(deps.settings)],
                 src: Annotated[Source, Depends(deps.hf_source)]) -> UpdateAppliedOut:
    """Update (in the Library): approve the artifact's recorded update now. The alias moves
    to the update's commit, as a Download of it would, and the download is queued to the
    hottest ready tier holding the older revision (else the default download tier; a
    retired artifact: the archive tier). The same click approves the copies that replace
    the older revision on every other tier (rule 12) and the archive copy (rule 9). A held
    artifact is refused with `detail.held`, as Download refuses it.

    When the recorded update is of files the entry lacks at its own commit (`latest_revision`
    is the artifact's revision), nothing moves and held does not matter: the files join its
    lock, and a job adds them to each verified copy (rule 14)."""
    from modelharbor.api.sources import reading_source
    from modelharbor.tiers import apply_update as au

    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    try:
        with reading_source():
            new, job = au.apply(session, src, art, "Update approved in the Library",
                                by_user=True)
    except au.UpdateError as e:
        session.rollback()
        raise HTTPException(e.status, e.detail) from e
    except HTTPException:
        session.rollback()
        raise
    session.commit()
    wake(request)
    return UpdateAppliedOut(artifact=out_one(new, cfg), job=job_out(job, cfg))


class LookupOut(BaseModel):
    alias: str
    tiers: list[str]  # tiers holding a verified copy, hottest first


@router.get("/lookup", response_model=dict[str, list[LookupOut]])
def lookup(session: SessionDep, repos: str = "") -> dict[str, list[LookupOut]]:
    """repo -> current artifacts in the catalog and where they are verified (browser badges)."""
    wanted = [r for r in repos.split(",") if r]
    if not wanted:
        return {}
    rows = session.scalars(
        select(Artifact)
        .where(Artifact.repo.in_(wanted), Artifact.superseded_by_id.is_(None),
               Artifact.removed_at.is_(None))   # a removed model is not in the library
        .options(selectinload(Artifact.copies).selectinload(Copy.tier))
        .order_by(Artifact.alias)
    ).all()
    out: dict[str, list[LookupOut]] = {}
    for a in rows:
        verified = sorted((c.tier for c in a.copies if c.state == CopyState.verified),
                          key=lambda t: t.level)
        tiers = [t.name for t in verified]
        out.setdefault(a.repo, []).append(LookupOut(alias=a.alias, tiers=tiers))
    return out


@router.post("/import/registry")
def import_registry_repo(
    session: SessionDep, cfg: Annotated[Settings, Depends(deps.settings)]
) -> dict:
    """Read the provisioning repo's registry + lock. Writes only ModelHarbor's database."""
    if not cfg.registry.repo:
        raise HTTPException(400, "registry.repo is not set in config")
    root = Path(cfg.registry.repo)
    if not (root / "storage" / "models.yml").exists():
        raise HTTPException(404, f"no storage/models.yml under {root}")
    return import_registry(session, root).__dict__


class UsageOut(BaseModel):
    by_hour: list[int]          # requests by hour of day (UTC), 24 values, last 30 days
    by_day: list[dict]          # [{"day": "2026-12-01", "requests": 3}] for 30 days
    estimated: bool             # some counts are estimates (engines without counters)
    seconds_loaded: int
    tests: int                  # requests of ModelKnots' tests, which are not in the counts


@router.get("/artifacts/{artifact_id}/usage", response_model=UsageOut)
def usage(artifact_id: int, session: SessionDep) -> UsageOut:
    """Use of one model by hour of day and by day over 30 days, without the requests of
    ModelKnots' tests. Counts only: nothing about what was asked is recorded
    (docs/host-agent.md, step 11)."""
    from modelharbor.catalog.models import UsageEvent, UsageHour

    if session.get(Artifact, artifact_id) is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    since = utcnow() - dt.timedelta(days=30)
    by_hour, by_day, estimated, loaded, tests = [0] * 24, {}, False, 0, 0
    for row in session.scalars(select(UsageHour).where(
            UsageHour.artifact_id == artifact_id, UsageHour.hour >= since)):
        used = row.requests - row.tests
        by_hour[row.hour.hour] += used
        day = row.hour.date().isoformat()
        by_day[day] = by_day.get(day, 0) + used
        tests += row.tests
        estimated = estimated or row.estimated
        loaded += row.seconds_loaded
    for at in session.scalars(select(UsageEvent.at).where(
            UsageEvent.artifact_id == artifact_id, UsageEvent.at >= since)):
        by_hour[at.hour] += 1
        by_day[at.date().isoformat()] = by_day.get(at.date().isoformat(), 0) + 1
    days = [(since + dt.timedelta(days=i + 1)).date().isoformat() for i in range(30)]
    return UsageOut(by_hour=by_hour, by_day=[{"day": d, "requests": by_day.get(d, 0)}
                                            for d in days],
                    estimated=estimated, seconds_loaded=loaded, tests=tests)

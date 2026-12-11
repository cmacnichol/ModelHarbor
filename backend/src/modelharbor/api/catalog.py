"""Catalog endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, selectinload

from modelharbor.api import deps
from modelharbor.api.jobs import wake
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.importer import import_registry
from modelharbor.catalog.models import NOTE_MAX, Artifact, Tier
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers.jobs import reconcile

router = APIRouter(prefix="/api/catalog", tags=["catalog"])
SessionDep = Annotated[Session, Depends(get_session)]


class CopyOut(BaseModel):
    tier: str
    state: str
    path: str


class FileOut(BaseModel):
    path: str
    size: int
    sha256: str | None


class ArtifactOut(BaseModel):
    id: int
    alias: str
    label: str  # alias, or alias@revision when superseded
    superseded: bool
    superseded_by: str | None  # label of the newer artifact
    protected: bool
    repo: str
    revision: str | None
    format: str
    quantization: str | None
    role: str
    total_bytes: int | None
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


def _out(a: Artifact, labels: dict[int, str], users: dict[int, list[Artifact]]) -> ArtifactOut:
    return ArtifactOut(
        id=a.id, alias=a.alias, label=a.label, superseded=a.superseded,
        superseded_by=labels.get(a.superseded_by_id) if a.superseded_by_id else None,
        protected=a.protected, repo=a.repo, revision=a.revision, format=a.format,
        quantization=a.quantization, role=a.role, total_bytes=a.total_bytes,
        storage_policy=a.storage_policy.value,
        assigned_tier=a.assigned_tier.name if a.assigned_tier else None,
        assigned_tier_id=a.assigned_tier_id, personal_use=a.personal_use,
        engines=a.engines or [], purpose=a.purpose or [],
        copies=[CopyOut(tier=c.tier.name, state=c.state.value, path=c.path) for c in a.copies],
        dependencies=[labels.get(d.requires_id, "?") for d in a.dependencies],
        follows=[] if a.superseded else sorted(u.label for u in users.get(a.id, [])),
        files=[FileOut(path=f.path, size=f.size, sha256=f.sha256) for f in a.files],
        note=a.user_note,
    )


def out_one(a: Artifact) -> ArtifactOut:
    """One artifact on its own, with the labels of its dependencies looked up."""
    session = object_session(a)
    users = dependents(session) if session is not None else {}
    return _out(a, {d.requires_id: d.requires.label for d in a.dependencies}, users)


@router.get("/artifacts", response_model=list[ArtifactOut])
def artifacts(session: SessionDep) -> list[ArtifactOut]:
    rows = session.scalars(
        select(Artifact)
        .options(selectinload(Artifact.copies), selectinload(Artifact.dependencies))
        .order_by(Artifact.alias, Artifact.superseded_by_id.is_not(None), Artifact.id)
    ).all()
    labels = {a.id: a.label for a in rows}
    users = dependents(session)
    return [_out(a, labels, users) for a in rows]


class ArtifactPatch(BaseModel):
    assigned_tier_id: int | None = None  # send null for automatic placement
    protected: bool | None = None
    note: str | None = None  # the user's note; empty or null clears it


@router.patch("/artifacts/{artifact_id}", response_model=ArtifactOut)
def change_artifact(
    artifact_id: int, body: ArtifactPatch, request: Request, session: SessionDep,
    cfg: Annotated[Settings, Depends(deps.settings)],
) -> ArtifactOut:
    """Assign an artifact to a tier (or to automatic placement), set protected, or write
    the user's note.

    The assignment is the approval for moving this artifact: the transfers it needs are
    queued at once and run in the background when no guard (such as in use) blocks them.
    A note is only text: writing one changes no assignment and queues nothing.
    """
    art = session.get(Artifact, artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {artifact_id}")
    if "assigned_tier_id" in body.model_fields_set:
        if art.superseded:
            raise HTTPException(409, "a superseded artifact cannot be assigned to a tier")
        using = dependents(session).get(art.id)
        if using:
            names = ", ".join(sorted(u.label for u in using))
            raise HTTPException(409, f"{art.alias} is a dependency and follows {names}: "
                                "change the tier of the model that uses it")
        if body.assigned_tier_id is not None and session.get(Tier, body.assigned_tier_id) is None:
            raise HTTPException(404, f"no tier {body.assigned_tier_id}")
        art.assigned_tier_id = body.assigned_tier_id
    if body.protected is not None:
        art.protected = body.protected
    if "note" in body.model_fields_set:
        if art.superseded:
            raise HTTPException(409, "the note of a superseded artifact is read-only")
        note = (body.note or "").strip()
        if len(note) > NOTE_MAX:
            raise HTTPException(
                422, f"a note is at most {NOTE_MAX} characters; this one has {len(note)}")
        art.user_note = note or None
    session.commit()
    session.expire_all()
    if body.model_fields_set - {"note"}:
        reconcile(session, cfg.policy.idle_days)
        wake(request)
    rows = session.scalars(select(Artifact).options(selectinload(Artifact.copies))).all()
    labels = {a.id: a.label for a in rows}
    return _out(session.get(Artifact, artifact_id), labels, dependents(session))


@router.get("/by-repo/{repo:path}", response_model=list[ArtifactOut])
def by_repo(repo: str, session: SessionDep) -> list[ArtifactOut]:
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
    return [_out(a, labels, users) for a in rows]


@router.get("/lookup")
def lookup(session: SessionDep, repos: str = "") -> dict[str, list[str]]:
    """repo -> aliases already in the catalog (browser badges)."""
    wanted = [r for r in repos.split(",") if r]
    if not wanted:
        return {}
    rows = session.execute(
        select(Artifact.repo, Artifact.alias)
        .where(Artifact.repo.in_(wanted), Artifact.superseded_by_id.is_(None))
    ).all()
    out: dict[str, list[str]] = {}
    for repo, alias in rows:
        out.setdefault(repo, []).append(alias)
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

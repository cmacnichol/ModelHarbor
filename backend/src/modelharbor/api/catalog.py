"""Catalog endpoints."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.api import deps
from modelharbor.catalog.importer import import_registry
from modelharbor.catalog.models import Artifact
from modelharbor.config import Settings
from modelharbor.db import get_session

router = APIRouter(prefix="/api/catalog", tags=["catalog"])
SessionDep = Annotated[Session, Depends(get_session)]


class CopyOut(BaseModel):
    tier: str
    state: str
    path: str


class ArtifactOut(BaseModel):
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
    storage_policy: str
    personal_use: bool
    engines: list[str]
    purpose: list[str]
    copies: list[CopyOut]
    dependencies: list[str]


def _out(a: Artifact, labels: dict[int, str]) -> ArtifactOut:
    return ArtifactOut(
        alias=a.alias, label=a.label, superseded=a.superseded,
        superseded_by=labels.get(a.superseded_by_id) if a.superseded_by_id else None,
        protected=a.protected, repo=a.repo, revision=a.revision, format=a.format,
        quantization=a.quantization, role=a.role, total_bytes=a.total_bytes,
        storage_policy=a.storage_policy.value, personal_use=a.personal_use,
        engines=a.engines or [], purpose=a.purpose or [],
        copies=[CopyOut(tier=c.tier.name, state=c.state.value, path=c.path) for c in a.copies],
        dependencies=[labels.get(d.requires_id, "?") for d in a.dependencies],
    )


@router.get("/artifacts", response_model=list[ArtifactOut])
def artifacts(session: SessionDep) -> list[ArtifactOut]:
    rows = session.scalars(
        select(Artifact)
        .options(selectinload(Artifact.copies), selectinload(Artifact.dependencies))
        .order_by(Artifact.alias, Artifact.superseded_by_id.is_not(None), Artifact.id)
    ).all()
    labels = {a.id: a.label for a in rows}
    return [_out(a, labels) for a in rows]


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

"""Download from the model page: write the registry entry, resolve its lock and queue a
download job. The request makes metadata calls only; an agent fetches the files."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from huggingface_hub.errors import GatedRepoError, RepositoryNotFoundError
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.catalog import ArtifactOut
from modelharbor.api.catalog import _out as artifact_out
from modelharbor.api.jobs import JobOut, wake
from modelharbor.api.jobs import _out as job_out
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Tier,
    TierRole,
    TransferJob,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.sources.base import Source, VariantInfo
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.store import list_tiers

router = APIRouter(prefix="/api/downloads", tags=["downloads"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
SourceDep = Annotated[Source, Depends(deps.hf_source)]

ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")


class DownloadIn(BaseModel):
    repo: str
    variant: str = "default"
    revision: str | None = None   # the commit to lock; the source's newest when omitted
    alias: str | None = None      # suggested from the repo and quantization when omitted
    tier_id: int | None = None    # destination; the default tier when omitted
    # A tier id assigns the artifact to that tier, "automatic" clears the assignment, and
    # None leaves an existing artifact's assignment alone (a new one starts automatic).
    assignment: int | Literal["automatic"] | None = None
    personal_use: bool | None = None


class DownloadOut(BaseModel):
    artifact: ArtifactOut
    job: JobOut


class TierChoice(BaseModel):
    id: int
    name: str
    level: int
    role: str
    host: str
    free_bytes: int | None  # room left under the tier's high-water mark; None: no budget
    has_agent: bool         # an agent that can download to this tier exists


class OptionsOut(BaseModel):
    default_tier_id: int | None
    alias: str  # suggested for a new registry entry of the repo and quantization asked about
    tiers: list[TierChoice]


def suggest_alias(repo: str, quantization: str | None) -> str:
    name = re.sub(r"[^a-z0-9.-]+", "-", repo.split("/")[-1].lower()).strip("-.") or "model"
    quant = re.sub(r"[^a-z0-9.-]+", "-", (quantization or "").lower()).strip("-.")
    return f"{name}-{quant}"[:100] if quant and quant not in name else name[:100]


def destinations(session: Session) -> list[Tier]:
    """Tiers a download may land on: every tier but the archive tier, hottest first."""
    return [t for t in list_tiers(session) if t.role != TierRole.archive]


def default_tier(tiers: list[Tier]) -> Tier | None:
    """The hottest ready tier, or the serving tier when no tier is ready."""
    ready = [t for t in tiers if t.role == TierRole.ready]
    return (ready or tiers or [None])[0]


@router.get("/options", response_model=OptionsOut)
def options(session: SessionDep, cfg: SettingsDep, repo: str = "",
            quantization: str | None = None) -> OptionsOut:
    tiers = destinations(session)
    default = default_tier(tiers)
    local = cfg.local_agent.host if cfg.local_agent.enabled else None
    return OptionsOut(
        default_tier_id=default.id if default else None,
        alias=suggest_alias(repo, quantization) if repo else "",
        tiers=[TierChoice(id=t.id, name=t.name, level=t.level, role=t.role, host=t.host,
                          free_bytes=jobq.free_bytes(session, t), has_agent=t.host == local)
               for t in tiers],
    )


def _variant(src: Source, body: DownloadIn) -> tuple[VariantInfo, str, str | None]:
    try:
        detail = src.detail(body.repo, body.revision, 0)
    except (RepositoryNotFoundError, GatedRepoError) as e:
        if isinstance(e, GatedRepoError):
            raise HTTPException(403, f"{body.repo} is gated; set HF_TOKEN with access") from e
        raise HTTPException(404, f"{body.repo} not found") from e
    v = next((x for x in detail.variants
              if x.key == body.variant and x.repo in ("", body.repo)), None)
    if v is None:
        raise HTTPException(404, f"variant {body.variant} not in {body.repo}")
    revision = v.revision or detail.revision
    if not revision:
        raise HTTPException(502, f"the source gave no commit for {body.repo}")
    return v, revision, detail.license


def _tier(session: Session, tier_id: int | None) -> Tier:
    allowed = destinations(session)
    if tier_id is None:
        tier = default_tier(allowed)
        if tier is None:
            raise HTTPException(422, "there is no tier to download to")
        return tier
    tier = session.get(Tier, tier_id)
    if tier is None:
        raise HTTPException(404, f"no tier {tier_id}")
    if tier.role == TierRole.archive:
        raise HTTPException(422, f"{tier.name} is the archive tier; nothing downloads to it")
    return tier


def _entry(session: Session, body: DownloadIn, v: VariantInfo, revision: str,
           license_: str | None) -> Artifact:
    """The registry entry for this exact variant and commit: the one that exists, a new
    revision of it, or a new entry."""
    if body.alias is not None and not ALIAS.match(body.alias):
        raise HTTPException(422, "an alias is lowercase letters, digits, '.', '-' and '_'")
    current = select(Artifact).where(Artifact.superseded_by_id.is_(None))
    same = session.scalars(current.where(
        Artifact.repo == body.repo, Artifact.format == v.format,
        Artifact.quantization.is_(None) if v.quantization is None
        else Artifact.quantization == v.quantization,
    )).first()
    if same is not None:
        if body.alias and body.alias != same.alias:
            raise HTTPException(409, f"this variant is already in the registry as {same.alias}")
        if same.revision == revision:
            return same
        art = supersede(session, same) if same.revision else same
    else:
        alias = body.alias or suggest_alias(body.repo, v.quantization)
        if session.scalars(current.where(Artifact.alias == alias)).first() is not None:
            raise HTTPException(409, f"the alias {alias} is taken by another artifact")
        art = Artifact(alias=alias, role="target",
                       engines=["llama-cpp"] if v.format == "gguf" else ["omlx"])
        session.add(art)

    art.repo, art.revision, art.format = body.repo, revision, v.format
    art.quantization, art.license, art.total_bytes = v.quantization, license_, v.total_bytes
    art.include = v.include or None
    art.notes = art.notes or "Added from the model browser."
    art.files.clear()
    session.flush()
    # A projector in the same repo is part of this artifact, not an artifact of its own.
    for f in [*v.files, *v.dependencies]:
        art.files.append(ArtifactFile(path=f.path, size=f.size or 0, sha256=f.sha256))
    return art


@router.post("", response_model=DownloadOut, status_code=201)
def start(body: DownloadIn, request: Request, session: SessionDep, cfg: SettingsDep,
          src: SourceDep) -> DownloadOut:
    tier = _tier(session, body.tier_id)
    assign: Tier | None = None
    if isinstance(body.assignment, int):
        assign = session.get(Tier, body.assignment)
        if assign is None:
            raise HTTPException(404, f"no tier {body.assignment}")
    v, revision, license_ = _variant(src, body)

    art = _entry(session, body, v, revision, license_)
    if not art.files:
        raise HTTPException(422, "the source lists no files for this variant")
    session.flush()
    # Every revision of an alias shares one folder per tier, so one download at a time.
    busy = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op == jobq.DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if busy is not None:
        session.rollback()
        raise HTTPException(409, f"{art.alias} is already downloading to {busy.tier.name}")
    row = session.scalars(select(Copy).where(Copy.artifact_id == art.id,
                                             Copy.tier_id == tier.id)).first()
    if row is not None and row.state == CopyState.verified:
        session.rollback()
        raise HTTPException(409, f"{art.alias} already has a verified copy on {tier.name}")

    if body.assignment is not None:
        art.assigned_tier = assign
    if body.personal_use is not None:
        art.personal_use = body.personal_use
    job = jobq.queue_download(session, art, tier, row)
    session.commit()
    wake(request)
    return DownloadOut(artifact=artifact_out(art, {}), job=job_out(job, cfg))


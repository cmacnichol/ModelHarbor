"""Tier endpoints: manage tiers, and evaluate triggers into proposals (nothing executes here)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.catalog.models import Tier
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers.paths import native_root
from modelharbor.tiers.policy import OCCUPYING, Trigger, evaluate
from modelharbor.tiers.state import artifact_views, tier_specs
from modelharbor.tiers.store import (
    TierChange,
    TierError,
    copy_count,
    create_tier,
    delete_tier,
    list_tiers,
    update_tier,
)

router = APIRouter(prefix="/api/tiers", tags=["tiers"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


Role = Literal["serving", "ready", "archive"]


class TierOut(BaseModel):
    id: int
    name: str
    level: int
    host: str
    root: str
    budget_gb: float | None
    budget_bytes: int | None
    high_water: float
    low_water: float
    used_bytes: int
    copies: int
    role: Role
    local_agent: bool  # the built-in local agent does this tier's file work
    has_agent: bool    # an agent works on this tier: scans, imports and downloads run


class TierIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    level: int = Field(ge=1, le=10)
    role: Role = "ready"
    host: str = ""
    root: str = ""
    local_agent: bool = False
    budget_gb: float | None = Field(default=None, gt=0)
    high_water: float = Field(default=0.90, gt=0, le=1)
    low_water: float = Field(default=0.80, gt=0, le=1)


class TierPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    level: int | None = Field(default=None, ge=1, le=10)
    role: Role | None = None
    host: str | None = None
    root: str | None = None
    local_agent: bool | None = None
    budget_gb: float | None = Field(default=None, gt=0)
    clear_budget: bool = False
    high_water: float | None = Field(default=None, gt=0, le=1)
    low_water: float | None = Field(default=None, gt=0, le=1)
    swap: bool = False


class EvaluateIn(BaseModel):
    kind: Literal["manual", "schedule", "watermark", "demand", "idle"] = "manual"
    aliases: list[str] = []
    op: Literal["promote", "demote"] | None = None
    tier: str | None = None


def _error(e: TierError) -> HTTPException:
    return HTTPException(409 if e.conflict else 422, str(e))


def _get(session: Session, tier_id: int) -> Tier:
    tier = session.get(Tier, tier_id)
    if tier is None:
        raise HTTPException(404, f"no tier {tier_id}")
    return tier


@router.get("", response_model=list[TierOut])
def tiers(session: SessionDep, cfg: SettingsDep) -> list[TierOut]:
    rows = list_tiers(session)
    views = artifact_views(session)
    out = []
    for t in rows:
        used = sum(a.bytes for a in views if a.copies.get(t.name) in OCCUPYING)
        out.append(TierOut(
            id=t.id, name=t.name, level=t.level, host=t.host,
            root=native_root(t.root),
            budget_gb=t.budget_gb,
            budget_bytes=int(t.budget_gb * 1e9) if t.budget_gb is not None else None,
            high_water=t.high_water, low_water=t.low_water, used_bytes=used,
            copies=copy_count(session, t), role=t.role,  # type: ignore[arg-type]
            local_agent=t.local_agent, has_agent=t.local_agent,
        ))
    return out


@router.post("", response_model=TierOut, status_code=201)
def add_tier(body: TierIn, session: SessionDep, cfg: SettingsDep) -> TierOut:
    try:
        tier = create_tier(session, TierChange(**body.model_dump()))
    except TierError as e:
        raise _error(e) from e
    return next(t for t in tiers(session, cfg) if t.id == tier.id)


@router.patch("/{tier_id}", response_model=TierOut)
def change_tier(tier_id: int, body: TierPatch, session: SessionDep,
                cfg: SettingsDep) -> TierOut:
    tier = _get(session, tier_id)
    try:
        update_tier(session, tier, TierChange(**body.model_dump()))
    except TierError as e:
        raise _error(e) from e
    return next(t for t in tiers(session, cfg) if t.id == tier_id)


@router.delete("/{tier_id}", status_code=204)
def remove_tier(tier_id: int, session: SessionDep) -> None:
    try:
        delete_tier(session, _get(session, tier_id))
    except TierError as e:
        raise _error(e) from e


@router.post("/evaluate")
def evaluate_trigger(body: EvaluateIn, session: SessionDep, cfg: SettingsDep) -> dict:
    specs = tier_specs(session)
    if not specs:
        raise HTTPException(400, "no tiers defined")
    if not any(t.role == "serving" for t in specs):
        raise HTTPException(400, "no serving tier: set one tier's role to serving")
    if body.tier and body.tier not in {t.name for t in specs}:
        raise HTTPException(400, f"unknown tier {body.tier}")
    trig = Trigger(body.kind, tuple(body.aliases), body.op, body.tier)
    # Workloads and active engine profiles already count as in use; agents add the models
    # engines report loaded in phase 1.
    prop = evaluate(specs, artifact_views(session), trig, idle_days=cfg.policy.idle_days)
    return asdict(prop)

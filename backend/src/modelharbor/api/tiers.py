"""Tier endpoints: manage tiers, and evaluate triggers into proposals (nothing executes here).
With an admin token set, every route that changes a tier needs it; reading and Evaluate do not."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent import executor
from modelharbor.api import deps
from modelharbor.api.auth import AdminDep
from modelharbor.catalog.models import Agent, Copy, CopyState, Tier, utcnow
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import dispatch
from modelharbor.tiers.paths import native_root
from modelharbor.tiers.policy import OCCUPYING, Trigger, evaluate, past_high_water
from modelharbor.tiers.state import artifact_views, no_copy_routes, tier_specs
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
    local_agent: bool  # the local agent does this tier's file work, or is the fallback
    agent_id: int | None    # the host agent that does this tier's file work
    agent: str | None       # its name
    agent_warning: str | None  # it does not reach the tier, or is not connected
    marker_written: bool    # the tier marker is in the tier root
    # A failed read or write check of the agent that does this tier's file work now
    # ("Write failed: Permission denied"); jobs that need that access wait.
    access_error: str | None
    has_agent: bool    # an agent may write this tier now: imports and downloads run
    can_scan: bool     # an agent may read this tier now: a scan runs (read-only is enough)
    # The free and total bytes an agent last reported for the archive tier; None otherwise.
    reported_free: int | None = None
    reported_total: int | None = None
    # The archive tier is past the high-water mark the user set (by its budget or the
    # reported free space): nothing is removed from it to make room, so this only warns.
    water_warning: str | None = None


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
    agent_id: int | None = None
    clear_agent: bool = False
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
    specs = {s.name: s for s in tier_specs(session)}
    out = []
    for t in rows:
        used = sum(a.bytes for a in views if a.copies.get(t.name) in OCCUPYING)
        spec = specs[t.name]
        water = past_high_water(spec, used) if t.role == "archive" else None
        warning = None
        if t.agent is not None:
            if t.agent.revoked:
                warning = f"{t.agent.name} is revoked"
            elif not dispatch.connected(t.agent, cfg):
                warning = f"{t.agent.name} is not connected"
            elif not dispatch.reaches(t.agent, t):
                why = ((t.agent.tiers or {}).get(t.name) or {}).get("why")
                warning = f"{t.agent.name} does not reach {t.name}" + (f": {why}" if why else "")
        out.append(TierOut(
            id=t.id, name=t.name, level=t.level, host=t.host,
            root=native_root(t.root),
            budget_gb=t.budget_gb,
            budget_bytes=int(t.budget_gb * 1e9) if t.budget_gb is not None else None,
            high_water=t.high_water, low_water=t.low_water, used_bytes=used,
            copies=copy_count(session, t), role=t.role,  # type: ignore[arg-type]
            local_agent=t.local_agent, agent_id=t.agent_id,
            agent=t.agent.name if t.agent else None, agent_warning=warning,
            marker_written=t.marker_written is not None,
            access_error=dispatch.access_error(t, cfg),
            has_agent=dispatch.tier_has_agent(t, cfg),
            can_scan=dispatch.tier_can_scan(t, cfg),
            reported_free=spec.free_bytes, reported_total=spec.total_bytes,
            water_warning=water,
        ))
    return out


@router.post("", response_model=TierOut, status_code=201, dependencies=[AdminDep])
def add_tier(body: TierIn, session: SessionDep, cfg: SettingsDep) -> TierOut:
    try:
        tier = create_tier(session, TierChange(**body.model_dump()))
    except TierError as e:
        raise _error(e) from e
    return next(t for t in tiers(session, cfg) if t.id == tier.id)


@router.patch("/{tier_id}", response_model=TierOut, dependencies=[AdminDep])
def change_tier(tier_id: int, body: TierPatch, session: SessionDep, cfg: SettingsDep) -> TierOut:
    tier = _get(session, tier_id)
    if body.agent_id is not None and session.get(Agent, body.agent_id) is None:
        raise HTTPException(422, f"no agent {body.agent_id}")
    before = (tier.root, tier.local_agent)
    try:
        update_tier(session, tier, TierChange(**body.model_dump()))
    except TierError as e:
        raise _error(e) from e
    if (tier.root, tier.local_agent) != before and tier.local_access is not None:
        tier.local_access = None  # the local agent checks the new folder on its next pass
        session.commit()
    return next(t for t in tiers(session, cfg) if t.id == tier_id)


@router.post("/{tier_id}/marker", response_model=TierOut, dependencies=[AdminDep])
def write_marker(tier_id: int, session: SessionDep, cfg: SettingsDep) -> TierOut:
    """Write the tier marker in a tier the local agent works (the Write marker button). The
    same checks as `modelharbor-agent init-tier`: the folder must hold one of the tier's
    verified copies, or the tier must have none (docs/host-agent.md, "Tier marker")."""
    tier = _get(session, tier_id)
    if not tier.local_agent:
        raise HTTPException(409, f"the local agent does not work {tier.name}; run "
                                 "`modelharbor-agent init-tier` on its agent's host")
    root = Path(tier.root)
    if not tier.root or not root.is_dir():
        raise HTTPException(409, f"the folder of {tier.name} is not there: {tier.root}")
    found = executor.read_marker(root)
    if found is not None and found != tier.marker_id:
        raise HTTPException(409, f"{root} holds another tier's marker")
    verified = session.scalars(select(Copy).where(
        Copy.tier_id == tier.id, Copy.state == CopyState.verified)).all()
    folders = [dispatch.folder_of(c) for c in verified]
    if verified and not any(f is not None and (root / f).is_dir() for f in folders):
        raise HTTPException(409, f"none of the copies on {tier.name} is under {root}: check "
                                 "that this is the tier's folder and that the share is mounted")
    try:
        executor.write_marker(root, tier.marker_id or "", tier.name)
    except OSError as e:
        raise HTTPException(409, f"the marker could not be written: {e}") from e
    tier.marker_written = utcnow()
    session.commit()
    return next(t for t in tiers(session, cfg) if t.id == tier_id)


@router.delete("/{tier_id}", status_code=204, dependencies=[AdminDep])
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
    # The same routing input the worker gives the engine, so Evaluate shows a download in
    # place of a copy no configured agent can make, as the worker would propose it.
    prop = evaluate(specs, artifact_views(session), trig, idle_days=cfg.policy.idle_days,
                    no_copy=no_copy_routes(session))
    return asdict(prop)

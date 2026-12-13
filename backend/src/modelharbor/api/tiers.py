"""Tier endpoints: manage tiers, and evaluate triggers into proposals (nothing executes here).
With an admin token set, every route that changes a tier needs it, like every route that is not
a read (api/auth.py); reading and Evaluate do not."""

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
from modelharbor.catalog import limits
from modelharbor.catalog.models import Agent, Copy, CopyState, Tier, utcnow
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import access, dispatch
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


class TierAgentOut(BaseModel):
    """One row of a tier's agent list: an agent that has the tier in its agent.yml, the
    tier's chosen agent, an agent the tier is set read-only for, or the local agent where the
    tier has it ticked (issue 32)."""
    agent_id: int | None          # None: the local agent
    name: str
    part: Literal["file work", "fallback", "mapped"]  # its part in the tier's file work
    read_only: bool               # the user set the tier read-only for it, here
    access: str                   # its access as shown: "reads and writes", "read-only (...)"
    error: bool                   # `access` is a failed check or a missing map, not expected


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
    # The agent that does the tier's file work now has it read-only: nothing writes it.
    read_only_note: str | None = None
    local_read_only: bool = False     # set read-only for the local agent
    read_only_agents: list[int] = []  # host agents it is set read-only for
    agents: list[TierAgentOut] = []
    # The free and total bytes an agent last reported for the archive tier; None otherwise.
    reported_free: int | None = None
    reported_total: int | None = None
    # The archive tier is past the high-water mark the user set (by its budget or the
    # reported free space): nothing is removed from it to make room, so this only warns.
    water_warning: str | None = None


class TierIn(BaseModel):
    name: str = Field(min_length=1, max_length=limits.size(Tier.name))
    level: int = Field(ge=1, le=10)
    role: Role = "ready"
    host: str = Field(default="", max_length=limits.size(Tier.host))
    root: str = Field(default="", max_length=limits.size(Tier.root))
    local_agent: bool = False
    budget_gb: float | None = Field(default=None, gt=0)
    high_water: float = Field(default=0.90, gt=0, le=1)
    low_water: float = Field(default=0.80, gt=0, le=1)


class TierPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=limits.size(Tier.name))
    level: int | None = Field(default=None, ge=1, le=10)
    role: Role | None = None
    host: str | None = Field(default=None, max_length=limits.size(Tier.host))
    root: str | None = Field(default=None, max_length=limits.size(Tier.root))
    local_agent: bool | None = None
    agent_id: int | None = None
    clear_agent: bool = False
    local_read_only: bool | None = None
    read_only_agents: list[int] | None = None  # the full set; [] clears it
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


def _pair(tier: Tier, agent: Agent | None) -> tuple[str, bool]:
    """One agent's access to one tier as the agent list shows it, and whether it is an
    error. Read-only is expected, never an error."""
    ro = access.read_only(tier, agent)
    if agent is None:
        info = tier.local_access
        if not info or (info.get("read") is None and info.get("write") is None):
            return (f"read-only ({ro})" if ro else "not checked yet"), False
    else:
        if agent.revoked:
            return "revoked", True
        if tier.name not in (agent.tiers or {}):
            if agent.last_hello is None:
                return "has not said hello yet", False
            return f"does not have {tier.name} in its agent.yml", True
        info = (agent.tiers or {}).get(tier.name) or {}
        if not info.get("reached"):
            why = info.get("why")
            return f"does not reach {tier.name}" + (f" ({why})" if why else ""), True
    f = dispatch.failed(info, dispatch.WRITE, ro)
    if f is None:
        if info.get("write"):
            return "reads and writes", False
        return ("reached; not checked" if info.get("read") is None
                else "reads; write not checked"), False
    return dispatch.failure_text(info, dispatch.WRITE, ro) or "", f[0] != "read-only"


def _agent_rows(session: Session, tier: Tier) -> list[TierAgentOut]:
    """The tier's agent list: its chosen agent, the local agent where ticked, then every
    other agent that has the tier in its agent.yml or is set read-only for it, by name."""
    set_ids = {r.agent_id for r in tier.read_only_rows}
    rows: list[TierAgentOut] = []

    def add(agent: Agent | None, part: str) -> None:
        text, error = _pair(tier, agent)
        rows.append(TierAgentOut(
            agent_id=agent.id if agent else None,
            name=agent.name if agent else "local agent", part=part,  # type: ignore[arg-type]
            read_only=access.set_read_only(tier, agent), access=text, error=error))

    if tier.agent is not None:
        add(tier.agent, "file work")
    if tier.local_agent:
        add(None, "fallback" if tier.agent is not None else "file work")
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        if agent.id != tier.agent_id and (
                tier.name in (agent.tiers or {}) or agent.id in set_ids):
            add(agent, "mapped")
    return rows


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
            read_only_note=dispatch.read_only_note(t, cfg),
            local_read_only=bool(t.local_read_only),
            read_only_agents=[r.agent_id for r in t.read_only_rows],
            agents=_agent_rows(session, t),
            reported_free=spec.free_bytes, reported_total=spec.total_bytes,
            water_warning=water,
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
def change_tier(tier_id: int, body: TierPatch, session: SessionDep, cfg: SettingsDep) -> TierOut:
    tier = _get(session, tier_id)
    for agent_id in [body.agent_id, *(body.read_only_agents or [])]:
        if agent_id is not None and session.get(Agent, agent_id) is None:
            raise HTTPException(422, f"no agent {agent_id}")
    before = (tier.root, tier.local_agent, tier.local_read_only)
    try:
        update_tier(session, tier, TierChange(**body.model_dump()))
    except TierError as e:
        raise _error(e) from e
    if (tier.root, tier.local_agent, tier.local_read_only) != before \
            and tier.local_access is not None:
        tier.local_access = None  # the local agent checks the new folder on its next pass
        session.commit()
    return next(t for t in tiers(session, cfg) if t.id == tier_id)


@router.post("/{tier_id}/marker", response_model=TierOut)
def write_marker(tier_id: int, session: SessionDep, cfg: SettingsDep) -> TierOut:
    """Write the tier marker in a tier the local agent works (the Write marker button). The
    same checks as `modelharbor-agent init-tier`: the folder must hold one of the tier's
    verified copies, or the tier must have none (docs/host-agent.md, "Tier marker")."""
    tier = _get(session, tier_id)
    if not tier.local_agent:
        raise HTTPException(409, f"the local agent does not work {tier.name}; run "
                                 "`modelharbor-agent init-tier` on its agent's host")
    if access.read_only(tier, None) is not None:
        raise HTTPException(409, f"the local agent has {tier.name} read-only "
                                 f"({access.TIERS_PAGE}); write the marker with the agent "
                                 "that writes the tier, or clear the setting")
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
    # The same routing input the worker gives the engine, so Evaluate shows a download in
    # place of a copy no configured agent can make, as the worker would propose it.
    prop = evaluate(specs, artifact_views(session), trig, idle_days=cfg.policy.idle_days,
                    no_copy=no_copy_routes(session))
    return asdict(prop)

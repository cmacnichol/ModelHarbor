"""Tier endpoints: manage tiers, and evaluate triggers into proposals (nothing executes here).
With an admin token set, every route that changes a tier needs it, like every route that is not
a read (api/auth.py); reading and Evaluate do not."""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent import executor
from modelharbor.api import deps
from modelharbor.api.jobs import wake
from modelharbor.catalog import limits
from modelharbor.catalog.models import Agent, Copy, CopyState, Tier, utcnow
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import access, dispatch, roots, space, storage
from modelharbor.tiers.jobs import reconcile
from modelharbor.tiers.policy import OCCUPYING, Trigger, evaluate, past_high_water
from modelharbor.tiers.state import artifact_views, copy_routing, tier_spec, tier_specs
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
    # Where it has the tier, as it last reported (the local agent: its local root): the
    # root, the folder it used, the model folder they make, and whether the root is a
    # mount point with the mount's source (None: not asked).
    root: str | None = None
    folder: str | None = None
    path: str | None = None
    mount: bool | None = None
    mount_source: str | None = None
    # The free and total bytes of the volume it has the tier on, as it last reported them (the
    # local agent: its last reading); `space_free` None: it reports none. Old: three scheduled
    # reports missed (issue 137).
    space_free: int | None = None
    space_total: int | None = None
    space_reported: str | None = None  # when, ISO 8601; None: not known
    space_stale: bool = False


class TierOut(BaseModel):
    id: int
    name: str
    level: int
    host: str
    # The folder holding the tier's models under each machine's root (the same on every
    # host); each agent names the root. Set on the Tiers page; no absolute path is.
    folder: str
    # The local agent's root for the tier on the service's machine and where it comes from
    # ("harbor.yml": `local_roots`; "database": kept from the old root at the upgrade), and
    # the model folder it opens. Read-only here.
    local_root: str | None = None
    local_root_from: Literal["harbor.yml", "database"] | None = None
    local_path: str | None = None
    # Agents report different folders for the tier (different roots are fine).
    folder_warning: str | None = None
    # No agent reports a model folder for the tier, and the local agent has no root for it.
    folder_waiting: str | None = None
    # Agents that reach the tier read different storage ids in its marker: the tier's name
    # is on more than one storage location.
    storage_warning: str | None = None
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
    marker_written: bool    # the tier marker was written
    # The local agent does not find it in the model folder any more, and the tier has no
    # verified copy, so Write marker writes it again.
    marker_lost: bool = False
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
    # The tier's drive space (issue 137): the volume with the least free space among its
    # agents' current reports; None when no agent reports any. Stale: every report is old.
    reported_free: int | None = None
    reported_total: int | None = None
    space_stale: bool = False
    space_reported: str | None = None
    # The tier's disk is past its high-water mark, by a current report (the archive tier says
    # so in `water_warning`).
    space_warning: str | None = None
    # The archive tier is past the high-water mark the user set (by its budget or the
    # reported free space): nothing is removed from it to make room, so this only warns.
    water_warning: str | None = None


NO_ROOT_FIELD = ("a tier has no absolute path any more: give its `folder` (relative, the "
                 "same on every host); each agent names the root in its agent.yml, and the "
                 "local agent in `local_roots` in harbor.yml")


def _no_root(data: Any) -> Any:
    if isinstance(data, dict) and "root" in data:
        raise ValueError(NO_ROOT_FIELD)
    return data


class TierIn(BaseModel):
    name: str = Field(min_length=1, max_length=limits.size(Tier.name))
    level: int = Field(ge=1, le=10)
    role: Role = "ready"
    host: str = Field(default="", max_length=limits.size(Tier.host))
    folder: str = Field(default="models", max_length=limits.size(Tier.folder))
    local_agent: bool = False
    budget_gb: float | None = Field(default=None, gt=0)
    high_water: float = Field(default=0.90, gt=0, le=1)
    low_water: float = Field(default=0.80, gt=0, le=1)

    _refuse_root = model_validator(mode="before")(_no_root)


class TierPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=limits.size(Tier.name))
    level: int | None = Field(default=None, ge=1, le=10)
    role: Role | None = None
    host: str | None = Field(default=None, max_length=limits.size(Tier.host))
    # Changes only while the tier holds no copies.
    folder: str | None = Field(default=None, max_length=limits.size(Tier.folder))
    local_agent: bool | None = None
    agent_id: int | None = None
    clear_agent: bool = False
    local_read_only: bool | None = None
    read_only_agents: list[int] | None = None  # the full set; [] clears it
    # Left out: no change. null (or clear_budget): no budget, so only free space limits room.
    budget_gb: float | None = Field(default=None, gt=0)
    clear_budget: bool = False
    high_water: float | None = Field(default=None, gt=0, le=1)
    low_water: float | None = Field(default=None, gt=0, le=1)
    swap: bool = False

    _refuse_root = model_validator(mode="before")(_no_root)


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


def _pair(tier: Tier, agent: Agent | None, cfg: Settings) -> tuple[str, bool]:
    """One agent's access to one tier as the agent list shows it, and whether it is an
    error. Read-only is expected, never an error."""
    ro = access.read_only(tier, agent)
    if agent is None:
        if roots.local_root(tier, cfg) is None:
            return roots.no_root_text(tier), True
        info = tier.local_access
        if text := dispatch.not_reached(tier):
            return text, True
        if not info or (info.get("read") is None and info.get("write") is None):
            return (f"read-only ({ro})" if ro else "not checked yet"), False
    else:
        if agent.revoked:
            return "revoked", True
        if dispatch.too_old(agent, cfg):
            return dispatch.not_connected(agent, cfg), True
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


def _agent_rows(session: Session, tier: Tier, cfg: Settings) -> list[TierAgentOut]:
    """The tier's agent list: its chosen agent, the local agent where ticked, then every
    other agent that has the tier in its agent.yml or is set read-only for it, by name."""
    set_ids = {r.agent_id for r in tier.read_only_rows}
    rows: list[TierAgentOut] = []
    now = dt.datetime.now(dt.UTC)

    def add(agent: Agent | None, part: str) -> None:
        text, error = _pair(tier, agent, cfg)
        if agent is None:
            where = {"root": roots.local_root(tier, cfg), "path": roots.local_path(tier, cfg),
                     "folder": roots.folder(tier)}
            sp = space.local_usage(where["path"], now)
        else:
            info = (agent.tiers or {}).get(tier.name) or {}
            where = {k: info.get(k) for k in ("root", "folder", "path", "mount",
                                               "mount_source")}
            sp = space.from_report(info, now)
        where.update(space_free=sp.free, space_total=sp.total, space_stale=sp.stale,
                     space_reported=sp.reported.isoformat() if sp.reported else None)
        rows.append(TierAgentOut(
            agent_id=agent.id if agent else None,
            name=agent.name if agent else "local agent", part=part,  # type: ignore[arg-type]
            read_only=access.set_read_only(tier, agent), access=text, error=error, **where))

    if tier.agent is not None:
        add(tier.agent, "file work")
    if tier.local_agent:
        add(None, "fallback" if tier.agent is not None else "file work")
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        if agent.id != tier.agent_id and (
                tier.name in (agent.tiers or {}) or agent.id in set_ids):
            add(agent, "mapped")
    return rows


WAITING_FOLDER = "waiting for an agent that reports a folder"


def _folder_notes(session: Session, tier: Tier, cfg: Settings) -> tuple[str | None, str | None]:
    """(folder_warning, folder_waiting): agents that report different folders for the tier
    (different roots are fine), and whether no agent reports a model folder for it and the
    local agent has no root for it."""
    used: dict[str, str] = {}
    found = tier.local_agent and roots.local_root(tier, cfg) is not None
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        info = (agent.tiers or {}).get(tier.name)
        if not info or agent.revoked:
            continue
        if info.get("folder") is not None:
            used[agent.name] = info["folder"]
        if info.get("present") and info.get("path"):
            found = True
    expected = roots.folder(tier)
    warning = None
    if len(set(used.values())) > 1 or any(f != expected for f in used.values()):
        each = ", ".join(f"{name} {folder!r}" for name, folder in used.items())
        warning = (f"agents report different folders for {tier.name}: {each}; the tier's "
                   f"folder is {expected!r}")
    return warning, None if found else WAITING_FOLDER


def _storage_warning(session: Session, tier: Tier) -> str | None:
    """A tier is one storage location. Each written marker holds a random storage id, so
    agents that reach the tier and read different ids (a marker from before storage ids
    counts as one value) are looking at different places under one tier's name."""
    seen: dict[str, str | None] = {}
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        info = (agent.tiers or {}).get(tier.name)
        if info and not agent.revoked and info.get("reached"):
            seen[agent.name] = info.get("storage")
    local = tier.local_access or {}
    if tier.local_agent and local.get("reached") and "storage" in local:
        seen["the local agent"] = local.get("storage")
    if len(set(seen.values())) < 2:
        return None
    each = ", ".join(f"{name} ({sid[:8] if sid else 'no storage id'})"
                     for name, sid in seen.items())
    return (f"{tier.name} is on more than one storage location: {each} read different "
            "tier markers. A tier is one storage location: several agents may map it only "
            "when it is the same share. Give other storage its own tier, and remove the "
            "marker from the folder that is not this tier's")


def _verified(session: Session, tier: Tier) -> list[Copy]:
    return list(session.scalars(select(Copy).where(
        Copy.tier_id == tier.id, Copy.state == CopyState.verified)))


def _marker_lost(session: Session, tier: Tier, cfg: Settings) -> bool:
    info = tier.local_access or {}
    return (tier.local_agent and tier.marker_written is not None
            and info.get("reached") is False and info.get("read") is not False
            and access.read_only(tier, None) is None
            and roots.local_root(tier, cfg) is not None and not _verified(session, tier))


@router.get("", response_model=list[TierOut])
def tiers(session: SessionDep, cfg: SettingsDep) -> list[TierOut]:
    rows = list_tiers(session)
    views = artifact_views(session)
    out = []
    for t in rows:
        used = sum(a.bytes for a in views if a.copies.get(t.name) in OCCUPYING)
        agent_rows = _agent_rows(session, t, cfg)
        drive = space.summary(space.Space(r.space_free, r.space_total,
                                          space.parse_reported(r.space_reported), r.space_stale)
                              for r in agent_rows)
        # An old report does not decide the archive tier's warning (issue 137).
        current = not drive.stale
        spec = tier_spec(t, drive.free if current else None, drive.total if current else None)
        water = past_high_water(spec, used) if t.role == "archive" else None
        drive_warning = (space.warning(t.name, drive, t.high_water)
                         if t.role != "archive" else None)
        warning = None
        if t.agent is not None:
            if t.agent.revoked:
                warning = f"{t.agent.name} is revoked"
            elif not dispatch.connected(t.agent, cfg):
                warning = f"{t.agent.name} {dispatch.not_connected(t.agent, cfg)}"
            elif not dispatch.reaches(t.agent, t):
                why = ((t.agent.tiers or {}).get(t.name) or {}).get("why")
                warning = f"{t.agent.name} does not reach {t.name}" + (f": {why}" if why else "")
        folder_warning, folder_waiting = _folder_notes(session, t, cfg)
        out.append(TierOut(
            id=t.id, name=t.name, level=t.level, host=t.host, folder=roots.folder(t),
            local_root=roots.local_root(t, cfg),
            local_root_from=roots.local_root_from(t, cfg),  # type: ignore[arg-type]
            local_path=roots.local_path(t, cfg),
            folder_warning=folder_warning, folder_waiting=folder_waiting,
            storage_warning=_storage_warning(session, t),
            budget_gb=t.budget_gb,
            budget_bytes=int(t.budget_gb * 1e9) if t.budget_gb is not None else None,
            high_water=t.high_water, low_water=t.low_water, used_bytes=used,
            copies=copy_count(session, t), role=t.role,  # type: ignore[arg-type]
            local_agent=t.local_agent, agent_id=t.agent_id,
            agent=t.agent.name if t.agent else None, agent_warning=warning,
            marker_written=t.marker_written is not None,
            marker_lost=_marker_lost(session, t, cfg),
            access_error=dispatch.access_error(t, cfg),
            has_agent=dispatch.tier_has_agent(t, cfg),
            can_scan=dispatch.tier_can_scan(t, cfg),
            read_only_note=dispatch.read_only_note(t, cfg),
            local_read_only=bool(t.local_read_only),
            read_only_agents=[r.agent_id for r in t.read_only_rows],
            agents=agent_rows,
            reported_free=drive.free, reported_total=drive.total,
            space_stale=drive.stale,
            space_reported=drive.reported.isoformat() if drive.reported else None,
            space_warning=drive_warning,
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
    before = (tier.folder, tier.local_agent, tier.local_read_only)
    change = TierChange(**body.model_dump())
    if "budget_gb" in body.model_fields_set and body.budget_gb is None:
        change.clear_budget = True  # an explicit null clears it; left out, it stays (issue 107)
    try:
        update_tier(session, tier, change)
    except TierError as e:
        raise _error(e) from e
    if (tier.folder, tier.local_agent, tier.local_read_only) != before \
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
    base, root = roots.local_root(tier, cfg), roots.local_folder(tier, cfg)
    if base is None or root is None:
        raise HTTPException(409, f"the local agent {roots.no_root_text(tier)}")
    if not _is_dir(base):
        raise HTTPException(409, f"the root of {tier.name} is not there: {base}")
    verified = _verified(session, tier)
    if not _is_dir(root):
        if verified:
            raise HTTPException(409, f"the folder of {tier.name} is not there: {root}; the "
                                     "catalog lists copies on it, so check the root")
        try:
            root.mkdir(parents=True)  # a new, empty tier: its folder under the root
        except OSError as e:
            raise HTTPException(409, f"the folder {root} could not be made: {e}") from e
    found = executor.read_marker(root)
    if found is not None and found != tier.marker_id:
        raise HTTPException(409, f"{root} holds another tier's marker")
    folders = [dispatch.folder_of(c) for c in verified]
    if verified and not any(f is not None and (root / f).is_dir() for f in folders):
        raise HTTPException(409, f"none of the copies on {tier.name} is under {root}: check "
                                 "that this is the tier's folder and that the share is mounted")
    try:
        executor.write_marker(root, tier.marker_id or "", tier.name)
    except OSError as e:
        raise HTTPException(409, f"the marker could not be written: {e}") from e
    if _marker_lost(session, tier, cfg):
        tier.local_access = None   # the local agent looks again
    tier.marker_written = utcnow()
    session.commit()
    return next(t for t in tiers(session, cfg) if t.id == tier_id)


class LostCopyOut(BaseModel):
    artifact: str                 # its label
    artifact_id: int
    state: str                    # now, before it is marked missing
    bytes: int
    removed: bool                 # being removed from the library: nothing brings it back
    local: bool                   # no source to download it from again
    others: list[str]             # tiers with a verified copy, hottest first; empty: no other
    # What the next pass does for it: "now" (no further approval), "approval" (a job is
    # proposed), "later" (`note` says why), "waits" (`note` says for what), or null: no rule
    # asks for it, so it comes back when it is requested or used.
    back: Literal["now", "approval", "later", "waits"] | None
    source: str | None            # the tier it is copied from; null: the model's source
    note: str | None


class StorageReplacedOut(BaseModel):
    """What marking a tier's storage as replaced does, and why it is refused now
    (docs/tiering.md, "Storage that was replaced"). The confirmation shows exactly this."""

    tier: str
    allowed: bool
    refusals: list[str]
    copies: list[LostCopyOut]     # marked missing; those with no other copy first
    bytes_back: int               # copied back with no further approval
    jobs_ended: list[str]         # jobs on the files that are gone, and failed copies
    token: str                    # names this preview; the confirmation sends it


class StorageReplacedIn(BaseModel):
    confirm: str                  # the tier's name, as the confirmation showed it
    token: str


def _storage_out(p: storage.Plan) -> StorageReplacedOut:
    def lost(x: storage.Lost) -> LostCopyOut:
        art, back = x.copy.artifact, x.back
        return LostCopyOut(
            artifact=art.label, artifact_id=art.id, state=x.state,
            bytes=art.total_bytes or 0, removed=art.removed, local=art.source == "local",
            others=x.others, back=back.start if back else "waits" if x.waits else None,
            source=back.action.source_tier if back else None,
            note=back.note if back else x.waits)

    return StorageReplacedOut(
        tier=p.tier.name, allowed=not p.refusals, refusals=p.refusals,
        copies=[lost(x) for x in p.copies], bytes_back=p.bytes_back,
        jobs_ended=p.ended_text, token=p.token)


@router.get("/{tier_id}/storage-replaced", response_model=StorageReplacedOut)
def storage_replaced_preview(tier_id: int, session: SessionDep,
                             cfg: SettingsDep) -> StorageReplacedOut:
    """What marking the tier's storage as replaced would do: the copies marked missing, those
    of models with no verified copy on another tier first, and what is copied back; or why it
    is refused. Changes nothing."""
    return _storage_out(storage.plan(session, _get(session, tier_id), cfg.policy.idle_days))


@router.post("/{tier_id}/storage-replaced", response_model=StorageReplacedOut)
def storage_replaced(tier_id: int, body: StorageReplacedIn, request: Request,
                     session: SessionDep, cfg: SettingsDep) -> StorageReplacedOut:
    """The user confirmed that the tier's storage was replaced or emptied: its copies are
    marked missing and every assignment stays, so the rules copy the models back. No file is
    deleted. `409` while a job or scan runs on the tier, or when the preview named by `token`
    is out of date; with nothing left to mark, it changes nothing."""
    tier = _get(session, tier_id)
    if body.confirm != tier.name:
        raise HTTPException(422, f"confirm with the tier's name, {tier.name}")
    try:
        out = _storage_out(storage.replaced(session, tier, body.token, cfg.policy.idle_days))
    except TierError as e:
        session.rollback()
        raise _error(e) from e
    session.commit()
    reconcile(session, cfg.policy.idle_days)
    wake(request)
    return out


def _is_dir(path: str | Path) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


@router.delete("/{tier_id}", status_code=204)
def remove_tier(tier_id: int, session: SessionDep, force: bool = False,
                expected_copies: int | None = None, expected_name: str | None = None) -> None:
    try:
        delete_tier(session, _get(session, tier_id), force=force,
                    expected_copies=expected_copies, expected_name=expected_name)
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
    routes, no_copy = copy_routing(session)
    prop = evaluate(specs, artifact_views(session), trig, idle_days=cfg.policy.idle_days,
                    no_copy=no_copy, copy_routes=routes)
    return asdict(prop)

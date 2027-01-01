"""The Engines page: every engine the agents watch, grouped by host (issue 139).

GET shows agent reports, including the guard's own EngineState rows. The user's
confirmation records a single-use oMLX refresh approval. Only the agent contacts the
engine (issue 203).
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, StrictBool
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent.config import client_address
from modelharbor.agent.spec import VIEWS_ROOT
from modelharbor.api import deps
from modelharbor.api.agents import status_of
from modelharbor.catalog.models import (
    Agent,
    EngineProfile,
    EngineState,
    EngineStatus,
    FrontDoorWorkload,
    Tier,
    TierRole,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import engines, refresh, roots, unwatched
from modelharbor.tiers.paths import display_path

router = APIRouter(prefix="/api/engines", tags=["engines"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]

LOCAL = unwatched.LOCAL


class LoadedModelOut(BaseModel):
    model: str                  # as the engine named it
    artifact_id: int | None     # the artifact it was matched to; None: unknown
    artifact: str | None        # its label
    loaded: bool
    busy: bool
    backend: str | None         # the engine that really runs it; None: not reported
    past_front_door: bool = False   # in the memory of `backend`, not loaded by this front door


class BehindOut(BaseModel):
    """An engine behind a front door, as that saw it at its last answer."""

    name: str
    type: str | None            # None: an older front door, which does not say
    reachable: bool
    # Whether the models it has loaded past the front door are known (those are in `models`,
    # with `past_front_door`): known | unknown; None: an older front door, which never says
    others: str | None


class ProfileOut(BaseModel):
    name: str
    artifact_id: int | None
    artifact: str | None


class CapabilitiesOut(BaseModel):
    """What its agent can read from the engine or do to it, by its last answer. A name in
    neither list is not known."""

    version: int
    supported: list[str]
    unsupported: list[str]


class WorkloadOut(BaseModel):
    """A workload as the front door named it: `alias` and `draft` may name no artifact here."""

    name: str
    alias: str
    draft: str | None


class WorkloadsOut(BaseModel):
    """A front door's workloads as it last reported them. They are from its last answer, which
    is older than its last report when it did not answer that one; the engine's `status` says
    whether they are current."""

    reported: str | None        # when it gave them, ISO 8601
    age_s: int | None           # how long ago that is, by this service's clock
    entries: list[WorkloadOut] | None   # None: never reported, so not known; []: it has none


class RefreshTarget(BaseModel):
    engine_id: int
    change: str


class PendingRefresh(RefreshTarget):
    approved: bool


class RefreshApproval(RefreshTarget):
    confirm_unload: StrictBool


@router.post("/refresh", status_code=204)
def approve_refresh(body: RefreshApproval, session: SessionDep, cfg: SettingsDep) -> None:
    """Approve a single immediate oMLX reload, which unloads every loaded model. Refused
    (`409`) for an engine behind a front door, which refreshes it itself."""
    if not body.confirm_unload:
        raise HTTPException(422, "Confirm unloading all models before refreshing.")
    local = [e.model_dump() for e in cfg.engines]
    if why := refresh.approve(session, body.engine_id, body.change, local):
        raise HTTPException(409, why)


class UnlistedViews(BaseModel):
    """oMLX lists none of the views on the serving tier (issue 268)."""

    folder: str                 # what it needs as a second model folder
    aliases: list[str]


class EngineOut(BaseModel):
    undiscovered: list[str] = []    # folders a refresh should have found: a warning
    # Behind a front door: folders oMLX has not been seen to list. Not a fault, since the
    # front door has it look for new models only when a request needs one.
    unlisted: list[str] = []
    unlisted_views: UnlistedViews | None = None
    pending_refresh: PendingRefresh | None = None
    name: str
    type: str | None
    # reachable | not reachable | stale | not reported | needs upgrade (its agent is refused
    # for its protocol: the last report is kept but counts for nothing; issue 153)
    status: str
    seen: str | None            # the last report, ISO 8601
    answered: str | None        # the last report in which it answered
    error: str | None           # why it did not answer, by the last report
    url: str | None             # where the agent reads it
    ui_url: str | None          # its web UI: only a URL configured for it
    activity: str | None        # api | log; None: not reported
    loads: str | None           # itself | at-start
    front_door: str | None      # the front door on this host that it is behind
    # Who has models loaded and unloaded: front_door | engine (it loads what a request
    # names) | host (its process serves the model it was started with); None: not known
    lifecycle_owner: str | None
    # Where clients may reach it and who may use it, only as configured; behind a front door,
    # as the front door's entry has them.
    client_url: str | None
    restrictions: str | None
    capabilities: CapabilitiesOut | None    # None: its agent reported none
    configured: bool            # its agent lists it now (hello, or harbor.yml for local)
    workloads: WorkloadsOut | None      # None: it is not a front door
    behind: list[BehindOut] | None = None   # a front door's engines; None: not said
    models: list[LoadedModelOut]
    profile: ProfileOut | None  # the active engine profile


class HostOut(BaseModel):
    agent_id: int | None        # None: the local agent
    host: str                   # the agent's name; "local" for the service's own machine
    agent_status: str           # active | inactive | never connected | revoked
    engines: list[EngineOut]


class UnwatchedOut(BaseModel):
    """What is loaded on the serving tier is not known: no agent that works on it lists an
    engine, and no agent lists a front door."""

    tier: str
    hosts: list[str]    # the agents that work on it, "local" for the local agent; may be empty
    reason: str


class EnginesOut(BaseModel):
    hosts: list[HostOut]
    unwatched: UnwatchedOut | None  # None: the serving tier is watched, or there is none
    engine_interval_s: float
    stale_after_s: float


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value else None


def _text(value: Any) -> str | None:
    return None if value is None or value == "" else str(value)


RESTRICTIONS_SIZE = 300


def _owner(front_door: str | None, loads: str | None) -> str | None:
    if front_door:
        return "front_door"
    return {"itself": "engine", "at-start": "host"}.get(loads or "")


def _capabilities(row: EngineStatus | None) -> CapabilitiesOut | None:
    kept = engines.capabilities(row.capabilities) if row else None
    if kept is None:
        return None
    return CapabilitiesOut(version=kept["version"],
                           supported=[k for k, v in kept["can"].items() if v],
                           unsupported=[k for k, v in kept["can"].items() if not v])


def _workloads(types: set[str | None], row: EngineStatus | None, kept: list[FrontDoorWorkload],
               now: dt.datetime) -> WorkloadsOut | None:
    if engines.FRONT_DOOR not in types and not kept:
        return None
    # The stored row may still be of another engine that had this name until now.
    reported = row.answered if row and row.type == engines.FRONT_DOOR else None
    return WorkloadsOut(
        reported=_iso(reported),
        age_s=max(0, int((now - reported).total_seconds())) if reported else None,
        entries=[WorkloadOut(name=w.name, alias=w.alias, draft=w.draft) for w in kept]
        if reported or kept else None)


NEEDS_UPGRADE = "needs upgrade"


def _views_folder(session: Session, agent: Agent | None, cfg: Settings) -> str:
    """The views folder as this host's oMLX is to be given it."""
    tier = session.scalar(select(Tier).where(Tier.role == TierRole.serving))
    base = None
    if tier is not None:
        base = roots.local_path(tier, cfg) if agent is None else (
            (agent.tiers or {}).get(tier.name) or {}).get("path")
    return display_path(str(base), VIEWS_ROOT) if base else \
        f"{VIEWS_ROOT} in the serving tier's model folder"


def _engines(session: Session, agent: Agent | None, configured: list[dict[str, Any]],
             cfg: Settings, now: dt.datetime) -> list[EngineOut]:
    """One host's engines: those its agent lists, those it has reported, and any whose
    loaded models are still kept from an earlier report (the guard still reads those)."""
    agent_id = agent.id if agent else None
    host = agent.name if agent else LOCAL

    def mine(column):
        return column.is_(None) if agent_id is None else column == agent_id

    rows = {r.engine: r for r in session.scalars(
        select(EngineStatus).where(mine(EngineStatus.agent_id)))}
    states: dict[str, list[EngineState]] = {}
    for s in session.scalars(select(EngineState).where(mine(EngineState.agent_id))
                             .order_by(EngineState.model, EngineState.id)):
        states.setdefault(s.engine, []).append(s)
    workloads: dict[str, list[FrontDoorWorkload]] = {}
    for w in session.scalars(select(FrontDoorWorkload).where(mine(FrontDoorWorkload.agent_id))
                             .order_by(FrontDoorWorkload.name, FrontDoorWorkload.id)):
        workloads.setdefault(w.engine, []).append(w)
    profiles: dict[str, EngineProfile] = {}
    for p in session.scalars(select(EngineProfile).where(EngineProfile.active.is_(True))
                             .order_by(EngineProfile.id)):
        # Its agent's reports made it, or it was written by hand for this host.
        if (agent_id is not None and p.agent_id == agent_id) or \
                (p.agent_id is None and p.host == host):
            profiles.setdefault(p.engine, p)
    config = {str(c["name"]): c for c in configured if isinstance(c, dict) and c.get("name")}

    doors = set(engines.front_doors(session))
    change = refresh.serving_change(session)
    views_folder = _views_folder(session, agent, cfg)
    out: list[EngineOut] = []
    for name in sorted(set(rows) | set(states) | set(config)):
        row, conf, held = rows.get(name), config.get(name, {}), states.get(name, [])
        if row is not None:
            seen, reachable = row.seen, row.reachable
        elif held:   # reports from before the engine's status was kept
            seen, reachable = max(s.seen for s in held), True
        else:
            seen, reachable = None, True
        profile = profiles.get(name)
        door = refresh.named_door(name, configured) or (row.front_door if row else None)
        pending = None
        if row and not door and (token := refresh.pending(row, change)):
            pending = PendingRefresh(engine_id=row.id, change=token,
                                     approved=refresh.approved(row, token, now))
        missing, unlisted = [], []
        if row and row.type == "omlx" and door:
            unlisted = refresh.unlisted(session, row)
        elif row and row.type == "omlx" and row.refreshed_change and not pending:
            missing = refresh.unlisted(session, row)
        no_views = refresh.unlisted_views(session, row) if row and row.type == "omlx" and (
            door or (row.refreshed_change and not pending)) else []
        loads = row.loads if row and row.loads else _text(conf.get("loads"))
        # Behind a front door, clients connect to it: its entry says where and who.
        access = config.get(door, {}) if door else conf
        restrictions = _text(access.get("restrictions"))
        out.append(EngineOut(
            undiscovered=missing, unlisted=unlisted,
            unlisted_views=UnlistedViews(folder=views_folder, aliases=no_views)
            if no_views else None,
            name=name, pending_refresh=pending,
            type=row.type if row else _text(conf.get("type")),
            status=NEEDS_UPGRADE if agent is not None and agent.refused
            else engines.status(seen, reachable, now, cfg.agents.engine_interval_s),
            seen=_iso(seen), answered=_iso(row.answered if row else None),
            error=row.error if row else None,
            url=row.url if row and row.url else _text(conf.get("url")),
            # Only a URL configured for the engine, as its agent reported it or, before the
            # first report, as its agent lists it.
            ui_url=row.ui_url if row else engines.web_url(conf.get("ui_url")),
            activity=row.activity if row else None,
            loads=loads, front_door=door, configured=name in config,
            lifecycle_owner=_owner(door, loads),
            # Only the agent's list says who may reach it. That its agent reads it over
            # loopback proves nothing about clients, and a report cannot claim it.
            client_url=client_address(access.get("client_url")),
            restrictions=restrictions and restrictions[:RESTRICTIONS_SIZE],
            capabilities=_capabilities(row),
            workloads=_workloads({row.type if row else None, _text(conf.get("type"))}, row,
                                 workloads.get(name, []), now),
            models=[LoadedModelOut(model=s.model, artifact_id=s.artifact_id,
                                   artifact=s.artifact.label if s.artifact else None,
                                   loaded=s.loaded, busy=s.busy, backend=s.backend,
                                   past_front_door=engines.past_front_door(s, doors))
                    for s in held],
            behind=None if row is None or row.behind is None else
            [BehindOut(**e) for e in row.behind],
            profile=ProfileOut(name=profile.name, artifact_id=profile.artifact_id,
                               artifact=profile.artifact.label if profile.artifact else None)
            if profile else None))
    return out


@router.get("", response_model=EnginesOut)
def list_engines(request: Request, session: SessionDep, cfg: SettingsDep) -> EnginesOut:
    """Every monitored engine, grouped by host: the local agent first, then each host
    agent by name. A host with no engine is left out."""
    now = utcnow()
    interval = cfg.agents.engine_interval_s
    hosts: list[HostOut] = []
    local = _engines(session, None, [e.model_dump() for e in cfg.engines], cfg, now)
    if local:
        # The local agent has no ping: active while the worker runs, as on the Agents page.
        worker = getattr(request.app.state, "worker", None)
        active = worker is not None and getattr(worker, "last_pass", None) is not None
        hosts.append(HostOut(agent_id=None, host=LOCAL,
                             agent_status="active" if active else "inactive", engines=local))
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        found = _engines(session, agent, list(agent.engines or []), cfg, now)
        if found:
            hosts.append(HostOut(agent_id=agent.id, host=agent.name,
                                 agent_status=status_of(agent, cfg), engines=found))
    found = unwatched.serving_tier(session, cfg)
    return EnginesOut(hosts=hosts, engine_interval_s=interval,
                      unwatched=UnwatchedOut(tier=found.tier, hosts=found.hosts,
                                             reason=found.reason) if found else None,
                      stale_after_s=engines.STALE_INTERVALS * interval)

"""Automation settings, move requests and usage reports.

Nothing here copies or removes a file: a request or a rule ends as transfer jobs for agents.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.jobs import wake
from modelharbor.api.settings import mcp_assistant
from modelharbor.catalog import limits
from modelharbor.catalog.models import MoveRequest, UsageEvent, utcnow
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import automation as auto
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import moves
from modelharbor.tiers.policy import MovePhase, Proposal

router = APIRouter(prefix="/api", tags=["automation"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


class AutomationOut(BaseModel):
    settings: auto.Automation
    default_idle_days: int  # from the config file; used while settings.idle_days is unset
    in_window: bool         # whether housekeeping jobs may start right now


@router.get("/automation", response_model=AutomationOut)
def get_automation(session: SessionDep, cfg: SettingsDep) -> AutomationOut:
    settings = auto.load(session)
    return AutomationOut(settings=settings, default_idle_days=cfg.policy.idle_days,
                         in_window=settings.in_window())


@router.put("/automation", response_model=AutomationOut)
def set_automation(body: auto.Automation, request: Request, session: SessionDep,
                   cfg: SettingsDep) -> AutomationOut:
    """Saving a rule as "auto" is the user's approval for that rule's actions."""
    if bool(body.window_start) != bool(body.window_end):
        raise HTTPException(422, "a time window needs both a start and an end")
    auto.save(session, body)
    wake(request)
    return get_automation(session, cfg)


# ------------------------------------------------------------------ move requests
class MoveIn(BaseModel):
    artifact: str | int  # an alias or an artifact id
    tier: str | int | None = None  # a tier name or id; left out with `automatic`
    assign: bool = False  # True: assign the artifact to the tier; False: move it once
    automatic: bool = False  # True: set the artifact back to automatic placement instead
    source: auto.PublicSource = "api"
    # Why, shown to the user.
    note: str | None = Field(default=None, max_length=limits.size(MoveRequest.note))

    @model_validator(mode="after")
    def _one_target(self) -> MoveIn:
        if (self.tier is None) != self.automatic:
            raise ValueError("give a tier, or automatic without one")
        return self


class MoveOut(BaseModel):
    id: int
    artifact: str
    artifact_id: int
    tier: str | None     # None: back to automatic placement (`automatic`)
    automatic: bool
    source: str
    assign: bool
    # Whether it takes copies off hotter tiers once the one on `tier` is verified: a one-time
    # move or an assignment to a colder tier. For an assignment that waits, as things are now.
    remove_hotter: bool
    state: str  # pending (needs approval) | approved (in progress) | done | cancelled
    note: str | None
    detail: str | None
    # What it is doing now, computed on read (docs/tiering.md, "Following a request").
    phase: MovePhase
    reason: str | None   # why it waits, is blocked or failed, or how it ended
    progress: float | None  # 0..1 while its copy runs and the size is known


def _proposal(session: Session, cfg: Settings, rows: list[MoveRequest]) -> Proposal | None:
    """The policy engine's proposal, evaluated once, only when a request is in progress."""
    if not any(r.state == "approved" for r in rows):
        return None
    return jobq.current_proposal(session, cfg.policy.idle_days)


def _move_out(session: Session, cfg: Settings, r: MoveRequest,
              proposal: Proposal | None = None) -> MoveOut:
    if proposal is None:
        proposal = _proposal(session, cfg, [r])
    st = moves.status(session, r, cfg, proposal)
    return MoveOut(id=r.id, artifact=r.artifact.label, artifact_id=r.artifact_id,
                   tier=r.tier.name if r.tier else None, automatic=r.tier is None,
                   source=r.source, assign=r.assign,
                   remove_hotter=moves.removes_hotter(session, r), state=r.state, note=r.note,
                   detail=r.detail, phase=st.phase, reason=st.reason, progress=st.progress)


def _move(session: Session, move_id: int) -> MoveRequest:
    req = session.get(MoveRequest, move_id)
    if req is None:
        raise HTTPException(404, f"no move request {move_id}")
    return req


@router.post("/moves", response_model=MoveOut, status_code=201)
def request_move(body: MoveIn, request: Request, session: SessionDep,
                 cfg: SettingsDep) -> MoveOut:
    """Ask for an artifact to be moved to a tier, or with `automatic` to be set back to
    automatic placement. Depending on the mode the user gave this kind of requester, the
    request is approved at once or waits as `pending`."""
    try:
        if body.tier is None:
            req = moves.request_automatic(session, body.artifact, body.source, note=body.note)
        else:
            req = moves.request_move(session, body.artifact, body.tier, body.source,
                                     assign=body.assign, note=body.note)
    except moves.MoveError as e:
        raise HTTPException(e.status, str(e)) from e
    wake(request)
    return _move_out(session, cfg, req)


@router.get("/moves", response_model=list[MoveOut])
def list_moves(session: SessionDep, cfg: SettingsDep, limit: int = 30) -> list[MoveOut]:
    """The move requests, newest first: every pending or approved one, however old, and the
    newest `limit` that are done or cancelled."""
    rows = moves.list_moves(session, limit)
    proposal = _proposal(session, cfg, rows)
    return [_move_out(session, cfg, r, proposal) for r in rows]


@router.get("/moves/{move_id}", response_model=MoveOut)
def get_move(move_id: int, session: SessionDep, cfg: SettingsDep) -> MoveOut:
    """One move request and what it is doing now: `phase`, `reason` and `progress`. A
    client that asked for a move follows it here."""
    return _move_out(session, cfg, _move(session, move_id))


@router.post("/moves/{move_id}/approve", response_model=MoveOut)
def approve_move(move_id: int, request: Request, session: SessionDep,
                 cfg: SettingsDep) -> MoveOut:
    req = _move(session, move_id)
    try:
        moves.approve(session, req)
    except moves.MoveError as e:
        raise HTTPException(e.status, str(e)) from e
    wake(request)
    return _move_out(session, cfg, req)


@router.post("/moves/{move_id}/cancel", response_model=MoveOut)
def cancel_move(move_id: int, request: Request, session: SessionDep,
                cfg: SettingsDep) -> MoveOut:
    req = _move(session, move_id)
    try:
        moves.cancel(session, req)
    except moves.MoveError as e:
        raise HTTPException(e.status, str(e)) from e
    wake(request)
    return _move_out(session, cfg, req)


@router.post("/moves/{move_id}/withdraw", response_model=MoveOut)
def withdraw_move(move_id: int, request: Request, session: SessionDep,
                  cfg: SettingsDep) -> MoveOut:
    """An MCP client takes back its own request (docs/tiering.md, "Move requests"). Only one
    made over MCP that still waits for the user."""
    req = _move(session, move_id)
    try:
        moves.withdraw(session, req)
    except moves.MoveError as e:
        raise HTTPException(e.status, str(e)) from e
    wake(request)
    return _move_out(session, cfg, req)


# ------------------------------------------------------------------ usage
class UsageIn(BaseModel):
    artifact: str | int
    engine: str = Field(default="unknown", max_length=limits.size(UsageEvent.engine))
    # Who reports it, as the caller says: the admin token (when set) says only that the caller
    # holds it, not who it is, so this stops an honest MCP server while the user has MCP usage
    # reports off; it is no security boundary.
    source: Literal["api", "agent", "gateway", "mcp"] = "api"


@router.post("/usage", status_code=204)
def report_usage(body: UsageIn, request: Request, session: SessionDep) -> None:
    """Report one successful inference use of an artifact (from an agent, the LLM gateway,
    a script or an MCP client). It sets "last used", which the idle and demand rules read.
    A report from an MCP client is refused unless the user turned those on in Settings."""
    if body.source == "mcp" and not mcp_assistant(session).mcp_usage:
        raise HTTPException(403, "usage reports from MCP clients are turned off in "
                                 "ModelHarbor's Settings")
    try:
        art = moves.find_artifact(session, body.artifact)
    except moves.MoveError as e:
        raise HTTPException(e.status, str(e)) from e
    art.last_used = utcnow()
    session.add(UsageEvent(artifact_id=art.id, engine=body.engine))
    session.commit()
    wake(request)

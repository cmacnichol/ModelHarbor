"""The Agents page: the local agent and every configured host agent (docs/host-agent.md,
"Agents page"). Adding an agent, replacing its token, revoking and removing it hand out or
withdraw access to file work: with an admin token set they need it, like every route that is
not a read (api/auth.py)."""

from __future__ import annotations

import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from modelharbor import buildinfo
from modelharbor.api import deps
from modelharbor.api.auth import token_sha256
from modelharbor.catalog import limits
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Agent,
    EngineProfile,
    EngineState,
    EngineStatus,
    FrontDoorWorkload,
    MoveRequest,
    Scan,
    ScanState,
    Tier,
    TierReadOnly,
    TransferJob,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import access, dispatch, roots
from modelharbor.tiers.store import list_tiers

router = APIRouter(prefix="/api/agents", tags=["agents"])
DEFAULT_BRANCH = "main"
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]

MIN_TOKEN = 24


class TierReport(BaseModel):
    tier: str
    root: str | None = None        # the tier's root on that host (agent.yml, local_roots)
    folder: str | None = None      # the tier's folder it used under the root
    path: str | None = None        # the model folder: root joined with folder
    mount: bool | None = None      # the root is a mount point; None: not asked (mount: true)
    mount_source: str | None = None  # what is mounted there (host:/export, \\host\share)
    present: bool = False
    reached: bool = False
    why: str | None = None
    free: int | None = None
    total: int | None = None
    read: bool | None = None       # the read check: None when not checked
    read_why: str | None = None
    write: bool | None = None      # the write check: None when not checked or read-only
    write_why: str | None = None
    read_only: bool = False        # set in the agent's agent.yml: expected, not an error
    read_only_set: bool = False    # set read-only for it on the Tiers page: expected too
    read_speed: int | None = None  # how fast its drive reads, in bytes per second
    read_speed_at: str | None = None   # when the agent measured that
    read_speed_why: str | None = None  # why it has not; None too when the agent does not say
    checked: str | None = None     # when the service received the checks
    error: str | None = None       # a failed check, as shown ("Write failed: ...")


class EngineOut(BaseModel):
    engine: str
    model: str
    artifact: str | None
    loaded: bool
    busy: bool


class AgentOut(BaseModel):
    id: int
    name: str
    status: str            # active | inactive | never connected | revoked
    last_ping: str | None
    changed: str | None    # when it last became active or inactive
    doing: str | None      # what its last ping said
    version: str | None
    commit: str | None     # the commit its build was made from
    commit_note: str | None  # why that is not known or not all; both None: it did not say
    protocol: int | None
    needs_upgrade: bool
    os: str | None
    tiers: list[TierReport]
    chosen_by: list[str]   # tiers whose file work it does
    job: int | None        # the job it is running
    engines: list[EngineOut]


class LocalOut(BaseModel):
    version: str            # the service's own build: the local agent is part of it
    commit: str | None
    commit_note: str | None
    active: bool
    last_pass: str | None
    works: list[str]        # tiers it works as their agent
    fallback_for: list[str]  # tiers it works while their host agent is not connected
    tiers: list[TierReport]  # its read and write checks of those tiers' roots
    engines: list[EngineOut]


class AgentsOut(BaseModel):
    local: LocalOut
    agents: list[AgentOut]
    ping_interval_s: float


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=limits.size(Agent.name))
    token: str | None = Field(default=None, min_length=MIN_TOKEN, max_length=200)


class TokenIn(BaseModel):
    token: str | None = Field(default=None, min_length=MIN_TOKEN, max_length=200)


class Created(BaseModel):
    agent: AgentOut
    token: str     # shown once
    env: str       # how to set it on the host
    config: str    # an agent.yml to start from


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _engines(session: Session, agent_id: int | None) -> list[EngineOut]:
    """The models its engines last reported. None for an agent refused for its protocol:
    those reports are kept but count for nothing (issue 153); `needs_upgrade` says why."""
    if agent_id is not None and session.scalar(
            select(Agent.refused).where(Agent.id == agent_id)):
        return []
    rows = session.scalars(select(EngineState).where(
        EngineState.agent_id.is_(None) if agent_id is None else
        EngineState.agent_id == agent_id).order_by(EngineState.engine, EngineState.model))
    return [EngineOut(engine=r.engine, model=r.model,
                      artifact=r.artifact.label if r.artifact else None,
                      loaded=r.loaded, busy=r.busy) for r in rows]


def status_of(agent: Agent, cfg: Settings) -> str:
    if agent.revoked:
        return "revoked"
    if agent.last_ping is None:
        return "never connected"
    return "active" if dispatch.connected(agent, cfg) else "inactive"


def _report(name: str, info: dict | None, set_here: bool) -> TierReport:
    info = info or {}
    fields = {k: v for k, v in info.items() if k in TierReport.model_fields
              and k not in ("tier", "error", "read_only_set")}
    # Read-only (agent.yml or the Tiers page) is expected, not an error, and a failed write
    # check of a read-only pair is not one either: no job writes there.
    error = dispatch.check_error(info, access.why_read_only(info, set_here))
    return TierReport(tier=name, error=error, read_only_set=set_here, **fields)


def _local_report(tier: Tier, cfg: Settings) -> TierReport:
    """The local agent's checks of one tier it works. Without a root for the tier on this
    machine it does no file work there, and says so."""
    info = tier.local_access or {}
    root = roots.local_root(tier, cfg)
    if root is None:
        return TierReport(tier=tier.name, folder=roots.folder(tier),
                          why=f"the local agent {roots.no_root_text(tier)}",
                          read_only_set=bool(tier.local_read_only),
                          error=f"the local agent {roots.no_root_text(tier)}")
    # `reached` and `why` are the local agent's own (its folder, and the marker once
    # written; issue 117); a check stored before them counts a readable folder as reached.
    reached = info.get("reached")
    return TierReport(tier=tier.name, root=root, folder=roots.folder(tier),
                      path=roots.local_path(tier, cfg), present=info.get("read") is not None,
                      reached=info.get("read") is True if reached is None else bool(reached),
                      why=info.get("why") or (
                          info.get("read_why") if info.get("read") is None else None),
                      read=info.get("read"), read_why=info.get("read_why"),
                      write=info.get("write"), write_why=info.get("write_why"),
                      read_speed=info.get("read_speed"),
                      read_speed_at=info.get("read_speed_at"),
                      read_speed_why=info.get("read_speed_why"),
                      checked=info.get("checked"), read_only_set=bool(tier.local_read_only),
                      error=dispatch.check_error(info, access.read_only(tier, None)))


def agent_out(session: Session, agent: Agent, cfg: Settings) -> AgentOut:
    job = session.scalar(select(TransferJob.id).where(
        TransferJob.agent_id == agent.id, TransferJob.state.in_(CLAIMED_JOB_STATES)))
    set_here = set(session.scalars(select(Tier.name).join(
        TierReadOnly, TierReadOnly.tier_id == Tier.id).where(TierReadOnly.agent_id == agent.id)))
    doing = agent.ping_state
    if doing == "running" and agent.ping_job_id:
        doing = f"running job {agent.ping_job_id}"
    return AgentOut(
        id=agent.id, name=agent.name, status=status_of(agent, cfg),
        last_ping=_iso(agent.last_ping), changed=_iso(agent.changed), doing=doing,
        version=agent.version, commit=agent.commit, commit_note=agent.commit_note,
        protocol=agent.protocol,
        needs_upgrade=dispatch.too_old(agent, cfg),
        os=agent.os,
        tiers=[_report(name, info, name in set_here)
               for name, info in sorted((agent.tiers or {}).items())],
        chosen_by=[t.name for t in session.scalars(
            select(Tier).where(Tier.agent_id == agent.id).order_by(Tier.level))],
        job=job, engines=_engines(session, agent.id),
    )


def _get(session: Session, agent_id: int) -> Agent:
    agent = session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(404, f"no agent {agent_id}")
    return agent


def _token(given: str | None) -> str:
    return given or secrets.token_urlsafe(32)


# Commented out: an agent told of an engine that does not run reports it as not reachable, and
# a front door that does not answer holds back every removal on the serving tier.
STARTER_ENGINES = """\
# The engines on this host, or the front door, so that ModelHarbor knows which models are in
# use. Uncomment and change what runs here. key_env names a variable in agent.env, never the
# key itself. More types: agent.example.yml.
#engines:
#  - name: berth                 # a front door; only once it runs
#    type: berth
#    url: http://127.0.0.1:8767
#    ui_url: https://berth.example.lan/   # optional: its web UI, linked on the Engines page
#    client_url: https://berth.example.lan/v1   # optional: where clients reach it
#    key_env: MODELHARBOR_BERTH_TOKEN
#  - name: llama                 # an engine
#    type: llama-server
#    url: http://127.0.0.1:8002
#    loads: at-start
"""


def _https(service: str) -> bool:
    return service.lower().startswith("https://")


def starter_config(service: str, name: str = "<agent name>") -> str:
    """The agent.yml to start from, in the install panel and after adding an agent. The tiers
    are for the person to fill in; the token is never here (it goes in agent.env)."""
    http = "" if _https(service) else (
        "allow_http: true  # this address is plain http: the agent token travels unencrypted\n")
    return (f"service: {service}\n{http}name: {name}\ntiers:\n"
            "  # <tier name>: <the tier's root on this host; the tier's folder is added>\n"
            f"{STARTER_ENGINES}")


def _created(session: Session, agent: Agent, token: str, cfg: Settings,
             request: Request) -> Created:
    service = str(request.base_url).rstrip("/")
    return Created(
        agent=agent_out(session, agent, cfg), token=token,
        env=("Put the token in a file only the service account can read, and point "
             "MODELHARBOR_AGENT_TOKEN_FILE at it (or set MODELHARBOR_AGENT_TOKEN):\n"
             "MODELHARBOR_AGENT_TOKEN=<the token above>"),
        config=starter_config(service, agent.name))


class InstallOs(BaseModel):
    id: Literal["macos", "windows", "linux"]
    label: str
    readme: str     # the OS page of deploy/agent/, at `ref`
    files: list[dict[str, str]]  # {"label", "url"}: the service definition or installer


class InstallOut(BaseModel):
    """What someone installing a host agent needs (issue 143): the version this service runs,
    the git ref the links point at, the `uv tool install` source and the per-OS pages."""

    version: str
    ref: str               # the release tag, or the default branch
    ref_is_tag: bool       # False: no release tag is configured, so `ref` is the default branch
    service: str           # this service's address as the agent should name it
    https: bool            # False: an agent refuses it unless allow_http is set (or it is loopback)
    uv_source: str         # for `uv tool install "<uv_source>"`
    common: str            # deploy/agent/README.md at `ref`
    example: str           # deploy/agent/agent.example.yml at `ref`
    config: str            # an agent.yml to start from, as `Created.config` has for one agent
    systems: list[InstallOs]


@router.get("/install", response_model=InstallOut)
def install(request: Request, cfg: SettingsDep) -> InstallOut:
    """Links and the install command for a host agent. Read-only, like the list."""
    repo = cfg.agents.repo_url.rstrip("/")
    tag = (cfg.agents.release_tag or "").strip() or None
    ref = tag or DEFAULT_BRANCH
    blob = f"{repo}/blob/{ref}/deploy/agent"
    service = str(request.base_url).rstrip("/")
    return InstallOut(
        version=buildinfo.THIS.version, ref=ref, ref_is_tag=tag is not None, service=service,
        https=_https(service),
        uv_source=f"git+{repo}@{ref}#subdirectory=backend",
        common=f"{blob}/README.md", example=f"{blob}/agent.example.yml",
        config=starter_config(service),
        systems=[
            InstallOs(id="macos", label="macOS", readme=f"{blob}/macos/README.md", files=[
                {"label": "LaunchDaemon plist",
                 "url": f"{blob}/macos/com.example.modelharbor-agent.plist"}]),
            InstallOs(id="windows", label="Windows", readme=f"{blob}/windows/README.md", files=[
                {"label": "install-agent.ps1", "url": f"{blob}/windows/install-agent.ps1"}]),
            InstallOs(id="linux", label="Linux", readme=f"{blob}/linux/README.md", files=[
                {"label": "systemd unit", "url": f"{blob}/linux/modelharbor-agent.service"}]),
        ])


@router.get("", response_model=AgentsOut)
def agents(request: Request, session: SessionDep, cfg: SettingsDep) -> AgentsOut:
    worker = getattr(request.app.state, "worker", None)
    last = getattr(worker, "last_pass", None)
    tiers = list_tiers(session)
    build = buildinfo.THIS
    local = LocalOut(
        version=build.version, commit=build.commit, commit_note=build.commit_note,
        active=worker is not None and last is not None,
        last_pass=_iso(last),
        works=[t.name for t in tiers if t.local_agent and t.agent_id is None],
        fallback_for=[t.name for t in tiers if t.local_agent and t.agent_id is not None],
        tiers=[_local_report(t, cfg) for t in tiers if t.local_agent],
        engines=_engines(session, None),
    )
    rows = session.scalars(select(Agent).order_by(Agent.name))
    return AgentsOut(local=local, agents=[agent_out(session, a, cfg) for a in rows],
                     ping_interval_s=cfg.agents.ping_interval_s)


@router.post("", response_model=Created, status_code=201)
def add_agent(body: AgentIn, request: Request, session: SessionDep,
              cfg: SettingsDep) -> Created:
    name = body.name.strip()
    if session.scalar(select(Agent).where(Agent.name == name)) is not None:
        raise HTTPException(409, f"an agent named {name} exists")
    token = _token(body.token)
    agent = Agent(name=name, token_sha256=token_sha256(token))
    session.add(agent)
    session.commit()
    return _created(session, agent, token, cfg, request)


@router.post("/{agent_id}/token", response_model=Created)
def replace_token(agent_id: int, body: TokenIn, request: Request, session: SessionDep,
                  cfg: SettingsDep) -> Created:
    """The old token stops working at once. A job the agent is running can no longer be
    confirmed, so the agent stops it and its lease runs out."""
    agent = _get(session, agent_id)
    token = _token(body.token)
    agent.token_sha256, agent.revoked = token_sha256(token), False
    session.commit()
    return _created(session, agent, token, cfg, request)


@router.post("/{agent_id}/revoke", response_model=AgentOut)
def revoke(agent_id: int, session: SessionDep, cfg: SettingsDep) -> AgentOut:
    agent = _get(session, agent_id)
    agent.revoked = True
    session.commit()
    return agent_out(session, agent, cfg)


@router.delete("/{agent_id}", status_code=204)
def remove(agent_id: int, session: SessionDep) -> None:
    """Only when no tier chooses it and it runs no job or scan. Every other row that names
    it is cleared (finished jobs and scans) or deleted (its engine states, the profiles its
    reports made, its engines' last status, and the tiers' read-only settings for it).
    Checked here, not left to the foreign keys, so that the answer says what is in the way."""
    agent = _get(session, agent_id)
    chosen = [t.name for t in session.scalars(select(Tier).where(Tier.agent_id == agent.id))]
    if chosen:
        raise HTTPException(409, f"{', '.join(chosen)} chose {agent.name}; choose another "
                                 "agent for them first")
    if session.scalar(select(TransferJob.id).where(
            TransferJob.agent_id == agent.id, TransferJob.state.in_(CLAIMED_JOB_STATES))):
        raise HTTPException(409, f"{agent.name} is running a job; revoke it and wait for "
                                 "the job to end")
    if session.scalar(select(Scan.id).where(
            Scan.agent_id == agent.id, Scan.state == ScanState.running.value)):
        raise HTTPException(409, f"{agent.name} is running a scan; revoke it and wait for "
                                 "the scan to end")
    for job in session.scalars(select(TransferJob).where(TransferJob.agent_id == agent.id)):
        job.agent_id = None
    for scan in session.scalars(select(Scan).where(Scan.agent_id == agent.id)):
        scan.agent_id = None
    for req in session.scalars(select(MoveRequest).where(MoveRequest.agent_id == agent.id)):
        req.agent_id = None
    for row in session.scalars(select(EngineState).where(EngineState.agent_id == agent.id)):
        session.delete(row)
    session.execute(delete(FrontDoorWorkload).where(FrontDoorWorkload.agent_id == agent.id))
    for status in session.scalars(select(EngineStatus).where(
            EngineStatus.agent_id == agent.id)):
        session.delete(status)
    for profile in session.scalars(select(EngineProfile).where(
            EngineProfile.agent_id == agent.id)):
        session.delete(profile)  # made from its reports; hand-written ones have no agent
    # The tiers set read-only for it: the setting goes with the agent (issue 32).
    session.execute(delete(TierReadOnly).where(TierReadOnly.agent_id == agent.id))
    # Engine states and profiles have no relationship to the agent, so the session would
    # not know to write them first: flush, then delete the agent.
    session.flush()
    session.delete(agent)
    session.commit()

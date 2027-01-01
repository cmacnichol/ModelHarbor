"""The calls a host agent makes (docs/host-agent.md, "Connection"). Every call carries the
agent's token; nothing here connects out to an agent."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from modelharbor.agent.spec import OPS, OPS_V2, SCAN, JobResult
from modelharbor.api import deps
from modelharbor.api.auth import current_agent
from modelharbor.api.jobs import wake
from modelharbor.catalog import limits, serving
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    MoveRequest,
    MoveState,
    Scan,
    ScanState,
    Tier,
    TierReadOnly,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.tiers import access as tier_access
from modelharbor.tiers import dispatch, engines, moves, refresh, roots, views
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.policy import MovePhase, MoveStatus

router = APIRouter(prefix="/api/agent", tags=["agent"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
# `hello` and `ping` take any agent with a valid token; every other route takes only an
# agent whose last hello gave a protocol the service accepts (accepted_agent).
AnyAgentDep = Annotated[Agent, Depends(current_agent)]


class TierIn(BaseModel):
    # Protocol 5: the tier's root in the agent's agent.yml, the tier's folder it used, and
    # `path`, the model folder they resolve to (root joined with folder).
    root: str | None = None
    folder: str | None = None
    path: str | None = None
    # Whether the root is a mount point, and the mount's source (`host:/export`, or
    # `\\host\share` on Windows); None when agent.yml does not ask (`mount: true`).
    mount: bool | None = None
    mount_source: str | None = None
    present: bool = False
    marker: str | None = None   # the marker id the agent read in the model folder
    storage: str | None = None  # the storage id in that marker (None: an older marker)
    why: str | None = None      # why it is not present
    free: int | None = None
    total: int | None = None
    # Protocol 2: the read and write checks. None: not checked (a protocol 1 agent, a
    # folder that is not there, or the write check of a read-only tier).
    read: bool | None = None
    read_why: str | None = None
    write: bool | None = None
    write_why: str | None = None
    read_only: bool = False
    # How fast the tier's drive reads, in bytes per second, and when the agent measured it, or
    # why it has not (issue 366). An agent from before it sends none of them.
    read_speed: int | None = None
    read_speed_at: str | None = None
    read_speed_why: str | None = None


class AccessIn(BaseModel):
    tiers: dict[str, TierIn] = Field(default_factory=dict)


class HelloIn(BaseModel):
    version: str | None = None
    # The commit its build was made from, and why that is not known or not all there is to
    # say. An agent from before issue 344 sends neither.
    commit: str | None = None
    commit_note: str | None = None
    protocol: int = 1
    # An agent that lists no ops runs what protocol 2 had: never a scan or an import.
    ops: list[str] = Field(default_factory=lambda: list(OPS_V2))
    os: str | None = None
    tiers: dict[str, TierIn] = Field(default_factory=dict)
    running: list[int] = Field(default_factory=list)   # jobs the agent is running now
    cleaned: list[int] = Field(default_factory=list)   # cleanup entries it deleted
    engines: list[dict[str, Any]] = Field(default_factory=list)  # engines it watches


class PingIn(BaseModel):
    state: str = "idle"          # idle | running | stopping
    job: int | None = None
    claim: str | None = None
    scan: int | None = None      # protocol 3: the scan it is running, and its claim id
    scan_claim: str | None = None
    version: str | None = None
    uptime_s: float | None = None


class ScanProgressIn(BaseModel):
    claim: str
    step: str | None = None


class ScanReportIn(BaseModel):
    claim: str
    page: int                    # from 0 within the claim; a repeat is acknowledged
    found: list[dict[str, Any]] = Field(default_factory=list)  # one page (spec.py bounds)
    final: bool = False          # the last page: record the scan
    error: str | None = None     # the scan failed on the agent: why


class ClaimIn(BaseModel):
    cleaned: list[int] = Field(default_factory=list)
    asks: bool = False   # it sends `guard_reports` before it changes a guarded file


class ProgressIn(BaseModel):
    claim: str
    guard_reports: list[dict[str, Any]] | None = None
    released: list[str] = Field(default_factory=list)   # aliases the front door released
    bytes_done: int | None = None
    step: str | None = None


class FinishIn(BaseModel):
    claim: str
    result: dict[str, Any]


class ViewsClaimIn(BaseModel):
    force: bool = False   # it started or ran a job: look even when nothing seems missing


class ViewsReportIn(BaseModel):
    claim: str
    made: list[str] = Field(default_factory=list, max_length=10000)
    problems: dict[str, str] = Field(default_factory=dict)


class EnginesIn(BaseModel):
    engines: list[dict[str, Any]]
    interval_s: float | None = None


def _settings_out(cfg: Settings) -> dict:
    a = cfg.agents
    return {"poll_interval_s": a.poll_interval_s, "ping_interval_s": a.ping_interval_s,
            "lease_s": a.lease_s, "engine_interval_s": a.engine_interval_s}


def _too_old(agent: Agent, cfg: Settings) -> JSONResponse | None:
    need = dispatch.min_protocol(cfg)
    if (agent.protocol or 0) < need:
        return JSONResponse(status_code=426, content={
            "detail": f"this agent speaks protocol {agent.protocol}; the service needs "
                      f"{need} or later: upgrade it",
            "min_protocol": need})
    return None


class ProtocolRefused(Exception):
    """An agent below the minimum protocol called a route that keeps what it reports or
    gives it work: answered `426` (refused_response)."""

    def __init__(self, response: JSONResponse) -> None:
        super().__init__(response.status_code)
        self.response = response


async def refused_response(_request: Request, exc: ProtocolRefused) -> JSONResponse:
    return exc.response


def accepted_agent(agent: AnyAgentDep, cfg: SettingsDep) -> Agent:
    """The calling agent, refused (`426`) when its last hello gave a protocol below the
    minimum (issue 153): nothing it reports is kept and nothing is given to it. An agent that
    has not said hello yet is not refused here (`modelharbor-agent check` and `init-tier`
    read `GET /api/agent/tiers` before any hello); the routes that need a hello say so."""
    if dispatch.too_old(agent, cfg) and (old := _too_old(agent, cfg)) is not None:
        raise ProtocolRefused(old)
    return agent


AgentDep = Annotated[Agent, Depends(accepted_agent)]


def _record_tiers(session: Session, agent: Agent, given: dict[str, TierIn],
                  now) -> dict[str, Tier]:
    """Store what the agent reports per tier: presence, reach, free space and the read and
    write checks (docs/host-agent.md, "Read and write checks")."""
    tiers = {t.name: t for t in session.scalars(select(Tier))}
    report: dict[str, dict] = {}
    for name, info in given.items():
        tier = tiers.get(name)
        reached, why = False, info.why
        if tier is None:
            why = "no tier of that name"
        elif not info.present:
            why = why or "the folder is not there"
        elif info.folder is not None and info.folder != roots.folder(tier):
            why = (f"it used the folder {info.folder!r}, and the tier's folder is "
                   f"{roots.folder(tier)!r}: it uses the new one after its next hello")
        elif info.read is False:
            why = f"cannot read the tier root: {info.read_why}"
        elif info.marker is None and tier.marker_written is not None:
            # It was there before (issue 117): most likely the share is not mounted.
            why = (f"the tier marker is missing in {info.path or 'the model folder'}: the "
                   "share may not be mounted there; if the marker was removed, run "
                   f"`modelharbor-agent init-tier {name}`")
        elif info.marker is None:
            why = "no tier marker: run `modelharbor-agent init-tier " + name + "`"
        elif info.marker != tier.marker_id:
            why = "the folder holds another tier's marker"
        else:
            reached, why = True, None
            tier.marker_written = tier.marker_written or now
        checked = info.read is not None or info.write is not None
        report[name] = {"root": info.root, "folder": info.folder, "path": info.path,
                        "mount": info.mount, "mount_source": info.mount_source,
                        "present": info.present, "reached": reached,
                        "storage": info.storage[:64] if info.storage else None,
                        "why": why, "free": info.free, "total": info.total,
                        "read": info.read, "read_why": info.read_why,
                        "write": info.write, "write_why": info.write_why,
                        "read_only": info.read_only,
                        "read_speed": info.read_speed,
                        "read_speed_at": (info.read_speed_at or "")[:40] or None,
                        "read_speed_why": (info.read_speed_why or "")[:300] or None,
                        "reported": now.isoformat(),   # when the free space was read (issue 137)
                        "checked": now.isoformat() if checked else None}
    agent.tiers = report
    return tiers


def _space_seen(session: Session, agent: Agent, cfg: Settings) -> None:
    """A job that waited for room on a tier this report shows room on runs at once."""
    dispatch.space_seen(session, cfg, agent,
                        lambda t: ((agent.tiers or {}).get(t.name) or {}).get("free"))


@router.post("/hello")
def hello(body: HelloIn, agent: AnyAgentDep, session: SessionDep, cfg: SettingsDep):
    now = utcnow()
    # Display text, cut to the column sizes: PostgreSQL refuses a longer value, where
    # SQLite kept it (catalog/limits.py).
    agent.version, agent.protocol = limits.cut(body.version, Agent.version) or None, body.protocol
    agent.commit = limits.cut(body.commit, Agent.commit) or None
    agent.commit_note = limits.cut(body.commit_note, Agent.commit_note) or None
    agent.os = limits.cut(body.os, Agent.os) or None
    agent.last_hello = agent.last_ping = now
    agent.ping_state = "idle"
    old = _too_old(agent, cfg)
    agent.refused = old is not None
    if old is not None:
        # An older agent reads each tier's root as the model folder: nothing it reports is
        # kept, and it is never connected (dispatch.connected), so it is given nothing.
        agent.tiers, agent.ops, agent.engines = None, None, None
        session.commit()
        return old
    agent.ops = [op for op in body.ops if op in OPS]
    agent.engines = body.engines or None
    # An engine no longer in its agent.yml is not watched any more: its last report would
    # guard its model forever (issue 178). One still listed keeps it (fail safe).
    engines.forget(session, agent, engines.listed(body.engines))
    tiers = _record_tiers(session, agent, body.tiers, now)
    _space_seen(session, agent, cfg)
    dispatch.cleaned(session, body.cleaned)
    session.commit()
    released = dispatch.release_unknown(session, agent, set(body.running), cfg)
    # An agent says hello only between tasks, so a scan it had claimed is not running.
    scans = dispatch.release_scans(session, agent)
    return {
        **_settings_out(cfg),
        "agent": agent.name,
        "markers": {n: tiers[n].marker_id for n in body.tiers if n in tiers},
        # Each tier's folder under the agent's root (protocol 5). The agent read them from
        # GET /api/agent/tiers before this report; a different value here makes it say
        # hello again with the new one.
        "folders": {n: roots.folder(tiers[n]) for n in body.tiers if n in tiers},
        "jobs": dispatch.running_jobs(session, agent),
        "released": released,
        "released_scans": scans,
        "cleanup": dispatch.cleanup_list(session, dispatch.writable(session, agent)),
    }


@router.post("/access")
def access(body: AccessIn, agent: AgentDep, session: SessionDep, cfg: SettingsDep):
    """The tier report between hellos: the same per-tier fields as in `hello`, sent when
    the scheduled checks ran (every 30 minutes by default), so a permission that changes is
    seen without a restart, and at once when a tier's root, mount, folder or marker changed
    (issue 117) or its free space moved (after each job, and by 1 GB or more at the
    one-minute look). An agent below the minimum protocol is refused, as at hello."""
    old = _too_old(agent, cfg)
    if old is not None:
        return old
    _record_tiers(session, agent, body.tiers, utcnow())
    _space_seen(session, agent, cfg)
    session.commit()
    return {"tiers": len(body.tiers)}


def _wants_hello(session: Session, agent: Agent, body: PingIn) -> bool:
    if agent.last_hello is None or agent.last_hello < dispatch.STARTED:
        return True
    if body.version and agent.version and limits.cut(body.version, Agent.version) != agent.version:
        return True
    reported = set((agent.tiers or {}).keys())
    for tier in session.scalars(select(Tier).where(Tier.agent_id == agent.id)):
        if tier.name not in reported:
            return True  # a tier chose this agent since its last hello
    for tier in session.scalars(select(Tier).where(Tier.name.in_(reported))):
        used = ((agent.tiers or {}).get(tier.name) or {}).get("folder")
        if used is not None and used != roots.folder(tier):
            return True  # the tier's folder changed since the agent's last report
    return any(t.marker_written and t.marker_written > agent.last_hello
               for t in session.scalars(select(Tier).where(Tier.name.in_(reported))))


@router.get("/tiers")
def tier_info(agent: AgentDep, session: SessionDep, names: str = "") -> dict:
    """Read-only: each named tier's folder (under the agent's root for it; protocol 5),
    marker id and the folders of its verified copies, for the agent's tier report,
    `modelharbor-agent check` and `init-tier`, and `read_only` when the user set the tier
    read-only for this agent on the Tiers page (init-tier then writes no marker), and
    `serving`, whether it is the serving tier. Changes nothing."""
    wanted = {n for n in names.split(",") if n}
    out = {}
    for tier in session.scalars(select(Tier)):
        if wanted and tier.name not in wanted:
            continue
        folders = sorted({f for f in (dispatch.folder_of(c) for c in session.scalars(
            select(Copy).where(Copy.tier_id == tier.id, Copy.state == CopyState.verified)))
            if f})
        out[tier.name] = {"folder": roots.folder(tier), "marker_id": tier.marker_id,
                          "folders": folders,
                          "marker_written": tier.marker_written is not None,
                          "read_only": tier_access.set_read_only(tier, agent),
                          "serving": tier.role == TierRole.serving}
    return {"agent": agent.name, "tiers": out}


@router.get("/read-test")
def read_test(tier: str, agent: AgentDep, session: SessionDep, cfg: SettingsDep) -> dict:
    """Read-only: `hold`, why the agent is not to test now how fast the tier's drive reads
    (file work goes on there or waits for this agent), or null; and `high_water`, the share of
    the drive the test file must not fill it above (issue 366). The agent asks before the test
    and while it runs."""
    row = session.scalar(select(Tier).where(Tier.name == tier))
    if row is None:
        return {"hold": "the service has no tier of that name", "high_water": 0.0}
    return {"hold": dispatch.read_test_hold(session, cfg, row, agent),
            "high_water": row.high_water}


@router.post("/views/claim", response_model=None)
def views_claim(body: ViewsClaimIn, agent: AgentDep, session: SessionDep,
                cfg: SettingsDep) -> dict | Response:
    """The views the serving tier needs (issue 268), for the agent that writes it: no job
    starts on the tier until its report, or for `lease_s` seconds. `204`: not this agent's
    work, a job is running there, or nothing to do."""
    return views.claim(session, cfg, agent, body.force) or Response(status_code=204)


@router.post("/views/report", status_code=204)
def views_report(body: ViewsReportIn, agent: AgentDep, session: SessionDep) -> None:
    """Which of those views exist now. `409` when the tier is no longer held for the claim."""
    if not views.report(session, body.claim, body.made, body.problems):
        raise HTTPException(409, "the tier is no longer held for this claim")


ALIASES_MAX = 500   # names one `GET /api/agent/aliases` may ask about


@router.get("/aliases")
def alias_info(agent: AgentDep, session: SessionDep,
               name: Annotated[list[str], Query()] = []) -> dict:  # noqa: B006
    """Read-only, for `modelharbor-agent check`: which of the named aliases the service
    knows, meaning a current artifact that is not removed (what `ready` can make ready).
    Changes nothing. `422` for more than ALIASES_MAX names."""
    if len(name) > ALIASES_MAX:
        raise HTTPException(422, f"at most {ALIASES_MAX} names")
    known = engines.known_aliases(session, name)
    return {"known": sorted(known), "unknown": sorted(set(name) - known)}


@router.post("/ping")
def ping(body: PingIn, agent: AnyAgentDep, session: SessionDep, cfg: SettingsDep) -> dict:
    """The health ping: marks the agent active and extends the running job's lease. An agent
    below the minimum protocol is still seen alive (the Agents page asks to upgrade it), but
    no lease of its is extended: it is not connected, and its results are refused."""
    now = utcnow()
    agent.last_ping, agent.ping_job_id = now, body.job
    agent.ping_state = limits.cut(body.state, Agent.ping_state)
    if not agent.active:
        agent.active, agent.changed = True, now
    cancel = False
    if dispatch.too_old(agent, cfg):
        body = body.model_copy(update={"job": None, "scan": None})
    if body.job is not None and body.claim:
        job = session.get(TransferJob, body.job)
        if job is not None and job.agent_id == agent.id and job.claim_id == body.claim:
            dispatch.extend(job, cfg, now)
            cancel = job.state.value == "cancelling"
    if body.scan is not None and body.scan_claim:
        scan = session.get(Scan, body.scan)
        if scan is not None and scan.agent_id == agent.id and scan.claim_id == body.scan_claim:
            dispatch.extend_scan(scan, cfg, now)
            cancel = cancel or scan.state == ScanState.cancelled.value
    # The tiers the user set read-only for this agent: it writes nothing there (issue 32).
    read_only = sorted(session.scalars(select(Tier.name).join(
        TierReadOnly, TierReadOnly.tier_id == Tier.id).where(TierReadOnly.agent_id == agent.id)))
    out = {"ping_interval_s": cfg.agents.ping_interval_s, "cancel": cancel,
           "hello": _wants_hello(session, agent, body), "read_only": read_only}
    session.commit()
    return out


@router.get("/jobs/next")
def next_job(agent: AgentDep, session: SessionDep, cfg: SettingsDep):
    """The job `claim` would give this agent now, without claiming it (a dry run)."""
    job = dispatch.peek(session, cfg, agent, tuple(agent.ops or OPS_V2))
    if job is None:
        return Response(status_code=204)
    return {"job": job.id, "op": dispatch.wire_op(job), "artifact": job.artifact.label,
            "tier": job.tier.name,
            "source": job.source_tier.name if job.source_tier else None,
            "bytes": job.bytes_total}


@router.post("/jobs/claim")
def claim(body: ClaimIn, agent: AgentDep, session: SessionDep, cfg: SettingsDep):
    dispatch.cleaned(session, body.cleaned)
    if agent.last_hello is None:
        raise HTTPException(409, "send hello first")
    claimed = dispatch.claim(session, cfg, agent, tuple(agent.ops or OPS_V2),
                             asks=body.asks)
    if claimed is None:
        return Response(status_code=204)
    _, spec = claimed
    return {"spec": spec.to_dict(),
            "cleanup": dispatch.cleanup_list(session, dispatch.writable(session, agent))}


# ------------------------------------------------------------------ scans (protocol 3)
@router.post("/scans/claim")
def claim_scan(agent: AgentDep, session: SessionDep, cfg: SettingsDep):
    """Take the oldest open scan of a tier this agent works and may read: the tier, its
    marker and the paths copy records cover. `204` when there is none, and always for an
    agent that did not list `scan` (an older agent is never given one)."""
    if agent.last_hello is None:
        raise HTTPException(409, "send hello first")
    if not dispatch.supports(agent, SCAN):
        return Response(status_code=204)
    scan = dispatch.claim_scan(session, cfg, agent)
    if scan is None:
        return Response(status_code=204)
    return dispatch.describe_scan(session, scan)


def _own_scan(session: Session, agent: Agent, scan_id: int) -> Scan:
    scan = session.get(Scan, scan_id)
    if scan is None:
        raise HTTPException(404, f"no scan {scan_id}")
    if scan.agent_id != agent.id:
        raise HTTPException(409, f"scan {scan_id} is not claimed by {agent.name}")
    return scan


@router.post("/scans/{scan_id}/progress")
def scan_progress(scan_id: int, body: ScanProgressIn, agent: AgentDep, session: SessionDep,
                  cfg: SettingsDep) -> dict:
    scan = _own_scan(session, agent, scan_id)
    try:
        return {"cancel": dispatch.scan_progress(session, scan, body.claim, cfg, body.step)}
    except dispatch.Stale as e:
        raise HTTPException(409, str(e)) from e


@router.post("/scans/{scan_id}/report")
def scan_report(scan_id: int, body: ScanReportIn, agent: AgentDep, session: SessionDep,
                cfg: SettingsDep, request: Request) -> dict:
    """Page number `page` of found models. The final page (`final`) records the scan;
    `error` fails it. A page sent again is acknowledged without being kept twice. `409` for
    a stale claim or a page that skips ahead, `413` over the bound, `422` malformed."""
    scan = _own_scan(session, agent, scan_id)
    try:
        cancel = dispatch.scan_report(session, scan, body.claim, cfg, body.page, body.found,
                                      body.final, body.error)
    except (dispatch.Stale, dispatch.SkippedPage) as e:
        raise HTTPException(409, str(e)) from e
    except dispatch.TooLarge as e:
        raise HTTPException(413, str(e)) from e
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"unreadable scan report: {e}") from e
    worker = getattr(request.app.state, "worker", None)
    if worker is not None and scan.state == ScanState.done.value:
        worker.wake()  # match the new found models
    return {"cancel": cancel, "state": scan.state}


def _own(session: Session, agent: Agent, job_id: int) -> TransferJob:
    job = session.get(TransferJob, job_id)
    if job is None:
        raise HTTPException(404, f"no job {job_id}")
    if job.agent_id != agent.id:
        raise HTTPException(409, f"job {job_id} is not claimed by {agent.name}")
    return job


@router.post("/jobs/{job_id}/progress")
def progress(job_id: int, body: ProgressIn, agent: AgentDep, session: SessionDep,
             cfg: SettingsDep) -> dict:
    job = _own(session, agent, job_id)
    try:
        cancel = dispatch.progress(session, job, body.claim, cfg, body.bytes_done, body.step)
    except dispatch.Stale as e:
        raise HTTPException(409, str(e)) from e
    if body.guard_reports is not None:
        try:
            reason, release = dispatch.go_ahead(session, job, body.claim,
                                                body.guard_reports, body.released)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise HTTPException(422, f"invalid guard report: {e}") from e
        return {"cancel": cancel, "guard": reason, "release": release}
    return {"cancel": cancel}


@router.post("/jobs/{job_id}/finish")
def finish(job_id: int, body: FinishIn, agent: AgentDep, session: SessionDep,
           cfg: SettingsDep, request: Request) -> dict:
    job = _own(session, agent, job_id)
    try:
        result = JobResult.from_dict(body.result)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"unreadable result: {e}") from e
    for path, sha in result.hashes.items():
        # Stored in the lock: a hash is matched, never cut (catalog/limits.py).
        err = limits.problem(f"result.hashes[{path!r}]", str(sha), ArtifactFile.sha256)
        if err is not None:
            raise HTTPException(422, str(err))
    try:
        dispatch.apply(session, job, body.claim, result, cfg)
    except dispatch.Stale as e:
        raise HTTPException(409, str(e)) from e
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.wake()  # a finished copy may unblock a removal
    return {"state": job.state.value}


@router.post("/engines", status_code=204)
def report_engines(body: EnginesIn, agent: AgentDep, session: SessionDep,
                   cfg: SettingsDep) -> None:
    """Each engine's state, sent by the agent on its engine poll (step 10). `422` names an
    engine or profile name longer than the service stores; nothing of the report is kept."""
    try:
        reports = [engines.EngineReport.from_dict(e) for e in body.engines]
        engines.check(reports)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"unreadable engine report: {e}") from e
    engines.record(session, agent, agent.name, reports,
                   body.interval_s or cfg.agents.engine_interval_s)


class RefreshIn(BaseModel):
    name: str
    url: str


class RefreshResult(BaseModel):
    claim: str
    change: str
    ok: bool


@router.post("/engines/refresh")
def claim_refresh(body: RefreshIn, agent: AgentDep, session: SessionDep) -> refresh.Refresh | None:
    """Claim a pending refresh of an oMLX engine on this agent."""
    return refresh.claim(session, agent.id, body.name, body.url)


@router.post("/engines/refreshed", status_code=204)
def finish_refresh(body: RefreshResult, agent: AgentDep, session: SessionDep) -> None:
    """Acknowledge the serving change this agent reloaded, or release it to retry."""
    refresh.finish(session, agent.id, body.claim, body.change, body.ok)


def claimed_count(session: Session, agent: Agent) -> int:
    return len(session.scalars(select(TransferJob.id).where(
        TransferJob.agent_id == agent.id, TransferJob.state.in_(CLAIMED_JOB_STATES))).all())


# ------------------------------------------------------------------ ready (issue 75)
class ReadyIn(BaseModel):
    """Only an alias: the tier is always the serving tier, the request a one-time move and
    its source `agent`. Any other field is refused (422)."""

    model_config = ConfigDict(extra="forbid")
    artifact: str = Field(min_length=1, max_length=limits.size(Artifact.alias))


class ReadyOut(BaseModel):
    artifact: str
    tier: str                # the serving tier
    ready: bool              # a verified copy is on the serving tier
    move: int | None         # the move request this agent made for it, if any
    phase: MovePhase         # as in GET /api/moves/{id} (docs/tiering.md)
    reason: str | None
    progress: float | None


def _serving_for(session: Session, agent: Agent) -> Tier:
    """The serving tier, when this agent reaches it: chosen by the tier, or reported reached
    in the agent's last tier report."""
    tier = session.scalars(select(Tier).where(Tier.role == TierRole.serving.value)).first()
    if tier is None:
        raise HTTPException(409, "there is no serving tier")
    reported = (agent.tiers or {}).get(tier.name) or {}
    if tier.agent_id != agent.id and not reported.get("reached"):
        raise HTTPException(403, f"{agent.name} does not reach the serving tier {tier.name}")
    return tier


def _current(session: Session, alias: str) -> Artifact:
    art = session.scalars(select(Artifact).where(
        Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).first()
    if art is None:
        raise HTTPException(404, f"no artifact {alias!r}")
    return art


def _eligible(session: Session, art: Artifact, tier: Tier) -> None:
    """Refuse, before anything is reported ready, what `request_move` refuses of the
    artifact itself: removed (its copies may still be verified while removal jobs run),
    assigned to another tier (retired included), or a dependency of other models. Checked
    when asking and at every read while waiting."""
    if art.removed:
        state = "is being removed" if art.copies else "was removed"
        raise HTTPException(409, f"{art.label} {state} from the library")
    if art.assigned_tier is not None and art.assigned_tier_id != tier.id:
        retired = " (retired)" if art.assigned_tier.role == TierRole.archive else ""
        raise HTTPException(409, f"{art.alias} is assigned to {art.assigned_tier.name}"
                                 f"{retired}: only the user changes an assignment")
    using = dependents(session).get(art.id)
    if using:
        names = ", ".join(sorted(u.label for u in using))
        raise HTTPException(409, f"{art.alias} is a dependency and follows {names}: ask for "
                                 "the model that uses it")


def _progress(session: Session, art: Artifact, tier: Tier) -> float | None:
    """Bytes in place over bytes needed, across the artifact and its dependencies: verified
    copies on `tier` count whole, running copies and downloads to it by their bytes done.
    Below 1 while anything is missing."""
    members = moves.closure(session, art)
    total = sum(a.total_bytes or 0 for a in members)
    if total <= 0:
        return None
    missing = {a.id for a in moves.missing_on(session, art, tier)}
    done = sum(a.total_bytes or 0 for a in members if a.id not in missing)
    for job in session.scalars(select(TransferJob).where(
            TransferJob.artifact_id.in_(missing), TransferJob.tier_id == tier.id,
            TransferJob.op.in_(("copy", "download")), TransferJob.state == JobState.running)):
        done += job.bytes_done or 0
    return min(done / total, 0.999) if missing else 1.0


def _ready_out(session: Session, cfg: Settings, art: Artifact, tier: Tier,
               req: MoveRequest | None) -> ReadyOut:
    """Ready means a verified copy on the serving tier of the artifact and of every
    dependency it needs (moves.closure)."""
    move = req.id if req is not None else None
    if not moves.missing_on(session, art, tier):
        st = MoveStatus("done", f"verified on {tier.name}", 1.0)
    elif req is not None:
        proposal = (jobq.current_proposal(session, cfg.policy.idle_days)
                    if req.state == MoveState.approved.value else None)
        st = moves.status(session, req, cfg, proposal)
        if st.phase == "done":   # done, yet something missing: removed since
            st = MoveStatus("cancelled", f"the move ended but {tier.name} lacks a verified "
                                         f"copy of {art.label} or a dependency")
    else:   # assigned to the serving tier: the assignment makes the copies
        st = moves.copy_status(session, art, tier, cfg,
                               jobq.current_proposal(session, cfg.policy.idle_days))
    ready = st.phase == "done"
    return ReadyOut(artifact=art.alias, tier=tier.name, ready=ready, move=move,
                    phase=st.phase, reason=st.reason,
                    progress=1.0 if ready else _progress(session, art, tier))


@router.post("/ready", response_model=ReadyOut)
def make_ready(body: ReadyIn, agent: AgentDep, session: SessionDep, cfg: SettingsDep,
               request: Request) -> ReadyOut:
    """Make an alias ready on the serving tier, for `modelharbor-agent ready` (through the
    agent's loopback listener): a verified copy there of it and of every dependency it
    needs. Ready already: says so. Otherwise a one-time move request to the serving tier
    with source `agent`, so the user's mode for agent requests decides whether it runs at
    once or waits; this agent's open request for the same artifact is reused. Never an
    assignment, never another tier. Refusals as for `POST /api/moves`, also when the copy
    is there already, and `403` when this agent does not reach the serving tier."""
    tier = _serving_for(session, agent)
    art = _current(session, body.artifact)
    _eligible(session, art, tier)
    if not moves.missing_on(session, art, tier) or art.assigned_tier_id == tier.id:
        return _ready_out(session, cfg, art, tier, None)
    req = session.scalars(select(MoveRequest).where(
        MoveRequest.artifact_id == art.id, MoveRequest.tier_id == tier.id,
        MoveRequest.agent_id == agent.id, MoveRequest.source == "agent",
        MoveRequest.assign.is_(False), MoveRequest.state.in_(moves.OPEN))
        .order_by(MoveRequest.id.desc())).first()
    if req is None:
        try:
            req = moves.request_move(session, art.id, tier.id, "agent",
                                     note=f"an engine start on {agent.name} asked for it")
        except moves.MoveError as e:
            raise HTTPException(e.status, str(e)) from e
        req.agent_id = agent.id
        session.commit()
        wake(request)
    return _ready_out(session, cfg, art, tier, req)


@router.get("/ready", response_model=ReadyOut)
def follow_ready(agent: AgentDep, session: SessionDep, cfg: SettingsDep, artifact: str,
                 move: int | None = None) -> ReadyOut:
    """How making `artifact` ready is going: by the move request `POST /ready` gave (only
    this agent's own), or, without one, by the copies its assignment to the serving tier
    makes. The artifact is checked again as `POST` checks it. Changes nothing."""
    tier = _serving_for(session, agent)
    art = _current(session, artifact)
    _eligible(session, art, tier)
    req = None
    if move is not None:
        req = session.get(MoveRequest, move)
        if (req is None or req.agent_id != agent.id or req.artifact_id != art.id
                or req.source != "agent"):
            raise HTTPException(404, f"{agent.name} has no move request {move} for {artifact}")
    elif moves.missing_on(session, art, tier) and art.assigned_tier_id != tier.id:
        raise HTTPException(409, f"nothing makes {artifact} ready: ask with POST")
    return _ready_out(session, cfg, art, tier, req)


# ------------------------------------------------------------------ front door hooks

class PrepareIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(min_length=1, max_length=100)
    draft: str | None = Field(min_length=1, max_length=100)  # null: drafting is off
    request_id: str = Field(min_length=1, max_length=200)


def _roles(session: Session, agent: Agent, asked: str | None) -> frozenset[str]:
    """The roles the front door behind this agent knows, by the question it asks now. Kept
    only for the Library to say why a model is not offered: no answer rests on it."""
    roles = serving.known_roles(asked)
    if agent.front_door_roles != (kept := sorted(roles)):
        agent.front_door_roles = kept
        session.commit()
    return roles


@router.get("/serving/inventory")
def serving_inventory(agent: AgentDep, session: SessionDep, cfg: SettingsDep,
                      roles: str | None = None) -> dict:
    """Every model the front door may serve, by alias, with every matching draft. Paths are
    relative to the serving tier's root. `roles`: those the front door knows, with commas."""
    tier = _serving_for(session, agent)
    known = _roles(session, agent, roles)
    excluded = set(dependents(session))
    changing = dispatch.changing(session, tier)
    models = []
    for art in session.scalars(select(Artifact).where(
            Artifact.superseded_by_id.is_(None)).order_by(Artifact.alias)):
        if (art.id in excluded or art.role == "draft" or not serving.available(art, tier)
                or not serving.listed(art)):
            continue
        try:
            models.append(serving.describe(art, tier, cfg, known)
                          .inventory(session, tier, changing))
        except moves.MoveError:
            # Prepare gives the reason to a caller who asks for this alias explicitly.
            continue
    return {"host": tier.host, "generated_at": utcnow().isoformat(),
            "tier": tier.name, "models": models}


def _prepare_move(session: Session, tier: Tier, art: Artifact, members: list[int],
                  agent: Agent) -> MoveRequest:
    # Serialize the lookup and insert across workers. An already approved matching
    # request at this destination is sufficient even when another caller started it.
    session.execute(update(Tier).where(Tier.id == tier.id).values(id=Tier.id))
    requests = session.scalars(select(MoveRequest).where(
        MoveRequest.artifact_id == art.id, MoveRequest.tier_id == tier.id,
        MoveRequest.assign.is_(False), MoveRequest.state.in_(moves.OPEN))
        .order_by(MoveRequest.state, MoveRequest.id)).all()
    needed = set(members)
    for req in requests:
        if req.state == MoveState.approved.value and needed == {
                member.id for member in moves.request_members(session, req.artifact, req.members)
                if member.id != art.id}:
            return req
        if (req.source == "front_door" and req.agent_id == agent.id
                and req.members == members):
            return req
    return moves.request_move(session, art.id, tier.id, "front_door",
                              note=f"the front door on {agent.name} asked for it",
                              members=members, agent_id=agent.id)


@router.post("/serving/prepare", responses={202: {"description": "Copies are being prepared"},
                                           409: {"description": "Readiness refused"}})
def serving_prepare(body: PrepareIn, agent: AgentDep, session: SessionDep, cfg: SettingsDep,
                    request: Request, roles: str | None = None) -> Response:
    """Make one model, what it always needs and, when named, one of its drafts ready.
    `roles` as for the inventory."""
    try:
        tier = _serving_for(session, agent)
        known = _roles(session, agent, roles)
        art = engines.by_alias(session, body.alias)
        if art is None:
            raise moves.MoveError(f"unknown alias {body.alias!r}")
        _eligible(session, art, tier)
        if art.role == "draft":
            raise moves.MoveError(f"{body.alias!r} is a draft: it is served with its model, "
                                  "not on its own")
        model = serving.describe(art, tier, cfg, known)
        parts = model.parts(body.draft)
        members = serving.members(art, parts)

        def ready() -> Response | None:
            changing = dispatch.changing(session, tier)
            files = serving.files(session, tier, parts, changing)
            if files is None:
                return None
            voice = model.voice_file(session, tier, changing)   # never waited for
            named = parts | ({"voice": model.voice} if voice else {})
            return JSONResponse({
                "state": "ready", "tier": tier.name, "files": files | voice,
                "revisions": {k: p.artifact.exact_revision for k, p in named.items()}})

        def preparing(missing: set[int], unload: bool = False) -> Response:
            needed = moves.request_members(session, art, members)
            total = sum(a.total_bytes or 0 for a in needed)
            copied = sum(a.total_bytes or 0 for a in needed if a.id not in missing)
            copied += sum(j.bytes_done or 0 for j in session.scalars(select(TransferJob).where(
                TransferJob.artifact_id.in_(missing), TransferJob.tier_id == tier.id,
                TransferJob.op.in_(("copy", "download")),
                TransferJob.state == JobState.running)))
            # `waits_for_unload` makes the front door unload an idle model that answers, so it
            # is said only when nothing else is in the way (issue 368).
            return JSONResponse({"state": "preparing", "done_bytes": min(copied, total),
                                 "total_bytes": total, "retry_after_s": 5,
                                 "waits_for_unload": unload}, status_code=202)

        if (done := ready()) is not None:
            return done
        # A claimed job is about to change a copy that is still verified: wait until it has
        # ended. Its files are then as they were, or gone and asked for again.
        if held := set(session.scalars(select(Copy.artifact_id).where(
                Copy.id.in_(dispatch.changing(session, tier)),
                Copy.state == CopyState.verified,
                Copy.artifact_id.in_([art.id, *members])))
                    ) | serving.awaiting_view(tier, parts, cfg):
            return preparing(held)   # or for a view that is still to be made
        req = _prepare_move(session, tier, art, members, agent)
        wake(request)
        st = moves.status(session, req, cfg, jobq.current_proposal(session, cfg.policy.idle_days))
        session.expire_all()   # the copy may have ended since it was read
        if (done := ready()) is not None:
            return done
        # A block that passes by itself is a wait: the front door unloaded the model, and the
        # guard rests on the last report until the next one (issue 334).
        if st.phase in {"pending", "blocked", "failed", "cancelled", "done"} and not st.passes:
            if held := serving.awaiting_view(tier, parts, cfg):
                return preparing(held)   # it ended just now, and its view comes next
            return JSONResponse({"state": "refused", "reason": st.reason
                                 or "the required copies are not verified"}, status_code=409)
        return preparing({a.id for a in moves.missing_on(session, art, tier, members)},
                         st.unload)
    except moves.MoveError as error:
        return JSONResponse({"state": "refused", "reason": str(error)}, status_code=409)
    except HTTPException as error:
        return JSONResponse({"state": "refused", "reason": error.detail}, status_code=409)

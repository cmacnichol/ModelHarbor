"""The service half of running a transfer job: who may run it, claiming it, describing it,
and applying the result (docs/host-agent.md, "Claims and leases" and step 2).

The local agent and host agents go through the same functions. Nothing here touches a file;
the agent half is modelharbor.agent.executor.
"""

from __future__ import annotations

import datetime as dt
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import case, or_, select, update
from sqlalchemy.orm import Session, object_session

from modelharbor.agent.probes import DRY_RUN, TIMED_OUT
from modelharbor.agent.scan import Found
from modelharbor.agent.spec import (
    IMPORT,
    MIN_PROTOCOL,
    OPS_V2,
    PROTOCOL,
    SCAN,
    SCAN_PAGE_FILES,
    SCAN_PAGE_MAX,
    SCAN_PAGE_MODELS,
    FetchFrom,
    JobResult,
    JobSpec,
    Place,
    lacked_space,
    space_needed,
)
from modelharbor.agent.transfer import FileSpec
from modelharbor.catalog import limits
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    JobState,
    Scan,
    ScanState,
    StagingCleanup,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.filenames import filename_problem, model_path_problem
from modelharbor.tiers import access, release, retries, reuse, roots, views
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.paths import is_absolute, relative_under
from modelharbor.tiers.policy import JobWait

log = logging.getLogger("modelharbor.dispatch")

LEASE_EXPIRED = "the agent stopped reporting"
FINISHED_LATE = "finished after the lease ran out"
LOCAL = "local"
# When this process started: agents that were active before it count as connected for a
# grace period, so the fallback does not take their jobs before their first ping.
STARTED = utcnow()


class Stale(Exception):
    """A call for a claim that is no longer the job's current one."""


# ------------------------------------------------------------------ who runs a job
def min_protocol(settings: Settings) -> int:
    """The oldest protocol the service accepts: `agents.min_protocol`, never below
    MIN_PROTOCOL (an older agent reads a tier's path as the model folder itself)."""
    return max(settings.agents.min_protocol, MIN_PROTOCOL)


def too_old(agent: Agent | None, settings: Settings) -> bool:
    """The agent's last hello gave a protocol the service refuses."""
    return agent is not None and agent.protocol is not None and (
        agent.protocol < min_protocol(settings))


def not_connected(agent: Agent, settings: Settings) -> str:
    """Why a configured agent is not connected, in words (after "which" or its name)."""
    if too_old(agent, settings):
        return (f"speaks protocol {agent.protocol}; the service needs "
                f"{min_protocol(settings)} or later: upgrade it")
    return "is not connected"


def connected(agent: Agent | None, settings: Settings, now: dt.datetime | None = None) -> bool:
    """An agent is connected while it is active by its health ping, not revoked, and of a
    protocol the service accepts (an older one is refused every claim)."""
    if agent is None or agent.revoked or too_old(agent, settings):
        return False
    now = now or utcnow()
    window = dt.timedelta(seconds=3 * settings.agents.ping_interval_s)
    if agent.last_ping is not None and now - agent.last_ping < window:
        return True
    return bool(agent.active) and now < STARTED + window  # start-up grace


def _info(agent: Agent, tier: Tier) -> dict:
    return (agent.tiers or {}).get(tier.name) or {}


def reaches(agent: Agent, tier: Tier) -> bool:
    return bool(_info(agent, tier).get("reached"))


def local_may(tier: Tier, settings: Settings, now: dt.datetime | None = None) -> bool:
    """The local agent may do this tier's file work: it is the tier's agent, or the
    fallback while the tier's own agent is not connected."""
    if not tier.local_agent:
        return False
    return tier.agent_id is None or not connected(tier.agent, settings, now)


# ------------------------------------------------------------------ read and write checks
READ, WRITE = "read", "write"


def failed(info: dict | None, need: str,
           read_only: str | None = None) -> tuple[str, str] | None:
    """What rules out `need` on a tier: ("read", why) when the agent's last read check of
    it failed, ("read-only", where) when it may not write there (`read_only`, from
    access.read_only: its agent.yml or the Tiers page), ("write", why) when its write check
    failed, or None. A check not made (an agent of protocol 1, a tier not checked yet) rules
    out nothing. Writing also needs the read check, since a job reads the tier marker before
    each irreversible step. A failed write check of a read-only pair is not reported: no job
    writes there anyway."""
    info = info or {}
    if info.get("read") is False:
        return READ, str(info.get("read_why") or "no reason given")
    if need == WRITE:
        if read_only:
            return "read-only", read_only
        if info.get("write") is False:
            return WRITE, str(info.get("write_why") or "no reason given")
    return None


def failure_text(info: dict | None, need: str = WRITE,
                 read_only: str | None = None) -> str | None:
    """A failed check as the Agents and Tiers pages show it."""
    f = failed(info, need, read_only)
    if f is None:
        return None
    kind, why = f
    if kind == "read-only":
        return f"read-only ({why})"
    return f"{kind.capitalize()} failed: {why}"


def check_error(info: dict | None, read_only: str | None) -> str | None:
    """A failed read or write check, as an error: read-only is expected, not one."""
    f = failed(info, WRITE, read_only)
    return None if f is None or f[0] == "read-only" else failure_text(info, WRITE, read_only)


def denied(tier: Tier, agent: Agent | None, need: str) -> tuple[str, str] | None:
    """failed() for one agent (None: the local agent) on one tier, read-only included."""
    info = tier.local_access if agent is None else _info(agent, tier)
    return failed(info, need, access.read_only(tier, agent))


def can(agent: Agent, tier: Tier, need: str) -> bool:
    """The agent reaches the tier, its last checks allow `need` there and, for writing,
    it does not have the tier read-only."""
    return reaches(agent, tier) and denied(tier, agent, need) is None


NO_ROOT = "no root"


def local_denied(tier: Tier, need: str, settings: Settings) -> tuple[str, str] | None:
    """denied() for the local agent, which also needs a root for the tier on this machine
    (`local_roots` in harbor.yml, or the one kept at the upgrade): (NO_ROOT, why) without."""
    if roots.local_root(tier, settings) is None:
        return NO_ROOT, roots.no_root_text(tier)
    return denied(tier, None, need)


def local_can(tier: Tier, need: str, settings: Settings,
              now: dt.datetime | None = None) -> bool:
    return local_may(tier, settings, now) and local_denied(tier, need, settings) is None


def writable(session: Session, agent: Agent) -> set[str]:
    """The tiers this agent reaches and may write: where it deletes staging."""
    return {t.name for t in session.scalars(select(Tier)) if can(agent, t, WRITE)}


def _lack(agent: Agent, tier: Tier, need: str) -> str | None:
    """What keeps a connected agent from `need` on a tier, in words, or None."""
    if tier.name not in (agent.tiers or {}):
        return f"does not have {tier.name} in its agent.yml"
    info = _info(agent, tier)
    if not info.get("reached"):
        why = info.get("why")
        return f"does not reach {tier.name}" + (f" ({why})" if why else "")
    return _said(denied(tier, agent, need), tier, need)


def _said(f: tuple[str, str] | None, tier: Tier, need: str) -> str | None:
    if f is None:
        return None
    if f[0] == "read-only":
        # agent.yml's read-only keeps its words from before the setting existed.
        return f"has {tier.name} read-only" + (
            "" if f[1] == access.AGENT_YML else f" ({f[1]})")
    return f"cannot {f[0]} {tier.name} ({f[1]})"


def ways_out(tier: Tier) -> str:
    """What the user does about a tier no agent works on (issue 108)."""
    return (f"choose an agent for {tier.name} on the Tiers page, or tick Local agent for "
            f"{tier.name} if this service reaches it")


def nobody_works(tier: Tier) -> bool:
    """No agent is chosen for the tier and the local agent is not ticked for it."""
    return tier.agent is None and not tier.local_agent


def local_lack(tier: Tier, need: str, settings: Settings) -> str | None:
    """What keeps the local agent from `need` on a tier it works, in words, or None."""
    f = local_denied(tier, need, settings)
    if f is not None and f[0] == NO_ROOT:
        return f[1]
    if f is not None and f[0] != "read-only":
        return not_reached(tier) or (
            f"cannot {need} {tier.name} ({failure_text(tier.local_access, need)})")
    return _said(f, tier, need)


def not_reached(tier: Tier) -> str | None:
    """That the local agent does not reach a tier it works, with why: its folder or marker
    went away (issue 117), or its share did not answer in time (issue 311). None when it does,
    and when the operating system refused the read, which is shown as a failed check."""
    info = tier.local_access or {}
    if info.get("reached") is not False or (
            info.get("read") is False and info.get("read_why") != TIMED_OUT):
        return None
    why = info.get("why")
    return f"does not reach {tier.name}" + (f" ({why})" if why else "")


def access_error(tier: Tier, settings: Settings) -> str | None:
    """A failed check of the agent that does this tier's file work now: the tier's own
    agent while it is connected and reaches it, otherwise the local agent where it may.
    Read-only is not an error (read_only_note says it)."""
    agent = tier.agent
    if agent is not None and connected(agent, settings) and reaches(agent, tier):
        return check_error(_info(agent, tier), access.read_only(tier, agent))
    if local_may(tier, settings):
        if roots.local_root(tier, settings) is None:
            return f"the local agent {roots.no_root_text(tier)}"
        # Jobs there wait or are released until it is back, and the local agent looks again
        # every REACH_RECHECK_S.
        text = not_reached(tier) or check_error(tier.local_access, access.read_only(tier, None))
        return f"local agent: {text}" if text else None
    return None


def read_only_note(tier: Tier, settings: Settings) -> str | None:
    """When the agent that does this tier's file work now has the tier read-only, in plain
    words: nothing writes the tier, as on a tier nobody works."""
    agent = tier.agent
    who: str | None = None
    why: str | None = None
    if agent is not None and connected(agent, settings) and reaches(agent, tier):
        why, who = access.read_only(tier, agent), agent.name
    elif local_may(tier, settings):
        why, who = access.read_only(tier, None), "the local agent"
    if who is None or why is None:
        return None
    return (f"{who} has {tier.name} read-only ({why}): no agent writes {tier.name}, so "
            "downloads, imports, removals and copies to it wait")


@dataclass(frozen=True)
class Runner:
    agent_id: int | None  # None: the local agent

    @property
    def local(self) -> bool:
        return self.agent_id is None


IMPORT_KEEP = "import+keep"  # an import that must leave files another copy needs


def supports(agent: Agent, op: str) -> bool:
    """The agent said in its hello that it runs `op`. Every connected agent speaks protocol
    5 or later, which runs scans and imports that leave files in place (`keep`), so only the
    list it gave counts (docs/host-agent.md, "Versions")."""
    if op == IMPORT_KEEP:
        op = IMPORT
    return op in (agent.ops or OPS_V2)


def tier_runner(tier: Tier, need: str, op: str, settings: Settings,
                now: dt.datetime | None = None) -> tuple[Runner | None, str | None]:
    """Who runs a scan (`need` READ) or an import (WRITE) on one tier now, or None and the
    reason it waits: the tier's agent while it is connected, runs `op`, reaches the tier and
    may `need` it; otherwise the local agent where the tier has it ticked and its own checks
    allow `need` (whatever the host agent's state: both take the folder lock)."""
    agent = tier.agent
    if agent is not None and connected(agent, settings, now) and supports(agent, op) \
            and can(agent, tier, need):
        return Runner(agent.id), None
    if tier.local_agent and local_denied(tier, need, settings) is None:
        return Runner(None), None
    local = (f"the local agent {local_lack(tier, need, settings)}" if tier.local_agent
             else None)
    if agent is not None:
        if not connected(agent, settings, now):
            why = not_connected(agent, settings)
        elif not supports(agent, op):
            what = "scans" if op == SCAN else "imports"
            why = f"does not run {what} (its hello did not list them)"
        else:
            why = _lack(agent, tier, need) or "cannot run it"
        return None, f"waiting for agent {agent.name}, which {why}" + (
            f"; {local}" if local else "")
    if local:
        return None, f"waiting: {local}"
    return None, f"waiting: no agent works on {tier.name}: {ways_out(tier)}"


def may_run(tier: Tier, op: str, settings: Settings) -> bool:
    """Whether work that writes the tier (`op`) gets done there without anybody changing
    something: the tier's agent, connected or not, or the local agent runs `op` and may write
    the tier. Not one that is too old, has the tier read-only, only makes a dry run or was
    refused by its last write check. One that is away or does not reach the tier now may."""
    agent = tier.agent
    if (agent is not None and not too_old(agent, settings) and supports(agent, op)
            and access.configured_writer(tier, agent)):
        info = _info(agent, tier)
        if info.get("write") is not False and info.get("write_why") != DRY_RUN:
            return True
    return (access.configured_writer(tier, None)
            and roots.local_root(tier, settings) is not None
            and (tier.local_access or {}).get("write") is not False)


def scan_runner(scan: Scan, settings: Settings,
                now: dt.datetime | None = None) -> tuple[Runner | None, str | None]:
    return tier_runner(scan.tier, READ, SCAN, settings, now)


def runner(job: TransferJob, settings: Settings,
           now: dt.datetime | None = None) -> tuple[Runner | None, str | None]:
    """Who runs a job now, or None and the reason it waits ("Which agent runs a job")."""
    who, why = _runner(job, settings, now)
    session = object_session(job)
    if who is None or who.local or session is None:
        return who, why
    agent = session.get(Agent, who.agent_id)
    if lack := views.in_the_way(session, job, agent):
        return None, f"waiting for agent {agent.name}, which {lack}"
    return who, why


def _runner(job: TransferJob, settings: Settings,
            now: dt.datetime | None = None) -> tuple[Runner | None, str | None]:
    tier, source = job.tier, job.source_tier
    if job.op == jobq.IMPORT:
        session = object_session(job)
        keeps = session is not None and bool(import_keep(session, job))
        return tier_runner(tier, WRITE, IMPORT_KEEP if keeps else IMPORT, settings, now)
    if job.op == "copy" or (job.op == jobq.REPAIR and source is not None):
        if source is None:
            return None, job.detail or "waiting: no verified source"
        # Reads the source, writes the destination: the destination tier's agent first,
        # then the source tier's, then the local agent.
        for own in (tier, source):
            agent = own.agent
            if agent is not None and connected(agent, settings, now) \
                    and can(agent, source, READ) and can(agent, tier, WRITE):
                return Runner(agent.id), None
        if local_can(source, READ, settings, now) and local_can(tier, WRITE, settings, now):
            return Runner(None), None
        return None, _copy_wait(tier, source, settings, now)
    # Download, remove: they write the tier.
    agent = tier.agent
    if agent is not None and connected(agent, settings, now) and can(agent, tier, WRITE):
        return Runner(agent.id), None
    if local_can(tier, WRITE, settings, now):
        return Runner(None), None
    if agent is not None:
        why = not_connected(agent, settings) if not connected(agent, settings, now) else \
              _lack(agent, tier, WRITE)
        return None, f"waiting for agent {agent.name}, which {why}"
    if local_may(tier, settings, now):
        return None, f"waiting: the local agent {local_lack(tier, WRITE, settings)}"
    return None, f"waiting: no agent works on {tier.name}: {ways_out(tier)}"


def _copy_wait(tier: Tier, source: Tier, settings: Settings,
               now: dt.datetime | None) -> str:
    """Why no agent can run a copy: which agent lacks what, and what to map
    (docs/host-agent.md, "Copying out of the serving tier")."""
    notes: list[str] = []
    seen: set[int] = set()
    for agent in (tier.agent, source.agent):
        if agent is None or agent.id in seen:
            continue
        seen.add(agent.id)
        if not connected(agent, settings, now):
            notes.append(f"{agent.name} {not_connected(agent, settings)}")
            continue
        lacks = [x for x in (_lack(agent, source, READ), _lack(agent, tier, WRITE)) if x]
        if lacks:
            notes.append(f"{agent.name} " + " and ".join(lacks))
    nobody = [t for t in (source, tier) if nobody_works(t)]
    if tier.local_agent or source.local_agent:
        lacks = []
        for t, need in ((source, READ), (tier, WRITE)):
            if t in nobody:
                continue   # said below, with what to do
            if not local_may(t, settings, now):
                lacks.append(f"does not work {t.name}")
            elif (lack := local_lack(t, need, settings)) is not None:
                lacks.append(lack)
        if lacks:
            notes.append("the local agent " + " and ".join(lacks))
    dest = tier.agent
    if dest is not None and connected(dest, settings, now) and can(dest, tier, WRITE) \
            and source.name not in (dest.tiers or {}):
        what = f"the serving tier {source.name}" if source.role == "serving" else source.name
        notes.append(f"map {what} on {dest.name}'s agent (`read_only: true` is enough)")
    # A tier no agent works on: what to do about it. An agent that is chosen but not
    # connected is said above instead ("<agent> is not connected").
    notes.extend(f"no agent works on {t.name}, so {ways_out(t)}" for t in nobody)
    head = f"waiting: no agent reads {source.name} and writes {tier.name}"
    return head + (": " + "; ".join(notes) if notes else "")


def running(session: Session, who: Runner) -> TransferJob | Scan | None:
    """The job or scan `who` has claimed: an agent runs one at a time, the local one too."""
    return session.scalars(select(TransferJob).where(
        TransferJob.state.in_(CLAIMED_JOB_STATES),
        TransferJob.agent_id == who.agent_id)).first() or session.scalars(select(Scan).where(
            Scan.state == ScanState.running.value, Scan.agent_id == who.agent_id)).first()


def local_turn(session: Session, who: Runner | None) -> str | None:
    """Why work of the local agent has not started: it runs one job or scan at a time, so
    one that hangs holds up the others, on healthy tiers too (issue 311). None when `who` is
    a host agent, or the local agent runs nothing."""
    if who is None or not who.local:
        return None
    work = running(session, who)
    if work is None:
        return None
    if isinstance(work, Scan):
        tiers, what = [work.tier], f"the scan of {work.tier.name}"
    else:
        tiers = [work.tier, *([work.source_tier] if work.source_tier else [])]
        what = f"job {work.id} ({work.op} of {work.artifact.label}, {work.tier.name})"
    down = [t.name for t in tiers if (t.local_access or {}).get("reached") is False]
    return (f"waiting: the local agent runs one job or scan at a time, and {what} is running"
            + (f"; it does not reach {', '.join(down)}" if down else ""))


def agent_wait(job: TransferJob, settings: Settings) -> str | None:
    """Why no agent is at a queued job, for the user: none can run it, or the one that is to
    run it is the local agent and is busy."""
    who, why = runner(job, settings)
    session = object_session(job)
    return why or (local_turn(session, who) if session is not None else None)


def has_runner(job: TransferJob, settings: Settings) -> bool:
    return runner(job, settings)[0] is not None


def tier_has_agent(tier: Tier, settings: Settings) -> bool:
    """An agent would do this tier's file work now and may write there: downloads,
    removals, scans and imports run (the download panel, jobs list and Tiers page)."""
    agent = tier.agent
    return local_can(tier, WRITE, settings) or (
        agent is not None and connected(agent, settings) and can(agent, tier, WRITE))


def tier_can_scan(tier: Tier, settings: Settings) -> bool:
    """A scan of this tier would run now: the routing a scan takes (tier_runner with READ),
    so a tier its own agent has read-only can still be scanned."""
    return tier_runner(tier, READ, SCAN, settings)[0] is not None


# ------------------------------------------------------------------ copy folders
def folder_of(row: Copy) -> str | None:
    """A copy's folder relative to its tier root, or None when its recorded path does not
    match the tier (no job runs on it)."""
    if row.path_mismatch:
        return None
    if not row.path:
        return row.artifact.library_folder
    if not is_absolute(row.path):
        return row.path.replace("\\", "/").strip("/")
    # Only a record from before step 1 that the upgrade did not rewrite is absolute.
    base = row.tier.root or roots.local_path(row.tier, None)
    return None if base is None else relative_under(base, row.path)


def copy_filename_problem(row: Copy) -> str | None:
    """A legacy copy may predate portable naming. Keep the original lock and state."""
    return model_path_problem(folder_of(row) or "", (f.path for f in row.artifact.files))


def _copy_row(session: Session, artifact_id: int, tier_id: int) -> Copy | None:
    return session.scalars(select(Copy).where(Copy.artifact_id == artifact_id,
                                              Copy.tier_id == tier_id)).first()


def _specs(artifact: Artifact) -> list[FileSpec]:
    return [FileSpec(f.path, f.size, f.sha256) for f in artifact.files]


def _extras(row: Copy) -> list[FileSpec]:
    """The projector files the copy has beyond its lock, which the user gave up."""
    return [FileSpec(f["path"], f["size"]) for f in row.extra_files or ()]


def shared_paths(session: Session, tier: Tier, folder: str, excluding: set[int]) -> set[str]:
    """File paths in `folder` that copies of other artifacts on this tier list. Variants of
    one repository share a folder and may share files (a projector)."""
    paths: set[str] = set()
    for other in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
        if other.artifact_id in excluding or other.state == CopyState.missing:
            continue
        where = folder_of(other)
        if where is None or where.lower() == folder.lower():
            # A copy whose path does not match counts as sharing: nothing of it is deleted.
            paths |= {f.path for f in other.artifact.files}
    return paths


def listed_elsewhere(session: Session, row: Copy) -> set[str]:
    """The copy's files that another artifact's copy on the tier lists too, as this copy's
    lock spells them. None for a copy recorded outside the tier root: no job runs on it."""
    folder = folder_of(row)
    if folder is None:
        return set()
    shared = {_same(p) for p in shared_paths(session, row.tier, folder, {row.artifact_id})}
    return {f.path for f in row.artifact.files if _same(f.path) in shared}


def changed_copies(session: Session, job: TransferJob) -> list[Copy]:
    """The copies on the job's tier whose files it deletes or gives other content: for a
    removal the copy itself; else every copy of an older revision it replaces, and any other
    copy that lists one of the files it writes with another content (a projector two
    variants share, or a revision the alias moved back to)."""
    own = job.artifact
    if job.op == jobq.TRIM:   # what it deletes is in no copy's lock: every copy stays whole
        return []
    copies = session.scalars(select(Copy).where(Copy.tier_id == job.tier.id)).all()
    if job.op == "remove":   # a file another copy lists too is left where it is
        return [c for c in copies if c.artifact_id == own.id]
    replaced = {c.id for c in jobq.replaced_copies(session, own, job.tier)
                if c.state != CopyState.missing}
    repair = job.op == jobq.REPAIR   # it writes only files its own copy does not have
    if repair:
        replaced = set()
    only = repairs(session, job) if repair else None
    writes = {_join(own.library_folder, f.path).lower(): f
              for f in own.files if only is None or f.path in only}

    def differs(new: ArtifactFile, f: ArtifactFile) -> bool:
        if repair and new.size == f.size and new.blob_id and new.blob_id == f.blob_id:
            return False   # the same git blob: variants of one repository share small files
        sha = (new.sha256 or "").lower()
        return not sha or (new.size, sha) != (f.size, (f.sha256 or "").lower())

    def changes(copy: Copy) -> bool:
        folder = folder_of(copy)
        if folder is None:
            return False   # recorded outside the tier: never offered, and no job runs on it
        lacking = copy.lacking   # a file that copy does not have is not changed
        for f in copy.artifact.files:
            new = writes.get(_join(folder, f.path).lower())
            if new is not None and f.path not in lacking and differs(new, f):
                return True
        return False

    return [c for c in copies if c.id in replaced or (
        c.artifact_id != own.id and c.state != CopyState.missing and changes(c))]


def repairs(session: Session, job: TransferJob) -> set[str]:
    """The lock paths a repair adds: what its claim was given, or what the copy lacks now."""
    if job.files is not None and job.state in CLAIMED_JOB_STATES:
        return set(job.files)
    row = _copy_row(session, job.artifact_id, job.tier_id)
    return set(row.lacking) if row is not None else set()


def changing(session: Session, tier: Tier) -> set[int]:
    """The ids of the copies on `tier` that a claimed job is removing or replacing: the
    front door is told neither `ready` nor a path for them (docs/tiering.md, "Guards"). It
    follows from the job's state alone, so it ends with the claim, however that ends."""
    return {c.id for job in session.scalars(select(TransferJob).where(
        TransferJob.tier_id == tier.id, TransferJob.state.in_(CLAIMED_JOB_STATES)))
        for c in changed_copies(session, job)}


def _spoil(session: Session, job: TransferJob) -> None:
    """The job changed files of the alias's other revisions in the folder they share: none
    of those copies counts as verified any more."""
    for row in changed_copies(session, job):
        if row.artifact_id != job.artifact_id and row.artifact.alias == job.artifact.alias \
                and row.state == CopyState.verified:
            row.state = CopyState.partial


def _same(path: str) -> str:
    """A lock path in the form two spellings of one file share."""
    return path.replace("\\", "/").lower()


def stale_after(session: Session, artifact: Artifact, tier: Tier, folder: str) -> list[str]:
    """Files only the older revisions this artifact replaces in place had."""
    replaced = [c for c in jobq.replaced_copies(session, artifact, tier)
                if c.state != CopyState.missing]
    if not replaced:
        return []
    keep = {f.path for f in artifact.files} | shared_paths(
        session, tier, folder, {artifact.id, *(c.artifact_id for c in replaced)})
    return sorted({f.path for old in replaced for f in (*old.artifact.files, *_extras(old))}
                  - keep)


def job_folders(job: TransferJob) -> list[tuple[int, str]]:
    folders = [(job.tier_id, job.artifact.library_folder.lower())]
    if job.source_tier_id is not None:
        folders.append((job.source_tier_id, job.artifact.library_folder.lower()))
    if job.op == IMPORT:   # it also reads, and moves out of, the found model's folder
        session = object_session(job)
        found = jobq.importing(session, job) if session is not None else None
        if found is not None and found.path.lower() != folders[0][1]:
            folders.append((job.tier_id, found.path.lower()))
    return folders


def import_keep(session: Session, job: TransferJob, found: FoundModel | None = None,
                on_disk: dict[str, str] | None = None) -> list[str]:
    """The lock paths of an import whose file another copy record on the tier also lists at
    that place (any state but missing; a shared projector or config file, or a file of the
    artifact the found model sits beside). The agent copies those into the library folder
    and leaves them; it moves the rest. A file already at its library place stays anyway.
    Case is ignored, as a Windows or SMB tier would."""
    from modelharbor.catalog.found import file_map

    found = found or jobq.importing(session, job)
    if found is None:
        return []
    files = job.artifact.files
    if on_disk is None:
        try:
            on_disk = file_map(found, [(f.path, f.size) for f in files])
        except LookupError:
            return []
    others: set[str] = set()
    for row in session.scalars(select(Copy).where(Copy.tier_id == job.tier_id,
                                                  Copy.artifact_id != job.artifact_id)):
        where = folder_of(row)
        if row.state == CopyState.missing or where is None:
            continue
        others |= {_join(where, f.path).lower() for f in row.artifact.files}
    folder = job.artifact.library_folder
    keep = []
    for f in files:
        src = _join(found.path, on_disk.get(f.path, f.path)).lower()
        if src != _join(folder, f.path).lower() and src in others:
            keep.append(f.path)
    return keep


def _join(folder: str, path: str) -> str:
    return f"{folder.strip('/')}/{path}" if folder.strip("/") else path


def held_folders(session: Session) -> tuple[set[tuple[int, str]], set[int]]:
    """Folders held by claimed jobs and running imports, and tiers held whole: by a scan, or
    while an agent makes views there."""
    held: set[tuple[int, str]] = set()
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state.in_(CLAIMED_JOB_STATES))):
        held.update(job_folders(job))
    scanning = set(session.scalars(select(Scan.tier_id).where(
        Scan.state == ScanState.running.value)))
    return held, scanning | views.held(session)


def on_hold(job: TransferJob, holds: tuple[set[tuple[int, str]], set[int]]) -> bool:
    """Whether what others do (`held_folders`) keeps a queued job from being handed out."""
    folders, tiers = holds
    return job.tier_id in tiers or job.source_tier_id in tiers or any(
        f in folders for f in job_folders(job))


# ------------------------------------------------------------------ claim
def _ok_to_hand_out(session: Session, job: TransferJob, now: dt.datetime) -> str | None:
    """Why a queued job is not handed out now, or None. Updates the shown wait reason."""
    w = hand_out_wait(session, job, now)
    return w[1] if w is not None else None


def hand_out_wait(session: Session, job: TransferJob,
                  now: dt.datetime) -> tuple[JobWait, str] | None:
    """Why a queued job is not handed out now and what kind of wait that is
    (policy.JobWait), or None. The move state reads the kind (moves.status). The in-use guard
    is said last: any other one lasts until somebody acts."""
    if job.op == "copy" and job.source_tier is None:
        return "guard", job.detail or "waiting: no verified source"
    if job.not_before is not None and job.not_before > now:
        return "turn", job.detail or "waiting after a release"
    if (w := jobq.wait(session, job)) and w[0] != "in_use":
        return w
    for t in [job.tier] + ([job.source_tier] if job.source_tier else []):
        row = _copy_row(session, job.artifact_id, t.id)
        if row is not None and (problem := filename_problem(folder_of(row) or "")):
            return "guard", f"waiting: {problem}"
        if row is not None and row.path_mismatch:
            return "guard", (f"waiting: the copy on {t.name} is recorded at a path outside "
                             "the tier root; fix the tier root or remove the record")
    # Guard old locks here too, before even an older agent can touch the files.
    art = job.artifact
    if problem := model_path_problem(art.library_folder, (f.path for f in art.files)):
        return "guard", f"waiting: {problem}"
    if job.op not in ("remove", jobq.TRIM):
        for old in jobq.replaced_copies(session, art, job.tier):
            if old.state != CopyState.missing and (problem := copy_filename_problem(old)):
                return "guard", f"waiting: older revision contains an {problem}"
    return w


def wire_op(job: TransferJob) -> str:
    """The op an agent sees. It deletes the files it is told to, so removing a copy's extra
    projector files is a removal that lists only those: any agent runs it. In the same way a
    repair is a copy or a download that lists only the missing files."""
    if job.op == jobq.REPAIR:
        return "copy" if job.source_tier_id is not None else jobq.DOWNLOAD
    return "remove" if job.op == jobq.TRIM else job.op


def candidates(session: Session, settings: Settings, agent: Agent | None,
               ops: tuple[str, ...] | None, now: dt.datetime) -> list[TransferJob]:
    """Queued jobs this agent (None: the local agent) is to run, oldest first, skipping
    jobs in back-off, blocked jobs and jobs whose folders are held."""
    holds = held_folders(session)
    out = []
    plan = None
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state == JobState.queued).order_by(TransferJob.id)):
        if job.op in ("copy", jobq.REPAIR):
            # A host may poll between worker passes. Pick the route before testing
            # agent access, held folders or scans, which all depend on the source.
            if plan is None:
                plan = jobq.wanted(session, settings.policy.idle_days)
            actions, proposal = plan
            action = actions.get((job.op, job.artifact_id, job.tier_id))
            if job.op == jobq.REPAIR:
                if action is not None:
                    jobq.refresh_repair(session, job, action)
            elif jobq.refresh_source(session, job, action, proposal):
                continue
        if ops is not None and wire_op(job) not in ops:
            continue
        who, _ = runner(job, settings, now)
        if who is None or who.agent_id != (agent.id if agent else None):
            continue
        reason = _ok_to_hand_out(session, job, now)
        if reason != job.detail and (job.not_before is None or job.not_before <= now):
            job.detail = reason
        if reason:
            continue
        if on_hold(job, holds):
            continue
        out.append(job)
    session.commit()
    return out


def claim(session: Session, settings: Settings, agent: Agent | None = None,
          ops: tuple[str, ...] | None = None, now: dt.datetime | None = None,
          asks: bool = True) -> tuple[TransferJob, JobSpec | None] | None:
    """Take the oldest job this agent is to run: guards checked again, marked running under
    a new claim id and lease in one compare-and-set, and described. Every op, imports
    included, runs from its description, on the local agent as on a host agent. `asks`: the
    agent waits for `go_ahead` before it changes a file of a job with `guard_serving`."""
    now = now or utcnow()
    for job in candidates(session, settings, agent, ops, now):
        if job.op not in jobq.USER_OPS:
            actions, _ = jobq.wanted(session, settings.policy.idle_days)
            action = actions.get((job.op, job.artifact_id, job.tier_id))
            if job.op == "copy" and (action is None or job.source_tier is None or
                                     action.source_tier != job.source_tier.name):
                continue  # recheck the route and guards on the next pass
            if job.op == jobq.REPAIR and action is not None and action.source_tier != (
                    job.source_tier.name if job.source_tier else None):
                continue
            if action is None:
                jobq.change_open(session, job, state=JobState.cancelled, finished=now,
                                 detail="no longer needed, or blocked by a guard")
                session.commit()
                continue
        claim_id = secrets.token_hex(4)
        staging = f"{settings.downloads.staging_dir}/job{job.id}-{claim_id}"
        previous = job.staging
        got = session.execute(
            update(TransferJob)
            .where(TransferJob.id == job.id, TransferJob.state == JobState.queued,
                   TransferJob.source_tier_id == job.source_tier_id,
                   TransferJob.tier_id.not_in(select(Tier.id).where(Tier.views_until > now)))
            .values(state=JobState.running, claim_id=claim_id,
                    agent_id=agent.id if agent else None,
                    lease_until=now + dt.timedelta(seconds=settings.agents.lease_s),
                    # Retry and release keep the first claim time, even if unknown on old jobs.
                    started=case((TransferJob.attempts == 0, now), else_=TransferJob.started),
                    finished=None, attempts=TransferJob.attempts + 1, bytes_done=0,
                    bytes_kept=None,
                    detail=None, wait_reason=None, not_before=None,
                    # The local agent records every first change (LocalReport.confirm).
                    untouched=True if agent is None else None,
                    files=None, staging=staging if job.op in (
                        "copy", jobq.DOWNLOAD, jobq.REPAIR) else None)
            .execution_options(synchronize_session=False))
        session.commit()
        if got.rowcount != 1:
            continue  # another claimant took it first
        session.refresh(job)
        try:
            spec = describe(session, job, settings, previous)
        except _Fail as e:
            if job.op == IMPORT:
                jobq.release_import(session, job)  # nothing moved: it waits for the user
            job.state, job.finished = JobState.failed, now
            job.detail = limits.cut(str(e), TransferJob.detail)
            session.commit()
            continue
        if agent is not None:
            job.untouched = True if asks and spec.guard_serving else None
        if not job.untouched:   # nothing more is asked before it changes files
            views.take_back(session, job)
        session.commit()
        return job, spec
    return None


def peek(session: Session, settings: Settings, agent: Agent | None,
         ops: tuple[str, ...] | None = None) -> TransferJob | None:
    jobs = candidates(session, settings, agent, ops, utcnow())
    return jobs[0] if jobs else None


def read_test_hold(session: Session, settings: Settings, tier: Tier,
                   agent: Agent | None) -> str | None:
    """Why this agent (None: the local agent) is not to test how fast the tier's drive reads
    now (issue 366): file work goes on there, or waits for the agent. A job or scan of the
    agent begins only after its test, so a waiting one counts as begun."""
    session.expire_all()
    now = utcnow()
    if tier_busy(session, tier.id):
        return "a job runs on the tier"
    if session.scalars(select(Scan.id).where(
            Scan.tier_id == tier.id, Scan.state == ScanState.running.value)).first() is not None:
        return "a scan runs on the tier"
    ops = None if agent is None else tuple(agent.ops or OPS_V2)
    if peek(session, settings, agent, ops) is not None:
        return "a job waits for this agent"
    if scan_candidates(session, settings, agent, now):
        return "a scan waits for this agent"
    return None


class _Fail(Exception):
    pass


def describe(session: Session, job: TransferJob, settings: Settings,
             previous_staging: str | None = None) -> JobSpec:
    """The job description for a claimed job. Marks the destination copy transferring."""
    artifact, tier = job.artifact, job.tier
    folder = artifact.library_folder
    touched = [tier] + ([job.source_tier] if job.source_tier else [])
    markers = {t.name: t.marker_id if (t.marker_written or job.agent_id) else None
               for t in touched}
    folders = {t.name: roots.folder(t) for t in touched}
    if job.op in ("remove", jobq.TRIM):
        row = _copy_row(session, artifact.id, tier.id)
        where = folder_of(row) if row is not None else folder
        if where is None:
            raise _Fail(f"the copy on {tier.name} is recorded outside the tier root")
        # Only files no other copy record on this tier lists (in this folder, or anywhere
        # when its record is outside the tier root). Compared without case, since a tier's
        # filesystem may ignore it: two spellings of one name are kept, never deleted.
        shared = {_same(p) for p in shared_paths(session, tier, where, {artifact.id})}
        lock = _specs(artifact)
        if job.op == jobq.TRIM:   # and never a file of the copy itself
            shared |= {_same(s.path) for s in lock}
            lock = []
        own = [s for s in [*lock, *(_extras(row) if row is not None else ())]
               if _same(s.path) not in shared]
        return JobSpec(job=job.id, claim=job.claim_id or "", op="remove",
                       dest=Place(tier.name, where), files=own if row is not None else [],
                       markers=markers, folders=folders, alias=artifact.alias,
                       guard_serving=tier.role == TierRole.serving,
                       by_user=release.by_user(job))
    if not artifact.files:
        raise _Fail("the artifact has no locked file list")
    if job.op == jobq.REPAIR:
        return _describe_repair(session, job, settings, markers, folders)
    spec = JobSpec(job=job.id, claim=job.claim_id or "", op=job.op,
                   dest=Place(tier.name, folder), files=_specs(artifact),
                   staging=job.staging, markers=markers, folders=folders,
                   delete_after=[] if job.op == IMPORT and artifact.superseded
                   else stale_after(session, artifact, tier, folder))
    if tier.role == TierRole.serving and changed_copies(session, job):
        spec.guard_serving = True
        spec.alias = artifact.alias
        spec.by_user = release.by_user(job)
    if job.op == IMPORT:
        from modelharbor.catalog.found import file_map

        found = jobq.importing(session, job)
        if found is None:
            raise _Fail("the found model this import was for is gone")
        try:
            spec.on_disk = file_map(found, [(f.path, f.size) for f in artifact.files])
        except LookupError as e:
            raise _Fail(f"{e.args[0]} is not among the files found") from e
        spec.source = Place(tier.name, found.path)
        spec.keep = import_keep(session, job, found, spec.on_disk)
    elif job.op == "copy":
        source = job.source_tier
        if source is None:
            raise _Fail("copy job has no source tier")
        src_row = _copy_row(session, artifact.id, source.id)
        if src_row is None or src_row.state != CopyState.verified:
            raise _Fail(f"no verified copy on {source.name}")
        src_folder = folder_of(src_row)
        if src_folder is None:
            raise _Fail(f"the copy on {source.name} is recorded outside the tier root")
        spec.source = Place(source.name, src_folder)
        if lacking := src_row.lacking:
            # It copies what is there: the new copy lacks the same files until rule 14 adds
            # them, and stale files of an older revision are still told by the whole lock.
            spec.files = [f for f in spec.files if f.path not in lacking]
            job.bytes_total = sum(f.size for f in spec.files)
    elif job.op == jobq.DOWNLOAD:
        if not artifact.revision:
            raise _Fail("the artifact is not locked to a commit")
        spec.fetch = FetchFrom(artifact.repo, artifact.revision,
                               settings.sources.huggingface.endpoint)
        spec.resume_from = previous_staging
    # The lock may get another file while this runs, which the copy then lacks.
    job.files = [f.path for f in spec.files]
    if job.op in ("copy", jobq.DOWNLOAD):
        spec.reuse = reuse.unchanged_files(
            artifact, jobq.replaced_copies(session, artifact, tier))
    row = _copy_row(session, artifact.id, tier.id)
    if row is None:
        session.add(Copy(artifact_id=artifact.id, tier_id=tier.id, path=folder,
                         state=CopyState.transferring))
    elif row.state != CopyState.verified:
        row.state, row.path, row.path_mismatch = CopyState.transferring, folder, None
    return spec


def _describe_repair(session: Session, job: TransferJob, settings: Settings,
                     markers: dict, folders: dict) -> JobSpec:
    """A copy or a download of nothing but the files the copy lacks. The copy stays verified,
    whatever becomes of the job, and nothing is deleted."""
    artifact, tier, source = job.artifact, job.tier, job.source_tier
    row = _copy_row(session, artifact.id, tier.id)
    if row is None or row.state != CopyState.verified:
        raise _Fail(f"no verified copy on {tier.name} to add files to")
    where = folder_of(row)
    if where is None:
        raise _Fail(f"the copy on {tier.name} is recorded outside the tier root")
    lacking = row.lacking
    files = [s for s in _specs(artifact) if s.path in lacking]
    job.files, job.bytes_total = [s.path for s in files], sum(s.size for s in files)
    spec = JobSpec(job=job.id, claim=job.claim_id or "", op=wire_op(job),
                   dest=Place(tier.name, where), files=files, staging=job.staging,
                   markers=markers, folders=folders)
    if source is not None:
        src_row = _copy_row(session, artifact.id, source.id)
        if src_row is None or src_row.state != CopyState.verified \
                or src_row.lacking.keys() & lacking.keys():
            raise _Fail(f"the copy on {source.name} does not have the missing files")
        src_folder = folder_of(src_row)
        if src_folder is None:
            raise _Fail(f"the copy on {source.name} is recorded outside the tier root")
        spec.source = Place(source.name, src_folder)
    else:
        if not artifact.revision:
            raise _Fail("the artifact is not locked to a commit")
        spec.fetch = FetchFrom(artifact.repo, artifact.revision,
                               settings.sources.huggingface.endpoint)
    if tier.role == TierRole.serving and changed_copies(session, job):
        spec.guard_serving, spec.alias = True, artifact.alias
    return spec


# ------------------------------------------------------------------ while it runs
def _current(job: TransferJob, claim_id: str) -> None:
    if not claim_id or job.claim_id != claim_id:
        raise Stale(f"claim {claim_id} is not the current claim of job {job.id}")


def extend(job: TransferJob, settings: Settings, now: dt.datetime | None = None) -> None:
    if job.state in CLAIMED_JOB_STATES:
        job.lease_until = (now or utcnow()) + dt.timedelta(seconds=settings.agents.lease_s)


def progress(session: Session, job: TransferJob, claim_id: str, settings: Settings,
             bytes_done: int | None = None, step: str | None = None) -> bool:
    """Save a progress report and extend the lease. True when the job is cancelling."""
    _current(job, claim_id)
    if job.state not in CLAIMED_JOB_STATES:
        raise Stale(f"job {job.id} is {job.state.value}")
    if bytes_done is not None:
        job.bytes_done = min(max(bytes_done, 0), job.bytes_total or bytes_done)
    if step:
        job.detail = limits.cut(step, TransferJob.detail)
    extend(job, settings)
    session.commit()
    return job.state == JobState.cancelling


def begin_changes(session: Session, job: TransferJob, claim_id: str) -> bool:
    """Record that a claim is about to change files in a model folder, before it changes the
    first one: from now on nobody knows how they are until its result is applied. One
    conditional UPDATE, so never for a claim that has ended or was cancelled; False then."""
    got = session.execute(
        update(TransferJob)
        .where(TransferJob.id == job.id, TransferJob.claim_id == claim_id,
               TransferJob.state == JobState.running)
        .values(untouched=False).execution_options(synchronize_session=False))
    if got.rowcount == 1:
        views.take_back(session, job)
    session.commit()
    session.refresh(job)
    return got.rowcount == 1


def go_ahead(session: Session, job: TransferJob, claim_id: str,
             reports: list[dict], released: list[str] | None = None,
             ) -> tuple[str | None, list[str]]:
    """The agent's last question before it changes files on the serving tier: why it must
    not, by the engines it just read (engines.fresh_guard), or None. None is recorded
    (`begin_changes`), so it is never given for a claim that has ended.

    With a front door the first answer is a reason and the aliases it has to release. The
    agent asks it, reads the engines again and asks here again, naming them in `released`.
    An agent that does not know this step sees the reason and changes nothing.

    For an action the user started (release.by_user) the first answer also names them while
    the front door has the job's alias loaded: the release unloads it (issue 267). The second
    question is answered as for any other job."""
    from modelharbor.tiers import engines

    user = release.by_user(job)
    unload = user and not released
    if unload and (job.state != JobState.running or job.claim_id != claim_id):
        return "the job was cancelled, or its claim has ended", []
    if reason := engines.fresh_guard(session, job, reports, unload=unload,
                                     released=user and not unload):
        return reason, []
    reason, aliases = engines.to_release(session, job, reports, unload=unload)
    if reason:
        return reason, []
    if missing := sorted(set(aliases) - set(released or ())):
        return f"the front door has not released {', '.join(missing)} yet", aliases
    if not begin_changes(session, job, claim_id):
        return "the job was cancelled, or its claim has ended", []
    return None, []


# ------------------------------------------------------------------ results
def _cleanup(session: Session, tier_id: int, folder: str | None) -> None:
    if not folder:
        return
    exists = session.scalar(select(StagingCleanup).where(
        StagingCleanup.tier_id == tier_id, StagingCleanup.folder == folder))
    if exists is None:
        session.add(StagingCleanup(tier_id=tier_id, folder=folder))


def _backoff(job: TransferJob, settings: Settings) -> dt.timedelta:
    n = max((job.releases or 0) - 1, 0)
    seconds = min(settings.agents.poll_interval_s * (2 ** n), settings.agents.max_backoff_s)
    return dt.timedelta(seconds=seconds)


def _space_waits(session: Session, tier: Tier | None = None) -> list[TransferJob]:
    """Queued jobs in back-off because an agent found too little free space on their tier."""
    rows = session.scalars(select(TransferJob).where(
        TransferJob.state == JobState.queued, TransferJob.not_before.is_not(None),
        *([TransferJob.tier_id == tier.id] if tier is not None else [])))
    return [job for job in rows if lacked_space(job.wait_reason)]


def _end_back_off(job: TransferJob) -> None:
    """Room was made: hand the job out at the next claim, with a fresh back-off should its
    agent still find too little (a file system may free deleted files' space late)."""
    job.not_before, job.releases = None, 0
    job.wait_reason = job.detail = None   # the free space it names is no longer so


def space_seen(session: Session, settings: Settings, agent: Agent | None,
               free: Callable[[Tier], int | None], now: dt.datetime | None = None) -> None:
    """`agent` (None: the local agent) just read its tiers' free bytes, which `free` gives:
    end the back-off of each job it is to run that was released for too little space and
    fits now. The agent still measures again before the job writes anything."""
    for job in _space_waits(session):
        who, _ = runner(job, settings, now)
        if who is None or who.agent_id != (agent.id if agent else None):
            continue
        room = free(job.tier)
        # What the agent counted as staying where it is needs no room (reuse).
        need = max(0, (job.bytes_total or 0) - (job.bytes_kept or 0))
        if room is not None and room >= space_needed(need):
            _end_back_off(job)


def _mark_verified(row: Copy, job: TransferJob, now: dt.datetime) -> None:
    """A successful placement needs fresh discovery even when it reused the folder. The files
    of the lock its claim was not given are what the copy lacks."""
    artifact, tier = job.artifact, job.tier
    row.state, row.verified_at, row.bytes = CopyState.verified, now, job.bytes_total
    row.missing_files = None if job.files is None else [
        {"path": f.path, "size": f.size or 0} for f in artifact.files
        if f.path not in job.files] or None
    row.discovery_id = tier.serving_change if tier.role == TierRole.serving else None
    row.path, row.path_mismatch = artifact.library_folder, None


def apply(session: Session, job: TransferJob, claim_id: str, result: JobResult,
          settings: Settings, now: dt.datetime | None = None) -> None:
    """Apply an agent's result. Accepted after the lease ran out too, as long as the job
    was not retried or claimed again (docs/host-agent.md, "A late finish")."""
    _current(job, claim_id)
    now = now or utcnow()
    # A queued job with a claim id waits for the retry of a claim whose agent was lost.
    awaiting = job.state == JobState.queued
    late = awaiting or (job.state == JobState.failed
                        and (job.detail or "").startswith(LEASE_EXPIRED))
    late_cancel = job.state == JobState.cancelled and (
        (job.detail or "").startswith("cancelled; " + LEASE_EXPIRED)
        # Withdrawn or cancelled while it waited for the retry of a lost claim.
        or (bool(job.retries) and job.not_before is not None and job.wait_reason is None))
    if job.state not in CLAIMED_JOB_STATES and not (late or late_cancel):
        raise Stale(f"job {job.id} is {job.state.value}")
    if awaiting:   # this is the end of the attempt already counted: not one more
        job.retries = (job.retries or 1) - 1
    job.not_before = None
    artifact, tier = job.artifact, job.tier
    row = _copy_row(session, artifact.id, tier.id)
    cancelling = job.state == JobState.cancelling or late_cancel
    status = result.status
    repair = job.op == jobq.REPAIR   # its copy stays what it was, whatever the result
    if job.op in ("copy", jobq.DOWNLOAD):
        job.bytes_kept = min(result.bytes_kept, job.bytes_total or 0) or None
    if status == "done" and tier.role == TierRole.serving and not repair:
        tier.serving_change = secrets.token_hex(16)
    if job.op in ("remove", jobq.TRIM) and status == "done":
        for held in _space_waits(session, tier):
            _end_back_off(held)
    if job.op == jobq.TRIM and row is not None and status == "done":
        row.extra_files = None
        row.bytes = (artifact.total_bytes or 0) - sum(row.lacking.values())
    if job.op not in ("remove", jobq.TRIM, jobq.REPAIR) and (
            status == "done" or result.touched):
        _spoil(session, job)

    # An import ends through its own cleanup, also when an agent stopping during a cancel
    # reports `released`; only an ordinary release queues it again below.
    if job.op == IMPORT and (status != "released" or cancelling):
        _apply_import(session, job, row, result, cancelling, late, now)
        session.commit()
        return
    if status == "done":
        if job.op == "remove":
            if row is not None:
                session.delete(row)
        elif repair:
            _repaired(job, row, result)
        elif job.op != jobq.TRIM:   # its copy is what it was, less the extra files
            if job.op == jobq.DOWNLOAD:
                for f in artifact.files:
                    f.sha256 = f.sha256 or result.hashes.get(f.path)
            if row is None:
                row = Copy(artifact_id=artifact.id, tier_id=tier.id, state=CopyState.verified)
                session.add(row)
            _mark_verified(row, job, now)
            replaced = jobq.replaced_copies(session, artifact, tier)
            views.placed(row, replaced)
            for old in replaced:
                session.delete(old)
            if job.op == jobq.DOWNLOAD and job.staging:
                pass  # placed: the staging folder is gone with the rename
        job.state, job.finished = JobState.done, now
        job.bytes_done = job.bytes_total
        job.detail = ("the cancel came too late: the files were already in place"
                      if cancelling else (FINISHED_LATE if late else None))
    elif status == "cancelled" or (cancelling and status in ("failed", "released", "lost")):
        if row is not None and row.state != CopyState.verified \
                and job.op not in (jobq.TRIM, jobq.REPAIR):
            if result.touched:
                row.state = CopyState.partial
            elif not artifact.removed:   # a removed model's record goes with its removal job
                session.delete(row)
        _cleanup(session, tier.id, job.staging)
        job.state, job.finished = JobState.cancelled, now
        job.detail = "cancelled by the user"
    elif status == "released":
        if job.op == "remove" and result.touched and row is not None:
            row.state = CopyState.partial
        if job.op == "copy" and row is not None and row.state == CopyState.transferring:
            if result.touched:
                row.state = CopyState.partial
            else:
                session.delete(row)
        if job.op in ("copy", jobq.REPAIR):
            _cleanup(session, tier.id, job.staging)
            job.staging = None
        job.state = JobState.queued
        job.claim_id = job.agent_id = job.lease_until = None
        job.finished = None
        job.releases = (job.releases or 0) + 1
        job.wait_reason = limits.cut(result.reason or "released by the agent",
                                     TransferJob.wait_reason)
        job.not_before = now + _backoff(job, settings)
        job.detail = limits.cut(f"waiting: {job.wait_reason}", TransferJob.detail)
    else:  # failed, or lost reported on purpose
        if job.op == "copy":
            if row is not None and row.state == CopyState.transferring:
                if result.touched:
                    row.state = CopyState.partial
                else:
                    session.delete(row)
            _cleanup(session, tier.id, job.staging)
        elif repair:
            _cleanup(session, tier.id, job.staging)
        elif job.op == jobq.DOWNLOAD:
            if row is not None and row.state != CopyState.verified:
                row.state = CopyState.partial  # staging is kept, so a retry resumes
        elif job.op == "remove" and result.touched and row is not None:
            # Some files were deleted and some are still there: not a copy any more, but
            # still files on the tier, so the removal stays wanted and Retry finishes it. A
            # removal that deleted nothing leaves the copy as it was (issue 100).
            row.state = CopyState.partial
        job.state, job.finished = JobState.failed, now
        job.detail = limits.cut(result.reason or "failed", TransferJob.detail)
        # Once files were put in place or deleted, the user looks first.
        if (result.temporary and not result.touched
                and retries.schedule(job, now, result.retry_after)):
            job.claim_id = job.agent_id = None
            _await_retry(job, row)
    session.commit()


def _repaired(job: TransferJob, row: Copy | None, result: JobResult) -> None:
    """The files the claim was given are in place: the copy lacks them no more. An engine has
    listed the model already, so nothing asks it to look again."""
    given = set(job.files or ())
    for f in job.artifact.files:
        if f.path in given:
            f.sha256 = f.sha256 or result.hashes.get(f.path)
    if row is not None:   # it may have been removed since the claim ran out
        row.missing_files = [
            f for f in row.missing_files or () if f["path"] not in given] or None
        row.bytes = max(0, (job.artifact.total_bytes or 0) - sum(row.lacking.values()))


def _await_retry(job: TransferJob, row: Copy | None) -> None:
    """A download that is to run again has its copy on the way, as after a user's Retry."""
    if job.op == jobq.DOWNLOAD and row is not None and row.state != CopyState.verified:
        row.state = CopyState.transferring


def _begun(job: TransferJob) -> bool:
    """Whether a claim whose agent is gone may have put files in place or deleted them. A
    job that asks first says so (`untouched`). Otherwise a removal may have, and a copy or
    download only once it reported every byte, which it does before it places the first."""
    if job.untouched is not None:
        return not job.untouched
    if job.op in ("remove", jobq.TRIM):
        return True
    return job.bytes_done >= job.bytes_total


def _found_of(session: Session, job: TransferJob) -> FoundModel | None:
    """The found model an import job was for: importing, or put back to new when the job's
    lease ran out (a late result still finds it)."""
    return session.scalars(select(FoundModel).where(
        FoundModel.artifact_id == job.artifact_id, FoundModel.tier_id == job.tier_id,
        FoundModel.state.in_((FoundState.importing.value, FoundState.new.value)))
        .order_by(FoundModel.state)).first()


def _apply_import(session: Session, job: TransferJob, row: Copy | None, result: JobResult,
                  cancelling: bool, late: bool, now: dt.datetime) -> None:
    """The end of an import. Done: the files are in the library folder and verified.
    Otherwise the found model waits for the user again, with the reason it failed; a copy
    record stays (as partial) only when a file was moved, and a registry entry the import
    wrote goes with its job when nothing else uses it (jobs.drop_import_entry, issue 113)."""
    artifact, tier = job.artifact, job.tier
    found = _found_of(session, job)
    if result.status == "done":
        for f in artifact.files:
            f.sha256 = f.sha256 or result.hashes.get(f.path)  # a local artifact's lock
        if row is None:
            row = Copy(artifact_id=artifact.id, tier_id=tier.id)
            session.add(row)
        _mark_verified(row, job, now)
        views.placed(row, [] if artifact.superseded
                     else jobq.replaced_copies(session, artifact, tier))
        if found is not None:
            found.state, found.artifact_id = FoundState.imported.value, artifact.id
        if not artifact.superseded:
            for old in jobq.replaced_copies(session, artifact, tier):
                session.delete(old)
        job.state, job.finished, job.bytes_done = JobState.done, now, job.bytes_total
        job.detail = ("the cancel came too late: the files were already in place"
                      if cancelling else (FINISHED_LATE if late else None))
        return
    if row is not None and row.state != CopyState.verified:
        if result.touched:
            row.state = CopyState.partial  # some files may have moved: not a copy yet
        else:
            session.delete(row)
    if found is not None:
        found.state = FoundState.new.value
        if result.status == "failed" and not cancelling and result.found_hashes:
            # The hashes disagreed with the lock: keep what was read, so the worker can look
            # for the commit these files came from. A malformed report is dropped.
            from modelharbor.catalog.found import keep_hashes

            if not keep_hashes(found, result.found_hashes, artifact):
                log.warning("job %s: dropped a malformed hash report", job.id)
    if result.status == "cancelled" or cancelling:
        job.state, job.detail = JobState.cancelled, "cancelled by the user"
    else:
        job.state = JobState.failed
        job.detail = limits.cut(result.reason or "failed", TransferJob.detail)
        if found is not None:
            found.import_error = limits.cut(result.reason or "failed", FoundModel.import_error)
    job.finished = now
    # The hashes a mismatch reported are on the found model, and the search for their
    # commit needs no entry: an entry this import wrote goes, whatever the failure.
    jobq.drop_import_entry(session, job)


def expire(session: Session, settings: Settings, now: dt.datetime | None = None) -> list[int]:
    """End claims whose lease ran out, and keep each agent's active flag current. Every
    copy record such a job could have changed becomes unconfirmed. Local-agent claims are
    left alone: that agent runs in this process (fail_interrupted covers a restart)."""
    now = now or utcnow()
    expired = []
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state.in_(CLAIMED_JOB_STATES), TransferJob.agent_id.is_not(None),
            TransferJob.lease_until < now)).all():
        # Taken with a conditional UPDATE, so a go-ahead or a late report that comes first
        # keeps the claim, and none is given afterwards.
        got = session.execute(
            update(TransferJob)
            .where(TransferJob.id == job.id, TransferJob.state == job.state,
                   TransferJob.lease_until < now)
            .values(lease_until=None).execution_options(synchronize_session=False))
        if got.rowcount != 1:
            continue
        session.refresh(job)
        unconfirm(session, job)
        if job.op in ("copy", jobq.REPAIR):
            _cleanup(session, job.tier_id, job.staging)
        if job.state == JobState.cancelling:
            job.state, job.detail = JobState.cancelled, (
                f"cancelled; {LEASE_EXPIRED}, so its copy records are unconfirmed")
        else:
            job.state, job.detail = JobState.failed, (
                f"{LEASE_EXPIRED}; the copy records it could have changed are unconfirmed"
                if job.op not in (jobq.TRIM, jobq.REPAIR) else
                f"{LEASE_EXPIRED}; some of the projector files may still be there"
                if job.op == jobq.TRIM else
                f"{LEASE_EXPIRED}; the copy stays as it was, some files may still be missing")
        job.finished = now
        # A lost agent is temporary. It keeps its claim id, for a late result.
        if (job.state == JobState.failed and (job.op == jobq.REPAIR or not _begun(job))
                and retries.schedule(job, now)):
            _await_retry(job, _copy_row(session, job.artifact_id, job.tier_id))
        expired.append(job.id)
        log.warning("job %s: %s", job.id, LEASE_EXPIRED)
    for scan in session.scalars(select(Scan).where(
            Scan.state == ScanState.running.value, Scan.agent_id.is_not(None),
            Scan.lease_until < now)):
        # A scan changed no file, so nothing is unconfirmed; the user scans again.
        scan.state, scan.detail = ScanState.failed.value, (
            f"{LEASE_EXPIRED}; nothing was recorded: scan again")
        scan.report, scan.finished = None, now
        log.warning("scan %s: %s", scan.id, LEASE_EXPIRED)
    for agent in session.scalars(select(Agent)):
        active = connected(agent, settings, now)
        if bool(agent.active) != active:
            agent.active, agent.changed = active, now
            log.info("agent %s is now %s", agent.name, "active" if active else "inactive")
    session.commit()
    return expired


def unconfirm(session: Session, job: TransferJob) -> None:
    """Nothing is known about the files a vanished claim touched: none of its records
    count as verified any more. One that was never told to go ahead (`untouched`) deleted
    and replaced nothing, so the copies it was about to change are as they were."""
    if job.op in (jobq.TRIM, jobq.REPAIR):
        # A trim deletes no file of the lock, a repair writes only files the copy lacks: the
        # list of either stays until it is done.
        return
    row = _copy_row(session, job.artifact_id, job.tier_id)
    if job.op == "remove":
        # Some or all of the files may still be there: `partial`, not `missing`, so the
        # removal stays wanted and a retry finishes it (issue 100).
        if row is not None and not job.untouched:
            row.state = CopyState.partial
        return
    if row is not None and row.state != CopyState.verified:
        row.state = CopyState.partial
    if job.op == IMPORT:
        found = _found_of(session, job)
        if found is not None:
            found.state = FoundState.new.value  # the user may scan and import it again
    # An older revision shares the folder and is replaced in place, file by file: its
    # files may now hold new bytes or a mix, whether or not any name became stale.
    if not job.untouched:
        _spoil(session, job)


def release_unknown(session: Session, agent: Agent, running: set[int],
                    settings: Settings) -> list[int]:
    """A restarted agent releases the claimed jobs it is not running. One that was told to
    go ahead may have deleted or replaced some files before the agent stopped."""
    out = []
    for job in session.scalars(select(TransferJob).where(
            TransferJob.agent_id == agent.id, TransferJob.state.in_(CLAIMED_JOB_STATES))):
        if job.id in running:
            continue
        apply(session, job, job.claim_id or "", JobResult(
            "cancelled" if job.state == JobState.cancelling else "released",
            "the agent restarted", touched=job.untouched is False), settings)
        out.append(job.id)
    return out


# ------------------------------------------------------------------ scans
class TooLarge(ValueError):
    """A scan report page over the bound in agent/spec.py."""


OPEN_SCAN = (ScanState.queued.value, ScanState.waiting.value)


def tier_busy(session: Session, tier_id: int) -> bool:
    """A claimed job holds a folder on the tier: a scan, which holds the whole tier, waits
    for it (the folder lock, docs/host-agent.md, "One job, self-contained")."""
    return session.scalars(select(TransferJob.id).where(
        TransferJob.state.in_(CLAIMED_JOB_STATES),
        or_(TransferJob.tier_id == tier_id, TransferJob.source_tier_id == tier_id))
    ).first() is not None


def scan_candidates(session: Session, settings: Settings, agent: Agent | None,
                    now: dt.datetime) -> list[Scan]:
    """Open scans this agent (None: the local agent) is to run now, oldest first, skipping
    those whose tier a running job holds."""
    out = []
    for scan in session.scalars(select(Scan).where(Scan.state.in_(OPEN_SCAN))
                                .order_by(Scan.id)):
        who, _ = scan_runner(scan, settings, now)
        if who is None or who.agent_id != (agent.id if agent else None):
            continue
        if not tier_busy(session, scan.tier_id):
            out.append(scan)
    return out


def claim_scan(session: Session, settings: Settings, agent: Agent | None = None,
               now: dt.datetime | None = None) -> Scan | None:
    """Take the oldest open scan this agent is to run: marked running under a new claim id
    and lease in one compare-and-set, as a job is claimed."""
    now = now or utcnow()
    for scan in scan_candidates(session, settings, agent, now):
        got = session.execute(
            update(Scan)
            .where(Scan.id == scan.id, Scan.state.in_(OPEN_SCAN))
            .values(state=ScanState.running.value, claim_id=secrets.token_hex(4),
                    agent_id=agent.id if agent else None, detail=None, report=None,
                    lease_until=now + dt.timedelta(seconds=settings.agents.lease_s))
            .execution_options(synchronize_session=False))
        session.commit()
        if got.rowcount == 1:
            session.refresh(scan)
            return scan
    return None


def describe_scan(session: Session, scan: Scan) -> dict:
    """What a host agent needs to run a scan: the tier, its marker, and the paths copy
    records already account for (left out of the report, as the local agent leaves them)."""
    from modelharbor.catalog.found import covered_paths

    return {"v": PROTOCOL, "scan": scan.id, "claim": scan.claim_id, "tier": scan.tier.name,
            "folder": roots.folder(scan.tier), "marker": scan.tier.marker_id,
            "covered": sorted(covered_paths(session, scan.tier)),
            "page_files": SCAN_PAGE_FILES, "page_models": SCAN_PAGE_MODELS}


def _scan_current(scan: Scan, claim_id: str) -> None:
    if not claim_id or scan.claim_id != claim_id:
        raise Stale(f"claim {claim_id} is not the current claim of scan {scan.id}")


def extend_scan(scan: Scan, settings: Settings, now: dt.datetime | None = None) -> None:
    if scan.state == ScanState.running.value:
        scan.lease_until = (now or utcnow()) + dt.timedelta(seconds=settings.agents.lease_s)


def scan_progress(session: Session, scan: Scan, claim_id: str, settings: Settings,
                  step: str | None = None) -> bool:
    """A host agent's scan is still under way: extend its lease. True when the user
    cancelled it (the agent stops; nothing is recorded)."""
    _scan_current(scan, claim_id)
    if scan.state == ScanState.cancelled.value:
        return True
    if scan.state != ScanState.running.value:
        raise Stale(f"scan {scan.id} is {scan.state}")
    if step:
        scan.detail = limits.cut(step, Scan.detail)
    extend_scan(scan, settings)
    session.commit()
    return False


def _checked_page(found: list[dict]) -> list[Found]:
    from modelharbor.agent.transfer import TransferError, checked_relative

    if len(found) > SCAN_PAGE_MODELS:
        raise TooLarge(f"a page holds at most {SCAN_PAGE_MODELS} found models")
    items = [Found.from_dict(d) for d in found]
    if sum(f.entries for f in items) > SCAN_PAGE_MAX:
        raise TooLarge(f"a page holds at most {SCAN_PAGE_MAX} file entries")
    try:
        for f in items:
            if f.path:
                checked_relative(f.path)
            for x in (*f.files, *f.extras):
                checked_relative(x.path)
    except TransferError as e:
        raise ValueError(str(e)) from e
    return items


class SkippedPage(ValueError):
    """A scan report page numbered past the next one expected."""


def scan_report(session: Session, scan: Scan, claim_id: str, settings: Settings,
                page: int, found: list[dict], final: bool = False,
                error: str | None = None) -> bool:
    """Page number `page` (from 0 within the claim) of a host agent's scan report. The
    pages are kept on the scan by number and recorded together when the final one arrives,
    so a scan cut off half-way records nothing, as on the local agent. A page sent again
    (its answer was lost) is acknowledged and not kept twice, and so is any page once the
    scan is recorded; a page past the next expected is refused (SkippedPage). `error` ends
    the scan as failed. True when the user cancelled it. Raises Stale, SkippedPage,
    TooLarge or ValueError (a malformed page)."""
    from modelharbor.catalog import found as store

    _scan_current(scan, claim_id)
    if scan.state == ScanState.cancelled.value:
        return True
    if scan.state == ScanState.done.value:
        return False  # a repeat of the final page: already recorded
    if scan.state != ScanState.running.value:
        raise Stale(f"scan {scan.id} is {scan.state}")
    now = utcnow()
    if error:
        scan.state, scan.detail = ScanState.failed.value, limits.cut(error, Scan.detail)
        scan.report, scan.finished = None, now
        session.commit()
        return False
    kept: list[list[dict]] = list(scan.report or [])
    if page < 0 or page > len(kept):
        raise SkippedPage(f"page {page} of scan {scan.id} comes before page {len(kept)}")
    if page < len(kept):
        extend_scan(scan, settings, now)
        session.commit()
        return False  # already kept
    items = _checked_page(found)
    kept.append([f.to_dict() for f in items])
    scan.report = kept
    extend_scan(scan, settings, now)
    if final:
        scan.found, skipped = store.record(session, scan.tier,
                                           [Found.from_dict(d) for p in kept for d in p])
        scan.state, scan.detail = ScanState.done.value, skipped
        scan.report, scan.finished = None, now
    session.commit()
    return False


def release_scans(session: Session, agent: Agent) -> list[int]:
    """A restarted agent is running no scan: its claimed ones are queued again (a scan
    changed no file, so it simply starts over)."""
    out = []
    for scan in session.scalars(select(Scan).where(
            Scan.agent_id == agent.id, Scan.state == ScanState.running.value)):
        scan.state, scan.detail = ScanState.queued.value, None
        scan.claim_id = scan.lease_until = scan.agent_id = None
        scan.report = None
        out.append(scan.id)
    session.commit()
    return out


def cleanup_list(session: Session, tier_names: set[str]) -> list[dict]:
    rows = session.scalars(select(StagingCleanup).join(Tier).where(Tier.name.in_(tier_names)))
    return [{"id": r.id, "tier": r.tier.name, "folder": r.folder} for r in rows]


def cleaned(session: Session, ids: list[int]) -> None:
    for i in ids:
        row = session.get(StagingCleanup, i)
        if row is not None:
            session.delete(row)
    session.commit()


def running_jobs(session: Session, agent: Agent) -> list[dict]:
    return [{"job": j.id, "claim": j.claim_id, "state": j.state.value}
            for j in session.scalars(select(TransferJob).where(
                TransferJob.agent_id == agent.id,
                TransferJob.state.in_(CLAIMED_JOB_STATES)))]


__all__ = ["PROTOCOL", "LOCAL", "READ", "WRITE", "Runner", "Stale", "access_error", "apply",
           "can", "claim", "claim_scan", "connected", "describe", "describe_scan", "expire",
           "extend", "extend_scan", "failed", "failure_text", "folder_of", "local_can", "peek",
           "progress", "release_scans", "runner", "scan_progress", "scan_report",
           "scan_runner", "supports", "tier_runner", "writable"]

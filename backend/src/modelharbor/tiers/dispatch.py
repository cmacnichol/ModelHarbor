"""The service half of running a transfer job: who may run it, claiming it, describing it,
and applying the result (docs/host-agent.md, "Claims and leases" and step 2).

The local agent and host agents go through the same functions. Nothing here touches a file;
the agent half is modelharbor.agent.executor.
"""

from __future__ import annotations

import datetime as dt
import logging
import secrets
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from modelharbor.agent.spec import PROTOCOL, FetchFrom, JobResult, JobSpec, Place
from modelharbor.agent.transfer import FileSpec
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Agent,
    Artifact,
    Copy,
    CopyState,
    JobState,
    Scan,
    ScanState,
    StagingCleanup,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.paths import copy_folder, relative_under

log = logging.getLogger("modelharbor.dispatch")

LEASE_EXPIRED = "the agent stopped reporting"
LOCAL = "local"
# When this process started: agents that were active before it count as connected for a
# grace period, so the fallback does not take their jobs before their first ping.
STARTED = utcnow()


class Stale(Exception):
    """A call for a claim that is no longer the job's current one."""


# ------------------------------------------------------------------ who runs a job
def connected(agent: Agent | None, settings: Settings, now: dt.datetime | None = None) -> bool:
    """An agent is connected while it is active by its health ping and not revoked."""
    if agent is None or agent.revoked:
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


def failed(info: dict | None, need: str) -> tuple[str, str] | None:
    """What in an agent's last checks of a tier rules out `need`: ("read", why),
    ("write", why) or ("read-only", ""), or None. A check not made (an agent of protocol 1,
    a tier not checked yet) rules out nothing. Writing also needs the read check, since a
    job reads the tier marker before each irreversible step."""
    info = info or {}
    if info.get("read") is False:
        return READ, str(info.get("read_why") or "no reason given")
    if need == WRITE:
        if info.get("read_only"):
            return "read-only", ""
        if info.get("write") is False:
            return WRITE, str(info.get("write_why") or "no reason given")
    return None


def failure_text(info: dict | None, need: str = WRITE) -> str | None:
    """A failed check as the Agents and Tiers pages show it."""
    f = failed(info, need)
    if f is None:
        return None
    kind, why = f
    if kind == "read-only":
        return "read-only for this agent (agent.yml)"
    return f"{kind.capitalize()} failed: {why}"


def can(agent: Agent, tier: Tier, need: str) -> bool:
    """The agent reaches the tier and its last checks allow `need` there."""
    return reaches(agent, tier) and failed(_info(agent, tier), need) is None


def local_can(tier: Tier, need: str, settings: Settings,
              now: dt.datetime | None = None) -> bool:
    return local_may(tier, settings, now) and failed(tier.local_access, need) is None


def writable(agent: Agent) -> set[str]:
    """The tiers this agent reaches and may write: where it deletes staging."""
    return {name for name, info in (agent.tiers or {}).items()
            if info.get("reached") and failed(info, WRITE) is None}


def _lack(agent: Agent, tier: Tier, need: str) -> str | None:
    """What keeps a connected agent from `need` on a tier, in words, or None."""
    if tier.name not in (agent.tiers or {}):
        return f"does not have {tier.name} in its agent.yml"
    info = _info(agent, tier)
    if not info.get("reached"):
        why = info.get("why")
        return f"does not reach {tier.name}" + (f" ({why})" if why else "")
    f = failed(info, need)
    if f is None:
        return None
    if f[0] == "read-only":
        return f"has {tier.name} read-only"
    return f"cannot {f[0]} {tier.name} ({f[1]})"


def access_error(tier: Tier, settings: Settings) -> str | None:
    """A failed check of the agent that does this tier's file work now: the tier's own
    agent while it is connected and reaches it, otherwise the local agent where it may."""
    agent = tier.agent
    if agent is not None and connected(agent, settings) and reaches(agent, tier):
        return failure_text(_info(agent, tier))
    if local_may(tier, settings):
        text = failure_text(tier.local_access)
        return f"local agent: {text}" if text else None
    return None


@dataclass(frozen=True)
class Runner:
    agent_id: int | None  # None: the local agent

    @property
    def local(self) -> bool:
        return self.agent_id is None


def runner(job: TransferJob, settings: Settings,
           now: dt.datetime | None = None) -> tuple[Runner | None, str | None]:
    """Who runs a job now, or None and the reason it waits ("Which agent runs a job")."""
    tier, source = job.tier, job.source_tier
    if job.op == jobq.IMPORT:
        if tier.local_agent:
            text = failure_text(tier.local_access)
            if text:
                return None, f"waiting: the local agent cannot work {tier.name}: {text}"
            return Runner(None), None
        return None, f"imports on {tier.name} wait until they are built for host agents"
    if job.op == "copy" and source is not None:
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
        why = "is not connected" if not connected(agent, settings, now) else \
              _lack(agent, tier, WRITE)
        return None, f"waiting for agent {agent.name}, which {why}"
    if local_may(tier, settings, now):
        return None, (f"waiting: the local agent cannot write {tier.name}: "
                      f"{failure_text(tier.local_access)}")
    return None, f"waiting: no agent works on {tier.name}"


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
            notes.append(f"{agent.name} is not connected")
            continue
        lacks = [x for x in (_lack(agent, source, READ), _lack(agent, tier, WRITE)) if x]
        if lacks:
            notes.append(f"{agent.name} " + " and ".join(lacks))
    if tier.local_agent or source.local_agent:
        lacks = []
        for t, need in ((source, READ), (tier, WRITE)):
            if not local_may(t, settings, now):
                lacks.append(f"does not work {t.name}")
            elif failed(t.local_access, need) is not None:
                lacks.append(f"cannot {need} {t.name} ({failure_text(t.local_access, need)})")
        if lacks:
            notes.append("the local agent " + " and ".join(lacks))
    dest = tier.agent
    if dest is not None and connected(dest, settings, now) and can(dest, tier, WRITE) \
            and source.name not in (dest.tiers or {}):
        what = f"the serving tier {source.name}" if source.role == "serving" else source.name
        notes.append(f"map {what} on {dest.name}'s agent (`read_only: true` is enough)")
    elif dest is None and not tier.local_agent:
        notes.append(f"choose an agent for {tier.name} on the Tiers page")
    head = f"waiting: no agent reads {source.name} and writes {tier.name}"
    return head + (": " + "; ".join(notes) if notes else "")


def has_runner(job: TransferJob, settings: Settings) -> bool:
    return runner(job, settings)[0] is not None


def tier_has_agent(tier: Tier, settings: Settings) -> bool:
    """An agent would do this tier's file work now and may write there: downloads,
    removals, scans and imports run (the download panel, jobs list and Tiers page)."""
    agent = tier.agent
    return local_can(tier, WRITE, settings) or (
        agent is not None and connected(agent, settings) and can(agent, tier, WRITE))


# ------------------------------------------------------------------ copy folders
def folder_of(row: Copy) -> str | None:
    """A copy's folder relative to its tier root, or None when its recorded path does not
    match the tier (no job runs on it)."""
    if row.path_mismatch:
        return None
    if not row.path:
        return copy_folder(row.artifact.repo)
    return relative_under(row.tier.root, row.path)


def _copy_row(session: Session, artifact_id: int, tier_id: int) -> Copy | None:
    return session.scalars(select(Copy).where(Copy.artifact_id == artifact_id,
                                              Copy.tier_id == tier_id)).first()


def _specs(artifact: Artifact) -> list[FileSpec]:
    return [FileSpec(f.path, f.size, f.sha256) for f in artifact.files]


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


def stale_after(session: Session, artifact: Artifact, tier: Tier, folder: str) -> list[str]:
    """Files only the older revisions this artifact replaces in place had."""
    replaced = jobq.replaced_copies(session, artifact, tier)
    if not replaced:
        return []
    keep = {f.path for f in artifact.files} | shared_paths(
        session, tier, folder, {artifact.id, *(c.artifact_id for c in replaced)})
    return sorted({f.path for old in replaced for f in old.artifact.files} - keep)


def job_folders(job: TransferJob) -> list[tuple[int, str]]:
    folders = [(job.tier_id, copy_folder(job.artifact.repo).lower())]
    if job.source_tier_id is not None:
        folders.append((job.source_tier_id, copy_folder(job.artifact.repo).lower()))
    return folders


def held_folders(session: Session) -> tuple[set[tuple[int, str]], set[int]]:
    """Folders held by claimed jobs and running imports, and tiers held whole by a scan."""
    held: set[tuple[int, str]] = set()
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state.in_(CLAIMED_JOB_STATES))):
        held.update(job_folders(job))
    scanning = set(session.scalars(select(Scan.tier_id).where(
        Scan.state == ScanState.running.value)))
    return held, scanning


# ------------------------------------------------------------------ claim
def _ok_to_hand_out(session: Session, job: TransferJob, now: dt.datetime) -> str | None:
    """Why a queued job is not handed out now, or None. Updates the shown wait reason."""
    if job.not_before is not None and job.not_before > now:
        return job.detail or "waiting after a release"
    if job.op not in ("remove", jobq.IMPORT):
        reason = jobq.blocked(session, job)
        if reason:
            return reason
    for t in [job.tier] + ([job.source_tier] if job.source_tier else []):
        row = _copy_row(session, job.artifact_id, t.id)
        if row is not None and row.path_mismatch:
            return (f"waiting: the copy on {t.name} is recorded at a path outside the tier "
                    "root; fix the tier root or remove the record")
    return None


def candidates(session: Session, settings: Settings, agent: Agent | None,
               ops: tuple[str, ...] | None, now: dt.datetime) -> list[TransferJob]:
    """Queued jobs this agent (None: the local agent) is to run, oldest first, skipping
    jobs in back-off, blocked jobs and jobs whose folders are held."""
    held, scanning = held_folders(session)
    out = []
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state == JobState.queued).order_by(TransferJob.id)):
        if ops is not None and job.op not in ops:
            continue
        who, _ = runner(job, settings, now)
        if who is None or who.agent_id != (agent.id if agent else None):
            continue
        reason = _ok_to_hand_out(session, job, now)
        if reason != job.detail and (job.not_before is None or job.not_before <= now):
            job.detail = reason
        if reason:
            continue
        if any(f in held for f in job_folders(job)) or job.tier_id in scanning or (
                job.source_tier_id in scanning):
            continue
        out.append(job)
    session.commit()
    return out


def claim(session: Session, settings: Settings, agent: Agent | None = None,
          ops: tuple[str, ...] | None = None,
          now: dt.datetime | None = None) -> tuple[TransferJob, JobSpec | None] | None:
    """Take the oldest job this agent is to run: guards checked again, marked running under
    a new claim id and lease in one compare-and-set, and described. Imports are returned
    without a description (the local agent runs them with its own code)."""
    now = now or utcnow()
    for job in candidates(session, settings, agent, ops, now):
        if job.op not in jobq.USER_OPS:
            actions, _ = jobq.wanted(session, settings.policy.idle_days)
            if (job.op, job.artifact_id, job.tier_id) not in actions:
                job.state, job.finished = JobState.cancelled, now
                job.detail = "no longer needed, or blocked by a guard"
                session.commit()
                continue
        claim_id = secrets.token_hex(4)
        staging = f"{settings.downloads.staging_dir}/job{job.id}-{claim_id}"
        previous = job.staging
        got = session.execute(
            update(TransferJob)
            .where(TransferJob.id == job.id, TransferJob.state == JobState.queued)
            .values(state=JobState.running, claim_id=claim_id,
                    agent_id=agent.id if agent else None,
                    lease_until=now + dt.timedelta(seconds=settings.agents.lease_s),
                    started=now, attempts=TransferJob.attempts + 1, bytes_done=0,
                    detail=None, wait_reason=None, not_before=None,
                    staging=staging if job.op in ("copy", jobq.DOWNLOAD) else None)
            .execution_options(synchronize_session=False))
        session.commit()
        if got.rowcount != 1:
            continue  # another claimant took it first
        session.refresh(job)
        if job.op == jobq.IMPORT:
            return job, None
        try:
            spec = describe(session, job, settings, previous)
        except _Fail as e:
            job.state, job.finished, job.detail = JobState.failed, now, str(e)[:500]
            session.commit()
            continue
        session.commit()
        return job, spec
    return None


def peek(session: Session, settings: Settings, agent: Agent | None,
         ops: tuple[str, ...] | None = None) -> TransferJob | None:
    jobs = candidates(session, settings, agent, ops, utcnow())
    return jobs[0] if jobs else None


class _Fail(Exception):
    pass


def describe(session: Session, job: TransferJob, settings: Settings,
             previous_staging: str | None = None) -> JobSpec:
    """The job description for a claimed job. Marks the destination copy transferring."""
    artifact, tier = job.artifact, job.tier
    folder = copy_folder(artifact.repo)
    markers = {t.name: t.marker_id if (t.marker_written or job.agent_id) else None
               for t in [tier] + ([job.source_tier] if job.source_tier else [])}
    if job.op == "remove":
        row = _copy_row(session, artifact.id, tier.id)
        where = folder_of(row) if row is not None else folder
        if where is None:
            raise _Fail(f"the copy on {tier.name} is recorded outside the tier root")
        own = [s for s in _specs(artifact)
               if s.path not in shared_paths(session, tier, where, {artifact.id})]
        return JobSpec(job=job.id, claim=job.claim_id or "", op="remove",
                       dest=Place(tier.name, where), files=own if row is not None else [],
                       markers=markers)
    if not artifact.files:
        raise _Fail("the artifact has no locked file list")
    spec = JobSpec(job=job.id, claim=job.claim_id or "", op=job.op,
                   dest=Place(tier.name, folder), files=_specs(artifact),
                   staging=job.staging, markers=markers,
                   delete_after=stale_after(session, artifact, tier, folder))
    if job.op == "copy":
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
    elif job.op == jobq.DOWNLOAD:
        if not artifact.revision:
            raise _Fail("the artifact is not locked to a commit")
        spec.fetch = FetchFrom(artifact.repo, artifact.revision,
                               settings.sources.huggingface.endpoint)
        spec.resume_from = previous_staging
    row = _copy_row(session, artifact.id, tier.id)
    if row is None:
        session.add(Copy(artifact_id=artifact.id, tier_id=tier.id, path=folder,
                         state=CopyState.transferring))
    elif row.state != CopyState.verified:
        row.state, row.path, row.path_mismatch = CopyState.transferring, folder, None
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
        job.detail = step[:500]
    extend(job, settings)
    session.commit()
    return job.state == JobState.cancelling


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


def apply(session: Session, job: TransferJob, claim_id: str, result: JobResult,
          settings: Settings, now: dt.datetime | None = None) -> None:
    """Apply an agent's result. Accepted after the lease ran out too, as long as the job
    was not retried or claimed again (docs/host-agent.md, "A late finish")."""
    _current(job, claim_id)
    now = now or utcnow()
    late = job.state == JobState.failed and (job.detail or "").startswith(LEASE_EXPIRED)
    late_cancel = job.state == JobState.cancelled and (job.detail or "").startswith(
        "cancelled; " + LEASE_EXPIRED)
    if job.state not in CLAIMED_JOB_STATES and not (late or late_cancel):
        raise Stale(f"job {job.id} is {job.state.value}")
    artifact, tier = job.artifact, job.tier
    row = _copy_row(session, artifact.id, tier.id)
    cancelling = job.state == JobState.cancelling or late_cancel
    status = result.status

    if status == "done":
        if job.op == "remove":
            if row is not None:
                session.delete(row)
        else:
            if job.op == jobq.DOWNLOAD:
                for f in artifact.files:
                    f.sha256 = f.sha256 or result.hashes.get(f.path)
            if row is None:
                row = Copy(artifact_id=artifact.id, tier_id=tier.id, state=CopyState.verified)
                session.add(row)
            row.state, row.verified_at, row.bytes = CopyState.verified, now, job.bytes_total
            row.path, row.path_mismatch = copy_folder(artifact.repo), None
            for old in jobq.replaced_copies(session, artifact, tier):
                session.delete(old)
            if job.op == jobq.DOWNLOAD and job.staging:
                pass  # placed: the staging folder is gone with the rename
        job.state, job.finished = JobState.done, now
        job.bytes_done = job.bytes_total
        job.detail = ("the cancel came too late: the files were already in place"
                      if cancelling else ("finished after the lease ran out" if late else None))
    elif status == "cancelled" or (cancelling and status in ("failed", "released", "lost")):
        if row is not None and row.state != CopyState.verified:
            if result.touched:
                row.state = CopyState.partial
            else:
                session.delete(row)
        _cleanup(session, tier.id, job.staging)
        job.state, job.finished = JobState.cancelled, now
        job.detail = "cancelled by the user"
    elif status == "released":
        if job.op == "copy" and row is not None and row.state == CopyState.transferring:
            if result.touched:
                row.state = CopyState.partial
            else:
                session.delete(row)
        if job.op == "copy":
            _cleanup(session, tier.id, job.staging)
            job.staging = None
        job.state = JobState.queued
        job.claim_id = job.agent_id = job.lease_until = None
        job.started = job.finished = None
        job.releases = (job.releases or 0) + 1
        job.wait_reason = (result.reason or "released by the agent")[:300]
        job.not_before = now + _backoff(job, settings)
        job.detail = f"waiting: {job.wait_reason}"[:500]
    else:  # failed, or lost reported on purpose
        if job.op == "copy":
            if row is not None and row.state == CopyState.transferring:
                if result.touched:
                    row.state = CopyState.partial
                else:
                    session.delete(row)
            _cleanup(session, tier.id, job.staging)
        elif job.op == jobq.DOWNLOAD:
            if row is not None and row.state != CopyState.verified:
                row.state = CopyState.partial  # staging is kept, so a retry resumes
        elif job.op == "remove" and result.touched and row is not None:
            row.state = CopyState.missing
        job.state, job.finished = JobState.failed, now
        job.detail = (result.reason or "failed")[:500]
    session.commit()


def expire(session: Session, settings: Settings, now: dt.datetime | None = None) -> list[int]:
    """End claims whose lease ran out, and keep each agent's active flag current. Every
    copy record such a job could have changed becomes unconfirmed. Local-agent claims are
    left alone: that agent runs in this process (fail_interrupted covers a restart)."""
    now = now or utcnow()
    expired = []
    for job in session.scalars(select(TransferJob).where(
            TransferJob.state.in_(CLAIMED_JOB_STATES), TransferJob.agent_id.is_not(None),
            TransferJob.lease_until < now)):
        unconfirm(session, job)
        if job.op == "copy":
            _cleanup(session, job.tier_id, job.staging)
        if job.state == JobState.cancelling:
            job.state, job.detail = JobState.cancelled, (
                f"cancelled; {LEASE_EXPIRED}, so its copy records are unconfirmed")
        else:
            job.state, job.detail = JobState.failed, (
                f"{LEASE_EXPIRED}; the copy records it could have changed are unconfirmed")
        job.finished = now
        expired.append(job.id)
        log.warning("job %s: %s", job.id, LEASE_EXPIRED)
    for agent in session.scalars(select(Agent)):
        active = connected(agent, settings, now)
        if bool(agent.active) != active:
            agent.active, agent.changed = active, now
            log.info("agent %s is now %s", agent.name, "active" if active else "inactive")
    session.commit()
    return expired


def unconfirm(session: Session, job: TransferJob) -> None:
    """Nothing is known about the files a vanished claim touched: none of its records
    count as verified any more."""
    row = _copy_row(session, job.artifact_id, job.tier_id)
    if job.op == "remove":
        if row is not None:
            row.state = CopyState.missing
        return
    if row is not None and row.state != CopyState.verified:
        row.state = CopyState.partial
    # An older revision shares the folder and is replaced in place, file by file: its
    # files may now hold new bytes or a mix, whether or not any name became stale.
    for old in jobq.replaced_copies(session, job.artifact, job.tier):
        if old.state == CopyState.verified:
            old.state = CopyState.partial


def release_unknown(session: Session, agent: Agent, running: set[int],
                    settings: Settings) -> list[int]:
    """A restarted agent releases the claimed jobs it is not running."""
    out = []
    for job in session.scalars(select(TransferJob).where(
            TransferJob.agent_id == agent.id, TransferJob.state.in_(CLAIMED_JOB_STATES))):
        if job.id in running:
            continue
        apply(session, job, job.claim_id or "", JobResult(
            "cancelled" if job.state == JobState.cancelling else "released",
            "the agent restarted"), settings)
        out.append(job.id)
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
           "can", "claim", "connected", "describe", "expire", "extend", "failed",
           "failure_text", "folder_of", "local_can", "peek", "progress", "runner", "writable"]

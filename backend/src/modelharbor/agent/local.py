"""The local agent: runs transfer jobs and scans on the service's own machine.

It works a tier when the tier has it as its agent, or as the fallback while the tier's host
agent is not connected (docs/host-agent.md, "Each tier chooses its agent"). Copy, remove and
download jobs go through the same claim, executor and apply steps as a host agent's; scans
and imports keep their own code. Nothing else in the service reads or writes a tier folder.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent import executor
from modelharbor.agent.fetch import Fetch, hf_fetcher
from modelharbor.agent.scan import list_tier, recognise
from modelharbor.agent.spec import ACCESS_INTERVAL_S, JobResult, JobSpec
from modelharbor.agent.transfer import (
    Cancelled,
    FileSpec,
    TransferError,
    import_verified,
    remove_files,
    remove_staging,
    safe_relative,
)
from modelharbor.catalog import found
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    FoundState,
    JobState,
    MoveRequest,
    Scan,
    ScanState,
    StagingCleanup,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import new_session
from modelharbor.sources.base import Source
from modelharbor.tiers import dispatch, moves
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.paths import copy_folder

log = logging.getLogger("modelharbor.agent")


def _specs(artifact: Artifact) -> list[FileSpec]:
    return [FileSpec(f.path, f.size, f.sha256) for f in artifact.files]


class LocalReport:
    """Progress of a job the local agent runs, saved to the job row. Cancel is seen by
    reading the job's state back between chunks."""

    def __init__(self, session: Session, job: TransferJob):
        self.session, self.job, self.last = session, job, time.monotonic()

    def _save(self) -> None:
        self.session.commit()
        self.session.refresh(self.job, ["state"])
        if self.job.state in (JobState.cancelling, JobState.cancelled):
            raise Cancelled

    def progress(self, n: int) -> None:
        self.job.bytes_done = min(self.job.bytes_done + n, self.job.bytes_total or n)
        if time.monotonic() - self.last >= 1:
            self.last = time.monotonic()
            self._save()

    def status(self, text: str) -> None:
        self.job.detail = text
        self._save()

    def checkpoint(self) -> None:
        self._save()

    def confirm(self) -> bool:
        return True  # the local agent's claim lives in this process


def copy_dir(tier: Tier, artifact: Artifact) -> Path:
    """Where an artifact lives on a tier, as a path on the service's own machine."""
    return Path(tier.root).joinpath(*copy_folder(artifact.repo).split("/"))


class LocalAgent:
    """The agent built into the service. It reads each tier's root as a path on this
    machine and works only on the tiers dispatch.local_may allows."""

    def __init__(self, fetch: Fetch | None = None,
                 staging_dir: str = ".modelharbor-staging",
                 settings: Settings | None = None,
                 access_s: float = ACCESS_INTERVAL_S):
        self.fetch = fetch
        self.staging_dir = staging_dir
        self.settings = settings or Settings()
        self.access_s = access_s  # how often the read and write checks run
        self.stop = threading.Event()

    def request_move(self, session: Session, artifact: str | int, tier: str | int,
                     assign: bool = False, note: str | None = None) -> MoveRequest:
        """Ask for an artifact to be moved to a tier, as the agent. Whether it runs at once
        or waits for the user is the user's setting for agent requests. An agent on another
        host makes the same request with POST /api/moves, source "agent"."""
        return moves.request_move(session, artifact, tier, "agent", assign=assign, note=note)

    # ------------------------------------------------------------ markers
    def prepare_markers(self, session: Session, spec: JobSpec) -> str | None:
        """Write the marker of a tier the job touches that has none yet, when that is
        safe: the catalog has no verified copy on the tier, or the folder of one is under
        the root. Returns why the job must wait otherwise."""
        for name, expected in list(spec.markers.items()):
            if expected is not None:
                continue
            tier = session.scalar(select(Tier).where(Tier.name == name))
            if tier is None:
                continue
            root = Path(tier.root)
            verified = session.scalars(select(Copy).where(
                Copy.tier_id == tier.id, Copy.state == CopyState.verified)).all()
            try:
                if not root.is_dir():
                    if verified or not tier.root:
                        continue  # the executor reports the missing folder
                    root.mkdir(parents=True)  # a new, empty tier on this machine
            except OSError:
                continue
            on_disk = executor.read_marker(root)
            if on_disk is not None:
                if on_disk != tier.marker_id:
                    return (f"the folder of {tier.name} ({root}) holds another tier's marker; "
                            "check the tier root")
            else:
                folders = [dispatch.folder_of(c) for c in verified]
                if verified and not any(f is not None and (root / f).is_dir() for f in folders):
                    return (f"the tier marker of {tier.name} is not written and none of its "
                            f"copies' folders are under {root}: check that the share is "
                            "mounted, then use Write marker on the Tiers page")
                executor.write_marker(root, tier.marker_id or "", tier.name)
            tier.marker_written = tier.marker_written or utcnow()
            spec.markers[name] = tier.marker_id
        session.commit()
        return None

    # ------------------------------------------------------------ access checks
    def check_access(self, session: Session, force: bool = False) -> list[str]:
        """The read and write checks of each tier this agent works (as its agent or as the
        fallback), the same as a host agent's: when a tier first has it, then every
        `access_s`. A tier with a job of this agent's claimed is skipped until the job
        ends. Results go to `Tier.local_access`. Returns the tiers checked."""
        from modelharbor.agent.runner import check_access, probe_name

        now = utcnow()
        busy: set[int] = set()
        for job in session.scalars(select(TransferJob).where(
                TransferJob.state.in_(CLAIMED_JOB_STATES), TransferJob.agent_id.is_(None))):
            busy.add(job.tier_id)
            if job.source_tier_id is not None:
                busy.add(job.source_tier_id)
        ran = []
        for tier in session.scalars(select(Tier).where(Tier.local_agent.is_(True))):
            if tier.id in busy or not tier.root:
                continue
            last = (tier.local_access or {}).get("checked")
            if not force and last is not None:
                try:
                    age = (now - dt.datetime.fromisoformat(last)).total_seconds()
                except (TypeError, ValueError):
                    age = None
                if age is not None and age < self.access_s:
                    continue
            root = Path(tier.root)
            try:
                present = root.is_dir()
            except OSError:
                present = False
            if present:
                result = check_access(root, probe_name(dispatch.LOCAL))
            else:
                result = {"read": None, "read_why": "not checked: the folder is not there",
                          "write": None, "write_why": None}
            tier.local_access = {**result, "checked": now.isoformat()}
            ran.append(tier.name)
        session.commit()
        return ran

    # ------------------------------------------------------------ jobs
    def next_job(self, session: Session) -> tuple[TransferJob, JobSpec | None] | None:
        return dispatch.claim(session, self.settings, None)

    def _in_use(self, spec: JobSpec, roots: dict[str, Path]):
        """A fresh read of this machine's engines just before a removal (step 10)."""
        if not self.settings.engines:
            return None

        def check(_folder: Path) -> bool:
            from modelharbor.agent import engines as engine_io

            reports = engine_io.read_all([e.model_dump() for e in self.settings.engines],
                                         roots, counters=False)
            return engine_io.loaded_under(reports, spec.dest.tier, spec.dest.dir)
        return check

    def run_claimed(self, session: Session, job: TransferJob, spec: JobSpec | None) -> TransferJob:
        """Run a job dispatch.claim gave the local agent and apply the result."""
        if spec is None:  # an import
            return self._run_import(session, job)
        wait = self.prepare_markers(session, spec)
        if wait is not None:
            result = JobResult("released", wait)
        else:
            roots = {t.name: Path(t.root) for t in session.scalars(
                select(Tier).where(Tier.name.in_(spec.tiers)))}
            result = executor.run(spec, roots, LocalReport(session, job), self.fetch,
                                  in_use=self._in_use(spec, roots), stop=self.stop)
            session.refresh(job)
        if result.status == "failed":
            log.warning("job %s failed: %s", job.id, result.reason)
        dispatch.apply(session, job, spec.claim, result, self.settings)
        return job

    def sweep(self, session: Session) -> None:
        """Delete the staging folders on the cleanup list of tiers this agent works, and
        clear copy records left transferring with no open job behind them. Runs between
        jobs, so a local claim still cancelling here was cut off (the service stopped) and
        is settled as cancelled."""
        jobq.fail_interrupted(session, self.staging_dir, only_cancelling=True)
        for row in session.scalars(select(StagingCleanup)).all():
            tier = row.tier
            if not dispatch.local_may(tier, self.settings):
                continue
            root = Path(tier.root)
            try:
                if root.is_dir():
                    remove_staging(executor.inside(root, row.folder))
            except (TransferError, OSError) as e:
                log.warning("staging %s on %s not deleted: %s", row.folder, tier.name, e)
                continue
            session.delete(row)
        session.commit()
        open_keys = {(j.artifact_id, j.tier_id) for j in session.scalars(
            select(TransferJob).where(TransferJob.state.in_(OPEN_JOB_STATES)))}
        for row in session.scalars(select(Copy).where(Copy.state == CopyState.transferring)):
            if (row.artifact_id, row.tier_id) not in open_keys:
                session.delete(row)  # nothing is under way, so it is not a copy
        session.commit()

    # ----------------------------------------------------------------- scan
    def run_scans(self, session: Session) -> None:
        """Run the open scans of this agent's tiers: list each tier and record what no copy
        covers. One left waiting while no agent worked on its tier is taken up too. The
        tier's folder is expected here, so a missing one fails the scan."""
        scans = session.scalars(select(Scan).where(
            Scan.state.in_((ScanState.queued.value, ScanState.waiting.value)))
            .order_by(Scan.id)).all()
        for scan in scans:
            tier = scan.tier
            if not tier.local_agent:  # as its agent or fallback (docs/host-agent.md)
                continue
            root = Path(tier.root)
            try:
                readable = root.is_dir()
            except OSError:
                readable = False
            if not readable:
                scan.state = ScanState.failed.value
                scan.detail = f"the folder of {tier.name} is not there: {tier.root}"[:500]
                scan.finished = utcnow()
                session.commit()
                continue
            scan.state, scan.detail = ScanState.running.value, None
            session.commit()
            if self._scan_one(session, scan, root):
                scan.finished = utcnow()
                session.commit()

    def _scan_one(self, session: Session, scan: Scan, root: Path) -> bool:
        """List one tier and record the result. False when the user cancelled meanwhile: the
        cancel already set the state, and nothing is recorded."""
        checked = time.monotonic()

        def check(now: bool = False) -> None:
            nonlocal checked
            if not now and time.monotonic() - checked < 1.0:
                return
            checked = time.monotonic()
            session.refresh(scan)
            if scan.state == ScanState.cancelled.value:
                raise Cancelled

        try:
            listing = list_tier(root, check)
            check(now=True)
            seen = recognise(listing, found.covered_paths(session, scan.tier))
            scan.found = found.record(session, scan.tier, seen)
            scan.state, scan.detail = ScanState.done.value, None
        except Cancelled:
            return False
        except OSError as e:
            session.rollback()
            scan.state, scan.detail = ScanState.failed.value, str(e)[:500]
        return True

    # ------------------------------------------------------------------ import
    def _run_import(self, session: Session, job: TransferJob) -> TransferJob:
        try:
            self._import(session, job)
            job.state, job.detail = JobState.done, None
        except Cancelled:
            session.rollback()
            jobq.release_import(session, job)
            job.state, job.detail = JobState.cancelled, "cancelled by the user"
        except (TransferError, OSError) as e:
            session.rollback()
            job.state, job.detail = JobState.failed, str(e)[:500]
            log.warning("job %s failed: %s", job.id, e)
        job.finished = utcnow()
        session.commit()
        return job

    def _replace_superseded(self, session: Session, artifact: Artifact, tier: Tier,
                            directory: Path) -> None:
        """A new revision has just verified in the folder it shares with older revisions:
        delete the files only the older ones had, and their copy records."""
        stale = dispatch.stale_after(session, artifact, tier, copy_folder(artifact.repo))
        if stale:
            remove_files(directory, [FileSpec(p, 0) for p in stale], Path(tier.root))
        for old in jobq.replaced_copies(session, artifact, tier):
            session.delete(old)

    def _import(self, session: Session, job: TransferJob) -> None:
        """Hash a found model's files where they are; when every one agrees with the lock,
        move them into the library layout on the same tier. Until then nothing moves."""
        artifact, tier = job.artifact, job.tier
        row_found = jobq.importing(session, job)
        if row_found is None:
            raise TransferError("the found model this import was for is gone")
        root = Path(tier.root)
        src_dir = root / safe_relative(row_found.path) if row_found.path else root
        dst_dir = copy_dir(tier, artifact)
        row = session.scalar(select(Copy).where(Copy.artifact_id == artifact.id,
                                                Copy.tier_id == tier.id))
        if row is None:
            row = Copy(artifact_id=artifact.id, tier_id=tier.id,
                       path=copy_folder(artifact.repo), state=CopyState.transferring)
            session.add(row)
        else:
            row.state, row.path = CopyState.transferring, copy_folder(artifact.repo)
        session.commit()

        def checkpoint() -> None:
            session.commit()
            session.refresh(job, ["state"])
            if job.state in (JobState.cancelling, JobState.cancelled):
                raise Cancelled

        def progress(n: int) -> None:
            job.bytes_done = min(job.bytes_done + n, job.bytes_total)

        def status(text: str) -> None:
            job.detail = text
            checkpoint()

        try:
            on_disk = found.file_map(row_found, [(f.path, f.size) for f in artifact.files])
            hashes = import_verified(src_dir, dst_dir, _specs(artifact), on_disk, root,
                                     progress, status)
        except (TransferError, OSError, LookupError) as e:
            session.rollback()
            jobq.release_import(session, job)
            session.commit()
            raise TransferError(str(e)) from e
        for f in artifact.files:
            f.sha256 = f.sha256 or hashes.get(f.path)  # a local artifact's lock is made here
        row.state, row.verified_at, row.bytes = CopyState.verified, utcnow(), job.bytes_total
        row_found.state = FoundState.imported.value
        job.bytes_done = job.bytes_total
        if not artifact.superseded:
            self._replace_superseded(session, artifact, tier, dst_dir)


class Worker:
    """Background loop: re-check assignments, then have the local agent (when it is on) run
    its scans and queued jobs. With it off, no tier folder is read or written."""

    def __init__(self, settings: Settings, fetch: Fetch | None = None,
                 source: Source | None = None):
        self.settings = settings
        self.source = source  # for matching found models; metadata calls only
        hf = settings.sources.huggingface
        # Always built; it works only on tiers that have the local agent enabled.
        self.agent = LocalAgent(fetch or hf_fetcher(hf.endpoint, settings.hf_token),
                                settings.downloads.staging_dir, settings)
        self.last_pass: object | None = None  # the local agent's heartbeat
        self._engines_read: float | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with new_session() as session:
            jobq.fail_interrupted(session, self.settings.downloads.staging_dir)
        self._thread = threading.Thread(target=self._loop, name="modelharbor-jobs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.agent.stop.set()  # a running job is released between chunks
        self._wake.set()

    def wake(self) -> None:
        """Run a pass now (called after an assignment changes)."""
        self._wake.set()

    def tick(self) -> None:
        idle_days = self.settings.policy.idle_days
        self.last_pass = utcnow()
        with new_session() as session:
            dispatch.expire(session, self.settings)
            self.watch_engines(session)
            jobq.reconcile(session, idle_days)
            self.agent.sweep(session)
            self.agent.check_access(session)
            found.park_scans(session)
            self.agent.run_scans(session)
            if self.source is not None:
                found.match_new(session, self.source)
            # Each job is chosen from the tiers as they are now, so clearing a tier's local
            # agent stops work there after the job that is running.
            while not self._stop.is_set():
                claimed = self.agent.next_job(session)
                if claimed is None:
                    break
                self.agent.run_claimed(session, *claimed)
                jobq.reconcile(session, idle_days)  # a finished copy may unblock a removal

    def watch_engines(self, session: Session) -> None:
        """Read the engines on this machine (`engines` in harbor.yml) at most once per
        engine interval, as the local agent (docs/host-agent.md, step 10)."""
        from modelharbor.agent import engines as engine_io
        from modelharbor.tiers.engines import EngineReport, record

        if not self.settings.engines:
            return
        interval = self.settings.agents.engine_interval_s
        now = time.monotonic()
        if self._engines_read is not None and now - self._engines_read < interval:
            return
        self._engines_read = now
        roots = {t.name: Path(t.root) for t in session.scalars(select(Tier))
                 if t.local_agent and t.root}
        reports = engine_io.read_all([e.model_dump() for e in self.settings.engines], roots)
        record(session, None, "local", [EngineReport.from_dict(r) for r in reports], interval)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # keep the loop alive; the next pass retries
                log.exception("job pass failed")
            self._wake.wait(self.settings.jobs.interval_s)
            self._wake.clear()

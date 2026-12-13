"""The local agent: runs transfer jobs and scans on the service's own machine.

It works a tier when the tier has it as its agent, or as the fallback while the tier's host
agent is not connected (docs/host-agent.md, "Each tier chooses its agent"). Every job goes
through the same claim, executor and apply steps as a host agent's, and scans through the
same scanner (agent/scan.py). Nothing else in the service reads or writes a tier folder.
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
from modelharbor.agent.scan import scan_tier
from modelharbor.agent.spec import ACCESS_INTERVAL_S, JobResult, JobSpec
from modelharbor.agent.transfer import Cancelled, TransferError, remove_staging
from modelharbor.catalog import found, limits
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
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
from modelharbor.tiers import access, dispatch, moves
from modelharbor.tiers import jobs as jobq

log = logging.getLogger("modelharbor.agent")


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
    return Path(tier.root).joinpath(*artifact.library_folder.split("/"))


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
            if access.read_only(tier, None) is not None:
                if executor.read_marker(Path(tier.root)) == tier.marker_id:
                    tier.marker_written = tier.marker_written or utcnow()
                    spec.markers[name] = tier.marker_id  # there already: only read it
                    continue
                return (f"the tier marker of {tier.name} is not written, and the local agent "
                        f"has {tier.name} read-only ({access.TIERS_PAGE}): write it with the "
                        "agent that writes the tier")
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
                # No write probe on a tier set read-only for the local agent (issue 32).
                result = check_access(root, probe_name(dispatch.LOCAL),
                                      access.read_only(tier, None) is not None)
            else:
                result = {"read": None, "read_why": "not checked: the folder is not there",
                          "write": None, "write_why": None}
            tier.local_access = {**result, "checked": now.isoformat()}
            ran.append(tier.name)
        session.commit()
        return ran

    # ------------------------------------------------------------ jobs
    def next_job(self, session: Session) -> tuple[TransferJob, JobSpec] | None:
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

    def run_claimed(self, session: Session, job: TransferJob, spec: JobSpec) -> TransferJob:
        """Run a job dispatch.claim gave the local agent and apply the result."""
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
            if not dispatch.local_can(tier, dispatch.WRITE, self.settings):
                continue  # kept until this agent may write the tier (read-only, a failed check)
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
        """Run the open scans dispatch gives this agent (the tier has it ticked and no host
        agent takes the scan): list each tier and record what no copy covers, with the same
        scanner a host agent runs. A scan waits while a job holds a folder on its tier. The
        tier's folder is expected here, so a missing one fails the scan."""
        while (scan := dispatch.claim_scan(session, self.settings, None)) is not None:
            tier = scan.tier
            root = Path(tier.root)
            try:
                readable = root.is_dir()
            except OSError:
                readable = False
            if not readable:
                scan.state = ScanState.failed.value
                scan.detail = limits.cut(
                    f"the folder of {tier.name} is not there: {tier.root}", Scan.detail)
                scan.finished = utcnow()
                session.commit()
                continue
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
            seen = scan_tier(root, found.covered_paths(session, scan.tier), check)
            check(now=True)
            scan.found, skipped = found.record(session, scan.tier, seen)
            scan.state, scan.detail = ScanState.done.value, skipped
        except Cancelled:
            return False
        except OSError as e:
            session.rollback()
            scan.state, scan.detail = ScanState.failed.value, limits.cut(str(e), Scan.detail)
        return True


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
            found.park_scans(session, self.settings)
            self.agent.run_scans(session)
            if self.source is not None:
                found.match_new(session, self.source)
                found.check_hashes(session, self.source)  # after an import's hash mismatch
                self.check_updates(session)
                self.apply_updates(session)
            # Each job is chosen from the tiers as they are now, so clearing a tier's local
            # agent stops work there after the job that is running.
            while not self._stop.is_set():
                claimed = self.agent.next_job(session)
                if claimed is None:
                    break
                self.agent.run_claimed(session, *claimed)
                jobq.reconcile(session, idle_days)  # a finished copy may unblock a removal

    def check_updates(self, session: Session) -> None:
        """The update check of the artifacts that are due (docs/tiering.md, "Updates").
        Metadata calls only; a failure is logged and leaves the rest of the pass alone."""
        from modelharbor.catalog import updates
        from modelharbor.tiers import automation as auto_settings

        if self.source is None:
            return
        try:
            updates.check_due(session, self.source, self.settings,
                              auto_settings.load(session), utcnow())
        except Exception:
            session.rollback()
            log.exception("update check failed")

    def apply_updates(self, session: Session) -> None:
        """Rule 11: apply or propose the updates the check found (tiers/apply_update.py).
        Metadata calls only; a failure is logged and leaves the rest of the pass alone."""
        from modelharbor.tiers import apply_update

        if self.source is None:
            return
        try:
            if apply_update.run(session, self.source):
                jobq.reconcile(session, self.settings.policy.idle_days)
        except Exception:
            session.rollback()
            log.exception("applying updates failed")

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

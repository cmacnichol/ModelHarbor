"""The local agent: runs transfer jobs and scans on the service's own machine.

It works a tier when the tier has it as its agent, or as the fallback while the tier's host
agent is not connected (docs/host-agent.md, "Each tier chooses its agent"). Every job goes
through the same claim, executor and apply steps as a host agent's, and scans through the
same scanner (agent/scan.py). Nothing else in the service reads or writes a tier folder.
"""

from __future__ import annotations

import datetime as dt
import logging
import shutil
import threading
import time
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor import modelknots
from modelharbor.agent import executor, views
from modelharbor.agent.fetch import Fetch, hf_fetcher
from modelharbor.agent.scan import scan_tier
from modelharbor.agent.spec import (
    ACCESS_INTERVAL_S,
    REACH_RECHECK_S,
    VIEWS,
    JobResult,
    JobSpec,
)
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
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import new_session
from modelharbor.sources.base import Source, SourceRateLimited
from modelharbor.tiers import access, dispatch, moves, roots
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import views as wanted_views

log = logging.getLogger("modelharbor.agent")

# After the source answers 429: how long the worker leaves it alone when it names no delay,
# and the longest delay it honours (issue 155).
RATE_LIMIT_REST_S = 300.0
RATE_LIMIT_MAX_REST_S = 3600.0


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


def copy_dir(tier: Tier, artifact: Artifact, settings: Settings | None = None) -> Path:
    """Where an artifact lives on a tier, as a path on the service's own machine."""
    folder = roots.local_folder(tier, settings)
    if folder is None:
        raise ValueError(f"the local agent {roots.no_root_text(tier)}")
    return folder.joinpath(*artifact.library_folder.split("/"))


class LocalAgent:
    """The agent built into the service. It opens each tier's model folder on this machine
    (its root from `local_roots` in harbor.yml, or the one kept at the upgrade, joined with
    the tier's folder) and works only on the tiers dispatch.local_may allows."""

    def __init__(self, fetch: Fetch | None = None,
                 staging_dir: str = ".modelharbor-staging",
                 settings: Settings | None = None,
                 access_s: float = ACCESS_INTERVAL_S,
                 reach_s: float = REACH_RECHECK_S):
        self.fetch = fetch
        self.staging_dir = staging_dir
        self.settings = settings or Settings()
        self.access_s = access_s  # how often the read and write checks run
        self.reach_s = reach_s    # how often a tier not reached is checked again
        self.stop = threading.Event()
        self._views_last: float | None = None   # the last pass over the views (issue 268)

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
        the model folder. Returns why the job must wait otherwise. The tier's root must be
        there; its folder is made under it only for a tier with no verified copy."""
        for name, expected in list(spec.markers.items()):
            if expected is not None:
                continue
            tier = session.scalar(select(Tier).where(Tier.name == name))
            if tier is None:
                continue
            root = roots.local_folder(tier, self.settings)
            base = roots.local_root(tier, self.settings)
            if root is None or base is None:
                return f"the local agent {roots.no_root_text(tier)}"
            if access.read_only(tier, None) is not None:
                if executor.read_marker(root) == tier.marker_id:
                    tier.marker_written = tier.marker_written or utcnow()
                    spec.markers[name] = tier.marker_id  # there already: only read it
                    continue
                return (f"the tier marker of {tier.name} is not written, and the local agent "
                        f"has {tier.name} read-only ({access.TIERS_PAGE}): write it with the "
                        "agent that writes the tier")
            verified = session.scalars(select(Copy).where(
                Copy.tier_id == tier.id, Copy.state == CopyState.verified)).all()
            try:
                if not root.is_dir():
                    if verified or not Path(base).is_dir():
                        continue  # the executor reports the missing folder
                    root.mkdir(parents=True)  # a new, empty tier: its folder under the root
            except OSError:
                continue
            on_disk = executor.read_marker(root)
            if on_disk is not None:
                if on_disk != tier.marker_id:
                    return (f"the folder of {tier.name} ({root}) holds another tier's marker; "
                            "check its root in local_roots")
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
    def check_access(self, session: Session, force: bool = False,
                     names: list[str] | None = None) -> list[str]:
        """The read and write checks of each tier this agent works (as its agent or as the
        fallback; only `names` when given), the same as a host agent's: when a tier first
        has it, then every `access_s`, and every `reach_s` while it is not reached. A tier
        with a job of this agent's claimed is skipped until the job ends. Results go to
        `Tier.local_access`, with whether the tier is reached (its folder there, and its
        marker once written) and why not. Returns the tiers checked."""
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
            root = roots.local_folder(tier, self.settings)
            if tier.id in busy or (names is not None and tier.name not in names):
                continue
            if root is None:
                # No root on this machine: no file work, and the pages say why.
                if (tier.local_access or {}).get("read_why") != self._no_root(tier):
                    tier.local_access = {"read": None, "read_why": self._no_root(tier),
                                         "write": None, "write_why": None,
                                         "checked": now.isoformat()}
                continue
            last = (tier.local_access or {}).get("checked")
            if not force and last is not None:
                try:
                    age = (now - dt.datetime.fromisoformat(last)).total_seconds()
                except (TypeError, ValueError):
                    age = None
                # Between the scheduled checks, the folder and marker are looked at every
                # `reach_s` (no file written), so a share that goes or comes back is seen
                # soon; the checks run again only when that changed.
                if age is not None and (age < self.reach_s or (
                        age < self.access_s and self._unchanged(tier, root))):
                    continue
            try:
                present = root.is_dir()
            except OSError:
                present = False
            if present:
                # No write probe on a tier set read-only for the local agent (issue 32).
                result = check_access(root, probe_name(dispatch.LOCAL),
                                      access.read_only(tier, None) is not None)
                result["reached"], result["why"] = self._reach(tier, root, result)
                result["storage"] = executor.read_storage(root)
            else:
                result = {"read": None, "read_why": "not checked: the folder is not there",
                          "write": None, "write_why": None, "reached": False,
                          "why": f"the folder of {tier.name} is not there: {root}"}
            tier.local_access = {**result, "checked": now.isoformat()}
            ran.append(tier.name)
        session.commit()
        return ran

    def check_space(self, session: Session) -> None:
        """Let a job that waits for room on a tier this agent works run as soon as the tier
        has it. A host agent's tier reports do the same for its tiers."""
        def free(tier: Tier) -> int | None:
            root = roots.local_folder(tier, self.settings)
            try:
                return shutil.disk_usage(root).free if root is not None else None
            except OSError:
                return None
        dispatch.space_seen(session, self.settings, None, free)
        session.commit()

    @staticmethod
    def _reach(tier: Tier, root: Path, result: dict) -> tuple[bool, str | None]:
        """Whether the local agent reaches a tier whose model folder is there: it can read
        it and, once the tier's marker was written, the marker is there and is this tier's.
        A tier whose marker is not written yet is reached: the local agent writes it before
        its first job there (prepare_markers)."""
        if result.get("read") is False:
            return False, f"cannot read the tier root: {result.get('read_why')}"
        if tier.marker_written is None:
            return True, None
        try:
            executor.check_marker(root, tier.name, tier.marker_id)
        except executor.Released as e:
            return False, str(e)
        return True, None

    @staticmethod
    def _unchanged(tier: Tier, root: Path) -> bool:
        """The folder, read access and marker agree with the last check."""
        from modelharbor.agent.runner import read_root

        info = tier.local_access or {}
        try:
            present = root.is_dir()
        except OSError:
            present = False
        if not present:
            return info.get("read") is None and info.get("reached") is False
        if info.get("read") is None:
            return False  # it was not there and is now
        try:
            read_root(root)
        except OSError:
            return info.get("read") is False
        if info.get("read") is False:
            return False
        was = info.get("reached") is not False
        if tier.marker_written is None:
            return was
        return was == (executor.read_marker(root) == tier.marker_id)

    @staticmethod
    def _no_root(tier: Tier) -> str:
        return f"not checked: the local agent {roots.no_root_text(tier)}"

    def model_folders(self, session: Session, names: list[str]) -> dict[str, Path]:
        """The model folder of each named tier on this machine, where it has a root."""
        out = {}
        for t in session.scalars(select(Tier).where(Tier.name.in_(names))):
            folder = roots.local_folder(t, self.settings)
            if folder is not None:
                out[t.name] = folder
        return out

    # ------------------------------------------------------------ jobs
    def next_job(self, session: Session) -> tuple[TransferJob, JobSpec] | None:
        return dispatch.claim(session, self.settings, None)

    def _in_use(self, session: Session, spec: JobSpec, folders: dict[str, Path]):
        """A fresh engine read before a removal or serving replacement (step 10)."""
        if not self.settings.engines and not spec.guard_serving:
            return None

        def check(_folder: Path) -> bool:
            from modelharbor.agent import engines as engine_io

            engines = [e.model_dump() for e in self.settings.engines]

            def read() -> list[dict]:
                return engine_io.read_all(engines, folders, counters=False)

            def ask(reports: list[dict], released: list[str]) -> tuple[str | None, list[str]]:
                session.commit()  # read the latest reports after a long transfer
                return dispatch.go_ahead(session, session.get_one(TransferJob, spec.job),
                                         spec.claim, reports, released)

            if not spec.guard_serving:
                reports = read()
            else:
                reason, reports = engine_io.clear_to_change(read, ask, engines,
                                                              spec.by_user)
                if reason:
                    raise executor.Released(reason)
            return engine_io.loaded_under(reports, spec.dest.tier, spec.dest.dir,
                                          spec.alias)
        return check

    def run_claimed(self, session: Session, job: TransferJob, spec: JobSpec) -> TransferJob:
        """Run a job dispatch.claim gave the local agent and apply the result."""
        wait = self.prepare_markers(session, spec)
        if wait is not None:
            result = JobResult("released", wait)
        else:
            folders = self.model_folders(session, spec.tiers)
            result = executor.run(spec, folders, LocalReport(session, job), self.fetch,
                                  in_use=self._in_use(session, spec, folders), stop=self.stop)
            session.refresh(job)
        if result.status == "failed":
            log.warning("job %s failed: %s", job.id, result.reason)
        dispatch.apply(session, job, spec.claim, result, self.settings)
        if result.status in ("released", "failed"):
            # A folder or marker that went away shows on the Tiers and Agents pages now,
            # not at the next scheduled check (issue 117).
            self.check_access(session, force=True, names=spec.tiers)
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
            root = roots.local_folder(tier, self.settings)
            if root is None:
                continue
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

    # ---------------------------------------------------------------- views
    def tend_views(self, session: Session, force: bool = False) -> None:
        """What a host agent does for the views of the tier it writes (runner.tend_views),
        when the local agent is the one that writes the serving tier."""
        tier = session.scalar(select(Tier).where(Tier.role == TierRole.serving))
        root = roots.local_folder(tier, self.settings) if tier is not None else None
        if tier is None or root is None:
            return
        who, _ = dispatch.tier_runner(tier, dispatch.WRITE, VIEWS, self.settings)
        if who is None or not who.local:
            return
        try:
            executor.check_marker(root, tier.name,
                                  tier.marker_id if tier.marker_written else None)
            force = views.hide_broken(root) or force
        except (executor.Released, TransferError, OSError) as e:
            log.debug("views on %s not checked: %s", tier.name, e)   # the Tiers page says why
            return
        started = time.monotonic()
        due = (force or self._views_last is None
               or started - self._views_last >= views.EVERY_S)
        claimed = wanted_views.claim(session, self.settings, None, due)
        if claimed is None:
            if due:
                self._views_last = None   # a job has the tier: due again at the next pass
            return
        done = views.run_pass(root, claimed, started, self.stop)
        if wanted_views.report(session, claimed["claim"], done.made, done.problems):
            self._views_last = started

    # ----------------------------------------------------------------- scan
    def run_scans(self, session: Session) -> None:
        """Run the open scans dispatch gives this agent (the tier has it ticked and no host
        agent takes the scan): list each tier and record what no copy covers, with the same
        scanner a host agent runs. A scan waits while a job holds a folder on its tier. The
        tier's folder is expected here, so a missing one fails the scan."""
        while (scan := dispatch.claim_scan(session, self.settings, None)) is not None:
            tier = scan.tier
            root = roots.local_folder(tier, self.settings)
            try:
                readable = root is not None and root.is_dir()
            except OSError:
                readable = False
            if root is None or not readable:
                scan.state = ScanState.failed.value
                scan.detail = limits.cut(
                    f"the local agent {roots.no_root_text(tier)}" if root is None else
                    f"the folder of {tier.name} is not there: {root}", Scan.detail)
                scan.finished = utcnow()
                session.commit()
                if root is not None:
                    self.check_access(session, force=True, names=[tier.name])  # issue 117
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
        self.tests = modelknots.Tests(settings)
        self.last_pass: object | None = None  # the local agent's heartbeat
        self._engines_read: float | None = None
        self._source_rest_until: float | None = None  # monotonic; see source_resting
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
            self.tests.leave_out(session)  # before the rules read how much a model is used
            jobq.reconcile(session, idle_days)
            self.agent.sweep(session)
            self.agent.check_access(session)
            self.agent.check_space(session)
            self.agent.tend_views(session)
            found.park_scans(session, self.settings)
            self.agent.run_scans(session)
            if self.source is not None:
                if not self.source_resting():
                    self.match_found(session)
                if not self.source_resting():
                    self.check_updates(session)
                self.apply_updates(session)
            # Each job is chosen from the tiers as they are now, so clearing a tier's local
            # agent stops work there after the job that is running.
            while not self._stop.is_set():
                claimed = self.agent.next_job(session)
                if claimed is None:
                    break
                self.agent.run_claimed(session, *claimed)
                self.agent.tend_views(session, force=True)
                jobq.reconcile(session, idle_days)  # a finished copy may unblock a removal

    def source_resting(self) -> bool:
        """Whether the source rate-limited a read of this worker's and its delay has not
        passed: until then the pass leaves the source alone."""
        return self._source_rest_until is not None and time.monotonic() < self._source_rest_until

    def match_found(self, session: Session) -> None:
        """Match a bounded number of new found models, then look for the commits of the
        hashes failed imports kept. Metadata calls only. At the source's first 429 both stop
        for this pass, without waiting it out, and the source is left alone for the delay it
        asked for (RATE_LIMIT_REST_S when it named none); the rest of the pass goes on
        (issue 155)."""
        if self.source is None:
            return
        try:
            found.match_new(session, self.source, self.settings.jobs.match_per_pass)
            found.check_hashes(session, self.source)  # after an import's hash mismatch
        except SourceRateLimited as e:
            session.rollback()
            self._rest_source(e)

    def _rest_source(self, e: SourceRateLimited) -> None:
        """Leave the source alone for the delay a 429 asked for (RATE_LIMIT_REST_S when it
        named none, at most RATE_LIMIT_MAX_REST_S); a later 429 extends the rest."""
        wait = min(RATE_LIMIT_REST_S if e.retry_after is None else e.retry_after,
                   RATE_LIMIT_MAX_REST_S)
        until = time.monotonic() + wait
        self._source_rest_until = max(until, self._source_rest_until or until)
        log.warning("the source is rate limiting reads; reads of it resume in %g seconds "
                    "(%s)", wait, e)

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
        except SourceRateLimited as e:   # the artifacts checked before it are committed
            self._rest_source(e)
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
            if apply_update.run(session, self.source, read_source=not self.source_resting()):
                jobq.reconcile(session, self.settings.policy.idle_days)
        except SourceRateLimited as e:   # what was applied before it is committed
            session.rollback()
            self._rest_source(e)
            jobq.reconcile(session, self.settings.policy.idle_days)
        except Exception:
            session.rollback()
            log.exception("applying updates failed")

    def watch_engines(self, session: Session, http: httpx.Client | None = None) -> None:
        """Read the engines on this machine (`engines` in harbor.yml) at most once per
        engine interval, as the local agent (docs/host-agent.md, step 10)."""
        from modelharbor.agent import engines as engine_io
        from modelharbor.tiers import refresh
        from modelharbor.tiers.engines import EngineReport, forget, listed, record

        # An engine no longer in harbor.yml is not watched any more (issue 178).
        configured = [e.model_dump() for e in self.settings.engines]
        if forget(session, None, listed(configured)):
            session.commit()
        if not self.settings.engines:
            return
        interval = self.settings.agents.engine_interval_s
        now = time.monotonic()
        if self._engines_read is not None and now - self._engines_read < interval:
            return
        self._engines_read = now
        folders = {t.name: f for t in session.scalars(select(Tier)) if t.local_agent
                   and (f := roots.local_folder(t, self.settings)) is not None}
        reports = engine_io.read_all(configured, folders, http)
        record(session, None, "local", [EngineReport.from_dict(r) for r in reports], interval)
        for config in configured:
            if config["type"] != "omlx":
                continue
            engine = engine_io.Engine.from_dict(config)
            if task := refresh.claim(session, None, engine.name, engine.url):
                ok = engine_io.refresh_omlx(engine, immediate=task.immediate, http=http)
                refresh.finish(session, None, task.claim, task.change, ok)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # keep the loop alive; the next pass retries
                log.exception("job pass failed")
            self._wake.wait(self.settings.jobs.interval_s)
            self._wake.clear()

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
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from modelharbor import modelknots, release
from modelharbor.agent import executor, read_speed, views
from modelharbor.agent.fetch import Fetch, hf_fetcher
from modelharbor.agent.probes import Probes
from modelharbor.agent.scan import scan_tier
from modelharbor.agent.spec import (
    ACCESS_INTERVAL_S,
    REACH_RECHECK_S,
    VIEWS,
    JobResult,
    JobSpec,
)
from modelharbor.agent.transfer import Cancelled, TransferError, remove_staging
from modelharbor.catalog import context_length, found, limits, on_demand
from modelharbor.catalog.models import (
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
NOT_RECORDED = ("that the job is about to change files could not be saved, so it changed none "
                "and runs again")


class LocalReport:
    """Progress of a job the local agent runs, saved to the job row. Cancel is seen by
    reading the job's state back between chunks. A save that fails, as while another
    connection holds the database's write lock, does not end the job: the next one saves what
    it held (issue 312)."""

    def __init__(self, session: Session, job: TransferJob):
        self.session, self.job, self.claim = session, job.id, job.claim_id or ""
        self.total, self.done, self.step = job.bytes_total, job.bytes_done, job.detail
        self.last = time.monotonic()
        self.confirmed = False

    def _save(self) -> None:
        saved = False
        try:
            # Only while it runs: what a cancel wrote on the row stays.
            saved = self.session.execute(
                update(TransferJob)
                .where(TransferJob.id == self.job, TransferJob.claim_id == self.claim,
                       TransferJob.state == JobState.running)
                .values(bytes_done=self.done, detail=limits.cut(self.step, TransferJob.detail))
                .execution_options(synchronize_session=False)).rowcount == 1
            self.session.commit()
        except SQLAlchemyError as e:
            saved = False
            self.session.rollback()
            log.warning("job %s: its progress could not be saved, and it goes on: %s",
                        self.job, e)
        self.last = time.monotonic()
        if not saved:
            self._look()

    def _look(self) -> None:
        """Raise Cancelled when the user cancelled the job, Lost when its claim has ended.
        When the state cannot be read either, the job goes on and the next save looks."""
        try:
            row = self.session.execute(select(TransferJob.state, TransferJob.claim_id).where(
                TransferJob.id == self.job)).first()
        except SQLAlchemyError as e:
            log.warning("job %s: its state could not be read: %s", self.job, e)
            return
        finally:
            self.session.rollback()   # nothing is pending: this only ends the read
        if row is None or row.claim_id != self.claim:
            raise executor.Lost
        if row.state in (JobState.cancelling, JobState.cancelled):
            raise Cancelled
        if row.state != JobState.running:
            raise executor.Lost

    def progress(self, n: int) -> None:
        self.done = min(self.done + n, self.total or n)
        if time.monotonic() - self.last >= 1:
            self._save()

    def status(self, text: str) -> None:
        self.step = text
        self._save()

    def checkpoint(self) -> None:
        self._save()

    def confirm(self) -> bool:
        """Record that the job is about to change files, before the first one, on every tier:
        a service that stops from here on cannot tell what is left of them. Not saved: the
        job changes nothing and runs again later."""
        if self.confirmed:
            return True
        try:
            self.session.expire_all()
            job = self.session.get(TransferJob, self.job)
            self.confirmed = job is not None and dispatch.begin_changes(
                self.session, job, self.claim)
        except SQLAlchemyError as e:
            self.session.rollback()
            log.warning("job %s: could not record that it changes files: %s", self.job, e)
            raise executor.Released(NOT_RECORDED) from e
        if not self.confirmed:
            self._look()
        return self.confirmed


def copy_dir(tier: Tier, artifact: Artifact, settings: Settings | None = None) -> Path:
    """Where an artifact lives on a tier, as a path on the service's own machine."""
    folder = roots.local_folder(tier, settings)
    if folder is None:
        raise ValueError(f"the local agent {roots.no_root_text(tier)}")
    return folder.joinpath(*artifact.library_folder.split("/"))


@dataclass(frozen=True)
class _Tier:
    """What a look needs of a tier, read before it: the look runs on a thread of its own,
    which may never end, and uses no session."""

    id: int
    name: str
    folder: str | None
    local_root: str | None
    root: Path
    marker: str | None    # the id its marker must have; None before it was written
    read_only: bool
    last: dict


def _said(info: dict) -> tuple:
    """What a look compares: whether the tier can be read and is reached, or why not."""
    down = info.get("reached") is False
    return info.get("read"), down, info.get("why") if down else None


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
        # The claim this agent runs now, and the result of the last job while it is not saved.
        # Both are in this process only. The lock is held from taking a claim until it is
        # noted here, and while claims nothing runs are ended, so the one is never taken for
        # the other, whatever thread asks (issue 312).
        self._claims = threading.RLock()
        self._running: str | None = None
        self._unsaved: tuple[JobSpec, JobResult] | None = None
        # The tiers that job or scan is on: only looked at until it ends (issue 311).
        self._busy: frozenset[str] = frozenset()
        self._owed: set[str] = set()   # tiers whose full check waits for that
        self.probe_timeout_s = 10.0
        self._probes = Probes()
        self._checks = threading.Lock()   # one round of looks at a time
        # Read speed (issue 366): why a tier has none, and when to try again.
        self._speed_why: dict[str, str] = {}
        self._speed_next: dict[str, float] = {}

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
            read_only = access.read_only(tier, None) is not None
            session.commit()   # no lock is held while the folder is read: it may not answer
            if read_only:
                if executor.read_marker(root) == tier.marker_id:
                    tier.marker_written = tier.marker_written or utcnow()
                    session.commit()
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
            session.commit()
            spec.markers[name] = tier.marker_id
        return None

    # ------------------------------------------------------------ access checks
    def check_access(self, session: Session, force: bool = False,
                     names: list[str] | None = None, look: bool = False) -> list[str]:
        """The read and write checks of each tier this agent works (as its agent or as the
        fallback; only `names` when given), the same as a host agent's: when a tier first
        has it, then every `access_s`. Between them the folder and marker are looked at every
        `reach_s`, or now with `look`, and the checks run again only when that changed. A tier
        with this agent's job or scan on it is only looked at: a share that stops answering
        hangs that as well, so nothing else would say so. Its full check waits until the work
        ends. All looks share one deadline, and a tier that misses it is not reached
        (runner.observe, probes.Probes). Results go to `Tier.local_access`, with whether the
        tier is reached (its folder there, and its marker once written) and why not. Returns
        the tiers whose result was saved."""
        with self._checks:
            now = utcnow()
            tiers: dict[str, tuple[_Tier, bool]] = {}
            for tier in session.scalars(select(Tier).where(Tier.local_agent.is_(True))):
                if names is not None and tier.name not in names:
                    continue
                root = roots.local_folder(tier, self.settings)
                last = tier.local_access or {}
                if root is None:
                    # No root on this machine: no file work, and the pages say why.
                    if last.get("read_why") != self._no_root(tier):
                        tier.local_access = {"read": None, "read_why": self._no_root(tier),
                                             "write": None, "write_why": None,
                                             "checked": now.isoformat()}
                    continue
                age = self._age(last, now)
                due = force or age is None or age >= self.access_s or tier.name in self._owed
                if not (due or look or age is None or age >= self.reach_s):
                    continue
                if due and tier.name in self._busy:
                    self._owed.add(tier.name)
                    due = False
                tiers[tier.name] = _Tier(
                    tier.id, tier.name, tier.folder, tier.local_root, root,
                    tier.marker_id if tier.marker_written else None,
                    access.read_only(tier, None) is not None, last), due
            session.commit()   # nothing is held open while the folders are read
            seen = self._probes.run({name: partial(self._look, tier, due)
                                     for name, (tier, due) in tiers.items()},
                                    self.probe_timeout_s)
            ran = []
            for name, (tier, due) in tiers.items():
                if isinstance(seen[name], OSError):
                    # Held back like a failed read, so no new job hangs on it too.
                    why = str(seen[name])
                    info, whole = {"read": False, "read_why": why,
                                   "write": tier.last.get("write"),
                                   "write_why": tier.last.get("write_why"),
                                   "reached": False, "why": why}, True
                else:
                    info, whole = seen[name]
                changed = _said(info) != _said(tier.last)
                if due or changed:
                    if whole and name not in self._busy:
                        self._owed.discard(name)
                    else:
                        self._owed.add(name)
                if changed or (due and whole):
                    self._keep(session, tier, {**info, "checked": now.isoformat()})
                    ran.append(name)
            return ran

    @staticmethod
    def _age(info: dict, now: dt.datetime) -> float | None:
        """Seconds since a tier was last checked, or None when it was not."""
        try:
            return (now - dt.datetime.fromisoformat(info["checked"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _keep(session: Session, tier: _Tier, info: dict) -> None:
        """Save what was seen of a tier, unless the user changed where it is meanwhile."""
        session.execute(
            update(Tier)
            .where(Tier.id == tier.id, Tier.local_agent.is_(True),
                   Tier.folder.is_not_distinct_from(tier.folder),
                   Tier.local_root.is_not_distinct_from(tier.local_root))
            .values(local_access=info).execution_options(synchronize_session="fetch"))
        session.commit()

    def _look(self, tier: _Tier, due: bool, deadline: float) -> tuple[dict, bool]:
        """One tier's folder, on a thread of its own: what `Tier.local_access` holds of it,
        and whether everything there was to check was checked."""
        from modelharbor.agent import runner

        try:
            present = tier.root.is_dir()
        except OSError:
            present = False
        if not present:
            return {"read": None, "read_why": "not checked: the folder is not there",
                    "write": None, "write_why": None, "reached": False,
                    "why": f"the folder of {tier.name} is not there: {tier.root}"}, True
        info: dict = {"read": None, "read_why": None, "write": tier.last.get("write"),
                      "write_why": tier.last.get("write_why")}
        whole = False

        def held() -> bool:
            return tier.name in self._busy

        def changed(seen: dict) -> bool:
            seen["reached"], seen["why"] = self._reach(tier, seen)
            return _said(seen) != _said(tier.last)

        def full() -> dict:
            nonlocal whole
            # No write probe on a tier set read-only for the local agent (issue 32).
            out = runner.check_access(tier.root, runner.probe_name(dispatch.LOCAL),
                                      tier.read_only, deadline=deadline, held=held)
            whole = "write" in out
            return out

        runner.observe(tier.root, info, due, held, changed, full, deadline)
        info["reached"], info["why"] = self._reach(tier, info)
        info["storage"] = executor.read_storage(tier.root)
        info.update(read_speed.known(tier.root, dispatch.LOCAL) or read_speed.none(
            "not measured: read-only for this agent" if tier.read_only
            else self._speed_why.get(tier.name, read_speed.NOT_YET)))
        return info, whole

    @staticmethod
    def _reach(tier: _Tier, result: dict) -> tuple[bool, str | None]:
        """Whether the local agent reaches a tier whose model folder is there: it can read
        it and, once the tier's marker was written, the marker is there and is this tier's.
        A tier whose marker is not written yet is reached: the local agent writes it before
        its first job there (prepare_markers)."""
        if result.get("read") is False:
            return False, f"cannot read the tier root: {result.get('read_why')}"
        try:
            executor.check_marker(tier.root, tier.name, tier.marker)
        except executor.Released as e:
            return False, str(e)
        return True, None

    def check_space(self, session: Session) -> None:
        """Let a job that waits for room on a tier this agent works run as soon as the tier
        has it. A host agent's tier reports do the same for its tiers."""
        wanted: dict[str, Path] = {}

        def note(tier: Tier) -> None:
            root = roots.local_folder(tier, self.settings)
            if root is not None and (tier.local_access or {}).get("reached") is not False:
                wanted[tier.name] = root

        def free(root: Path, _deadline: float) -> int:
            return shutil.disk_usage(root).free

        dispatch.space_seen(session, self.settings, None, note)
        session.commit()
        if not wanted:
            return
        with self._checks:
            seen = self._probes.run({n: partial(free, root) for n, root in wanted.items()},
                                    self.probe_timeout_s)

        def room(tier: Tier) -> int | None:
            found = seen.get(tier.name)
            return found if isinstance(found, int) else None
        dispatch.space_seen(session, self.settings, None, room)
        session.commit()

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
    @property
    def unsaved(self) -> bool:
        """Whether the result of its last job is not saved yet: it starts nothing new."""
        return self._unsaved is not None

    def next_job(self, session: Session) -> tuple[TransferJob, JobSpec] | None:
        with self._claims:
            claimed = dispatch.claim(session, self.settings, None)
            if claimed is not None:
                self._began(claimed[1].claim, claimed[1].tiers)
        return claimed

    def _began(self, claim: str | None, tiers: list[str]) -> None:
        self._running, self._busy = claim, frozenset(tiers)

    def _ended(self) -> None:
        self._running, self._busy = None, frozenset()

    def settle(self, session: Session) -> bool:
        """Before any new work: save the result the last pass could not, then end the jobs
        and scans that are claimed here and that this agent does not run, by the rules of a
        restart (jobs.fail_interrupted). False while the database refuses either."""
        with self._claims:
            if not self._save_result(session):
                return False
            session.expire_all()
            try:
                jobq.fail_interrupted(session, self.staging_dir,
                                      running={self._running} if self._running else set())
            except SQLAlchemyError as e:
                session.rollback()
                log.warning("lost jobs and scans could not be ended yet: %s", e)
                return False
        return True

    def _save_result(self, session: Session) -> bool:
        """Apply the result kept in this process, if there is one. False when the database
        refused it: it is kept, and nobody has to work the files again."""
        if self._unsaved is None:
            return True
        spec, result = self._unsaved
        session.rollback()     # nothing of the job itself, or of an earlier try, is pending
        session.expire_all()   # its progress was saved past the session's objects
        try:
            job = session.get(TransferJob, spec.job)
            if job is None:
                raise dispatch.Stale(f"job {spec.job} is gone")
            dispatch.apply(session, job, spec.claim, result, self.settings)
        except dispatch.Stale as e:   # ended meanwhile, by whoever ended it
            session.rollback()
            log.warning("job %s: its result (%s) is dropped: %s", spec.job, result.status, e)
        except SQLAlchemyError as e:
            session.rollback()
            log.warning("job %s: its result (%s) could not be saved and is saved later: %s",
                        spec.job, result.status, e)
            return False
        except Exception:
            self._unsaved = None   # no later try can do better: the next pass ends the claim
            raise
        self._unsaved = None
        return True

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
                try:
                    session.commit()
                    session.expire_all()  # read the latest reports after a long transfer
                    return dispatch.go_ahead(session, session.get_one(TransferJob, spec.job),
                                             spec.claim, reports, released)
                except SQLAlchemyError as e:
                    session.rollback()
                    log.warning("job %s: could not record that it changes files: %s",
                                spec.job, e)
                    raise executor.Released(NOT_RECORDED) from e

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
        """Run a job dispatch.claim gave the local agent and apply the result. A result that
        cannot be saved is kept, and `settle` saves it at a later pass."""
        try:
            result = self._run(session, job, spec)
            with self._claims:
                self._unsaved = spec, result
                self._ended()
                saved = self._save_result(session)
        finally:
            self._ended()
        if result.status == "failed":
            log.warning("job %s failed: %s", spec.job, result.reason)
        if saved and result.status in ("released", "failed"):
            # A folder or marker that went away shows on the Tiers and Agents pages now,
            # not at the next scheduled check (issue 117).
            self.check_access(session, force=True, names=spec.tiers)
        return job

    def _run(self, session: Session, job: TransferJob, spec: JobSpec) -> JobResult:
        try:
            wait = self.prepare_markers(session, spec)
            folders = self.model_folders(session, spec.tiers)
            session.commit()   # nothing is held open while the folders are read
        except SQLAlchemyError as e:
            session.rollback()
            log.warning("job %s was not started: %s", spec.job, e)
            return JobResult("released", "the database refused a save before the job started")
        if wait is not None:
            return JobResult("released", wait)
        return executor.run(spec, folders, LocalReport(session, job), self.fetch,
                            in_use=self._in_use(session, spec, folders), stop=self.stop)

    def sweep(self, session: Session) -> None:
        """Delete the staging folders on the cleanup list of tiers this agent works, and
        clear copy records left transferring with no open job behind them. Runs between
        jobs, after `settle`."""
        for row in session.scalars(select(StagingCleanup)).all():
            tier = row.tier
            if not dispatch.local_can(tier, dispatch.WRITE, self.settings):
                continue  # kept until this agent may write the tier (read-only, a failed check)
            root = roots.local_folder(tier, self.settings)
            if root is None:
                continue
            session.commit()   # nothing is held open while the folder is deleted
            try:
                if root.is_dir():
                    remove_staging(executor.inside(root, row.folder))
            except (TransferError, OSError) as e:
                log.warning("staging %s on %s not deleted: %s", row.folder, tier.name, e)
                continue
            session.delete(row)
            session.commit()
        # Nothing is under way for these, so they are no copies. One statement, since a
        # request may start a job at any moment.
        session.execute(
            delete(Copy).where(
                Copy.state == CopyState.transferring,
                ~select(TransferJob.id).where(
                    TransferJob.artifact_id == Copy.artifact_id,
                    TransferJob.tier_id == Copy.tier_id,
                    TransferJob.state.in_(OPEN_JOB_STATES)).exists())
            .execution_options(synchronize_session="fetch"))
        session.commit()

    # ---------------------------------------------------------------- read speed
    def measure_speed(self, session: Session) -> None:
        """What a host agent does with nothing else to do (runner.measure_speed), for the
        tiers this agent works: measure one drive that has no figure."""
        now = time.monotonic()
        for tier in session.scalars(select(Tier).where(Tier.local_agent.is_(True))).all():
            info = tier.local_access or {}
            root = roots.local_folder(tier, self.settings)
            if (root is None or not info.get("reached") or info.get("read_speed")
                    or tier.marker_written is None or now < self._speed_next.get(tier.name, 0.0)
                    or not dispatch.local_can(tier, dispatch.WRITE, self.settings)):
                continue
            name = tier.name
            why, wait_s = self._try_speed(session, tier, root)
            self._speed_next[name] = time.monotonic() + wait_s
            if why is None or why != self._speed_why.get(name):
                self._speed_why[name] = why or read_speed.NOT_YET
                self.check_access(session, force=True, names=[name])   # keep it on the tier
            return

    def _try_speed(self, session: Session, tier: Tier,
                   root: Path) -> tuple[str | None, float]:
        """Why there is no figure (None: there is one now), and how long until the next try."""
        from modelharbor.agent import engines as engine_io

        engines = [e.model_dump() for e in self.settings.engines]
        folders = self.model_folders(session, [tier.name])

        def hold() -> str | None:
            if self.stop.is_set():
                return "the service is stopping"
            why = dispatch.read_test_hold(session, self.settings, tier, None)
            session.commit()   # nothing is held open while the drive is read
            return why or read_speed.engines_hold(
                engine_io.read_all(engines, folders, counters=False))

        try:
            if why := read_speed.cannot(root):
                raise read_speed.NotMeasured(why)
            read_speed.clear(root, dispatch.LOCAL)
            if why := read_speed.no_room(root, tier.high_water):
                raise read_speed.NotMeasured(why)
            read_speed.measure(root, dispatch.LOCAL, hold)
            return None, read_speed.RETRY_FAILED_S
        except read_speed.Held as e:
            return f"not measured yet: {e}", read_speed.RETRY_HELD_S
        except read_speed.NotMeasured as e:
            return f"not measured: {e}", read_speed.RETRY_FAILED_S
        except Exception as e:   # whatever it was, the next try is not at the next pass
            session.rollback()
            log.warning("the read speed of a tier was not measured", exc_info=True)
            why = (e.strerror if isinstance(e, OSError) else None) or type(e).__name__
            return f"not measured: {why}", read_speed.RETRY_FAILED_S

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
        session.commit()   # nothing is held open while the folder is read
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
    def run_scans(self, session: Session) -> int:
        """Run the open scans dispatch gives this agent (the tier has it ticked and no host
        agent takes the scan): list each tier and record what no copy covers, with the same
        scanner a host agent runs. A scan waits while a job holds a folder on its tier. The
        tier's folder is expected here, so a missing one fails the scan. A scan whose end
        cannot be saved recorded nothing, and `settle` ends it at the next pass. Returns how
        many it ran."""
        ran = 0
        while (scan := self._next_scan(session)) is not None:
            scan_id = scan.id
            try:
                self._run_scan(session, scan)
            except SQLAlchemyError as e:
                session.rollback()
                log.warning("scan %s: its end could not be saved, so nothing was recorded: %s",
                            scan_id, e)
            finally:
                self._ended()
            ran += 1
        return ran

    def _next_scan(self, session: Session) -> Scan | None:
        with self._claims:
            scan = dispatch.claim_scan(session, self.settings, None)
            if scan is not None:
                self._began(scan.claim_id, [scan.tier.name])
        return scan

    def _run_scan(self, session: Session, scan: Scan) -> None:
        tier = scan.tier
        root = roots.local_folder(tier, self.settings)
        session.commit()   # nothing is held open while the folder is read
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
            self._ended()
            if root is not None:
                self.check_access(session, force=True, names=[tier.name])  # issue 117
        elif self._scan_one(session, scan, root):
            scan.finished = utcnow()
            session.commit()

    def _scan_one(self, session: Session, scan: Scan, root: Path) -> bool:
        """List one tier and record the result. False when the user cancelled meanwhile: the
        cancel already set the state, and nothing is recorded."""
        checked = time.monotonic()
        scan_id = scan.id

        def check(now: bool = False) -> None:
            nonlocal checked
            if not now and time.monotonic() - checked < 1.0:
                return
            checked = time.monotonic()
            try:
                state = session.scalar(select(Scan.state).where(Scan.id == scan_id))
            except SQLAlchemyError as e:   # the next look sees a cancel
                log.warning("scan %s: its state could not be read: %s", scan_id, e)
                return
            finally:
                session.rollback()   # nothing is pending: this only ends the read
            if state != ScanState.running.value:
                raise Cancelled

        try:
            covered = found.covered_paths(session, scan.tier)
            session.commit()
            seen = scan_tier(root, covered, check)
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
        self._lengths_later: dict[int, float] = {}    # context_length.fill's failed reads
        self._headers_later: dict[int, float] = {}    # on_demand.fill's
        self._stop = threading.Event()
        self._wake = threading.Event()         # housekeeping: something changed
        self._files_wake = threading.Event()   # file work: a job or scan may be ready
        self._access_wake = threading.Event()  # checks: file work ended on a tier
        self._looked = threading.Event()       # the first round of checks is over

    def start(self) -> None:
        """Three threads, so that a call on a share that does not answer holds up only its
        own (issue 311): housekeeping, which opens no tier folder; the local agent's file
        work, one job or scan at a time; and the checks of its tiers, which have a deadline.
        None is waited for at a stop."""
        with new_session() as session:
            jobq.fail_interrupted(session, self.settings.downloads.staging_dir)
        for name, work, wake, every_s in (
                ("housekeeping", self._housekeep, self._wake, self.settings.jobs.interval_s),
                ("files", self._file_work, self._files_wake, self.settings.jobs.interval_s),
                ("access", self._check_tiers, self._access_wake,
                 min(self.agent.access_s, self.agent.reach_s))):
            threading.Thread(target=self._loop, name=f"modelharbor-{name}", daemon=True,
                             args=(work, wake, every_s)).start()

    def stop(self) -> None:
        self._stop.set()
        self.agent.stop.set()  # a running job is released between chunks
        for event in (self._wake, self._files_wake, self._access_wake, self._looked):
            event.set()

    def wake(self) -> None:
        """Run a pass now (called after an assignment changes)."""
        self._wake.set()

    def tick(self) -> None:
        """One pass of everything on the calling thread, each part once and in turn: what the
        three threads do between them."""
        self.last_pass = utcnow()
        with new_session() as session:
            settled = self.agent.settle(session)
            self._look_after(session)
            if settled:
                self.agent.sweep(session)
            self.agent.check_access(session)
            self.agent.check_space(session)
            if settled:
                self.agent.tend_views(session)
            found.park_scans(session, self.settings)
            if settled:
                self.agent.run_scans(session)
            self._read_source(session)
            self._check_release(session)
            if settled:
                # A finished copy may unblock a removal.
                self._run_jobs(session, partial(self._reconcile, session))
                self.agent.measure_speed(session)

    # ------------------------------------------------------------ the three threads
    def _loop(self, work: Callable[[], None], wake: threading.Event, every_s: float) -> None:
        while not self._stop.is_set():
            try:
                work()
            except Exception:  # keep the loop alive; the next pass retries
                log.exception("%s pass failed", threading.current_thread().name)
            wake.wait(every_s)
            wake.clear()

    def _housekeep(self) -> None:
        self.last_pass = utcnow()
        with new_session() as session:
            self._look_after(session)
            found.park_scans(session, self.settings)
            self._files_wake.set()     # before the source, which may be slow to answer
            self._read_source(session)
            self._check_release(session)
        self._files_wake.set()

    def _file_work(self) -> None:
        # The first checks come first, so nothing starts on a share that is gone already.
        self._looked.wait(2 * self.agent.probe_timeout_s)
        with new_session() as session:
            kept = self.agent.unsaved
            if not self.agent.settle(session):
                return
            if kept:
                self._work_ended()
            self.agent.sweep(session)
            self.agent.tend_views(session)
            if self.agent.run_scans(session):
                self._work_ended()   # match the new found models
            self._run_jobs(session, self._work_ended)
            if not self.agent.unsaved:
                self.agent.measure_speed(session)

    def _check_tiers(self) -> None:
        try:
            with new_session() as session:
                self.agent.check_access(session, look=True)
                self._looked.set()
                self.agent.check_space(session)
        finally:
            self._looked.set()
        self._files_wake.set()   # a tier may be back, or have room

    def _work_ended(self) -> None:
        """A job or scan ended: housekeeping decides what follows from it, and the full
        check it held back is due."""
        self._wake.set()
        self._access_wake.set()

    # ------------------------------------------------------------ parts of a pass
    def _look_after(self, session: Session) -> None:
        """The part of housekeeping that comes before any file work."""
        dispatch.expire(session, self.settings)
        self.watch_engines(session)
        self.tests.leave_out(session)  # before the rules read how much a model is used
        self._reconcile(session)

    def _reconcile(self, session: Session) -> None:
        session.expire_all()   # other threads and requests write too
        jobq.reconcile(session, self.settings.policy.idle_days)

    def _check_release(self, session: Session) -> None:
        """Weekly, and only when the user turned it on."""
        release.check_due(session, self.settings.agents.repo_url, utcnow())

    def _read_source(self, session: Session) -> None:
        if self.source is None:
            return
        if not self.source_resting():
            self.match_found(session)
        if not self.source_resting():
            self.check_updates(session)
        self.apply_updates(session)
        if not self.source_resting():
            self.read_context_lengths(session)

    def _run_jobs(self, session: Session, after: Callable[[], object]) -> None:
        """Run the local agent's queued jobs, one at a time, with `after` behind each. Each
        is chosen from the tiers as they are now, so clearing a tier's local agent stops
        work there after the job that is running."""
        while not self._stop.is_set():
            session.expire_all()   # other threads and requests write too
            claimed = self.agent.next_job(session)
            if claimed is None:
                return
            self.agent.run_claimed(session, *claimed)
            if self.agent.unsaved:
                return   # saved at a later pass, before anything else is started
            self.agent.tend_views(session, force=True)
            after()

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

    def read_context_lengths(self, session: Session) -> None:
        """Read the context length of artifacts that have none recorded, a few a pass, then
        the headers that say how much of a model stays in its file (`on_demand.py`). A
        failure is logged and leaves the rest of the pass alone."""
        if self.source is None:
            return
        try:
            context_length.fill(session, self.source, self._lengths_later)
            on_demand.fill(session, self.source, self._headers_later)
        except SourceRateLimited as e:   # those read before it are committed
            session.rollback()
            self._rest_source(e)
        except Exception:
            session.rollback()
            log.exception("reading context lengths failed")

    def apply_updates(self, session: Session) -> None:
        """Rule 11: apply or propose the updates the check found (tiers/apply_update.py).
        Metadata calls only; a failure is logged and leaves the rest of the pass alone."""
        from modelharbor.tiers import apply_update

        if self.source is None:
            return
        try:
            if apply_update.run(session, self.source, read_source=not self.source_resting()):
                self._reconcile(session)
        except SourceRateLimited as e:   # what was applied before it is committed
            session.rollback()
            self._rest_source(e)
            self._reconcile(session)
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

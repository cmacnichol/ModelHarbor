"""The local agent: runs transfer jobs and scans on the service's own machine.

It takes a job or a scan only when every tier it touches carries one of this agent's host
names, so a standalone install can work on its own folders while a homelab install (where
the tiers live on other hosts) leaves the work for those hosts' agents. Nothing else in the
service reads or writes a tier's folder.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent import switch
from modelharbor.agent.fetch import Fetch, hf_fetcher
from modelharbor.agent.scan import list_tier, recognise
from modelharbor.agent.transfer import (
    Cancelled,
    FileSpec,
    TransferError,
    copy_verified,
    download_verified,
    import_verified,
    remove_files,
    remove_staging,
    safe_relative,
)
from modelharbor.catalog import found
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    Copy,
    CopyState,
    FoundState,
    JobState,
    MoveRequest,
    Scan,
    ScanState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import new_session
from modelharbor.sources.base import Source
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import moves

log = logging.getLogger("modelharbor.agent")


def copy_dir(tier: Tier, artifact: Artifact) -> Path:
    """Where an artifact lives on a tier: <root>/hf/<owner>/<repo> (no revision in the path)."""
    return Path(tier.root).joinpath("hf", *artifact.repo.split("/"))


def _specs(artifact: Artifact) -> list[FileSpec]:
    return [FileSpec(f.path, f.size, f.sha256) for f in artifact.files]


class LocalAgent:
    def __init__(self, hosts: frozenset[str], fetch: Fetch | None = None,
                 staging_dir: str = ".modelharbor-staging"):
        self.hosts = hosts
        self.fetch = fetch
        self.staging_dir = staging_dir

    def request_move(self, session: Session, artifact: str | int, tier: str | int,
                     assign: bool = False, note: str | None = None) -> MoveRequest:
        """Ask for an artifact to be moved to a tier, as the agent (for example when an
        engine on this host asks for a model that is not on the serving tier). Whether it
        runs at once or waits for the user is the user's setting for agent requests. An
        agent on another host makes the same request with POST /api/moves, source "agent"."""
        return moves.request_move(session, artifact, tier, "agent", assign=assign, note=note)

    def staging(self, job: TransferJob) -> Path:
        """Download staging for one copy or download job: on the destination tier's
        filesystem, outside the folders an engine reads."""
        return Path(job.tier.root) / self.staging_dir / f"job{job.id}"

    def handles(self, job: TransferJob) -> bool:
        tiers = [job.tier] + ([job.source_tier] if job.source_tier else [])
        return all(t.host in self.hosts for t in tiers)

    def next_job(self, session: Session) -> TransferJob | None:
        queued = session.scalars(
            select(TransferJob).where(TransferJob.state == JobState.queued)
            .order_by(TransferJob.id)
        )
        for job in queued:
            if not self.handles(job):
                continue
            if job.op != "remove":
                # A download that does not fit, and a copy or download that would replace
                # an in-use older revision, wait with the reason shown.
                reason = jobq.blocked(session, job)
                if reason != job.detail:
                    job.detail = reason
                    session.commit()
                if reason:
                    continue
            return job
        return None

    def sweep(self, session: Session) -> None:
        """Clear what this host's cancelled downloads left: staging folders, and a copy
        record still marked transferring because the service stopped before the running
        download saw the cancel."""
        open_keys = {(j.artifact_id, j.tier_id) for j in session.scalars(
            select(TransferJob).where(TransferJob.state.in_(OPEN_JOB_STATES)))}
        # A copy job that was interrupted leaves its staging folder behind; a copy does
        # not resume, so it goes.
        for job in session.scalars(select(TransferJob).where(
                TransferJob.op == "copy", TransferJob.state == JobState.failed)):
            if self.handles(job) and self.staging(job).exists():
                remove_staging(self.staging(job))
        # A copy record still transferring with no job behind it would block every later
        # action on the artifact: nothing is under way, so it is not a copy.
        for row in session.scalars(select(Copy).where(Copy.state == CopyState.transferring)):
            if row.tier.host in self.hosts and (row.artifact_id, row.tier_id) not in open_keys:
                session.delete(row)
        session.commit()
        cancelled = session.scalars(select(TransferJob).where(
            TransferJob.op == jobq.DOWNLOAD, TransferJob.state == JobState.cancelled)).all()
        for job in cancelled:
            if not self.handles(job):
                continue
            if self.staging(job).exists():
                remove_staging(self.staging(job))
            row = self._copy_row(session, job, job.tier)
            if (row is not None and row.state == CopyState.transferring
                    and (job.artifact_id, job.tier_id) not in open_keys):
                session.delete(row)
        session.commit()

    # ----------------------------------------------------------------- scan
    def run_scans(self, session: Session) -> None:
        """Run the open scans of this agent's tiers: list each tier and record what no copy
        covers. One left waiting while no agent worked on its host is taken up too. The
        tier's folder is expected here, so a missing one fails the scan."""
        scans = session.scalars(select(Scan).where(
            Scan.state.in_((ScanState.queued.value, ScanState.waiting.value)))
            .order_by(Scan.id)).all()
        for scan in scans:
            tier = scan.tier
            if tier.host not in self.hosts:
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

    # ------------------------------------------------------------------ run
    def run(self, session: Session, job: TransferJob, idle_days: int = 14) -> TransferJob:
        """Run one job. Guards are checked again first: the catalog may have changed (the
        artifact came into use, the assignment moved) since the job was queued."""
        if job.op not in jobq.USER_OPS:
            actions, _ = jobq.wanted(session, idle_days)
            if (job.op, job.artifact_id, job.tier_id) not in actions:
                job.state, job.finished = JobState.cancelled, utcnow()
                job.detail = "no longer needed, or blocked by a guard"
                session.commit()
                return job

        job.state, job.started, job.attempts = JobState.running, utcnow(), job.attempts + 1
        job.bytes_done, job.detail = 0, None
        session.commit()
        try:
            if job.op == "copy":
                self._copy(session, job)
            elif job.op == jobq.DOWNLOAD:
                self._download(session, job)
            elif job.op == jobq.IMPORT:
                self._import(session, job)
            else:
                self._remove(session, job)
            job.state, job.detail = JobState.done, None
        except Cancelled:
            # The user's cancel already set the job's state; only the files and the copy
            # record are left to clear.
            session.rollback()
            if job.op == jobq.IMPORT:
                jobq.release_import(session, job)
                session.commit()
                return job
            remove_staging(self.staging(job))
            row = self._copy_row(session, job, job.tier)
            if row is not None and row.state != CopyState.verified:
                session.delete(row)
            session.commit()
            return job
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
        delete the files only the older ones had, and their copy records. Without this a
        later removal of the old copy would delete the new revision's files by name."""
        replaced = jobq.replaced_copies(session, artifact, tier)
        keep = {f.path for f in artifact.files} | self._shared_paths(
            session, tier, directory, {artifact.id, *(c.artifact_id for c in replaced)})
        for old in replaced:
            stale = [s for s in _specs(old.artifact) if s.path not in keep]
            if stale:
                remove_files(directory, stale, Path(tier.root))
            session.delete(old)

    def _shared_paths(self, session: Session, tier: Tier, directory: Path,
                      excluding: set[int]) -> set[str]:
        """File paths in `directory` that copies of other artifacts on this tier list.
        Variants of one repository share a folder and may share files (a projector), so
        removing one artifact's copy must leave these."""
        paths: set[str] = set()
        for other in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
            if other.artifact_id in excluding or other.state == CopyState.missing:
                continue
            where = Path(other.path) if other.path else copy_dir(tier, other.artifact)
            if where == directory:
                paths |= {f.path for f in other.artifact.files}
        return paths

    def _copy_row(self, session: Session, job: TransferJob, tier: Tier) -> Copy | None:
        return session.scalar(
            select(Copy).where(Copy.artifact_id == job.artifact_id, Copy.tier_id == tier.id)
        )

    def _copy(self, session: Session, job: TransferJob) -> None:
        artifact, tier, source = job.artifact, job.tier, job.source_tier
        if source is None:
            raise TransferError("copy job has no source tier")
        src_row = self._copy_row(session, job, source)
        if src_row is None or src_row.state != CopyState.verified:
            raise TransferError(f"no verified copy on {source.name}")
        src_dir = Path(src_row.path) if src_row.path else copy_dir(source, artifact)
        dst_dir = copy_dir(tier, artifact)

        row = self._copy_row(session, job, tier)
        created = row is None
        if row is None:
            row = Copy(artifact_id=artifact.id, tier_id=tier.id, path=str(dst_dir),
                       state=CopyState.transferring)
            session.add(row)
        else:
            row.state, row.path = CopyState.transferring, str(dst_dir)
        session.commit()

        last = time.monotonic()

        def progress(n: int) -> None:
            nonlocal last
            job.bytes_done += n
            if time.monotonic() - last >= 1:
                session.commit()
                last = time.monotonic()

        def status(text: str) -> None:
            job.detail = text
            session.commit()

        try:
            copy_verified(src_dir, self.staging(job), dst_dir, _specs(artifact), progress,
                          status)
        except (TransferError, OSError):
            # Nothing reaches the model folder unless every file verified, so no copy exists.
            if created:
                session.delete(row)
            else:
                row.state = CopyState.missing
            session.commit()
            raise
        row.state, row.verified_at, row.bytes = CopyState.verified, utcnow(), job.bytes_total
        job.bytes_done = job.bytes_total
        self._replace_superseded(session, artifact, tier, dst_dir)

    def _download(self, session: Session, job: TransferJob) -> None:
        artifact, tier = job.artifact, job.tier
        if self.fetch is None:
            raise TransferError("this agent has no source to download from")
        if not artifact.revision:
            raise TransferError("the artifact is not locked to a commit")
        dst_dir = copy_dir(tier, artifact)
        row = self._copy_row(session, job, tier)
        if row is None:
            row = Copy(artifact_id=artifact.id, tier_id=tier.id, path=str(dst_dir),
                       state=CopyState.transferring)
            session.add(row)
        else:
            row.state, row.path = CopyState.transferring, str(dst_dir)
        session.commit()
        repo, revision, fetch = artifact.repo, artifact.revision, self.fetch

        def checkpoint() -> None:
            """Save progress and stop if the user cancelled from another session."""
            session.commit()
            session.refresh(job, ["state"])
            if job.state == JobState.cancelled:
                raise Cancelled

        last = time.monotonic()

        def progress(n: int) -> None:
            nonlocal last
            job.bytes_done = min(job.bytes_done + n, job.bytes_total)
            if time.monotonic() - last >= 1:
                last = time.monotonic()
                checkpoint()

        def status(text: str) -> None:
            job.detail = text  # saved by the checkpoint that follows each status

        try:
            hashes = download_verified(
                lambda path, directory, report: fetch(repo, revision, path, directory, report),
                self.staging(job), dst_dir, _specs(artifact), progress, checkpoint, status,
            )
        except (TransferError, OSError):
            row.state = CopyState.partial  # staging is kept so a retry resumes
            session.commit()
            raise
        for f in artifact.files:
            f.sha256 = f.sha256 or hashes.get(f.path)  # small files the source did not hash
        row.state, row.verified_at, row.bytes = CopyState.verified, utcnow(), job.bytes_total
        job.bytes_done = job.bytes_total
        self._replace_superseded(session, artifact, tier, dst_dir)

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
        row = self._copy_row(session, job, tier)
        if row is None:
            row = Copy(artifact_id=artifact.id, tier_id=tier.id, path=str(dst_dir),
                       state=CopyState.transferring)
            session.add(row)
        else:
            row.state, row.path = CopyState.transferring, str(dst_dir)
        session.commit()

        def checkpoint() -> None:
            session.commit()
            session.refresh(job, ["state"])
            if job.state == JobState.cancelled:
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

    def _remove(self, session: Session, job: TransferJob) -> None:
        row = self._copy_row(session, job, job.tier)
        if row is None:
            return
        directory = Path(row.path) if row.path else copy_dir(job.tier, job.artifact)
        shared = self._shared_paths(session, job.tier, directory, {job.artifact_id})
        own = [s for s in _specs(job.artifact) if s.path not in shared]
        remove_files(directory, own, Path(job.tier.root))
        session.delete(row)
        job.bytes_done = job.bytes_total


class Worker:
    """Background loop: re-check assignments, then have the local agent (when it is on) run
    its scans and queued jobs. With it off, no tier folder is read or written."""

    def __init__(self, settings: Settings, fetch: Fetch | None = None,
                 source: Source | None = None):
        self.settings = settings
        self.source = source  # for matching found models; metadata calls only
        hf = settings.sources.huggingface
        # Always built; it works only while the switch in Settings is on (see tick).
        self.agent = LocalAgent(settings.local_agent.all_hosts,
                                fetch or hf_fetcher(hf.endpoint, settings.hf_token),
                                settings.downloads.staging_dir)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with new_session() as session:
            jobq.fail_interrupted(session)
        self._thread = threading.Thread(target=self._loop, name="modelharbor-jobs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """Run a pass now (called after an assignment changes)."""
        self._wake.set()

    def tick(self) -> None:
        idle_days = self.settings.policy.idle_days
        with new_session() as session:
            jobq.reconcile(session, idle_days)
            on = switch.enabled(session, self.settings)
            if on:
                self.agent.sweep(session)
            found.park_scans(session, self.agent.hosts if on else frozenset())
            if on:
                self.agent.run_scans(session)
            if self.source is not None:
                found.match_new(session, self.source)
            # Asked again before every job, so switching the agent off stops it after the
            # job that is running.
            while not self._stop.is_set() and switch.enabled(session, self.settings):
                job = self.agent.next_job(session)
                if job is None:
                    break
                self.agent.run(session, job, idle_days)
                jobq.reconcile(session, idle_days)  # a finished copy may unblock a removal

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # keep the loop alive; the next pass retries
                log.exception("job pass failed")
            self._wake.wait(self.settings.jobs.interval_s)
            self._wake.clear()

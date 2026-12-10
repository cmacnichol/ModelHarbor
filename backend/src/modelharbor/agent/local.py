"""The local agent: runs transfer jobs on the service's own machine.

It takes a job only when every tier the job touches carries this agent's host name, so a
standalone install can move files between its own folders while a homelab install (where
the tiers live on other hosts) leaves every job for those hosts' agents.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.agent.transfer import FileSpec, TransferError, copy_verified, remove_files
from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    JobState,
    Tier,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.db import new_session
from modelharbor.tiers import jobs as jobq

log = logging.getLogger("modelharbor.agent")


def copy_dir(tier: Tier, artifact: Artifact) -> Path:
    """Where an artifact lives on a tier: <root>/hf/<owner>/<repo> (no revision in the path)."""
    return Path(tier.root).joinpath("hf", *artifact.repo.split("/"))


def _specs(artifact: Artifact) -> list[FileSpec]:
    return [FileSpec(f.path, f.size, f.sha256) for f in artifact.files]


class LocalAgent:
    def __init__(self, host: str):
        self.host = host

    def handles(self, job: TransferJob) -> bool:
        tiers = [job.tier] + ([job.source_tier] if job.source_tier else [])
        return all(t.host == self.host for t in tiers)

    def next_job(self, session: Session) -> TransferJob | None:
        queued = session.scalars(
            select(TransferJob).where(TransferJob.state == JobState.queued)
            .order_by(TransferJob.id)
        )
        return next((j for j in queued if self.handles(j)), None)

    # ------------------------------------------------------------------ run
    def run(self, session: Session, job: TransferJob, idle_days: int = 14) -> TransferJob:
        """Run one job. Guards are checked again first: the catalog may have changed (the
        artifact came into use, the assignment moved) since the job was queued."""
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
            else:
                self._remove(session, job)
            job.state = JobState.done
        except (TransferError, OSError) as e:
            session.rollback()
            job.state, job.detail = JobState.failed, str(e)[:500]
            log.warning("job %s failed: %s", job.id, e)
        job.finished = utcnow()
        session.commit()
        return job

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

        try:
            copy_verified(src_dir, dst_dir, _specs(artifact), f"job{job.id}", progress)
        except (TransferError, OSError):
            # Nothing was renamed into place unless every file verified, so no copy exists.
            if created:
                session.delete(row)
            else:
                row.state = CopyState.missing
            session.commit()
            raise
        row.state, row.verified_at, row.bytes = CopyState.verified, utcnow(), job.bytes_total
        job.bytes_done = job.bytes_total

    def _remove(self, session: Session, job: TransferJob) -> None:
        row = self._copy_row(session, job, job.tier)
        if row is None:
            return
        directory = Path(row.path) if row.path else copy_dir(job.tier, job.artifact)
        remove_files(directory, _specs(job.artifact), Path(job.tier.root))
        session.delete(row)
        job.bytes_done = job.bytes_total


class Worker:
    """Background loop: re-check assignments, then run this machine's queued jobs."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.agent = (LocalAgent(settings.local_agent.host)
                      if settings.local_agent.enabled else None)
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
            while self.agent and not self._stop.is_set():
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

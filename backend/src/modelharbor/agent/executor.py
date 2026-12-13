"""Run one job description on this machine: copy, remove, download or import.

No database, no web framework: the local agent and `modelharbor-agent` both call `run`.
The checks every host needs live here (docs/host-agent.md, step 3): paths confined to the
tier roots, the tier marker, free space, cancel, stop, and no irreversible step without a
recent answer from the service.
"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

from modelharbor.agent.fetch import Fetch
from modelharbor.agent.spec import IMPORT, IMPORT_HASHES_MAX, MARKER_FILE, JobResult, JobSpec
from modelharbor.agent.transfer import (
    Cancelled,
    FileSpec,
    HashMismatch,
    TransferError,
    copy_verified,
    download_verified,
    import_verified,
    remove_files,
    remove_staging,
    safe_relative,
)

FREE_MARGIN = 0.05
WINDOWS = os.name == "nt"
LONG_PATH = 240


class Released(Exception):
    """The job cannot run here now; it goes back to the queue with the reason."""


class Lost(Exception):
    """The claim is no longer confirmed by the service: stop before changing any file."""


class Stopping(Exception):
    """The agent is stopping (a service stop): release the job between chunks."""


class Report(Protocol):
    def progress(self, n: int) -> None:
        """Bytes done since the last call. May raise Cancelled."""

    def status(self, text: str) -> None:
        """What is being done now. May raise Cancelled."""

    def checkpoint(self) -> None:
        """Between files: save progress, raise Cancelled when the user cancelled."""

    def confirm(self) -> bool:
        """True while the service has confirmed this claim recently enough for an
        irreversible step (docs/host-agent.md, "Claims and leases")."""


def read_marker(root: Path) -> str | None:
    try:
        text = (root / MARKER_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[0] if lines else None


def write_marker(root: Path, marker_id: str, tier: str) -> None:
    (root / MARKER_FILE).write_text(f"{marker_id}\n{tier}\n", encoding="utf-8")


def check_marker(root: Path, tier: str, expected: str | None) -> None:
    """Raise Released when the tier's marker is missing or names another tier. No check
    when `expected` is None (a local-agent tier whose marker is not written yet)."""
    if expected is None:
        return
    found = read_marker(root)
    if found is None:
        raise Released(f"the tier marker of {tier} is missing at {root}: the share may not "
                       "be mounted, or the marker was never written")
    if found != expected:
        raise Released(f"the folder given for {tier} ({root}) holds another tier's marker")


def long_path(path: Path) -> Path:
    """On Windows, a path near 260 characters gets the extended-length prefix."""
    text = str(path)
    if not WINDOWS or len(text) < LONG_PATH or text.startswith("\\\\?\\"):
        return path
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text[2:])
    return Path("\\\\?\\" + text)


def inside(root: Path, relative: str) -> Path:
    """`relative` under `root`, refusing anything that resolves outside it."""
    if not relative:
        return root
    target = root / safe_relative(relative)
    try:
        resolved, base = target.resolve(), root.resolve()
    except OSError as e:
        raise TransferError(f"cannot resolve {target}: {e}") from e
    if resolved != base and base not in resolved.parents:
        raise TransferError(f"{relative} resolves outside the tier root {root}")
    return long_path(target)


def _root(roots: Mapping[str, Path], tier: str) -> Path:
    root = roots.get(tier)
    if root is None:
        raise Released(f"this agent has no path for {tier}")
    try:
        ok = root.is_dir()
    except OSError:
        ok = False
    if not ok:
        raise Released(f"the folder of {tier} is not there: {root}")
    return root


def _in_use_error(e: OSError, what: str) -> TransferError:
    if WINDOWS and isinstance(e, PermissionError):
        return TransferError(f"{what} is in use by another program (an engine may have it "
                             "open); the rest of the artifact was left as it was")
    return TransferError(f"{what}: {e}")


def run(spec: JobSpec, roots: Mapping[str, Path], report: Report,
        fetch: Fetch | None = None, in_use: Callable[[Path], bool] | None = None,
        stop: threading.Event | None = None, margin: float = FREE_MARGIN) -> JobResult:
    """Run one job. Never raises for a job outcome: the result says what happened."""
    touched = False
    done = 0
    staging: Path | None = None

    def progress(n: int) -> None:
        nonlocal done
        if stop is not None and stop.is_set():
            raise Stopping
        done += n
        report.progress(n)

    def checkpoint() -> None:
        if stop is not None and stop.is_set():
            raise Stopping
        report.checkpoint()

    try:
        dest_root = _root(roots, spec.dest.tier)
        check_marker(dest_root, spec.dest.tier, spec.markers.get(spec.dest.tier))
        dst_dir = inside(dest_root, spec.dest.dir)

        def irreversible() -> None:
            nonlocal touched
            check_marker(dest_root, spec.dest.tier, spec.markers.get(spec.dest.tier))
            if not report.confirm():
                raise Lost
            touched = True

        if spec.op == "remove":
            if in_use is not None and in_use(dst_dir):
                raise Released(f"an engine has a model in {spec.dest.dir} loaded")
            irreversible()
            try:
                remove_files(dst_dir, spec.files, dest_root)
            except OSError as e:
                raise _in_use_error(e, f"removing from {spec.dest.dir}") from e
            return JobResult("done", touched=True, bytes_done=spec.bytes)

        if spec.op == IMPORT:
            # Hash the found files where they are; move them into the library folder on the
            # same tier only when every one agrees with the lock (docs/tiering.md).
            found_dir = inside(dest_root, spec.source.dir if spec.source else "")
            try:
                hashes = import_verified(found_dir, dst_dir, spec.files, spec.on_disk,
                                         dest_root, progress, report.status,
                                         before_move=irreversible, keep=set(spec.keep))
            except HashMismatch as e:
                # Nothing moved. The hashes go back so the service can look for the commit
                # these files came from (docs/tiering.md, "Importing models ...").
                kept = dict(list(e.found.items())[:IMPORT_HASHES_MAX])
                return JobResult("failed", str(e)[:500], touched=touched, bytes_done=done,
                                 found_hashes=kept)
            if spec.delete_after:
                irreversible()
                try:
                    remove_files(dst_dir, [FileSpec(p, 0) for p in spec.delete_after],
                                 dest_root)
                except OSError as e:
                    raise _in_use_error(e, "removing the older revision's files") from e
            return JobResult("done", hashes=hashes, touched=touched, bytes_done=spec.bytes)

        if spec.op not in ("copy", "download"):
            raise TransferError(f"this agent cannot run {spec.op} jobs")
        if not spec.staging:
            raise TransferError("the job has no staging folder")
        staging = inside(dest_root, spec.staging)
        reused = sum(f.size for f in spec.files if f.path in spec.reuse)
        need = int((spec.bytes - reused) * (1 + margin))
        free = shutil.disk_usage(dest_root).free
        if free < need:
            raise Released(f"{spec.dest.tier} has {free / 1e9:.1f} GB free and this needs "
                           f"{need / 1e9:.1f} GB with a {margin:.0%} margin")

        hashes: dict[str, str] = {}
        if spec.op == "copy":
            if spec.source is None:
                raise TransferError("copy job has no source tier")
            src_root = _root(roots, spec.source.tier)
            check_marker(src_root, spec.source.tier, spec.markers.get(spec.source.tier))
            src_dir = inside(src_root, spec.source.dir)
            hashes = copy_verified(src_dir, staging, dst_dir, spec.files, progress,
                                   report.status, before_place=irreversible,
                                   reuse=spec.reuse, stop_at=dest_root)
        else:
            if fetch is None:
                raise TransferError("this agent has no source to download from")
            if spec.fetch is None:
                raise TransferError("the download has no source")
            if spec.resume_from and spec.resume_from != spec.staging:
                earlier = inside(dest_root, spec.resume_from)
                if earlier.is_dir() and not staging.exists():
                    try:
                        staging.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(earlier, staging)
                    except OSError:
                        pass  # start afresh; the old folder goes on the cleanup list
            src = spec.fetch
            hashes = download_verified(
                lambda path, directory, rep: fetch(src.repo, src.revision, path, directory, rep),
                staging, dst_dir, spec.files, progress, checkpoint, report.status,
                before_place=irreversible, reuse=spec.reuse, stop_at=dest_root)
        if spec.delete_after:
            irreversible()
            try:
                remove_files(dst_dir, [FileSpec(p, 0) for p in spec.delete_after], dest_root)
            except OSError as e:
                raise _in_use_error(e, "removing the older revision's files") from e
        return JobResult("done", hashes=hashes, touched=True, bytes_done=spec.bytes)
    except Cancelled:
        if staging is not None:
            remove_staging(staging)  # a cancelled download does not resume either
        return JobResult("cancelled", "cancelled by the user", touched=touched, bytes_done=done)
    except Stopping:
        if staging is not None and spec.op == "copy":
            remove_staging(staging)
        return JobResult("released", "the agent stopped", touched=touched, bytes_done=done)
    except Released as e:
        return JobResult("released", str(e), touched=touched, bytes_done=done)
    except Lost:
        if staging is not None and spec.op == "copy":
            remove_staging(staging)
        return JobResult("lost", "the service no longer confirms this claim",
                         touched=touched, bytes_done=done)
    except (TransferError, OSError) as e:
        return JobResult("failed", str(e)[:500], touched=touched, bytes_done=done)

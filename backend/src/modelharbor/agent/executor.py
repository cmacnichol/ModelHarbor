"""Run one job description on this machine: copy, remove, download or import.

No database, no web framework: the local agent and `modelharbor-agent` both call `run`.
The checks every host needs live here (docs/host-agent.md, step 3): paths confined to the
tier roots, the tier marker, free space, cancel, stop, and no irreversible step without a
recent answer from the service.
"""

from __future__ import annotations

import errno
import os
import shutil
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

from modelharbor.agent import mounts, views
from modelharbor.agent.fetch import Fetch
from modelharbor.agent.spec import (
    FREE_MARGIN,
    IMPORT,
    IMPORT_HASHES_MAX,
    MARKER_FILE,
    NO_SPACE,
    JobResult,
    JobSpec,
    space_needed,
)
from modelharbor.agent.transfer import (
    Cancelled,
    FileSpec,
    HashMismatch,
    KeptFile,
    TransferError,
    check_kept,
    copy_verified,
    download_verified,
    import_verified,
    keep_unchanged,
    long_path,
    network_error,
    plain_path,
    real_path,
    remove_files,
    remove_staging,
    safe_relative,
    under,
)

WINDOWS = os.name == "nt"
# How Linux and macOS report a network share that stopped answering, besides a timeout. A
# `soft` NFS mount on Linux gives EIO, and so does a failing disk of the machine itself.
_SHARE_LOST = frozenset({errno.EIO, errno.ESTALE, errno.EHOSTDOWN, errno.EHOSTUNREACH,
                         errno.ENETUNREACH})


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


STORAGE = "storage "


def read_storage(root: Path) -> str | None:
    """The storage id in the tier marker: a random id made each time a marker is written,
    so two folders that hold the same tier's marker can be told apart (a tier is one
    storage location; docs/host-agent.md, "Tier marker"). None for a marker written before
    storage ids, or when there is no marker."""
    try:
        text = (root / MARKER_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines()[1:]:
        if line.strip().startswith(STORAGE):
            return line.strip()[len(STORAGE):].strip()[:64] or None
    return None


def write_marker(root: Path, marker_id: str, tier: str) -> None:
    (root / MARKER_FILE).write_text(
        f"{marker_id}\n{tier}\n{STORAGE}{uuid.uuid4()}\n", encoding="utf-8")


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


def inside(root: Path, relative: str) -> Path:
    """`relative` under `root`, refusing anything that resolves outside it (a link out of
    the root). On Windows the result is in extended-length form (transfer.long_path), so
    every file under it opens however long its path; the check compares plain forms."""
    target = root / safe_relative(relative) if relative else root
    try:
        resolved, base = real_path(target), real_path(root)
    except OSError as e:
        raise _too_long(e) or TransferError(f"cannot resolve {target}: {e}") from e
    if not under(resolved, base):
        raise TransferError(f"{relative} resolves outside the tier root {root}")
    return long_path(target)


def size_text(n: float) -> str:
    """A byte count for a reason: in GB, or in MB below 1 GB (issue 124)."""
    return f"{n / 1e9:.1f} GB" if abs(n) >= 1e9 else f"{n / 1e6:.1f} MB"


# Windows' ERROR_FILENAME_EXCED_RANGE and ERROR_BUFFER_OVERFLOW say a path is too long;
# ERROR_INVALID_NAME does too when one name in it is past the file system's 255 characters
# (the extended-length form lifts the 260-character limit on the whole path, not that one).
_TOO_LONG_WINERRORS = (206, 111)
_INVALID_NAME, NAME_MAX = 123, 255


def _too_long(e: OSError) -> TransferError | None:
    """A reason naming the length when `e` says a path or a name in it is too long, else
    None. Of the paths `e` names (a rename names two), the one with the longest name."""
    names = [str(plain_path(Path(n))) for n in (e.filename, e.filename2)
             if isinstance(n, str) and n]

    def longest(name: str) -> int:
        return max((len(p) for p in Path(name).parts), default=0)

    code = getattr(e, "winerror", None)
    if not (e.errno == errno.ENAMETOOLONG or code in _TOO_LONG_WINERRORS or (
            code == _INVALID_NAME and any(longest(n) > NAME_MAX for n in names))):
        return None
    if not names:
        return TransferError(f"a path is too long for this system: {e}")
    name = max(names, key=lambda n: (longest(n), len(n)))
    return TransferError(f"the path is too long for this system ({len(name)} characters, the "
                         f"longest name in it {longest(name)}): {name}")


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


def _temporary(e: Exception, shares: list[Path]) -> bool:
    if isinstance(e, TransferError):
        return e.temporary
    return isinstance(e, OSError) and (network_error(e) or _share_gone(e, shares))


def _in_use_error(e: OSError, what: str, shares: list[Path]) -> TransferError:
    too_long = _too_long(e)
    if too_long is not None:
        return too_long
    if WINDOWS and isinstance(e, PermissionError):
        return TransferError(f"{what} is in use by another program (an engine may have it "
                             "open); the rest of the artifact was left as it was")
    return TransferError(f"{what}: {e}", temporary=_temporary(e, shares))


def _share_gone(e: OSError, shares: list[Path]) -> bool:
    """The error is that of a share that stopped answering: a timeout, or one of the codes
    above on a file of one of `shares`, the job's tier roots that are on a network share."""
    if isinstance(e, TimeoutError) or getattr(e, "winerror", None) in (53, 64, 121):
        return True
    return e.errno in _SHARE_LOST and isinstance(e.filename, str) and any(
        under(plain_path(Path(e.filename)), plain_path(root)) for root in shares)


def run(spec: JobSpec, roots: Mapping[str, Path], report: Report,
        fetch: Fetch | None = None, in_use: Callable[[Path], bool] | None = None,
        stop: threading.Event | None = None, margin: float = FREE_MARGIN) -> JobResult:
    """Run one job. Never raises for a job outcome: the result says what happened."""
    touched = False
    done = 0
    kept: dict[str, KeptFile] = {}
    bytes_kept = 0
    staging: Path | None = None
    shares: list[Path] = []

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
        # A legacy lock can name nonportable files even on the revision being
        # replaced. Validate the entire job before resuming staging or deleting a file.
        for file in spec.files:
            safe_relative(file.path)
        for path in spec.delete_after:
            safe_relative(path)
        for place in (spec.dest, spec.source):
            if place is not None and views.is_view_path(place.dir):
                raise TransferError(f"{place.dir} is in the views folder, which no job works in")
        dest_root = _root(roots, spec.dest.tier)
        check_marker(dest_root, spec.dest.tier, spec.markers.get(spec.dest.tier))
        dst_dir = inside(dest_root, spec.dest.dir)
        if spec.op != "copy" and mounts.on_share(dest_root):   # a copy adds both below
            shares.append(dest_root)

        def irreversible(mark: bool = True) -> None:
            nonlocal touched
            check_marker(dest_root, spec.dest.tier, spec.markers.get(spec.dest.tier))
            if (not touched and (spec.op == "remove" or spec.guard_serving)
                    and in_use is not None and in_use(dst_dir)):
                raise Released(f"an engine has a model in {spec.dest.dir} loaded")
            if not report.confirm():
                raise Lost
            if not touched:
                check_kept(kept, dest_root)
            # Before any file changes, no view an engine can see leads to it (issue 268).
            views.hide_for(dest_root, [
                f"{spec.dest.dir}/{p}" for p in
                (*(f.path for f in spec.files), *spec.delete_after)])
            touched = touched or mark

        def remove_older() -> None:
            """Delete the files only the older revision had, once the new ones are placed."""
            if not spec.delete_after:
                return
            irreversible()
            try:
                remove_files(dst_dir, [FileSpec(p, 0) for p in spec.delete_after], dest_root,
                             placed=[dst_dir / safe_relative(f.path) for f in spec.files])
            except OSError as e:
                raise _in_use_error(e, "removing the older revision's files", shares) from e

        def removed(_path: str) -> None:
            nonlocal touched
            touched = True

        if spec.op == "remove":
            # For a removal, touched means a file was deleted: a removal that failed before
            # deleting any leaves the copy as it was (issue 100).
            irreversible(mark=False)
            try:
                remove_files(dst_dir, spec.files, dest_root, removed)
            except OSError as e:
                raise _in_use_error(e, f"removing from {spec.dest.dir}", shares) from e
            return JobResult("done", touched=touched, bytes_done=spec.bytes)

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
            remove_older()
            return JobResult("done", hashes=hashes, touched=touched, bytes_done=spec.bytes)

        if spec.op not in ("copy", "download"):
            raise TransferError(f"this agent cannot run {spec.op} jobs")
        if not spec.staging:
            raise TransferError("the job has no staging folder")
        staging = inside(dest_root, spec.staging)

        def check_room(staying: int) -> None:
            """Release the job when the files it transfers, all but `staying` bytes, do not
            fit."""
            nonlocal bytes_kept
            bytes_kept = staying
            need = space_needed(spec.bytes - staying, margin)
            free = shutil.disk_usage(dest_root).free
            if free < need:
                raise Released(f"{spec.dest.tier} has {size_text(free)}{NO_SPACE}"
                               f"{size_text(need)} with a {margin:.0%} margin")

        def settle_kept() -> None:
            """Find the listed files that stay where they are, and check the free space for
            the others. Without room even if all of them stay, none is read."""
            nonlocal kept
            check_room(sum(f.size for f in spec.files if f.path in spec.reuse))
            if spec.reuse:
                kept = keep_unchanged(dst_dir, spec.files, spec.reuse, dest_root, progress,
                                      report.status)
                check_room(sum(k.size for k in kept.values()))

        hashes: dict[str, str] = {}
        if spec.op == "copy":
            if spec.source is None:
                raise TransferError("copy job has no source tier")
            src_root = _root(roots, spec.source.tier)
            check_marker(src_root, spec.source.tier, spec.markers.get(spec.source.tier))
            src_dir = inside(src_root, spec.source.dir)
            shares += [root for root in (src_root, dest_root) if mounts.on_share(root)]
            settle_kept()
            copy_verified(src_dir, staging, dst_dir, spec.files, progress, report.status,
                          before_place=irreversible, kept=kept)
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
            # After the rename, so a job that ends here leaves no staging nobody knows of.
            settle_kept()
            src = spec.fetch
            hashes = download_verified(
                lambda path, directory, rep: fetch(src.repo, src.revision, path, directory, rep),
                staging, dst_dir, spec.files, progress, checkpoint, report.status,
                before_place=irreversible, kept=kept)
        remove_older()
        return JobResult("done", hashes=hashes, touched=True, bytes_done=spec.bytes,
                         bytes_kept=bytes_kept)
    except Cancelled:
        if staging is not None:
            remove_staging(staging)  # a cancelled download does not resume either
        return JobResult("cancelled", "cancelled by the user", touched=touched, bytes_done=done)
    except Stopping:
        if staging is not None and spec.op == "copy":
            remove_staging(staging)
        return JobResult("released", "the agent stopped", touched=touched, bytes_done=done)
    except Released as e:
        return JobResult("released", str(e), touched=touched, bytes_done=done,
                         bytes_kept=bytes_kept)
    except Lost:
        if staging is not None and spec.op == "copy":
            remove_staging(staging)
        return JobResult("lost", "the service no longer confirms this claim",
                         touched=touched, bytes_done=done)
    except (TransferError, OSError) as e:
        # A share that goes away during copy staging leaves the target unchanged. Use
        # the normal release/back-off path. Once placement began we cannot assume
        # the previous copy is intact. Downloads may time out at the source instead.
        if (spec.op == "copy" and not touched and isinstance(e, OSError)
                and _share_gone(e, shares)):
            return JobResult("released", str(e)[:500], bytes_done=done)
        reason = (_too_long(e) if isinstance(e, OSError) else None) or e
        return JobResult("failed", str(reason)[:500], touched=touched, bytes_done=done,
                         temporary=_temporary(e, shares),
                         retry_after=getattr(e, "retry_after", None))

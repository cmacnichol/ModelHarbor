"""File operations for transfer jobs. No database access.

A copy or a download goes to a staging folder on the destination filesystem, outside the
folders an engine reads. Every file is checked against its sha256 (or its size when the lock
has no hash), and only then do the files reach the model folder (see `place`).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CHUNK = 8 * 1024 * 1024


class TransferError(RuntimeError):
    pass


class HashMismatch(TransferError):
    """An import's files disagree with the lock's sha256. `found` holds the sha256 of every
    file read where it was found, by its path under the found model's folder: what the
    service looks for the files' own commit with (issue 25)."""

    def __init__(self, message: str, found: dict[str, str]):
        super().__init__(message)
        self.found = found


class Cancelled(Exception):
    """The user cancelled the job while it was running."""


@dataclass(frozen=True)
class FileSpec:
    path: str  # relative to the artifact's folder, POSIX separators
    size: int
    sha256: str | None = None


def safe_relative(path: str) -> Path:
    """A lock's file path as a relative path, refusing anything that could leave the folder."""
    pure = PurePosixPath(path.replace("\\", "/"))
    if pure.is_absolute() or not pure.parts or any(p in ("..", "") for p in pure.parts) \
            or ":" in pure.parts[0]:
        raise TransferError(f"unsafe file path in the lock: {path!r}")
    return Path(*pure.parts)


# Open flags for a file created at a predictable name: never through a link (where the
# system has O_NOFOLLOW), and never with text-mode translation (Windows).
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def clear_leftover(path: Path) -> None:
    """Remove what a stopped run left at a predictable name: a file, or a link itself
    (never what it points to). A folder there raises IsADirectoryError."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(errno.EISDIR, f"a folder is in the way of {path.name}")
    os.unlink(path)


def open_new(path: Path, mode: int = 0o644) -> int:
    """Create `path` as a new regular file and return a descriptor open for writing. It is
    created exclusively and not through a link, so an entry already there is an error,
    never opened; call clear_leftover first."""
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | NOFOLLOW, mode)


def _write_hashed(src: Path, dst: Path,
                  progress: Callable[[int], None]) -> tuple[str, int]:
    """Copy `src` to `dst` as a new regular file, whatever stood there (see clear_leftover,
    open_new), hashing the bytes as they are written: one read of the source, none of the
    copy. Returns the sha256 and size of what was written. A file it created is removed
    when the copy fails; nothing else is."""
    digest, size = hashlib.sha256(), 0
    clear_leftover(dst)
    with src.open("rb") as fin:
        fd = open_new(dst)
        try:
            with os.fdopen(fd, "wb") as fout:
                while chunk := fin.read(CHUNK):
                    fout.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    progress(len(chunk))
                fout.flush()
                os.fsync(fout.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(dst)
            raise
    return digest.hexdigest(), size


def copy_new(src: Path, part: Path, size: int, sha256: str) -> None:
    """Copy `src` to the temporary name `part` (see _write_hashed) and check the bytes
    written against `sha256` and `size` before anything renames it. The temporary file is
    removed on any failure."""
    digest, written = _write_hashed(src, part, lambda n: None)
    if written != size or digest != sha256.lower():
        os.unlink(part)
        what = "came out the wrong size" if written != size else "does not match its sha256"
        raise TransferError(f"the copy of {src.name} {what}; nothing was moved")


def drop_links(folder: Path) -> None:
    """Unlink every link in `folder` and below, and `folder` itself when it is one: a
    staging folder kept for a retry has predictable names, and a link there would be
    written through or placed in the library. Regular files stay, so a retry resumes."""
    if folder.is_symlink():
        folder.unlink()
        return
    for top, dirs, names in os.walk(folder):  # links to folders are listed, not entered
        for name in dirs + names:
            entry = Path(top) / name
            if entry.is_symlink():
                entry.unlink()


def _copy_one(src: Path, dst: Path, spec: FileSpec, progress: Callable[[int], None]) -> None:
    if not src.is_file():
        raise TransferError(f"source file is missing: {spec.path}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    digest, size = _write_hashed(src, dst, progress)
    if spec.sha256 and digest != spec.sha256.lower():
        raise TransferError(f"sha256 mismatch for {spec.path}")
    if size != spec.size:
        raise TransferError(f"size mismatch for {spec.path}: {size} != {spec.size}")


def in_place(dst_dir: Path, rel: Path, size: int, sha256: str, stop_at: Path | None,
             progress: Callable[[int], None] = lambda n: None) -> str | None:
    """The sha256 of a file the destination folder already holds, when it is a regular file
    (not a link) inside the tier root `stop_at`, of the locked size, and its bytes hash to
    `sha256`: an unchanged file of the older revision this job replaces in place, kept
    where it is rather than transferred again (docs/tiering.md, "Applying an update").
    None otherwise; the caller then transfers it as usual. Reads, never writes."""
    path = dst_dir / rel
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size != size:
        return None
    if stop_at is not None:
        try:
            path.resolve().relative_to(stop_at.resolve())
        except (OSError, ValueError):
            return None
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    if digest.hexdigest() != sha256.lower():
        return None
    progress(size)
    return digest.hexdigest()


PLACING = ".modelharbor-place"


def place(staging: Path, dst_dir: Path, rels: list[Path]) -> None:
    """Move verified files from `staging` into the model folder `dst_dir`, then delete
    staging. Both are on one filesystem, so every step is a rename.

    A model folder that does not exist yet appears in one step: the files are gathered in a
    folder inside staging and that folder is renamed to `dst_dir`, so a reader sees no folder
    or the whole artifact, and a stop before the rename leaves nothing there. A folder that
    exists is shared (another variant of the repository, or the older revision this one
    replaces), so it cannot be swapped whole: the files are renamed into it one at a time,
    and a stop in between leaves some of them there under no verified copy record."""
    if dst_dir.exists():
        for rel in rels:
            final = dst_dir / rel
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging / rel, final)
    else:
        whole = staging / PLACING
        if whole.exists():
            shutil.rmtree(whole)
        for rel in rels:
            (whole / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging / rel, whole / rel)
        dst_dir.parent.mkdir(parents=True, exist_ok=True)
        os.rename(whole, dst_dir)
    remove_staging(staging)


def copy_verified(src_dir: Path, staging: Path, dst_dir: Path, files: list[FileSpec],
                  progress: Callable[[int], None] = lambda n: None,
                  status: Callable[[str], None] = lambda text: None,
                  before_place: Callable[[], None] = lambda: None,
                  reuse: dict[str, str] | None = None,
                  stop_at: Path | None = None) -> dict[str, str]:
    """Copy `files` from src_dir into `staging`, check each against the lock, then place
    them in dst_dir. Staging is deleted whether or not the copy succeeds: a copy does not
    resume. `status` receives a short line saying what is being done now. `before_place`
    runs just before the first file is renamed into place and may raise to stop.

    `reuse` maps lock paths to the sha256 the file already in dst_dir must have to be kept
    there (`in_place`) instead of copied. Returns the sha256 of the files kept."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    rels = [safe_relative(f.path) for f in files]
    reuse = reuse or {}
    kept: dict[str, str] = {}
    remove_staging(staging)
    try:
        moved = []
        for i, (spec, rel) in enumerate(zip(files, rels, strict=True), start=1):
            if spec.path in reuse:
                status(f"checking file {i} of {len(files)} already in place: {rel.name}")
                digest = in_place(dst_dir, rel, spec.size, reuse[spec.path], stop_at,
                                  progress)
                if digest is not None:
                    kept[spec.path] = digest
                    continue
            status(f"copying and verifying file {i} of {len(files)}: {rel.name}")
            _copy_one(src_dir / rel, staging / rel, spec, progress)
            moved.append(rel)
        status("moving the files into place")
        before_place()
        place(staging, dst_dir, moved)
    finally:
        remove_staging(staging)
    return kept


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _staged_ok(target: Path, spec: FileSpec) -> str | None:
    """The file's sha256 when it is complete and matches the lock, else None."""
    if not target.is_file() or target.stat().st_size != spec.size:
        return None
    digest = sha256_of(target)
    return digest if not spec.sha256 or digest == spec.sha256.lower() else None


def download_verified(fetch_one: Callable[[str, Path, Callable[[int], None]], None],
                      staging: Path, dst_dir: Path, files: list[FileSpec],
                      progress: Callable[[int], None] = lambda n: None,
                      checkpoint: Callable[[], None] = lambda: None,
                      status: Callable[[str], None] = lambda text: None,
                      before_place: Callable[[], None] = lambda: None,
                      reuse: dict[str, str] | None = None,
                      stop_at: Path | None = None) -> dict[str, str]:
    """Fetch `files` into `staging`, check each against the lock, then place them in
    dst_dir. Files a previous attempt left complete in staging are not fetched again, and
    neither are files `reuse` names that dst_dir already holds with the sha256 it gives
    (`in_place`): those stay where they are.
    Returns the sha256 of every file. `checkpoint` runs before each file and may raise to
    stop. On failure staging is kept so a retry resumes; nothing reaches dst_dir.

    `progress` is given exactly each file's size in total, whatever the source reports: a
    source may report more than it wrote (one that counts transferred and written bytes
    both) or less (a resumed file). `status` receives a short line saying what is being
    done now, including the work after the last byte arrives."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    rels = [safe_relative(f.path) for f in files]  # every path is checked before any fetch
    if staging.exists() or staging.is_symlink():
        drop_links(staging)  # the source's own partial files there are resumed, so no link
    hashes: dict[str, str] = {}
    total = len(files)
    reuse = reuse or {}
    moved = []
    for i, (spec, rel) in enumerate(zip(files, rels, strict=True), start=1):
        target = staging / rel
        if spec.path in reuse:
            status(f"checking file {i} of {total} already in place: {rel.name}")
            checkpoint()
            digest = in_place(dst_dir, rel, spec.size, reuse[spec.path], stop_at, progress)
            if digest is not None:
                hashes[spec.path] = digest
                if target.is_file() or target.is_symlink():
                    target.unlink()   # an earlier attempt's copy of it is not needed
                continue
        moved.append(rel)
        if target.is_file():
            status(f"checking file {i} of {total} from an earlier attempt: {rel.name}")
        checkpoint()
        digest = _staged_ok(target, spec)
        if digest is not None:
            progress(spec.size)
        else:
            counted = 0

            def capped(n: int, size: int = spec.size) -> None:
                nonlocal counted
                step = max(0, min(n, size - counted))
                counted += step
                if step:
                    progress(step)

            status(f"downloading file {i} of {total}: {rel.name}")
            checkpoint()
            fetch_one(spec.path, staging, capped)
            if not target.is_file():
                raise TransferError(f"the source did not deliver {spec.path}")
            if target.stat().st_size != spec.size:
                size = target.stat().st_size
                target.unlink()
                raise TransferError(f"size mismatch for {spec.path}: {size} != {spec.size}")
            progress(spec.size - counted)  # the file is whole: count what was not reported
            status(f"verifying file {i} of {total}: {rel.name}")
            checkpoint()
            digest = sha256_of(target)
            if spec.sha256 and digest != spec.sha256.lower():
                target.unlink()
                raise TransferError(f"sha256 mismatch for {spec.path}")
        hashes[spec.path] = digest
    status("moving the files into place")
    checkpoint()
    before_place()
    place(staging, dst_dir, moved)
    return hashes


def import_verified(src_dir: Path, dst_dir: Path, files: list[FileSpec],
                    on_disk: dict[str, str], stop_at: Path,
                    progress: Callable[[int], None] = lambda n: None,
                    status: Callable[[str], None] = lambda text: None,
                    before_move: Callable[[], None] = lambda: None,
                    keep: frozenset[str] | set[str] = frozenset()) -> dict[str, str]:
    """Check files that are already on the tier, then move them into dst_dir on the same
    filesystem. `on_disk` maps each lock path to where the file is under src_dir. A file not
    there is looked for at its place in dst_dir (another variant's import may have moved a
    shared file already). A lock path in `keep` is a file another copy needs where it is: it
    is copied into dst_dir (through a temporary name, hashed as it is written and checked
    before one rename) and left in place.
    Every file is hashed before any is moved, so a failure leaves the tier as it was.
    Returns the sha256 of every file. `status` may raise to stop; `before_move` runs just
    before the first file moves and may raise to stop.

    Confined to the tier root `stop_at`: a file, or a link, whose real place is outside it
    is refused before anything is hashed or moved, and so is a destination that resolves
    outside it (a linked folder in the way).

    A sha256 that disagrees does not stop the hashing: every file is read, nothing moves,
    and HashMismatch carries the hashes of the files read where they were found."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    root = stop_at.resolve()

    def confined(path: Path, what: str) -> None:
        real = path.resolve()
        if real != root and root not in real.parents:
            raise TransferError(f"{what} resolves outside the tier root")

    total = len(files)
    moves: list[tuple[Path, Path]] = []
    copies: list[tuple[Path, Path, FileSpec, str]] = []   # files another copy needs there
    hashes: dict[str, str] = {}
    found: dict[str, str] = {}   # path under src_dir -> sha256, for a mismatch report
    wrong: list[str] = []
    for i, spec in enumerate(files, start=1):
        final = dst_dir / safe_relative(spec.path)
        rel = safe_relative(on_disk.get(spec.path, spec.path))
        here = src_dir / rel
        src = here if here.is_file() else final
        status(f"verifying file {i} of {total}: {final.name}")
        if not src.is_file():
            raise TransferError(f"{spec.path} is not on the tier")
        confined(src, spec.path)
        confined(final, f"the library place of {spec.path}")
        if src.stat().st_size != spec.size:
            raise TransferError(
                f"size mismatch for {spec.path}: {src.stat().st_size} != {spec.size}")
        digest = sha256_of(src)
        if src == here:
            found[rel.as_posix()] = digest
        progress(spec.size)
        if spec.sha256 and digest != spec.sha256.lower():
            wrong.append(spec.path)
            continue
        hashes[spec.path] = digest
        if src != final:
            if spec.path in keep:
                copies.append((src, final, spec, digest))
            else:
                moves.append((src, final))
    if wrong:
        more = f" and {len(wrong) - 3} more" if len(wrong) > 3 else ""
        raise HashMismatch(f"sha256 mismatch for {', '.join(wrong[:3])}{more}", found)
    status("moving the files into the library folder")
    if moves or copies:
        before_move()
    # Kept files are copied to temporary names first, all of them, each hashed as it is
    # written and checked against the hash just read, so a copy that fails or comes out
    # different leaves nothing placed and nothing moved. Progress counted them once, above.
    parts: list[tuple[Path, Path]] = []
    try:
        for src, final, spec, digest in copies:
            final.parent.mkdir(parents=True, exist_ok=True)
            part = final.with_name(f".{final.name}.modelharbor-copy")
            copy_new(src, part, spec.size, digest)
            parts.append((part, final))
    except BaseException:
        for part, _ in parts:
            with contextlib.suppress(OSError):
                os.unlink(part)
        raise
    for part, final in parts:
        os.replace(part, final)
    for src, final in moves:
        final.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            # A cache snapshot links to its blob: the bytes move, the link goes.
            os.replace(src.resolve(), final)
            src.unlink()
        else:
            os.replace(src, final)
    remove_files(src_dir, [FileSpec(str(s.relative_to(src_dir).as_posix()), 0)
                           for s, _ in moves], stop_at)
    return hashes


def remove_staging(staging: Path) -> None:
    """Delete one job's staging folder, and the staging root when that leaves it empty. A
    link at the staging name is unlinked, never followed."""
    if staging.is_symlink():
        with contextlib.suppress(OSError):
            staging.unlink()
    shutil.rmtree(staging, ignore_errors=True)
    with contextlib.suppress(OSError):
        staging.parent.rmdir()


LITTER = (".DS_Store",)


def _clear_litter(folder: Path) -> None:
    """Files macOS writes on network shares (`.DS_Store`, `._*`) would keep a folder from
    being pruned. They are deleted only from a folder that holds nothing else."""
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    litter = [e for e in entries if e.is_file() and (e.name in LITTER or e.name.startswith("._"))]
    if litter and len(litter) == len(entries):
        for e in litter:
            with contextlib.suppress(OSError):
                e.unlink()


def remove_files(directory: Path, files: list[FileSpec], stop_at: Path) -> None:
    """Delete an artifact's files, then any folders left empty, up to but not including
    `stop_at` (the tier root). Other artifacts sharing the folder keep their files."""
    for spec in files:
        target = directory / safe_relative(spec.path)
        if target.is_file():
            target.unlink()
    stop = stop_at.resolve()
    folders = {directory / safe_relative(f.path).parent for f in files} | {directory}
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        current = folder
        while current.exists() and current.resolve() != stop and stop in current.resolve().parents:
            _clear_litter(current)
            try:
                current.rmdir()  # only succeeds when empty
            except OSError:
                break
            current = current.parent

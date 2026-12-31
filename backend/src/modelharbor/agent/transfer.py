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
import socket
import stat
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from modelharbor.filenames import filename_problem

CHUNK = 8 * 1024 * 1024
WINDOWS = os.name == "nt"
EXTENDED, EXTENDED_UNC = "\\\\?\\", "\\\\?\\UNC\\"


class TransferError(RuntimeError):
    """`temporary`: another attempt may succeed. `retry_after`: the seconds a source asked
    to be left alone."""

    def __init__(self, message: str, *, temporary: bool = False,
                 retry_after: float | None = None):
        super().__init__(message)
        self.temporary, self.retry_after = temporary, retry_after


_NETWORK_ERRNOS = frozenset({
    errno.ETIMEDOUT, errno.ECONNRESET, errno.ECONNABORTED, errno.ECONNREFUSED, errno.ENETDOWN,
    errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ESTALE})
# Windows: path or name gone from the network, unexpected network error, semaphore timeout.
_NETWORK_WINERRORS = frozenset({53, 59, 64, 121, 1231, 1232})


def network_error(e: BaseException) -> bool:
    """Whether an error is of the network or a timeout, so it may be gone at another try."""
    if isinstance(e, ConnectionError | TimeoutError | socket.gaierror):
        return True
    return isinstance(e, OSError) and (
        e.errno in _NETWORK_ERRNOS or getattr(e, "winerror", None) in _NETWORK_WINERRORS)


def long_path(path: Path) -> Path:
    """On Windows, `path` made absolute in extended-length form (`\\\\?\\`, `\\\\?\\UNC\\` for
    a network path), so a file under it opens past 260 characters whether or not the
    system allows long paths. Elsewhere, `path` as it is."""
    text = str(path)
    if not WINDOWS or text.startswith((EXTENDED, "\\\\.\\")):
        return path
    text = os.path.abspath(text)  # the prefixed form is taken literally: no `..`, no `/`
    if text.startswith("\\\\"):
        return Path(EXTENDED_UNC + text[2:])
    return Path(EXTENDED + text)


def plain_path(path: Path) -> Path:
    """`path` without the extended-length prefix."""
    text = str(path)
    if text.startswith(EXTENDED_UNC):
        return Path("\\\\" + text[len(EXTENDED_UNC):])
    if text.startswith(EXTENDED):
        return Path(text[len(EXTENDED):])
    return path


def real_path(path: Path) -> Path:
    """Where `path` really is, links followed, in plain form: a long path and its tier root
    compare like with like (resolving a prefixed path keeps the prefix, a plain one not)."""
    return plain_path(long_path(path).resolve())


def under(path: Path, root: Path) -> bool:
    """True when real path `path` is `root` or lies below it (both from real_path)."""
    return path == root or root in path.parents


def path_key(path: str) -> str:
    """A path as a volume that ignores case and Unicode form compares it."""
    return unicodedata.normalize("NFC", path).casefold()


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


def checked_relative(path: str) -> PurePosixPath:
    """Scan reports may flag nonportable names, but paths must stay in the tier."""
    pure = PurePosixPath(path.replace("\\", "/"))
    if pure.is_absolute() or not pure.parts or any(p in ("..", "") for p in pure.parts) \
            or PureWindowsPath(path).is_absolute() or "\x00" in path:
        raise TransferError(f"unsafe file path in the lock: {path!r}")
    return pure


def safe_relative(path: str) -> Path:
    """Only translate a checked, portable path to a native file operation."""
    if problem := filename_problem(path):
        raise TransferError(problem)
    return Path(*checked_relative(path).parts)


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
    when the copy fails; nothing else is. An error of the system names the file it was on,
    which a failed read or write does not by itself."""
    digest, size = hashlib.sha256(), 0
    at: Path | None = src
    clear_leftover(dst)
    with src.open("rb") as fin:
        fd = open_new(dst)
        try:
            with os.fdopen(fd, "wb") as fout:
                while chunk := fin.read(CHUNK):
                    at = dst
                    fout.write(chunk)
                    at = None   # not the copy's own files
                    digest.update(chunk)
                    size += len(chunk)
                    progress(len(chunk))
                    at = src
                at = dst
                fout.flush()
                os.fsync(fout.fileno())
        except BaseException as e:
            if isinstance(e, OSError) and e.filename is None and at is not None:
                e.filename = str(plain_path(at))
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
    # Asked with stat: from Python 3.14, is_file() also says no when a share does not answer.
    try:
        there = stat.S_ISREG(os.stat(src).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        there = False
    if not there:
        raise TransferError(f"source file is missing: {spec.path}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    digest, size = _write_hashed(src, dst, progress)
    if spec.sha256 and digest != spec.sha256.lower():
        raise TransferError(f"sha256 mismatch for {spec.path}")
    if size != spec.size:
        raise TransferError(f"size mismatch for {spec.path}: {size} != {spec.size}")


@dataclass(frozen=True)
class KeptFile:
    """A file a job leaves where it is, as it was when its hash was read."""

    target: Path
    size: int
    mtime_ns: int
    sha256: str


def _regular_inside(path: Path, root: Path) -> os.stat_result | None:
    """The status of `path` when it is a regular file, no link, whose real place is under
    `root` (from real_path); else None."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st if stat.S_ISREG(st.st_mode) and under(real_path(path), root) else None


def keep_unchanged(dst_dir: Path, files: list[FileSpec], reuse: Mapping[str, str],
                   stop_at: Path, progress: Callable[[int], None] = lambda n: None,
                   status: Callable[[str], None] = lambda text: None) -> dict[str, KeptFile]:
    """Which of `files` are already in `dst_dir` as the lock wants them, by lock path. `reuse`
    maps the lock paths to look at to the sha256 each must have: the unchanged files of the
    older revision this job replaces in place. One is kept when it is a regular file inside
    the tier root `stop_at`, of the locked size, and its bytes have that sha256; every other
    one is left out, and the caller transfers it. Writes nothing. A kept file's size goes to
    `progress` once it is checked; both callbacks may raise to stop."""
    root = real_path(stop_at)
    kept: dict[str, KeptFile] = {}
    for i, spec in enumerate(files, start=1):
        want = reuse.get(spec.path, "").lower()
        if not want or (spec.sha256 and spec.sha256.lower() != want):
            continue
        target = dst_dir / safe_relative(spec.path)
        status(f"checking file {i} of {len(files)}, already in place: {target.name}")
        try:
            st = _regular_inside(target, root)
            if st is None or st.st_size != spec.size:
                continue
            digest = hashlib.sha256()
            with target.open("rb") as f:
                while chunk := f.read(CHUNK):
                    digest.update(chunk)
                    progress(0)   # a cancel or a stop does not wait for a large file
        except OSError as e:
            if network_error(e):   # the share, not the file: nothing is known about it
                e.filename = e.filename or str(plain_path(target))
                raise
            continue
        if digest.hexdigest() == want:
            kept[spec.path] = KeptFile(target, st.st_size, st.st_mtime_ns, want)
            progress(spec.size)
    return kept


def check_kept(kept: Mapping[str, KeptFile], stop_at: Path) -> None:
    """Raise when a kept file is no longer as it was when it was hashed (by its size and
    modification time), or no longer a regular file inside the tier root. Called just before
    the first file changes: a download can take hours after that hash."""
    root = real_path(stop_at) if kept else stop_at
    for path, was in kept.items():
        st = _regular_inside(was.target, root)
        if st is None or (st.st_size, st.st_mtime_ns) != (was.size, was.mtime_ns):
            raise TransferError(f"{path} changed on the tier after it was checked; no file was "
                                "replaced")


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


def _moved(files: list[FileSpec], kept: Collection[str]) -> list[Path]:
    """The files a job places: all but those it keeps where they are."""
    return [safe_relative(f.path) for f in files if f.path not in kept]


def copy_verified(src_dir: Path, staging: Path, dst_dir: Path, files: list[FileSpec],
                  progress: Callable[[int], None] = lambda n: None,
                  status: Callable[[str], None] = lambda text: None,
                  before_place: Callable[[], None] = lambda: None,
                  kept: Collection[str] = ()) -> None:
    """Copy `files` from src_dir into `staging`, check each against the lock, then place
    them in dst_dir. Staging is deleted whether or not the copy succeeds: a copy does not
    resume. `status` receives a short line saying what is being done now. `before_place`
    runs just before the first file is renamed into place and may raise to stop. The lock
    paths in `kept` stay as they are in dst_dir (see keep_unchanged)."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    rels = [safe_relative(f.path) for f in files]
    remove_staging(staging)
    try:
        for i, (spec, rel) in enumerate(zip(files, rels, strict=True), start=1):
            if spec.path in kept:
                continue
            status(f"copying and verifying file {i} of {len(files)}: {rel.name}")
            _copy_one(src_dir / rel, staging / rel, spec, progress)
        status("moving the files into place")
        before_place()
        place(staging, dst_dir, _moved(files, kept))
    finally:
        remove_staging(staging)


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
                      kept: Mapping[str, KeptFile] | None = None) -> dict[str, str]:
    """Fetch `files` into `staging`, check each against the lock, then place them in
    dst_dir. Files a previous attempt left complete in staging are not fetched again.
    Returns the sha256 of every file. `checkpoint` runs before each file and may raise to
    stop. On failure staging is kept so a retry resumes; nothing reaches dst_dir. Files in
    `kept` stay as they are in dst_dir and are not fetched (see keep_unchanged).

    `progress` is given exactly each file's size in total, whatever the source reports: a
    source may report more than it wrote (one that counts transferred and written bytes
    both) or less (a resumed file). `status` receives a short line saying what is being
    done now, including the work after the last byte arrives."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    rels = [safe_relative(f.path) for f in files]  # every path is checked before any fetch
    if staging.exists() or staging.is_symlink():
        drop_links(staging)  # the source's own partial files there are resumed, so no link
    kept = kept or {}
    hashes = {path: k.sha256 for path, k in kept.items()}
    total = len(files)
    for i, (spec, rel) in enumerate(zip(files, rels, strict=True), start=1):
        if spec.path in kept:
            continue
        target = staging / rel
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
    place(staging, dst_dir, _moved(files, kept))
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
    root = real_path(stop_at)

    def confined(path: Path, what: str) -> None:
        if not under(real_path(path), root):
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
                           for s, _ in moves], stop_at, placed=[final for _, final in moves])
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


def remove_files(directory: Path, files: list[FileSpec], stop_at: Path,
                 removed: Callable[[str], None] = lambda path: None,
                 placed: Iterable[Path] = ()) -> None:
    """Delete an artifact's files, then any folders left empty, up to but not including
    `stop_at` (the tier root). Other artifacts sharing the folder keep their files.
    `removed` is called with each file's lock path once that file is deleted, so a caller
    knows whether a failure part way left some of them gone (issue 100).

    `placed` are files the job has just put in place. On a volume that ignores case, another
    spelling of such a name is that same file, and it is left alone (issue 324). A volume
    that tells the spellings apart has two files, and the one named in `files` goes."""
    kept: dict[str, list[Path]] = {}
    for path in placed:
        kept.setdefault(path_key(str(plain_path(path))), []).append(path)
    for spec in files:
        target = directory / safe_relative(spec.path)
        if target.is_file():
            twins = kept.get(path_key(str(plain_path(target))), ())
            if any(os.path.samefile(target, path) for path in twins):
                continue
            target.unlink()
            removed(spec.path)
    stop = real_path(stop_at)
    folders = {directory / safe_relative(f.path).parent for f in files} | {directory}
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        current = folder
        while current.exists() and (real := real_path(current)) != stop and under(real, stop):
            _clear_litter(current)
            try:
                current.rmdir()  # only succeeds when empty
            except OSError:
                break
            current = current.parent

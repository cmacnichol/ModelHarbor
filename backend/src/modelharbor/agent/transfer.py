"""File operations for transfer jobs. No database access.

A copy goes to a temp directory on the destination filesystem, every file is checked against
its sha256 (or its size when the lock has no hash), and only then is each file renamed into
place. A failed copy leaves nothing behind outside the temp directory, which is removed.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CHUNK = 8 * 1024 * 1024


class TransferError(RuntimeError):
    pass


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


def _copy_one(src: Path, dst: Path, spec: FileSpec, progress: Callable[[int], None]) -> None:
    if not src.is_file():
        raise TransferError(f"source file is missing: {spec.path}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    with src.open("rb") as fin, dst.open("wb") as fout:
        while chunk := fin.read(CHUNK):
            fout.write(chunk)
            digest.update(chunk)
            size += len(chunk)
            progress(len(chunk))
        fout.flush()
        os.fsync(fout.fileno())
    if spec.sha256 and digest.hexdigest() != spec.sha256.lower():
        raise TransferError(f"sha256 mismatch for {spec.path}")
    if size != spec.size:
        raise TransferError(f"size mismatch for {spec.path}: {size} != {spec.size}")


def copy_verified(src_dir: Path, dst_dir: Path, files: list[FileSpec], tag: str,
                  progress: Callable[[int], None] = lambda n: None) -> None:
    """Copy `files` from src_dir to dst_dir: temp directory, verify, then rename."""
    if not files:
        raise TransferError("the artifact has no locked file list")
    rels = [safe_relative(f.path) for f in files]
    tmp = dst_dir / f".modelharbor-{tag}.tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        for spec, rel in zip(files, rels, strict=True):
            _copy_one(src_dir / rel, tmp / rel, spec, progress)
        for rel in rels:
            final = dst_dir / rel
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp / rel, final)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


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
            try:
                current.rmdir()  # only succeeds when empty
            except OSError:
                break
            current = current.parent

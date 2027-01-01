"""How fast the drive under a tier reads (issue 366; docs/host-agent.md, "Read speed").

An agent writes a test file of its own into the model folder, reads it back with several
threads and past the file cache, and deletes it. The figure is kept in a small file on the same
drive, so a restart measures nothing again and another drive has none. In doubt there is no
figure: whoever judges a load by one that is too low takes a load from the drive for one from
memory.

Imports only the agent package and the standard library.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import errno
import json
import logging
import mmap
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from modelharbor.agent.mounts import filesystem, mount_info, on_share
from modelharbor.agent.transfer import NOFOLLOW, clear_leftover, open_new

if sys.platform != "win32":
    import fcntl

log = logging.getLogger("modelharbor.agent")

# + the agent's name. Both start with a dot, so no engine and no scan reads them.
TEST_PREFIX, KEPT_PREFIX = ".modelharbor-speedtest-", ".modelharbor-speed-"
SIZE = 4 * 1024**3
BLOCK = 8 * 1024**2      # one read or write; a multiple of every page and sector size
THREADS = 8              # engines read with several: MLX with 4 to 16
PASSES = 3               # the fastest counts
WRITE_LIMIT_S = 120.0    # a drive that needs longer is not measured
LOOK_S = 1.0             # how often a running test asks whether it has to give way
RETRY_HELD_S = 60.0      # after something else was going on
RETRY_FAILED_S = 1800.0  # after a test that failed, or a drive that cannot be measured
CACHED_SHARE = 0.01      # of the test file, that may be in the file cache

# Where the system is known to read past its file cache. Elsewhere it may say so and still
# read from memory, as a file system in memory or one with a cache of its own does.
FILESYSTEMS = {"darwin": ("apfs", "hfs"), "linux": ("ext4", "xfs")}

NOT_YET = "not measured yet: that waits until nothing else uses the host"


class Held(Exception):
    """Something else is going on, so there is no test now."""


class NotMeasured(Exception):
    """This drive gives no figure, or not today."""


def _name(prefix: str, agent: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in agent)[:60]
    return prefix + (safe or "agent")


def none(why: str) -> dict:
    """What a tier report says without a figure."""
    return {"read_speed": None, "read_speed_at": None, "read_speed_why": why}


def known(folder: Path, agent: str) -> dict | None:
    """The figure this agent kept on the drive, as a tier report has it. None when there is
    none, or when the drive has another size now: then it may be another one."""
    try:
        kept = json.loads((folder / _name(KEPT_PREFIX, agent)).read_text(encoding="utf-8"))
        speed, at, total = kept["bytes_per_s"], kept["measured"], kept["total"]
        if type(speed) is not int or speed <= 0 or total != shutil.disk_usage(folder).total:
            return None
        dt.datetime.fromisoformat(at)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"read_speed": speed, "read_speed_at": at, "read_speed_why": None}


def cannot(folder: Path) -> str | None:
    """Why no test can tell how fast the drive under `folder` reads, or None."""
    if on_share(folder) or (os.name == "nt" and mount_info(folder)[0]):
        return "it is a network share"
    if not hasattr(os, "preadv") or sys.platform not in FILESYSTEMS:
        return "the file cache cannot be kept out of a test on this system"
    kind = filesystem(folder)
    if kind not in FILESYSTEMS[sys.platform]:
        return f"the file cache cannot be kept out of a test on {kind or 'its file system'}"
    return None


def engines_hold(reports: list[dict]) -> str | None:
    """Why the engines of the host leave no time for a test, by a read of them just now. A
    model that is only loaded does not count: a front door may keep some loaded all the time."""
    for report in reports:
        name = report.get("name")
        if not report.get("reachable"):
            return f"cannot tell whether {name} is in use: it does not answer"
        sees_busy = ((report.get("capabilities") or {}).get("can") or {}).get("busy") is True
        for model in report.get("models") or []:
            if model.get("loading"):
                return f"{name} is loading a model"
            if model.get("busy"):
                return f"{name} is answering"
            if model.get("loaded") and not sees_busy:
                return f"cannot tell whether {name} is answering: it does not say"
        for engine in report.get("behind") or []:   # a front door's
            if engine.get("others", []) != []:
                return (f"cannot tell whether {engine.get('name')} behind {name} is answering "
                        "with a model that was not loaded through it")
    return None


def clear(folder: Path, agent: str) -> None:
    """Delete the test file of an agent that was killed during its test. It comes before the
    look at the free space, which that file may have used up."""
    clear_leftover(folder / _name(TEST_PREFIX, agent))


def no_room(folder: Path, high_water: float) -> str | None:
    """Why the test file has no room, or None: it must not fill the tier's drive above the
    share at which the tier counts as full."""
    usage = shutil.disk_usage(folder)
    if usage.total - usage.free + SIZE > usage.total * high_water:
        return f"the test file needs {SIZE / 1e9:.1f} GB, and the drive is nearly full"
    return None


def measure(folder: Path, agent: str, hold: Callable[[], str | None]) -> dict:
    """Measure the drive under `folder` and keep the figure there. `hold` says why something
    else goes first: it is asked before, every LOOK_S and at the end, on this thread, and then
    there is no figure (Held). Raises NotMeasured or OSError when there is none otherwise. The
    test file is gone in every case."""
    if why := cannot(folder):
        raise NotMeasured(why)
    halt = threading.Event()

    def look() -> None:
        if why := hold():
            raise Held(why)

    look()
    with ThreadPoolExecutor(1, "read-speed") as pool:
        test = pool.submit(_test, folder / _name(TEST_PREFIX, agent), halt)
        try:
            while not wait([test], LOOK_S).done:
                look()
            speed = test.result()
            look()
        finally:
            halt.set()   # the pool waits until the file is deleted
    kept = {"bytes_per_s": speed, "total": shutil.disk_usage(folder).total,
            "measured": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    path = folder / _name(KEPT_PREFIX, agent)
    clear_leftover(path)
    with os.fdopen(open_new(path), "w", encoding="utf-8") as f:
        json.dump(kept, f)
    log.info("%s reads %.2f GB per second", folder, speed / 1e9)
    return {"read_speed": speed, "read_speed_at": kept["measured"], "read_speed_why": None}


# ---------------------------------------------------------------- the test
def _test(path: Path, halt: threading.Event) -> int:
    """Bytes per second. A leftover of a stopped agent is removed first, never opened."""
    clear_leftover(path)
    os.close(open_new(path, 0o600))
    try:
        _write(path, halt)
        fd = _open_uncached(path, os.O_RDONLY)
        try:
            _check_uncached(fd)
            speed = max(_read(fd, halt) for _ in range(PASSES))
            _check_uncached(fd)
        finally:
            os.close(fd)
    finally:
        os.unlink(path)
    return speed


def _open_uncached(path: Path, flags: int) -> int:
    """Open the test file so that what is read or written does not go through the file cache."""
    if sys.platform == "linux":
        return os.open(path, flags | NOFOLLOW | os.O_DIRECT)
    fd = os.open(path, flags | NOFOLLOW)
    if sys.platform == "darwin":
        fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
    return fd


def _write(path: Path, halt: threading.Event) -> None:
    """Fill the file with random bytes, which nothing on the way can compress."""
    started = time.monotonic()
    fd = _open_uncached(path, os.O_WRONLY)
    try:
        with mmap.mmap(-1, BLOCK) as block:   # aligned, as uncached access needs it
            for offset in range(0, SIZE, BLOCK):
                if halt.is_set():
                    raise Held("stopped")
                if time.monotonic() - started > WRITE_LIMIT_S:
                    raise NotMeasured("the drive took too long to write the test file")
                block[:] = os.urandom(BLOCK)
                if os.pwrite(fd, block, offset) != BLOCK:
                    raise OSError(errno.EIO, "the test file was not written whole")
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(fd: int, halt: threading.Event) -> int:
    """Read the whole file once, with every thread taking the next block. Bytes per second."""
    offsets = iter(range(0, SIZE, BLOCK))
    lock = threading.Lock()

    def work() -> None:
        with mmap.mmap(-1, BLOCK) as block:
            while not halt.is_set():
                with lock:
                    offset = next(offsets, None)
                if offset is None:
                    return
                if os.preadv(fd, [block], offset) != BLOCK:
                    raise OSError(errno.EIO, "the test file was not read whole")
        raise Held("stopped")

    started = time.perf_counter()
    with ThreadPoolExecutor(THREADS, "read-speed-pass") as pool:
        for done in [pool.submit(work) for _ in range(THREADS)]:
            done.result()
    return int(SIZE / (time.perf_counter() - started))


def _check_uncached(fd: int) -> None:
    """The system was told to leave the file out of its cache. Whether it did is asked too: a
    figure from memory would be far too high."""
    share = cached_share(fd, SIZE)
    if share > CACHED_SHARE:
        raise NotMeasured(f"{share:.0%} of the test file was in the file cache")


def cached_share(fd: int, size: int) -> float:
    """How much of a file is in the file cache, from 0 to 1 (mincore). Reads none of it."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_long]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    at = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
    if at == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_errno(), "the file cache cannot be asked about the test file")
    try:
        pages = (ctypes.c_ubyte * (-(-size // mmap.PAGESIZE)))()
        if libc.mincore(at, size, pages) != 0:
            raise OSError(ctypes.get_errno(),
                          "the file cache cannot be asked about the test file")
        return sum(page & 1 for page in pages) / len(pages)
    finally:
        libc.munmap(at, size)

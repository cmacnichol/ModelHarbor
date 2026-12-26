"""Measured drive space per tier (issue 137): the free and total bytes of the volume behind
a tier's model folder, as each agent reports it, and a one-line summary for the tier.

A host agent sends `free` and `total` with its tier report (at hello, then with every
scheduled check). The local agent reads the volume itself, for a tier that has it ticked.
This module only reads what an agent reported (or the local volume's usage); the catalog's
byte budget arithmetic is separate (`tiers/policy.py`) and is shown beside it.
"""

from __future__ import annotations

import datetime as dt
import shutil
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from modelharbor.agent.spec import ACCESS_INTERVAL_S

# A host agent's report is old once three scheduled reports have been missed.
STALE_AFTER_S = 3 * ACCESS_INTERVAL_S
# The local agent's reading is reused for this long, so a page load does not hit a share each time.
LOCAL_CACHE_S = 30.0
# A request waits this long for a reading. A share that is gone can hang whoever looks at it, and
# every page asks for the tiers, so the reading runs on a thread of its own (issue 336).
LOCAL_WAIT_S = 1.0

_local_lock = threading.Lock()
_local_cache: dict[str, tuple[float, tuple[int, int] | None]] = {}
# The one reading under way for a folder, and until when a request waits for it.
_local_reads: dict[str, tuple[threading.Thread, float]] = {}


@dataclass(frozen=True)
class Space:
    """One volume's space as one agent reports it. `free` None: it reported none."""

    free: int | None = None
    total: int | None = None
    reported: dt.datetime | None = None   # when; None: not known
    stale: bool = False

    @property
    def known(self) -> bool:
        return self.free is not None


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)


def parse_reported(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(dt.datetime.fromisoformat(value))
    except ValueError:
        return None


def is_stale(reported: dt.datetime | None, now: dt.datetime) -> bool:
    """A report of unknown age (one from before agents stamped it) is not called stale."""
    return reported is not None and (now - reported).total_seconds() > STALE_AFTER_S


def from_report(info: dict | None, now: dt.datetime) -> Space:
    """The space in one tier's entry of an agent's last tier report."""
    info = info or {}
    free = info.get("free")
    total = info.get("total")
    reported = parse_reported(info.get("reported"))
    return Space(free=int(free) if free is not None else None,
                 total=int(total) if total else None,
                 reported=reported, stale=free is not None and is_stale(reported, now))


def _read_volume(path: str) -> None:
    usage: tuple[int, int] | None = None
    try:
        if Path(path).is_dir():
            u = shutil.disk_usage(path)
            usage = (u.free, u.total)
    except OSError:
        pass
    finally:
        with _local_lock:
            _local_cache[path] = (time.monotonic(), usage)
            _local_reads.pop(path, None)


def local_usage(path: str | None, now: dt.datetime) -> Space:
    """The local agent's reading of the volume holding `path` (a tier's local model folder).
    Nothing when the folder is not there or cannot be read. While it does not answer, the last
    reading with its own time, which gets old like a host agent's report; no second reading is
    started beside one that hangs."""
    if not path:
        return Space()
    reading = None
    with _local_lock:
        hit = _local_cache.get(path)
        if hit is None or time.monotonic() - hit[0] > LOCAL_CACHE_S:
            reading = _local_reads.get(path)
            if reading is None:
                thread = threading.Thread(target=_read_volume, args=(path,), daemon=True,
                                          name="modelharbor-drive-space")
                thread.start()
                reading = _local_reads[path] = (thread, time.monotonic() + LOCAL_WAIT_S)
    if reading is not None:
        thread, until = reading
        thread.join(max(0.0, until - time.monotonic()))
        hit = _local_cache.get(path)
    if hit is None or hit[1] is None:
        return Space()
    age = time.monotonic() - hit[0]
    reported = now if age <= LOCAL_CACHE_S else now - dt.timedelta(seconds=age)
    return Space(free=hit[1][0], total=hit[1][1], reported=reported,
                 stale=is_stale(reported, now))


def summary(spaces: Iterable[Space]) -> Space:
    """The tier's line: the volume with the least free space among the current reports;
    when every report is old, the least free of those, marked stale. Nothing known: empty."""
    known = [s for s in spaces if s.known]
    fresh = [s for s in known if not s.stale]
    pool = fresh or known
    if not pool:
        return Space()
    least = min(pool, key=lambda s: s.free)  # type: ignore[arg-type,return-value]
    return least if fresh else Space(least.free, least.total, least.reported, stale=True)


def warning(name: str, space: Space, high_water: float) -> str | None:
    """Why the tier's volume is nearly full: past the tier's high-water mark, by the disk
    itself. None when it is not, or when no current report says."""
    if not space.known or space.stale or not space.total:
        return None
    full = 1 - space.free / space.total  # type: ignore[operator]
    if full > high_water:
        return (f"{name}'s disk is {full:.0%} full ({(space.free or 0) / 1e9:.1f} GB free), "
                f"past the tier's high-water mark of {high_water:.0%}")
    return None

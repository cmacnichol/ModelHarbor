"""Calls on a tier's folder that may never return, under a deadline.

A call on a share that stopped answering cannot be cancelled: it returns when the operating
system says so. Both agents therefore look at a tier from a thread of its own and stop
waiting at the deadline (docs/host-agent.md, "Read and write checks")."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, wait
from typing import Any

TIMED_OUT = "tier access check timed out"
# The `write_why` of an agent run without --execute. The service reads it: no other field
# of a report tells a dry run.
DRY_RUN = "not checked: a dry run writes no file"


class Probes:
    """At most one call per name at a time. One that misses the deadline goes on by itself:
    its late result is dropped, and no second call for its name starts before it returned."""

    def __init__(self) -> None:
        self._calls: dict[str, Future[Any]] = {}
        self._lock = threading.Lock()

    def run(self, calls: Mapping[str, Callable[[float], Any]],
            timeout_s: float) -> dict[str, Any]:
        """Call each of `calls`, side by side, with the deadline (time.monotonic). Returns
        what each returned, or the OSError it raised: TimeoutError when it has not answered
        in time, or an earlier call for the name still blocks. Other errors are raised."""
        with self._lock:
            deadline = time.monotonic() + timeout_s
            started: dict[str, Future[Any]] = {}
            for name, call in calls.items():
                if name in self._calls and not self._calls[name].done():
                    continue
                future = self._calls[name] = started[name] = Future()
                threading.Thread(target=self._one, daemon=True, name=f"probe-{name}",
                                 args=(call, deadline, future)).start()
            # Never accept an old call that happens to finish during this pass.
            done, _ = wait(started.values(), timeout=max(0, deadline - time.monotonic()))
            out: dict[str, Any] = {}
            for name in calls:
                try:
                    if started.get(name) not in done:
                        raise TimeoutError(TIMED_OUT)
                    out[name] = started[name].result()
                except OSError as e:
                    out[name] = e
            return out

    @staticmethod
    def _one(call: Callable[[float], Any], deadline: float, future: Future[Any]) -> None:
        try:
            result = call(deadline)
            if time.monotonic() >= deadline:
                raise TimeoutError(TIMED_OUT)
            future.set_result(result)
        except Exception as e:
            future.set_exception(e)

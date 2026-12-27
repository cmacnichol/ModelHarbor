"""The host agent's loop: hello, claim, run, report, wait; the health ping and the engine
poll on their own threads (docs/host-agent.md, steps 5 and 10).

One job at a time. Imports only the agent package, httpx and the standard library."""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import platform
import secrets
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx

from modelharbor import __version__, buildinfo
from modelharbor.agent import engines as engine_io
from modelharbor.agent import executor, read_speed, views
from modelharbor.agent.client import Refused, ServiceClient, Unreachable
from modelharbor.agent.config import AgentConfig, TierPath
from modelharbor.agent.fetch import Fetch
from modelharbor.agent.mounts import mount_info
from modelharbor.agent.probes import TIMED_OUT, Probes
from modelharbor.agent.scan import pages, scan_tier
from modelharbor.agent.spec import (
    ACCESS_INTERVAL_S,
    MARKER_FILE,
    OPS,
    PROBE_PREFIX,
    PROTOCOL,
    REACH_RECHECK_S,
    SCAN_PAGE_FILES,
    SCAN_PAGE_MODELS,
    SPACE_CHANGE_BYTES,
    JobResult,
    JobSpec,
)
from modelharbor.agent.transfer import (
    NOFOLLOW,
    Cancelled,
    TransferError,
    clear_leftover,
    open_new,
    remove_staging,
)

log = logging.getLogger("modelharbor.agent")

CONFIRM_SHARE = 0.8   # an irreversible step needs an answer younger than 80% of the lease
REPORT_EVERY_S = 2.0


@dataclass
class Located:
    """Where a mapped tier is on this host: its root from agent.yml, the tier's folder from
    the service, and the model folder they make (docs/host-agent.md, "Tier paths")."""
    root: Path
    folder: str | None
    path: Path | None              # root joined with folder; None while the folder is unknown
    present: bool                  # the model folder is there (and the root mounted if asked)
    why: str | None = None         # why not
    mount: bool | None = None      # the root is a mount point; None: `mount: true` not set
    mount_source: str | None = None
    folder_missing: bool = False   # only the folder under a usable root is missing


def model_folder(root: Path, folder: str) -> Path:
    return root.joinpath(*[p for p in folder.split("/") if p])


def old_layout(name: str, root: Path, folder: str) -> str | None:
    """Why `root` looks like the model folder itself (agent.yml from before protocol 5),
    or None: the tier marker is in the root and not in the model folder, or the root's last
    part is the folder's and there is no such folder under it."""
    if not folder:
        return None
    last = folder.rstrip("/").rsplit("/", 1)[-1]
    path = model_folder(root, folder)
    try:
        marker_here = (root / MARKER_FILE).is_file() and not (path / MARKER_FILE).is_file()
        named = root.name.lower() == last.lower() and not path.is_dir()
    except OSError:
        return None
    if not (marker_here or named):
        return None
    fix = (f"remove the trailing {root.name!r} ({root.parent})" if root.name.lower() ==
           last.lower() else f"give the folder that holds {folder!r}")
    return (f"agent.yml gives the model folder of {name}, not its root: since protocol 5 a "
            f"tier's value is its root and the service adds the folder {folder!r}; {fix}")


def locate(name: str, tier: TierPath, folder: str | None) -> Located:
    """Find a mapped tier's model folder: the root is there (and a mount point where
    agent.yml says `mount: true`), the service gave the folder, agent.yml is not in the
    old layout, and the folder is there under the root. A root that is an empty local folder
    where a share should be mounted is "not present", never an empty tier."""
    root = tier.root
    path = model_folder(root, folder) if folder is not None else None
    out = Located(root=root, folder=folder, path=path, present=False)
    try:
        there = root.is_dir()
    except OSError as e:
        out.why = f"the root {root} cannot be opened: {str(e)[:200]}"
        return out
    if tier.mount:
        out.mount, out.mount_source = mount_info(root) if there else (False, None)
    if not there:
        out.why = f"the root {root} is not there"
        return out
    if tier.mount and not out.mount:
        out.why = f"the root {root} is not a mount point: the share is not mounted there"
        return out
    if folder is None or path is None:
        out.why = f"the service has not given the folder of {name}"
        return out
    out.why = old_layout(name, root, folder)
    if out.why is not None:
        return out
    try:
        out.present = path.is_dir()
    except OSError as e:
        out.why = f"the folder {path} cannot be opened: {str(e)[:200]}"
        return out
    if not out.present:
        out.why = f"the folder {folder!r} is not there under the root {root}"
        out.folder_missing = True
    return out


def _tier_info(name: str, tier: TierPath, loc: Located) -> dict:
    info: dict = {"root": str(loc.root), "folder": loc.folder,
                  "path": str(loc.path) if loc.path is not None else None,
                  "mount": loc.mount, "mount_source": loc.mount_source,
                  "present": loc.present, "marker": None, "storage": None,
                  "why": loc.why,
                  "free": None, "total": None, "read_only": tier.read_only}
    if loc.present and loc.path is not None:
        info["marker"] = executor.read_marker(loc.path)
        info["storage"] = executor.read_storage(loc.path)
        try:
            usage = shutil.disk_usage(loc.path)
            info["free"], info["total"] = usage.free, usage.total
        except OSError as e:
            # Not fatal for the report, but never silent (issue 125).
            log.warning("free space of %s not read at %s: %s", name, loc.path, e)
    return info


def tier_report(cfg: AgentConfig, folders: dict[str, str] | None = None,
                access: dict[str, dict] | None = None) -> dict[str, dict]:
    """One-shot report for the CLI. The running agent bounds its probes per tier."""
    return {n: {**_tier_info(n, t, locate(n, t, (folders or {}).get(n))),
                **((access or {}).get(n) or {})} for n, t in cfg.tiers.items()}


def reach_key(info: dict) -> tuple:
    """What decides whether the service has a tier reached, from one tier report entry:
    a report is sent again only when this changes (issue 117) or its free space moved
    enough (SPACE_CHANGE_BYTES)."""
    return (info.get("present"), info.get("marker"), info.get("storage"), info.get("why"),
            info.get("folder"), info.get("read"), info.get("write"))


def _speed_key(info: dict) -> tuple:
    return info.get("read_speed"), info.get("read_speed_at"), info.get("read_speed_why")


def reached(info: dict, marker_id: str | None) -> bool:
    """The tier is reached by this report as the service judges it: there, readable, with
    a marker that is the tier's (when its id is known here)."""
    marker = info.get("marker")
    return bool(info.get("present")) and marker is not None and info.get("read") is not False \
        and (marker_id is None or marker == marker_id)


# ------------------------------------------------------------------ read and write checks
def _reason(e: OSError) -> str:
    return (e.strerror or str(e) or type(e).__name__)[:200]


def probe_name(agent: str) -> str:
    """The write check's file name: fixed per agent, so a leftover one is recognised."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in agent)[:60]
    return PROBE_PREFIX + (safe or "agent")


def read_root(root: Path) -> None:
    """The read check: list the tier root and read the tier marker. Raises OSError. A
    missing marker is not a read failure: the reach check reports it."""
    with os.scandir(root) as entries:
        next(entries, None)
    with contextlib.suppress(FileNotFoundError):
        (root / MARKER_FILE).read_bytes()


def write_probe(root: Path, name: str) -> None:
    """The write check: create, write, read back and delete one small file in the tier
    root. Raises OSError naming the step that failed.

    The probe's name is predictable, so an existing entry there is never opened: a
    leftover is unlinked first (which removes a symlink or hard link itself, never what it
    points to; a folder there fails the check), then the probe is created exclusively. A
    probe that cannot be created exclusively fails the check; it is never overwritten."""
    probe = root / name
    data = secrets.token_hex(16).encode()
    created = False
    step = "remove a leftover probe file"
    try:
        clear_leftover(probe)
        step = "create the probe file"
        fd = open_new(probe, 0o600)
        created = True
        step = "write the probe file"
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        step = "read the probe file back"
        fd = os.open(probe, os.O_RDONLY | NOFOLLOW)
        try:
            back = os.read(fd, len(data) + 1)
        finally:
            os.close(fd)
        if back != data:
            raise OSError(errno.EIO, "the probe file read back different bytes")
        step = "delete the probe file"
        os.unlink(probe)
    except OSError as e:
        if created and step != "delete the probe file":
            with contextlib.suppress(OSError):
                os.unlink(probe)  # only the file this check created
        raise OSError(e.errno, f"{_reason(e)} ({step})") from e


def check_access(root: Path, probe: str, read_only: bool = False,
                 write: bool = True, *, deadline: float | None = None,
                 held: Callable[[], bool] | None = None) -> dict:
    """Run the read check and, unless the tier is read-only for this agent or `write` is
    off (a dry run, which changes no file), the write check on a tier root that is there.
    True, False with the operating system's reason, or None when not checked. `held`, asked
    last: work began on the tier, so nothing is written and the answer has no `write`."""
    out: dict = {"read": None, "read_why": None, "write": None, "write_why": None}
    try:
        read_root(root)
        out["read"] = True
    except OSError as e:
        out["read"], out["read_why"] = False, _reason(e)
    if read_only:
        out["write_why"] = "read-only for this agent"
    elif deadline is not None and time.monotonic() >= deadline:
        out["write_why"] = f"not checked: {TIMED_OUT}"
    elif not write:
        out["write_why"] = "not checked: a dry run writes no file"
    elif held is not None and held():
        del out["write"], out["write_why"]
    else:
        try:
            write_probe(root, probe)
            out["write"] = True
        except OSError as e:
            out["write"], out["write_why"] = False, _reason(e)
    return out


def observe(path: Path, info: dict, due: bool, held: Callable[[], bool],
            changed: Callable[[dict], bool], full: Callable[[], dict], deadline: float) -> None:
    """One look at a model folder that is there, for either agent: list it and read its
    marker, then run the `full` check when it is due or the look `changed` what was last
    said. A look writes no file. The full check does, so it is left out while a job or scan
    runs on the tier (`held`, issue 303). `info` comes with the last write result and gets
    what is seen."""
    # Cached stat and marker reads can outlive an outage. Test the directory even if its
    # marker and mount look unchanged.
    try:
        read_root(path)
        info.update(read=True, read_why=None)
    except OSError as e:
        info.update(read=False, read_why=_reason(e))
    if not held() and time.monotonic() < deadline and (due or changed(info)):
        info.update(full())


class AgentReport:
    """Progress reports for one claimed job, and the confirmation before each
    irreversible step (docs/host-agent.md, "Claims and leases")."""

    def __init__(self, agent: Agent, spec: JobSpec, total: int):
        self.agent, self.spec, self.total = agent, spec, total
        self.done = 0
        self.step: str | None = None
        self.last_sent = 0.0
        self.lost = False

    def _send(self) -> None:
        try:
            out = self.agent.client.progress(self.spec.job, self.spec.claim, self.done,
                                             self.step)
        except Unreachable:
            return
        except Refused as e:
            if e.status in (401, 409):
                self.lost = True
            return
        self.agent.answered()
        if out.get("cancel"):
            self.agent.cancel.set()

    def _check(self) -> None:
        if self.agent.cancel.is_set():
            raise Cancelled
        if self.lost or self.agent.silent_for() >= CONFIRM_SHARE * self.agent.lease_s:
            raise executor.Lost

    def progress(self, n: int) -> None:
        self.done += n
        if time.monotonic() - self.last_sent >= REPORT_EVERY_S:
            self.last_sent = time.monotonic()
            self._send()
        self._check()

    def status(self, text: str) -> None:
        self.step = text
        self._send()
        self._check()

    def checkpoint(self) -> None:
        self._send()
        self._check()

    def confirm(self) -> bool:
        """Ask the service now; without an answer, wait and retry while the last answer is
        younger than 80% of the lease. False once it is not."""
        while not self.lost:
            self._send()
            if self.lost:
                return False
            if self.agent.silent_for() < 1.0:
                return True
            remaining = CONFIRM_SHARE * self.agent.lease_s - self.agent.silent_for()
            if remaining <= 0:
                return False
            if self.agent.stop.wait(min(5.0, remaining)):
                return False
        return False


class Agent:
    def __init__(self, cfg: AgentConfig, client: ServiceClient, fetch: Fetch | None = None,
                 execute: bool = False, access_s: float = ACCESS_INTERVAL_S,
                 reach_s: float = REACH_RECHECK_S):
        self.cfg, self.client, self.fetch, self.execute = cfg, client, fetch, execute
        self.stop = threading.Event()
        self.cancel = threading.Event()
        self.need_hello = threading.Event()
        self.refused = threading.Event()   # the token was refused: claim nothing
        self.started = time.monotonic()
        self._answered = time.monotonic()
        self.poll_s, self.ping_s, self.lease_s, self.engine_s = 10.0, 30.0, 600.0, 15.0
        self.job: JobSpec | None = None
        self.guard_reason: str | None = None   # why the serving guard last held a job
        self.scan: dict | None = None   # the scan being run: {"scan", "claim", "tier"}
        self.cleaned: list[int] = []
        self._threads: list[threading.Thread] = []
        self._ping_failed = False
        # The read and write checks: the last result per tier and when it was taken.
        self.access_s = access_s
        self.access: dict[str, dict] = {}
        self._checked: dict[str, float] = {}
        self._reports: dict[str, dict] = {}
        self.probe_timeout_s = 10.0
        self._probes = Probes()
        self._access_lock = threading.Lock()
        self.access_wake = threading.Event()   # a job ended: full checks held back may be due
        # Tiers the user set read-only for this agent on the Tiers page (issue 32), as the
        # service last said: treated like `read_only: true` in agent.yml, except that the
        # tier report's `read_only` stays agent.yml's own.
        self.service_read_only: set[str] = set()
        # Each mapped tier's folder under its root, as the service last said (protocol 5).
        self.folders: dict[str, str] = {}
        # Each mapped tier's marker id, as the service last said.
        self.markers: dict[str, str] = {}
        # The tier report the service last took (issue 117): reach_key per tier, and the
        # tiers it does not have reached. Every `reach_s` the tiers are looked at again.
        self.reach_s = reach_s
        self._sent: dict[str, tuple] = {}
        self._sent_free: dict[str, int | None] = {}   # free bytes per tier in that report
        self._down: set[str] = set()
        self._resend = False
        # Views (issue 268): a pass is due at the start and after each job; where the last
        # one was; False once the service answered that it has no such route.
        self._views_due = True
        self._views_last = 0.0
        self._views_root: Path | None = None
        self._views_known = True
        # Read speed (issue 366): why a tier has none and when to try again, and False once
        # the service answered that it does not know it.
        self._speed_why: dict[str, str] = {}
        self._speed_next: dict[str, float] = {}
        self._speed_known = True
        self._sent_speed: dict[str, tuple] = {}
        self._report_lock = threading.RLock()

    def read_only(self, name: str) -> bool:
        """This agent writes nothing on the tier: agent.yml or the Tiers page says so."""
        tier = self.cfg.tiers.get(name)
        return bool(tier is not None and tier.read_only) or name in self.service_read_only

    def learn_read_only(self, names) -> None:
        """The service's list of tiers set read-only for this agent. A tier whose setting
        changed is checked again at once."""
        new = {str(n) for n in names or []}
        changed = new ^ self.service_read_only
        self.service_read_only = new
        if changed:
            with self._access_lock:
                for name in changed:
                    self._checked.pop(name, None)
            self.access_wake.set()

    def learn_folders(self, folders: dict) -> bool:
        """The service's folder for each tier. True when one changed: checks run again."""
        new = {str(k): str(v) for k, v in (folders or {}).items() if v is not None}
        changed = {n for n in set(new) | set(self.folders)
                   if new.get(n) != self.folders.get(n)}
        self.folders = new
        if changed:
            with self._access_lock:
                for name in changed:
                    self._checked.pop(name, None)
            self.access_wake.set()
        return bool(changed)

    def fetch_tiers(self) -> None:
        """Ask the service, before the checks of each hello, for each mapped tier's folder
        (the model folder is the root joined with it) and which tiers it set read-only for
        this agent. Without an answer the folders already known are kept."""
        try:
            known = self.client.tiers(list(self.cfg.tiers)).get("tiers") or {}
        except (Unreachable, Refused) as e:
            log.debug("tier info not read: %s", e)
            return
        self.learn_folders({n: (info or {}).get("folder") for n, info in known.items()})
        self.learn_markers({n: (info or {}).get("marker_id") for n, info in known.items()})
        self.learn_read_only(n for n, info in known.items() if (info or {}).get("read_only"))

    def learn_markers(self, markers: dict) -> None:
        self.markers.update({str(k): str(v) for k, v in (markers or {}).items() if v})

    def locate(self, name: str, folder: str | None = None) -> Located | None:
        """Where a mapped tier is on this host, with the service's folder (or `folder`)."""
        tier = self.cfg.tiers.get(name)
        if tier is None:
            return None
        return locate(name, tier, folder if folder is not None else self.folders.get(name))

    def model_folders(self, folders: dict[str, str] | None = None) -> dict[str, Path]:
        """Each mapped tier's model folder, where the service gave its folder."""
        given = {**self.folders, **(folders or {})}
        return {name: model_folder(t.root, given[name]) for name, t in self.cfg.tiers.items()
                if name in given}

    # ------------------------------------------------------------ timing
    def answered(self) -> None:
        self._answered = time.monotonic()

    def silent_for(self) -> float:
        return time.monotonic() - self._answered

    # ------------------------------------------------------------ access checks
    def _look(self, name: str, folder: str | None, due: bool, held: bool,
              deadline: float) -> dict:
        """Produce one self-contained observation. Only the caller updates shared state.
        `held`: a job or scan runs on the tier, so nothing is written to it."""
        tier = self.cfg.tiers[name]
        loc = locate(name, tier, folder)
        info = _tier_info(name, tier, loc)
        path = loc.path
        if not loc.present or path is None:
            info.update(read=None, read_why=f"not checked: {loc.why}",
                        write=None, write_why=None)
            return info
        info.update(self.access.get(name, {}))
        observe(path, info, due, lambda: held, lambda i: reach_key(i) != self._sent.get(name),
                lambda: check_access(path, probe_name(self.cfg.name), self.read_only(name),
                                     write=self.execute, deadline=deadline), deadline)
        info.update(self._speed_of(name, path))
        return info

    def run_checks(self, force: bool = False, names: list[str] | None = None,
                   *, look: bool = False) -> list[str]:
        """Run due checks, also checking for reach changes on a short pass. A blocked
        kernel call cannot be cancelled. Keep at most one daemon probe per tier,
        discard late results and let the other tiers report under one deadline.

        A tier that a running job or scan uses is only looked at: a share that stops
        answering hangs the job as well, so nothing else would say so (issue 303). Its full
        check, whether scheduled or called for by a change, waits until the work ends."""
        job, scan = self.job, self.scan
        busy = set(job.tiers) if job else set()
        if scan:
            busy.add(scan["tier"])
        now = time.monotonic()
        ran = []
        with self._access_lock:
            pending: dict[str, bool] = {}
            looks: dict[str, Callable[[float], dict]] = {}
            for name in self.cfg.tiers:
                if names is not None and name not in names:
                    continue
                last = self._checked.get(name)
                due = name not in busy and (
                    force or last is None or now - last >= self.access_s)
                if not due and not look:
                    continue
                pending[name] = due
                looks[name] = partial(self._look, name, self.folders.get(name), due,
                                      name in busy)
            seen = self._probes.run(looks, self.probe_timeout_s)
            for name, due in pending.items():
                info = seen[name]
                if isinstance(info, OSError):
                    tier = self.cfg.tiers[name]
                    folder = self.folders.get(name)
                    path = model_folder(tier.root, folder) if folder is not None else None
                    info = _tier_info(name, tier, Located(tier.root, folder, path, False,
                                                          _reason(info)))
                if due or reach_key(info) != self._sent.get(name):
                    ran.append(name)
                    if name in busy:
                        self._checked.pop(name, None)   # its full check is owed
                    else:
                        self._checked[name] = now
                found = {k: info.get(k) for k in ("read", "read_why", "write", "write_why")}
                if name in busy and not info.get("present"):
                    # No write check follows while the work runs: keep the last result, for
                    # when the tier is back before that.
                    before = self.access.get(name, {})
                    found.update({k: before.get(k) for k in ("write", "write_why")})
                self.access[name] = found
                self._reports[name] = info
        return ran

    def _taken(self, report: dict[str, dict]) -> None:
        """The service took this tier report: remember what it says per tier."""
        self._resend = False
        self._sent = {name: reach_key(info) for name, info in report.items()}
        self._sent_free = {name: info.get("free") for name, info in report.items()}
        self._sent_speed = {name: _speed_key(info) for name, info in report.items()}
        self._down = {name for name, info in report.items()
                      if not reached(info, self.markers.get(name))}

    def _space_moved(self, least: int) -> bool:
        """A tier's free space, as last looked at, is `least` bytes or more away from what
        the service last took (or was read in only one of the two)."""
        for name, info in self._reports.items():
            free, sent = info.get("free"), self._sent_free.get(name)
            if free != sent and (free is None or sent is None or abs(free - sent) >= least):
                return True
        return False

    def _speed_moved(self) -> bool:
        """What is said of a tier's read speed is not what the service last took."""
        return any(_speed_key(info) != self._sent_speed.get(name)
                   for name, info in self._reports.items())

    def report_access(self) -> bool:
        """Send a scheduled report only if full checks are due."""
        return self._report_checks(look=False)

    def report_reach(self, names: list[str] | None = None,
                     least: int = SPACE_CHANGE_BYTES) -> bool:
        """Send a report on a reach change, when a tier's free space moved by `least` bytes
        or more, or when full checks are due."""
        return self._report_checks(look=True, names=names, least=least)

    def _report_checks(self, look: bool, names: list[str] | None = None,
                       least: int = SPACE_CHANGE_BYTES) -> bool:
        with self._report_lock:
            checked = self.run_checks(names=names, look=look)
            if not (checked or self._resend or self._space_moved(least)
                    or self._speed_moved()):
                return False
            report = self._reports.copy()
            # A lost answer does not tell us whether the service took the report.
            self._resend = True
            self.client.access(report)
            self.answered()
            self._taken(report)
            for name in checked:
                log.info("tier %s: %s", name, "reached" if name not in self._down else
                         f"not reached ({report[name].get('why') or 'see the tier report'})")
            return True

    def recheck(self, names: list[str], least: int = SPACE_CHANGE_BYTES) -> None:
        """After a job on these tiers ended, or a scan failed: report a tier whose state or
        free space changed. A report that cannot be sent now is sent by the access loop."""
        try:
            self.report_reach(names, least)
        except (Unreachable, Refused) as e:
            log.debug("tier report not sent: %s", e)

    def access_pass(self) -> bool:
        """One pass of the access loop: the scheduled checks when due, otherwise a look at
        each tier's root, mount, folder, marker and free space (no file written), with a
        report only when one changed. A tier in use by a job or scan gets the look alone.
        True when a report was sent."""
        return self.report_reach()

    def _access_loop(self) -> None:
        while not self.stop.is_set():
            # Every `reach_s`, so a share that goes away, or comes back, is seen soon.
            if self.access_wake.wait(min(self.access_s, self.reach_s)):
                self.access_wake.clear()
            if self.stop.is_set():
                break
            if self.refused.is_set():
                continue  # the token or the protocol was refused: report nothing
            try:
                self.access_pass()
            except (Unreachable, Refused) as e:
                log.debug("access report not sent: %s", e)

    # ------------------------------------------------------------ calls
    def hello(self) -> dict:
        with self._report_lock:
            self.fetch_tiers()
            self.run_checks(force=True)
            build = buildinfo.THIS
            body = {"version": __version__, "commit": build.commit,
                    "commit_note": build.commit_note,
                    "protocol": PROTOCOL, "ops": list(OPS),
                    "os": f"{platform.system()} {platform.release()}",
                    "tiers": self._reports.copy(),
                    "running": [self.job.job] if self.job else [],
                    "cleaned": self.cleaned, "engines": self.cfg.engines}
            out = self.client.hello(body)
            self.learn_markers(out.get("markers") or {})
            self._taken(body["tiers"])
        self.cleaned = []
        self.answered()
        self.poll_s = float(out.get("poll_interval_s", self.poll_s))
        self.ping_s = float(out.get("ping_interval_s", self.ping_s))
        self.lease_s = float(out.get("lease_s", self.lease_s))
        self.engine_s = float(out.get("engine_interval_s", self.engine_s))
        self.need_hello.clear()
        # The service may be a newer one now.
        self._views_due = self._views_known = self._speed_known = True
        if "folders" in out and self.learn_folders(out["folders"]):
            self.need_hello.set()   # the folders changed since GET tiers: report again
        self.do_cleanup(out.get("cleanup") or [])
        for job in out.get("released") or []:
            log.info("job %s was released: this agent restarted", job)
        return out

    def do_cleanup(self, entries: list[dict]) -> None:
        """Delete the staging folders the service listed, and nothing else."""
        roots = self.model_folders()
        for e in entries:
            root = roots.get(e.get("tier", ""))
            if root is None or not self.execute or self.read_only(e.get("tier", "")):
                continue  # the service lists no read-only tier; never delete there anyway
            try:
                if root.is_dir():
                    remove_staging(executor.inside(root, e["folder"]))
                self.cleaned.append(int(e["id"]))
            except (TransferError, OSError, KeyError, ValueError) as err:
                log.warning("staging %s not deleted: %s", e.get("folder"), err)

    # ------------------------------------------------------------ threads
    def _ping_loop(self) -> None:
        while not self.stop.is_set():
            self.ping_once()
            self.stop.wait(self.ping_s)

    def ping_once(self) -> None:
        """One health ping, and what its answer says (cancel, hello, read-only tiers)."""
        job, scan = self.job, self.scan
        body = {"state": "stopping" if self.stop.is_set() else
                ("running" if job or scan else "idle"),
                "job": job.job if job else None, "claim": job.claim if job else None,
                "scan": scan["scan"] if scan else None,
                "scan_claim": scan["claim"] if scan else None,
                "version": __version__, "uptime_s": round(time.monotonic() - self.started)}
        try:
            out = self.client.ping(body)
            if self._ping_failed:
                log.info("the service answers again")
            self._ping_failed = False
            self.answered()
            self.ping_s = float(out.get("ping_interval_s", self.ping_s))
            if out.get("cancel"):
                self.cancel.set()
            if out.get("hello"):
                self.need_hello.set()
            if "read_only" in out:
                self.learn_read_only(out["read_only"])
        except Unreachable as e:
            if not self._ping_failed:
                log.warning("the service does not answer the ping: %s", e)
            self._ping_failed = True
        except Refused as e:
            if e.status == 401:
                if not self.refused.is_set():
                    log.error("the service refused this agent's token: it was replaced "
                              "or revoked. Claiming nothing until restarted with a "
                              "valid token")
                self.refused.set()

    def engine_reports(self, http: httpx.Client | None = None) -> list[dict]:
        return engine_io.read_all(self.cfg.engines, self.model_folders(), http)

    def poll_engines(self, http: httpx.Client | None = None) -> None:
        self.client.engines(self.engine_reports(http), self.engine_s)
        if self.execute:
            for config in self.cfg.engines:
                if config["type"] != "omlx":
                    continue
                engine = engine_io.Engine.from_dict(config)
                if engine.front_door:   # the front door has it rescan (issue 242)
                    continue
                task = self.client.claim_refresh(engine.name, engine.url)
                if task:
                    ok = engine_io.refresh_omlx(engine, immediate=task["immediate"] is True,
                                                http=http)
                    self.client.finish_refresh(task["claim"], task["change"], ok)

    def _engine_loop(self) -> None:
        while not self.stop.is_set():
            if self.cfg.engines:
                try:
                    self.poll_engines()
                except (Unreachable, Refused) as e:
                    log.debug("engine report not sent: %s", e)
            self.stop.wait(self.engine_s)

    def _in_use(self, folder: Path) -> bool:
        """A fresh engine read before a removal or serving replacement (step 10)."""
        if self.job is None or (not self.cfg.engines and not self.job.guard_serving):
            return False
        job = self.job

        def read() -> list[dict]:
            return engine_io.read_all(self.cfg.engines, self.model_folders(job.folders),
                                      counters=False)

        if not job.guard_serving:
            reports = read()
        else:
            try:
                reason, reports = engine_io.clear_to_change(
                    read, lambda *said: self.client.serving_guard(job.job, job.claim, *said),
                    self.cfg.engines, job.by_user)
            except (Unreachable, Refused) as e:
                raise executor.Released("cannot confirm the serving guard") from e
            if reason:
                self.guard_reason = reason
                raise executor.Released(reason)
        return engine_io.loaded_under(reports, self.job.dest.tier,
                                      self.job.dest.dir, self.job.alias)

    # ------------------------------------------------------------ jobs
    def run_job(self, spec: JobSpec) -> JobResult:
        self.job, total = spec, spec.bytes
        self.cancel.clear()
        report = AgentReport(self, spec, total)
        log.info("job %s: %s %s on %s", spec.job, spec.op, spec.dest.dir, spec.dest.tier)
        dest = self.cfg.tiers.get(spec.dest.tier)
        try:
            missing = [f"{name}: {loc.why}" for name in spec.tiers
                       if (loc := self.locate(name, spec.folders.get(name))) is not None
                       and not loc.present]
            if dest is not None and self.read_only(spec.dest.tier):
                # Every op writes its destination; the service should never route it here.
                where = "agent.yml" if dest.read_only else "set on the Tiers page"
                result = JobResult("released", f"{spec.dest.tier} is read-only for agent "
                                               f"{self.cfg.name} ({where})")
            elif missing:
                result = JobResult("released", "; ".join(missing))
            else:
                result = executor.run(spec, self.model_folders(spec.folders), report,
                                      self.fetch, in_use=self._in_use, stop=self.stop)
        finally:
            self.job = None
            self.access_wake.set()  # the job's tiers may have a full check due
        self.finish(spec, result)
        if result.status in ("released", "failed"):
            # A root, mount, folder or marker that went away is reported now, not at the
            # next scheduled check (issue 117); nothing is sent when no tier changed.
            self.recheck(spec.tiers)
        elif result.status in ("done", "cancelled"):
            # It took or made room: whatever waits for room is judged by what is free now.
            self.recheck(spec.tiers, least=1)
        return result

    def finish(self, spec: JobSpec, result: JobResult) -> None:
        """Send the result until the service answers. A refusal means the job was retried
        or claimed again meanwhile; the agent has already stopped touching its files."""
        if result.status == "lost":
            log.warning("job %s stopped: %s", spec.job, result.reason)
            return
        delay = 2.0
        while True:
            try:
                out = self.client.finish(spec.job, spec.claim, result.to_dict())
                self.answered()
                # The guard's reason can quote the front door's answer, which is not logged.
                why = ("the serving guard held it; the job shows why"
                       if result.reason and result.reason == self.guard_reason
                       else result.reason)
                log.info("job %s: %s%s", spec.job, out.get("state"), f" ({why})" if why else "")
                return
            except Refused as e:
                log.warning("job %s: the service refused the result (%s)", spec.job, e)
                return
            except Unreachable:
                if self.stop.is_set() and delay > 30:
                    log.warning("job %s: stopping before the service took the result",
                                spec.job)
                    return
                time.sleep(min(delay, 60))
                delay *= 2

    # ------------------------------------------------------------ views
    def tend_views(self, force: bool = False) -> None:
        """Make the views the serving tier needs and clear away the others (agent/views.py):
        due at the start, after each job, when one was found broken and every EVERY_S;
        otherwise the service says whether one is missing. Only between jobs."""
        if not self.execute:
            return
        try:
            if self._views_root is not None and views.hide_broken(self._views_root):
                force = True
        except (TransferError, OSError) as e:
            log.warning("views not checked: %s", e)
        started = time.monotonic()
        self._views_due = (self._views_due or force
                           or started - self._views_last >= views.EVERY_S)
        if not self._views_known:
            return
        try:
            claimed = self.client.claim_views(self._views_due)
            self.answered()
            if not claimed:
                return   # not this agent's tier, a job is running there, or nothing to do
            tended, whole = self._views_pass(claimed, started)
            self.client.report_views(claimed["claim"], tended.made, tended.problems)
            self._views_due, self._views_last = not whole, started
        except Refused as e:
            if e.status in (404, 405):
                self._views_known = False   # an older service: it is offered no such build
            else:
                log.warning("views: the service refused: %s", e)
        except Unreachable as e:
            log.debug("views not reported: %s", e)

    def _views_pass(self, claimed: dict, started: float) -> tuple[views.Tended, bool]:
        """What the pass left, and whether the tier could be worked on."""
        name = str(claimed["tier"])
        loc = self.locate(name, claimed.get("folder"))
        if loc is None or not loc.present or loc.path is None:
            why = loc.why if loc is not None and loc.why else "the tier's folder is not there"
            return views.none_made(claimed, why), False
        if self.read_only(name):
            return views.none_made(claimed, f"{name} is read-only for this agent"), False
        try:
            executor.check_marker(loc.path, name, claimed.get("marker"))
        except executor.Released as e:
            return views.none_made(claimed, str(e)), False
        self._views_root = loc.path
        return views.run_pass(loc.path, claimed, started, self.stop), True

    # ------------------------------------------------------------ read speed
    def _speed_of(self, name: str, folder: Path) -> dict:
        """What a tier report says of how fast the tier's drive reads (issue 366)."""
        if found := read_speed.known(folder, self.cfg.name):
            return found
        if not self.execute:
            return read_speed.none("not measured: a dry run writes no file")
        if self.read_only(name):
            return read_speed.none("not measured: read-only for this agent")
        return read_speed.none(self._speed_why.get(name, read_speed.NOT_YET))

    def measure_speed(self) -> None:
        """With nothing else to do: measure one tier's drive that has no figure. A job or scan
        that comes meanwhile waits until the test has given way. A tier that had to wait or
        failed is tried again later."""
        now = time.monotonic()
        for name in self.cfg.tiers:
            info = self._reports.get(name) or {}
            if not self._speed_known or info.get("read_speed") or self.read_only(name) \
                    or now < self._speed_next.get(name, 0.0) \
                    or not reached(info, self.markers.get(name)):
                continue
            loc = self.locate(name)
            if loc is None or not loc.present or loc.path is None:
                continue
            why, wait_s = self._try_speed(name, loc.path)
            if not self._speed_known:
                return
            if why:
                self._speed_why[name] = why
            self._speed_next[name] = time.monotonic() + wait_s
            self.recheck([name])   # the figure, or why there is none
            return

    def _try_speed(self, name: str, folder: Path) -> tuple[str | None, float]:
        """Why there is no figure (None: there is one now), and how long until the next try."""
        said: dict = {}

        def hold() -> str | None:
            if self.stop.is_set():
                return "this agent is stopping"
            try:
                said.update(self.client.read_test(name))
            except Unreachable:
                return "the service does not answer"
            except Refused as e:
                self._speed_known = self._speed_known and e.status not in (404, 405)
                return "the service refused it"
            self.answered()
            return said.get("hold") or read_speed.engines_hold(engine_io.read_all(
                self.cfg.engines, self.model_folders(), counters=False))

        try:
            if why := read_speed.cannot(folder):
                raise read_speed.NotMeasured(why)
            read_speed.clear(folder, self.cfg.name)
            if why := hold():
                raise read_speed.Held(why)
            if why := read_speed.no_room(folder, float(said.get("high_water") or 0)):
                raise read_speed.NotMeasured(why)
            read_speed.measure(folder, self.cfg.name, hold)
            return None, read_speed.RETRY_FAILED_S
        except read_speed.Held as e:
            return f"not measured yet: {e}", read_speed.RETRY_HELD_S
        except read_speed.NotMeasured as e:
            return f"not measured: {e}", read_speed.RETRY_FAILED_S
        except Exception as e:   # whatever it was, the agent's work goes on
            log.warning("the read speed of %s was not measured", name, exc_info=True)
            why = _reason(e) if isinstance(e, OSError) else type(e).__name__
            return f"not measured: {why}", read_speed.RETRY_FAILED_S

    # ------------------------------------------------------------ scans
    def run_scan(self, desc: dict) -> str:
        """Run one scan the service gave this agent: check the tier marker, list the tier
        with the scanner the local agent uses, and report the found models in pages. Reads
        only. Returns how it ended: done, failed, cancelled, lost or stopped. A failed scan
        reports its tier again when the tier's state changed (issue 117)."""
        ended = self._run_scan(desc)
        if ended == "failed":
            self.recheck([str(desc["tier"])])
        return ended

    def _run_scan(self, desc: dict) -> str:
        scan_id, claim, tier = int(desc["scan"]), str(desc["claim"]), str(desc["tier"])
        self.scan = {"scan": scan_id, "claim": claim, "tier": tier}
        self.cancel.clear()
        last = time.monotonic()
        log.info("scan %s: listing %s", scan_id, tier)

        def progress() -> None:
            try:
                out = self.client.scan_progress(scan_id, claim, f"listing {tier}")
            except Unreachable:
                return
            except Refused as e:
                if e.status in (401, 404, 409):
                    raise executor.Lost from e
                return
            self.answered()
            if out.get("cancel"):
                self.cancel.set()

        def check() -> None:
            nonlocal last
            if self.stop.is_set():
                raise executor.Stopping
            if time.monotonic() - last >= REPORT_EVERY_S:
                last = time.monotonic()
                progress()
            if self.cancel.is_set():
                raise Cancelled
            if self.silent_for() >= CONFIRM_SHARE * self.lease_s:
                raise executor.Lost  # the service would expire the lease: stop

        try:
            loc = self.locate(tier, desc.get("folder"))
            if loc is None:
                raise executor.Released(f"this agent has no root for {tier}")
            if not loc.present or loc.path is None:
                raise executor.Released(f"the folder of {tier} is not there: {loc.why}")
            executor.check_marker(loc.path, tier, desc.get("marker"))
            found = scan_tier(loc.path, set(desc.get("covered") or []), check)
            check()
            # The bounds are spec.py's, shared with the service; it may ask for smaller.
            files = max(1, min(int(desc.get("page_files") or SCAN_PAGE_FILES),
                               SCAN_PAGE_FILES))
            models = max(1, min(int(desc.get("page_models") or SCAN_PAGE_MODELS),
                                SCAN_PAGE_MODELS))
            chunks = pages(found, files, models)
            for i, chunk in enumerate(chunks):
                out = self._scan_page(scan_id, claim, i, [f.to_dict() for f in chunk],
                                      final=i == len(chunks) - 1)
                if out.get("cancel"):
                    raise Cancelled
            log.info("scan %s: %d found model(s) reported", scan_id, len(found))
            return "done"
        except Cancelled:
            log.info("scan %s: cancelled", scan_id)
            return "cancelled"
        except executor.Lost:
            log.warning("scan %s stopped: the service no longer confirms it", scan_id)
            return "lost"
        except executor.Stopping:
            return "stopped"  # the next hello queues it again
        except (executor.Released, TransferError, OSError) as e:
            log.warning("scan %s failed: %s", scan_id, e)
            with contextlib.suppress(executor.Lost, Refused, Unreachable):
                self._scan_page(scan_id, claim, 0, [], error=str(e)[:500])
            return "failed"
        finally:
            self.scan = None
            self.access_wake.set()

    def _scan_page(self, scan_id: int, claim: str, page: int, found: list[dict],
                   final: bool = False, error: str | None = None) -> dict:
        """Send report page number `page` (from 0 within the claim), retrying while the
        service does not answer and the claim is still young enough. A retry of a page the
        service already has is acknowledged, not counted twice. A refusal of the claim
        stops the scan (Lost)."""
        delay = 1.0
        while True:
            try:
                out = self.client.scan_report(scan_id, claim, page, found, final, error)
                self.answered()
                return out
            except Refused as e:
                if e.status in (401, 404, 409):
                    raise executor.Lost from e
                raise TransferError(f"the service refused the scan report: {e}") from e
            except Unreachable:
                if self.stop.is_set() or self.silent_for() >= CONFIRM_SHARE * self.lease_s:
                    raise executor.Lost from None
                self.stop.wait(min(delay, 30))
                delay *= 2

    def once(self) -> bool:
        """One pass: claim a scan, else a job, and run it. True when one ran."""
        if self.need_hello.is_set():
            self.hello()
        if not self.execute:
            job = self.client.next_job()
            if job:
                log.info("dry run: would claim job %s (%s %s to %s); claiming nothing",
                         job["job"], job["op"], job["artifact"], job["tier"])
            return False
        self.tend_views()
        try:
            scan = self.client.claim_scan()
            if scan:
                self.answered()
                self.run_scan(scan)
                return True
            out = self.client.claim(self.cleaned)
        except Unreachable:
            # The service may have claimed a job or scan whose answer was lost: say hello
            # again, so it releases claims this agent is not running.
            self.need_hello.set()
            raise
        self.cleaned = []
        self.answered()
        if not out:
            self.measure_speed()
            return False
        self.do_cleanup(out.get("cleanup") or [])
        self.run_job(JobSpec.from_dict(out["spec"]))
        self.tend_views(force=True)
        return True

    def start_threads(self) -> None:
        for target, name in ((self._ping_loop, "ping"), (self._engine_loop, "engines"),
                             (self._access_loop, "access")):
            t = threading.Thread(target=target, name=f"modelharbor-agent-{name}", daemon=True)
            t.start()
            self._threads.append(t)

    def run(self) -> None:
        """Until stopped: hello (retried while the service does not answer), then claim and
        run jobs one at a time."""
        while not self.stop.is_set():
            try:
                self.hello()
                break
            except Unreachable as e:
                log.warning("the service does not answer hello: %s", e)
            except Refused as e:
                log.error("hello refused: %s", e)
                if e.status == 426 or e.status == 401:
                    self.refused.set()
                    break
            self.stop.wait(self.poll_s)
        self.start_threads()
        while not self.stop.is_set():
            ran = False
            if not self.refused.is_set():
                try:
                    ran = self.once()
                except Unreachable as e:
                    log.warning("the service does not answer: %s", e)
                except Refused as e:
                    if e.status == 401:
                        self.refused.set()
                    log.warning("refused: %s", e)
            if not ran:
                self.stop.wait(self.poll_s)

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
import stat
import threading
import time
from pathlib import Path

from modelharbor import __version__
from modelharbor.agent import engines as engine_io
from modelharbor.agent import executor
from modelharbor.agent.client import Refused, ServiceClient, Unreachable
from modelharbor.agent.config import AgentConfig, TierPath
from modelharbor.agent.fetch import Fetch
from modelharbor.agent.spec import (
    ACCESS_INTERVAL_S,
    MARKER_FILE,
    OPS,
    PROBE_PREFIX,
    PROTOCOL,
    JobResult,
    JobSpec,
)
from modelharbor.agent.transfer import Cancelled, TransferError, remove_staging

log = logging.getLogger("modelharbor.agent")

CONFIRM_SHARE = 0.8   # an irreversible step needs an answer younger than 80% of the lease
REPORT_EVERY_S = 2.0


def presence(tier: TierPath) -> tuple[bool, str | None]:
    """Whether a mapped tier's folder is there (and mounted, where the map says so)."""
    try:
        present = tier.path.is_dir()
    except OSError as e:
        return False, str(e)[:200]
    if present and tier.mount and os.name != "nt" and not os.path.ismount(tier.path):
        return False, "not a mount point: the share is not mounted"
    return present, None if present else "the folder is not there"


def tier_report(cfg: AgentConfig, access: dict[str, dict] | None = None) -> dict[str, dict]:
    """Each tier in the map: path, present, the marker found, free and total bytes, and,
    when `access` is given, the last read and write checks."""
    out: dict[str, dict] = {}
    for name, tier in cfg.tiers.items():
        present, why = presence(tier)
        info: dict = {"path": str(tier.path), "present": present, "marker": None, "why": why,
                      "free": None, "total": None, "read_only": tier.read_only}
        if present:
            info["marker"] = executor.read_marker(tier.path)
            try:
                usage = shutil.disk_usage(tier.path)
                info["free"], info["total"] = usage.free, usage.total
            except OSError:
                pass
        if access is not None:
            info.update(access.get(name) or {})
        out[name] = info
    return out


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


# Never follow a link at the probe's name, and open files as bytes on Windows.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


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
        try:
            st = os.lstat(probe)
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISDIR(st.st_mode):
                raise OSError(errno.EISDIR, "a folder is in the way of the probe file")
            os.unlink(probe)
        step = "create the probe file"
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600)
        created = True
        step = "write the probe file"
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        step = "read the probe file back"
        fd = os.open(probe, os.O_RDONLY | _NOFOLLOW)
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
                 write: bool = True) -> dict:
    """Run the read check and, unless the tier is read-only for this agent or `write` is
    off (a dry run, which changes no file), the write check on a tier root that is there.
    True, False with the operating system's reason, or None when not checked."""
    out: dict = {"read": None, "read_why": None, "write": None, "write_why": None}
    try:
        read_root(root)
        out["read"] = True
    except OSError as e:
        out["read"], out["read_why"] = False, _reason(e)
    if read_only:
        out["write_why"] = "read-only for this agent"
    elif not write:
        out["write_why"] = "not checked: a dry run writes no file"
    else:
        try:
            write_probe(root, probe)
            out["write"] = True
        except OSError as e:
            out["write"], out["write_why"] = False, _reason(e)
    return out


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
                 execute: bool = False, access_s: float = ACCESS_INTERVAL_S):
        self.cfg, self.client, self.fetch, self.execute = cfg, client, fetch, execute
        self.stop = threading.Event()
        self.cancel = threading.Event()
        self.need_hello = threading.Event()
        self.refused = threading.Event()   # the token was refused: claim nothing
        self.started = time.monotonic()
        self._answered = time.monotonic()
        self.poll_s, self.ping_s, self.lease_s, self.engine_s = 10.0, 30.0, 600.0, 15.0
        self.job: JobSpec | None = None
        self.cleaned: list[int] = []
        self._threads: list[threading.Thread] = []
        self._ping_failed = False
        # The read and write checks: the last result per tier and when it was taken.
        self.access_s = access_s
        self.access: dict[str, dict] = {}
        self._checked: dict[str, float] = {}
        self._access_lock = threading.Lock()
        self.access_wake = threading.Event()   # a job ended: suspended checks may be due

    # ------------------------------------------------------------ timing
    def answered(self) -> None:
        self._answered = time.monotonic()

    def silent_for(self) -> float:
        return time.monotonic() - self._answered

    # ------------------------------------------------------------ access checks
    def run_checks(self, force: bool = False) -> list[str]:
        """Check the tiers whose last check is older than the interval (all of them with
        `force`), skipping tiers that are not there and the tiers of the running job: a job
        suspends its tiers' checks until it ends. Returns the tiers checked."""
        busy = set(self.job.tiers) if self.job else set()
        ran = []
        with self._access_lock:
            for name, tier in self.cfg.tiers.items():
                if name in busy:
                    continue
                now = time.monotonic()
                last = self._checked.get(name)
                if not force and last is not None and now - last < self.access_s:
                    continue
                present, why = presence(tier)
                if present:
                    # A dry run (no --execute) changes no file: read check only.
                    self.access[name] = check_access(tier.path, probe_name(self.cfg.name),
                                                     tier.read_only, write=self.execute)
                else:
                    self.access[name] = {"read": None, "read_why": f"not checked: {why}",
                                         "write": None, "write_why": None}
                self._checked[name] = now
                ran.append(name)
        return ran

    def report_access(self) -> bool:
        """The scheduled report: run the checks that are due and, when any ran, send the
        tier report. True when it was sent."""
        if not self.run_checks():
            return False
        self.client.access(tier_report(self.cfg, self.access))
        self.answered()
        return True

    def _access_loop(self) -> None:
        while not self.stop.is_set():
            if self.access_wake.wait(min(self.access_s, 60.0)):
                self.access_wake.clear()
            if self.stop.is_set():
                break
            try:
                self.report_access()
            except (Unreachable, Refused) as e:
                log.debug("access report not sent: %s", e)

    # ------------------------------------------------------------ calls
    def hello(self) -> dict:
        self.run_checks(force=True)
        body = {"version": __version__, "protocol": PROTOCOL, "ops": list(OPS),
                "os": f"{platform.system()} {platform.release()}",
                "tiers": tier_report(self.cfg, self.access),
                "running": [self.job.job] if self.job else [],
                "cleaned": self.cleaned, "engines": self.cfg.engines}
        out = self.client.hello(body)
        self.cleaned = []
        self.answered()
        self.poll_s = float(out.get("poll_interval_s", self.poll_s))
        self.ping_s = float(out.get("ping_interval_s", self.ping_s))
        self.lease_s = float(out.get("lease_s", self.lease_s))
        self.engine_s = float(out.get("engine_interval_s", self.engine_s))
        self.need_hello.clear()
        self.do_cleanup(out.get("cleanup") or [])
        for job in out.get("released") or []:
            log.info("job %s was released: this agent restarted", job)
        return out

    def do_cleanup(self, entries: list[dict]) -> None:
        """Delete the staging folders the service listed, and nothing else."""
        roots = self.cfg.roots
        for e in entries:
            root = roots.get(e.get("tier", ""))
            if root is None or not self.execute:
                continue
            try:
                if root.is_dir():
                    remove_staging(executor.inside(root, e["folder"]))
                self.cleaned.append(int(e["id"]))
            except (TransferError, OSError, KeyError, ValueError) as err:
                log.warning("staging %s not deleted: %s", e.get("folder"), err)

    # ------------------------------------------------------------ threads
    def _ping_loop(self) -> None:
        while not self.stop.is_set():
            job = self.job
            body = {"state": "stopping" if self.stop.is_set() else
                    ("running" if job else "idle"),
                    "job": job.job if job else None, "claim": job.claim if job else None,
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
            self.stop.wait(self.ping_s)

    def engine_reports(self) -> list[dict]:
        return engine_io.read_all(self.cfg.engines, self.cfg.roots)

    def _engine_loop(self) -> None:
        while not self.stop.is_set():
            if self.cfg.engines:
                try:
                    self.client.engines(self.engine_reports(), self.engine_s)
                except (Unreachable, Refused) as e:
                    log.debug("engine report not sent: %s", e)
            self.stop.wait(self.engine_s)

    def _in_use(self, folder: Path) -> bool:
        """A fresh read of this host's engines just before a removal (step 10)."""
        if not self.cfg.engines or self.job is None:
            return False
        reports = engine_io.read_all(self.cfg.engines, self.cfg.roots, counters=False)
        return engine_io.loaded_under(reports, self.job.dest.tier,
                                      self.job.dest.dir)

    # ------------------------------------------------------------ jobs
    def run_job(self, spec: JobSpec) -> JobResult:
        self.job, total = spec, spec.bytes
        self.cancel.clear()
        report = AgentReport(self, spec, total)
        log.info("job %s: %s %s on %s", spec.job, spec.op, spec.dest.dir, spec.dest.tier)
        dest = self.cfg.tiers.get(spec.dest.tier)
        try:
            if dest is not None and dest.read_only:
                # Every op writes its destination; the service should never route it here.
                result = JobResult("released", f"{spec.dest.tier} is read-only for agent "
                                               f"{self.cfg.name} (agent.yml)")
            else:
                result = executor.run(spec, self.cfg.roots, report, self.fetch,
                                      in_use=self._in_use, stop=self.stop)
        finally:
            self.job = None
            self.access_wake.set()  # the job's tiers' checks may run again
        self.finish(spec, result)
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
                log.info("job %s: %s%s", spec.job, out.get("state"),
                         f" ({result.reason})" if result.reason else "")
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

    def once(self) -> bool:
        """One pass: claim a job and run it. True when a job ran."""
        if self.need_hello.is_set():
            self.hello()
        if not self.execute:
            job = self.client.next_job()
            if job:
                log.info("dry run: would claim job %s (%s %s to %s); claiming nothing",
                         job["job"], job["op"], job["artifact"], job["tier"])
            return False
        try:
            out = self.client.claim(self.cleaned)
        except Unreachable:
            # The service may have claimed a job whose answer was lost: say hello again,
            # so it releases claims this agent is not running.
            self.need_hello.set()
            raise
        self.cleaned = []
        self.answered()
        if not out:
            return False
        self.do_cleanup(out.get("cleanup") or [])
        self.run_job(JobSpec.from_dict(out["spec"]))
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

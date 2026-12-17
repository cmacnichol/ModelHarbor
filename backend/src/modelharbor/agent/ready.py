"""`modelharbor-agent ready <alias> --port <port> -- <command...>`: llama-swap's `cmd` for a
model (docs/host-agent.md, "Making a model ready for llama-swap").

It asks the agent daemon on loopback (`ready_listen` in agent.yml) to make the alias ready
on the serving tier, answers llama-swap's health check on the engine's port with a non-200
status and the move's progress while it waits, then frees the port and runs the engine
command in its place. With --hold it stays after a successful launch.
It holds no token and sends none: the daemon talks to the service.
It reads, copies and removes no model file.

It also watches the process that started it (llama-swap): when that process has gone, a
wait ends at once with EXIT_PARENT and frees the port, and on Windows an engine `ready`
runs is stopped as well (see `Parent`).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("modelharbor.agent.ready")

# Exit codes of `ready` itself. Once the command runs, the exit code is the command's.
EXIT_USAGE = 2      # bad arguments, no daemon address
EXIT_REFUSED = 3    # the request was refused, or the move blocked, failed or was cancelled
EXIT_TIMEOUT = 4    # --timeout passed before the copy was verified
EXIT_DAEMON = 5     # the daemon is not reachable, or its listener is not configured
EXIT_PORT = 6       # the health port could not be bound, or was not free again in time
EXIT_PARENT = 7     # the process that started `ready` (llama-swap) has gone
PARENT_POLL_S = 0.5  # how often the watcher looks at the parent
PARENT_GRACE_S = 2.0  # how long a call to the daemon may hold `ready` once the parent has gone
# Kept out of the command's environment: the engine has no use for the agent's token.
TOKEN_VARS = ("MODELHARBOR_AGENT_TOKEN", "MODELHARBOR_AGENT_TOKEN_FILE")
WAITING = ("pending", "queued", "running", "waiting_room", "waiting_agent")


class Stop(Exception):
    """`ready` ends without running the command."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class DaemonDown(Exception):
    pass


class DaemonRefused(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(f"{status}: {error}")
        self.status, self.error = status, error


class Daemon:
    """The agent daemon's ready listener. No credential, no proxy from the environment."""

    def __init__(self, address: tuple[str, int], timeout: float = 30,
                 http: httpx.Client | None = None):
        host, port = address
        self.base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        self._http = http or httpx.Client(timeout=timeout, trust_env=False)

    def _call(self, method: str, params: dict | None = None, body: dict | None = None) -> dict:
        try:
            r = self._http.request(method, self.base + "/ready", params=params, json=body)
        except httpx.HTTPError as e:
            raise DaemonDown(f"the agent daemon at {self.base} did not answer "
                             f"({type(e).__name__})") from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if r.status_code != 200:
            raise DaemonRefused(r.status_code, str(data.get("error") or r.reason_phrase))
        return data

    def make(self, alias: str) -> dict:
        return self._call("POST", body={"alias": alias})

    def follow(self, alias: str, move: int | None) -> dict:
        params: dict = {"alias": alias}
        if move is not None:
            params["move"] = move
        return self._call("GET", params=params)


# ------------------------------------------------------------------ standard streams
def _to_null(name: str) -> None:
    """Point sys.stdout or sys.stderr at the null device, so later writes and the
    interpreter's flush at exit succeed. The file descriptor itself is redirected where it
    can be, so the logging handler, which holds the same stream object, goes there too."""
    stream = getattr(sys, name)
    try:
        fd = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, fd)
        finally:
            os.close(null)
        stream.flush()      # what the failed write left in the buffer goes to the null device
        return
    except (OSError, ValueError, AttributeError):
        pass
    setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115


def _dead(e: BaseException) -> bool:
    """A write that failed because nobody reads the stream any more: a pipe without a
    reader (BrokenPipeError on POSIX; EINVAL or EPIPE on Windows) or a closed file."""
    return isinstance(e, (OSError, ValueError)) and not isinstance(e, UnicodeError)


def say(text: str) -> None:
    """One line on standard error, which llama-swap reads through a pipe. When llama-swap
    has been killed the pipe has no reader: the line is lost, and the stream is pointed at
    the null device, so neither this write nor the flush at interpreter exit (which makes
    Python exit with 120) changes `ready`'s exit code (issue 179)."""
    try:
        print(f"modelharbor-agent ready: {text}", file=sys.stderr, flush=True)
    except Exception as e:
        if not _dead(e):
            raise
        _to_null("stderr")


def settle_streams() -> None:
    """Flush stdout and stderr before `ready` returns its exit code; a stream nobody reads
    any more is pointed at the null device instead of failing the exit (issue 179)."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            continue
        try:
            stream.flush()
        except Exception as e:
            if not _dead(e):
                raise
            _to_null(name)


# ------------------------------------------------------------------ the health answer
@dataclass
class State:
    progress: float = 0.0
    message: str = "starting"
    lock: threading.Lock = field(default_factory=threading.Lock)

    def set(self, progress: float, message: str) -> None:
        with self.lock:
            self.progress, self.message = progress, message

    def body(self) -> bytes:
        with self.lock:
            return json.dumps({"progress": self.progress, "message": self.message}).encode()


class _HealthHandler(BaseHTTPRequestHandler):
    server: HealthServer
    protocol_version = "HTTP/1.1"
    server_version = "modelharbor-agent-ready"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        log.debug("health: " + format, *args)

    def _answer(self) -> None:
        found = urlsplit(self.path).path == self.server.path
        data = self.server.state.body() if found else b'{"error": "not found"}'
        # Never 200: the engine is not there yet.
        self.send_response(503 if found else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self.close_connection = True

    do_GET = do_HEAD = do_POST = _answer  # noqa: N815

    def finish(self) -> None:
        super().finish()
        # Let the caller close first, so the closed connection's TIME_WAIT is on its side
        # and not on the port the engine is about to bind.
        try:
            self.connection.settimeout(1.0)
            while self.connection.recv(1024):
                pass
        except OSError:
            pass


class HealthServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR would let two sockets share the port; bind exclusively there.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], path: str, state: State):
        self.path, self.state = path, state
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, _HealthHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind asks socket.getfqdn() for the address, a reverse DNS lookup
        # that can take many seconds (seen on macOS); the name is never used here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), \
            int(self.server_address[1])


class Health:
    def __init__(self, host: str, port: int, path: str, state: State):
        self.server = HealthServer((host, port), path, state)
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        name="modelharbor-ready-health", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


def port_free(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        if os.name != "nt":   # as servers on POSIX bind, past TIME_WAIT
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        elif hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def wait_free(host: str, port: int, within_s: float = 10, step_s: float = 0.05) -> bool:
    end = time.monotonic() + within_s
    while True:
        if port_free(host, port):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step_s)


# ------------------------------------------------------------------ the parent process
class Parent:
    """The process that started `ready` (llama-swap), as it was when `ready` started;
    `gone()` turns true once it has ended.

    POSIX: an orphan is given a new parent (init, launchd or a subreaper), so the parent
    pid read now differs from the one read at start. Windows has no reparenting: a handle
    to the parent is opened at start and tested with `WaitForSingleObject(handle, 0)`; the
    handle names that one process object, so a reused pid cannot fool it, and a parent
    created after `ready` (its pid already reused at start) is not taken for it. On Windows
    `ready` is usually not llama-swap's child but its great-grandchild: llama-swap starts
    the console-script launcher `modelharbor-agent.exe`, which starts the virtual
    environment's `python.exe`, which starts the base interpreter. Each launcher waits on
    its child and would outlive llama-swap, so the walk goes up through them and watches
    each of them and the first process above them; any one gone counts.

    A parent that has already gone when `ready` starts is not watched (POSIX cannot tell:
    the pid read at start is already the new parent's), so a `ready` started on purpose
    from a process that exits at once (`start`, a double fork) is left alone."""

    def __init__(self, describe: str, gone: Callable[[], bool],
                 close: Callable[[], None] = lambda: None):
        self.describe, self._gone, self._close = describe, gone, close

    def gone(self) -> bool:
        return self._gone()

    def close(self) -> None:
        self._close()

    @classmethod
    def of_this_process(cls) -> Parent | None:
        if os.name == "nt":
            try:
                return _windows_parent()
            except (OSError, AttributeError, ValueError) as e:
                log.warning("cannot watch the process that started `ready`: %s", e)
                return None
        start = os.getppid()
        return cls(f"pid {start}", lambda: os.getppid() != start)


class ParentWatch:
    """Looks at `parent` every `every_s` seconds on its own thread. Once it has gone,
    `gone` is set and each callback given to `on_gone` runs once (on that thread; a
    callback given after that runs at once)."""

    def __init__(self, parent: Parent, every_s: float = PARENT_POLL_S):
        self.parent, self.every_s = parent, every_s
        self.gone = threading.Event()
        self._callbacks: list[Callable[[], None]] = []
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="modelharbor-ready-parent",
                                        daemon=True)
        self._thread.start()

    def on_gone(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if not self.gone.is_set():
                self._callbacks.append(callback)
                return
        callback()

    def _run(self) -> None:
        while not self._done.wait(self.every_s):
            try:
                gone = self.parent.gone()
            except OSError as e:
                log.debug("parent check failed: %s", e)
                continue
            if gone:
                with self._lock:
                    self.gone.set()
                    callbacks = list(self._callbacks)
                for callback in callbacks:
                    try:
                        callback()
                    except Exception:   # one failing callback must not keep the others
                        log.exception("after the parent went")
                return

    def close(self) -> None:
        self._done.set()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self.parent.close()


# Windows. Access rights and constants from the Win32 documentation.
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x2
_WAIT_OBJECT_0 = 0


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    k32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD,
                                               wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    return k32


def windows_processes() -> dict[int, tuple[int, str]]:
    """Windows: every process as pid -> (parent pid, executable name), from a Toolhelp
    snapshot. A parent pid may name a process that has gone, or a later one with its pid."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):   # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k32 = _kernel32()
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    found: dict[int, tuple[int, str]] = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            found[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


def _created(k32, handle) -> int | None:
    from ctypes import byref
    from ctypes.wintypes import FILETIME

    times = [FILETIME() for _ in range(4)]
    if not k32.GetProcessTimes(handle, *(byref(t) for t in times)):
        return None
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def _image(k32, handle) -> str | None:
    import ctypes
    from ctypes import wintypes

    size = wintypes.DWORD(32768)
    buf = ctypes.create_unicode_buffer(size.value)
    if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
        return None
    return buf.value


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _is_launcher(image: str, own_image: str) -> bool:
    """A process whose only job is to start the one below it and wait for it: the
    console-script launcher (`modelharbor-agent.exe`, wherever it is installed), or a
    virtual environment's `python.exe`, which on Windows starts the base interpreter as its
    child (`sys.executable` names it, while this process runs another image)."""
    if _same_file(image, own_image):
        return False
    if _same_file(image, sys.executable):
        return True
    return os.path.splitext(os.path.basename(image))[0].lower() == "modelharbor-agent"


def _windows_parent() -> Parent | None:
    k32 = _kernel32()
    procs = windows_processes()
    me = k32.GetCurrentProcess()
    child_created, own_image = _created(k32, me), _image(k32, me) or sys.executable
    pid = procs.get(os.getpid(), (0, ""))[0]
    watched: list[tuple[int, str, int]] = []
    while pid and pid in procs and len(watched) < 4:
        handle = k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            log.info("not watching pid %s, which started `ready`: it cannot be opened", pid)
            break
        created = _created(k32, handle)
        if created is None or child_created is None or created > child_created:
            k32.CloseHandle(handle)   # a later process with the pid: the parent has gone
            break
        image = _image(k32, handle) or procs[pid][1]
        watched.append((pid, os.path.basename(image), handle))
        if not _is_launcher(image, own_image):
            break
        child_created, pid = created, procs[pid][0]
    if not watched:
        return None

    def gone() -> bool:
        return any(k32.WaitForSingleObject(h, 0) == _WAIT_OBJECT_0 for _, _, h in watched)

    def close() -> None:
        for _, _, h in watched:
            k32.CloseHandle(h)
        watched.clear()

    describe = ", started by ".join(f"pid {p} ({exe})" for p, exe, _ in watched)
    return Parent(describe, gone, close)


# ------------------------------------------------------------------ waiting
@dataclass
class Options:
    alias: str
    command: list[str]
    port: int | None = None
    host: str = "127.0.0.1"
    health_path: str = "/health"
    timeout_s: float | None = None
    poll_s: float = 2.0
    grace_s: float = 30.0      # how long the daemon may be unreachable while waiting
    watch_parent: bool = True  # end when the process that started `ready` has gone
    parent_poll_s: float = PARENT_POLL_S
    parent_grace_s: float = PARENT_GRACE_S
    hold: bool = False


def _message(alias: str, out: dict) -> str:
    phase, reason = out.get("phase"), out.get("reason")
    if phase == "pending":
        return f"{alias}: waits for the user's approval in ModelHarbor" + (
            f" ({reason})" if reason and "approval" not in reason else "")
    return f"{alias}: {phase}" + (f": {reason}" if reason else "")


def ask(opts: Options, daemon: Daemon) -> dict:
    """The first call: make the alias ready (a move request, unless it already is)."""
    try:
        return daemon.make(opts.alias)
    except DaemonDown as e:
        raise Stop(EXIT_DAEMON, f"{e}: is `modelharbor-agent run --execute` running with "
                                "`ready_listen` set in agent.yml?") from e
    except DaemonRefused as e:
        code = EXIT_DAEMON if e.status >= 500 else EXIT_REFUSED
        raise Stop(code, f"{opts.alias}: refused: {e.error}") from e


PARENT_GONE = "the process that started `ready` has gone; the move request stays"


def wait_ready(opts: Options, daemon: Daemon, stop: threading.Event, state: State,
               out: dict, clock: Callable[[], float] = time.monotonic,
               parent_gone: threading.Event | None = None) -> None:
    """From the first answer `out`, return once a verified copy is on the serving tier;
    raise Stop otherwise. `stop` set (a signal, or the parent gone: `parent_gone` set too)
    ends the wait with Stop as well."""
    started = clock()
    move = out.get("move")
    last_phase, down_since = None, None
    while True:
        if out.get("ready"):
            return
        phase = out.get("phase")
        if phase not in WAITING:
            raise Stop(EXIT_REFUSED, f"{opts.alias}: {phase}: {out.get('reason') or 'no reason'}")
        progress = out.get("progress")
        message = _message(opts.alias, out)
        state.set(float(progress) if progress is not None else state.progress, message)
        if phase != last_phase:
            say(message)
            last_phase = phase
        if opts.timeout_s is not None and clock() - started >= opts.timeout_s:
            raise Stop(EXIT_TIMEOUT, f"{opts.alias}: not ready after {opts.timeout_s:g} s "
                                     f"({message}); the move request stays")
        if stop.wait(opts.poll_s):
            if parent_gone is not None and parent_gone.is_set():
                raise Stop(EXIT_PARENT, PARENT_GONE)
            raise Stop(EXIT_REFUSED, "stopped while waiting; the move request stays")
        try:
            out = daemon.follow(opts.alias, move)
            down_since = None
        except DaemonDown as e:
            down_since = down_since if down_since is not None else clock()
            if clock() - down_since >= opts.grace_s:
                raise Stop(EXIT_DAEMON, str(e)) from e
        except DaemonRefused as e:
            code = EXIT_DAEMON if e.status >= 500 else EXIT_REFUSED
            raise Stop(code, f"{opts.alias}: {e.error}") from e


# ------------------------------------------------------------------ running the command
def command_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in TOKEN_VARS}


def _kill_with_us(proc: subprocess.Popen):
    """Windows: put the child in a job object that kills it when this process ends, however
    it ends (llama-swap may terminate `ready` without a signal it can catch). Best effort:
    returns the job handle, kept open for this process's life, or None."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Io),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        return None   # 9: JobObjectExtendedLimitInformation
    if not k32.AssignProcessToJobObject(job, int(proc._handle)):  # type: ignore[attr-defined]
        return None
    return job


def exit_code(code: int) -> int:
    """A child's code as this process can exit with it. Windows reports exit codes as
    unsigned 32-bit numbers, and an NTSTATUS such as 0xC000013A (STATUS_CONTROL_C_EXIT, a
    process ended by Ctrl+C or Ctrl+Break) does not fit the C long `sys.exit` takes, which
    then exits with -1 (0xFFFFFFFF) instead. Passed as the signed number with the same
    bits, it reaches the caller unchanged."""
    if os.name == "nt" and code >= 1 << 31:
        return code - (1 << 32)
    return code


def spawn_and_wait(command: list[str], env: dict[str, str],
                   watch: ParentWatch | None = None, *, stop: threading.Event | None = None) -> int:
    """Supervise a Windows engine or a short-lived launcher for --hold. In the latter
    case the caller keeps watching for a stop after a successful launch."""
    try:
        proc = subprocess.Popen(command, env=env)
    except OSError as e:
        say(f"cannot run {command[0]}: {e}")
        return 127
    if os.name == "nt":
        try:
            if _kill_with_us(proc) is None:
                log.warning("could not tie the command to this process; stopping `ready` "
                            "abruptly may leave it running")
        except (OSError, AttributeError) as e:
            log.warning("could not tie the command to this process: %s", e)

    def forward(signum, frame) -> None:
        if proc.poll() is None:
            proc.terminate()

    if stop is None:
        for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), forward)

    def end_command() -> None:   # on the watcher's thread; proc.wait() below then returns
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass

    if watch is not None:
        watch.on_gone(end_command)
    if stop is not None:
        # Keep install_stop's signal handler through both launch and hold.
        while proc.poll() is None:
            if not stop.wait(0.1):
                continue
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                end_command()
            break
    code = proc.wait()
    if watch is not None and watch.gone.is_set():
        say(f"the process that started `ready` has gone; {command[0]} was stopped")
        return EXIT_PARENT
    return 128 - code if code < 0 and os.name != "nt" else exit_code(code)


def run_command(command: list[str], watch: ParentWatch | None = None) -> int:
    """Run the engine command in `ready`'s place: exec on POSIX (the command keeps the
    process id llama-swap knows, and stopping it is llama-swap's job from then on; the
    watcher goes with the exec), spawn-and-wait on Windows, where `watch` stops the command
    when the parent has gone."""
    env = command_env()
    settle_streams()
    if os.name == "nt":
        return spawn_and_wait(command, env, watch)
    try:
        os.execvpe(command[0], command, env)
    except OSError as e:
        say(f"cannot run {command[0]}: {e}")
        return 127
    return 0  # not reached


def ready(opts: Options, daemon: Daemon, stop: threading.Event | None = None,
          run: Callable[[list[str], ParentWatch | None], int] = run_command,
          parent: Parent | None = None) -> int:
    """The whole command. Returns `ready`'s exit code, or the command's. `parent` is the
    process to watch (default: the one that started this process, unless
    `opts.watch_parent` is off); once it has gone, `stop` is set."""
    stop = stop or threading.Event()
    if parent is None and opts.watch_parent:
        parent = Parent.of_this_process()
    watch = ParentWatch(parent, opts.parent_poll_s) if parent is not None else None
    if watch is not None:
        log.debug("watching the process that started `ready`: %s", watch.parent.describe)
        watch.on_gone(stop.set)
    try:
        return _ready(opts, daemon, stop, run, watch)
    finally:
        if watch is not None:
            watch.close()


def abandon(code: int) -> None:
    """Leave now, without unwinding: the main thread is inside a call that cannot be
    interrupted."""
    os._exit(code)


def _ready(opts: Options, daemon: Daemon, stop: threading.Event,
           run: Callable[[list[str], ParentWatch | None], int],
           watch: ParentWatch | None) -> int:
    gone = watch.gone if watch is not None else None
    state = State(message=f"{opts.alias}: asking ModelHarbor")
    health: Health | None = None
    waited = threading.Event()   # set once the wait is over, whatever ended it

    def give_up() -> None:
        """The parent has gone. `stop` ends the wait at once unless the main thread is
        inside a call to the daemon, which no event interrupts (up to its HTTP timeout).
        Past the grace, free the port and leave, so a restarted llama-swap can bind it."""
        if waited.wait(opts.parent_grace_s):
            return
        listener = health
        if listener is not None:
            with contextlib.suppress(OSError):
                listener.close()
        say(PARENT_GONE)
        abandon(EXIT_PARENT)

    if watch is not None:
        watch.on_gone(lambda: threading.Thread(
            target=give_up, name="modelharbor-ready-give-up", daemon=True).start())
    try:
        first = ask(opts, daemon)
        if gone is not None and gone.is_set():
            raise Stop(EXIT_PARENT, PARENT_GONE)
        if not first.get("ready"):
            if opts.port is not None:
                try:
                    health = Health(opts.host, opts.port, opts.health_path, state)
                except OSError as e:
                    raise Stop(EXIT_PORT, f"cannot listen on {opts.host}:{opts.port}: "
                                          f"{e}") from e
            wait_ready(opts, daemon, stop, state, first, parent_gone=gone)
    except Stop as e:
        say(str(e))
        return e.code
    finally:
        waited.set()
        if health is not None:
            health.close()
    if opts.port is not None and not wait_free(opts.host, opts.port):
        say(f"{opts.host}:{opts.port} is not free; the command was not run")
        return EXIT_PORT
    if gone is not None and gone.is_set():
        say(PARENT_GONE)
        return EXIT_PARENT
    if stop.is_set():
        return EXIT_REFUSED
    say(f"{opts.alias} is on the serving tier; running {opts.command[0]}")
    if opts.hold:
        settle_streams()
        code = spawn_and_wait(opts.command, command_env(), watch, stop=stop)
        if code:
            return code
        say(f"{opts.alias}: start command succeeded; holding until stopped")
        stop.wait()
        if gone is not None and gone.is_set():
            say("parent exited; ending the hold")
            return EXIT_PARENT
        return 0
    return run(opts.command, watch)


def install_stop(stop: threading.Event, codes: dict[str, int]) -> None:
    """Signals while waiting set `stop`; `codes` gets the exit code (128 + the signal)."""
    def handler(signum, frame) -> None:
        codes.setdefault("signal", 128 + signum)
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)

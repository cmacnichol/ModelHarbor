"""`modelharbor-agent ready <alias> --port <port> -- <command...>`: llama-swap's `cmd` for a
model (docs/host-agent.md, "Making a model ready for llama-swap").

It asks the agent daemon on loopback (`ready_listen` in agent.yml) to make the alias ready
on the serving tier, answers llama-swap's health check on the engine's port with a non-200
status and the move's progress while it waits, then frees the port and runs the engine
command in its place. It holds no token and sends none: the daemon talks to the service.
It reads, copies and removes no model file.
"""

from __future__ import annotations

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


def wait_ready(opts: Options, daemon: Daemon, stop: threading.Event, state: State,
               out: dict, clock: Callable[[], float] = time.monotonic) -> None:
    """From the first answer `out`, return once a verified copy is on the serving tier;
    raise Stop otherwise. `stop` set (a signal) ends the wait with Stop as well."""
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
            print(f"modelharbor-agent ready: {message}", file=sys.stderr, flush=True)
            last_phase = phase
        if opts.timeout_s is not None and clock() - started >= opts.timeout_s:
            raise Stop(EXIT_TIMEOUT, f"{opts.alias}: not ready after {opts.timeout_s:g} s "
                                     f"({message}); the move request stays")
        if stop.wait(opts.poll_s):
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


def spawn_and_wait(command: list[str], env: dict[str, str]) -> int:
    """Where exec does not replace the process cleanly (Windows): start the command, stop it
    when `ready` is asked to stop, and exit with its code."""
    try:
        proc = subprocess.Popen(command, env=env)
    except OSError as e:
        print(f"modelharbor-agent ready: cannot run {command[0]}: {e}", file=sys.stderr)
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

    for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), forward)
    return proc.wait()


def run_command(command: list[str]) -> int:
    """Run the engine command in `ready`'s place: exec on POSIX (the command keeps the
    process id llama-swap knows), spawn-and-wait on Windows."""
    env = command_env()
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        return spawn_and_wait(command, env)
    try:
        os.execvpe(command[0], command, env)
    except OSError as e:
        print(f"modelharbor-agent ready: cannot run {command[0]}: {e}", file=sys.stderr)
        return 127
    return 0  # not reached


def ready(opts: Options, daemon: Daemon, stop: threading.Event | None = None,
          run: Callable[[list[str]], int] = run_command) -> int:
    """The whole command. Returns `ready`'s exit code, or the command's."""
    stop = stop or threading.Event()
    state = State(message=f"{opts.alias}: asking ModelHarbor")
    health: Health | None = None
    try:
        first = ask(opts, daemon)
        if not first.get("ready"):
            if opts.port is not None:
                try:
                    health = Health(opts.host, opts.port, opts.health_path, state)
                except OSError as e:
                    raise Stop(EXIT_PORT, f"cannot listen on {opts.host}:{opts.port}: "
                                          f"{e}") from e
            wait_ready(opts, daemon, stop, state, first)
    except Stop as e:
        print(f"modelharbor-agent ready: {e}", file=sys.stderr, flush=True)
        return e.code
    finally:
        if health is not None:
            health.close()
    if opts.port is not None and not wait_free(opts.host, opts.port):
        print(f"modelharbor-agent ready: {opts.host}:{opts.port} is not free; the command "
              "was not run", file=sys.stderr, flush=True)
        return EXIT_PORT
    if stop.is_set():
        return EXIT_REFUSED
    print(f"modelharbor-agent ready: {opts.alias} is on the serving tier; running "
          f"{opts.command[0]}", file=sys.stderr, flush=True)
    return run(opts.command)


def install_stop(stop: threading.Event, codes: dict[str, int]) -> None:
    """Signals while waiting set `stop`; `codes` gets the exit code (128 + the signal)."""
    def handler(signum, frame) -> None:
        codes.setdefault("signal", 128 + signum)
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)

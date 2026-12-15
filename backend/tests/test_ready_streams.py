"""`ready` whose standard error (and output) is a pipe nobody reads any more (issue 179):
llama-swap killed while `ready` waits closes the pipe's read end. The lines `ready` writes
then are lost, but its exit code stays the one docs/host-agent.md gives (7 for the parent
gone), not Python's 120 for a failed flush of a standard stream at exit."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_ready import (  # noqa: F401  (procs is a fixture)
    DEADLINE,
    FakeDaemon,
    Other,
    Run,
    Scripted,
    _free_port,
    _health,
    _st,
    _until,
    procs,
)

from modelharbor.agent import ready as rd


class Broken(io.TextIOBase):
    """A standard stream whose reader has gone: every write and flush fails as a pipe
    without a reader does (BrokenPipeError on POSIX; Windows gives EINVAL)."""

    def __init__(self, error: OSError):
        self.error, self.tried = error, 0

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        self.tried += 1
        raise self.error

    def flush(self) -> None:
        raise self.error


@pytest.mark.parametrize("error", [BrokenPipeError(32, "Broken pipe"),
                                   OSError(22, "Invalid argument")])
def test_a_parent_gone_with_its_pipe_keeps_exit_code_7(monkeypatch, error):
    broken = Broken(error)
    monkeypatch.setattr(sys, "stderr", broken)
    monkeypatch.setattr(sys, "stdout", Broken(error))
    port = _free_port()
    gone = threading.Event()
    run = Run(Scripted(_st("queued")), port, parent=rd.Parent("a stand-in", gone.is_set),
              poll_s=30, parent_poll_s=0.01)
    _until(lambda: _health(port), "the health answer")
    gone.set()
    assert run.join() == rd.EXIT_PARENT and run.ran is None
    assert broken.tried            # it tried to say why
    rd.settle_streams()            # what the command does before it exits: no error


def test_a_closed_stream_is_not_an_error_either(monkeypatch):
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(sys, "stderr", closed)
    rd.say("a line nobody reads")
    rd.settle_streams()


def test_the_give_up_path_still_leaves_with_7_when_its_line_cannot_be_written(monkeypatch):
    """A parent gone during a call to the daemon: `give_up` writes its line from another
    thread, then leaves. A failed write must not keep it from leaving."""
    monkeypatch.setattr(sys, "stderr", Broken(BrokenPipeError(32, "Broken pipe")))
    port = _free_port()
    gone, release, left = threading.Event(), threading.Event(), threading.Event()
    seen: dict = {}

    class Blocked(Scripted):
        def follow(self, alias, move):
            self.calls.append(("follow", alias, move))
            release.wait(DEADLINE)
            return self.last

    def abandon(code: int) -> None:
        seen["code"] = code
        left.set()

    monkeypatch.setattr(rd, "abandon", abandon)
    daemon = Blocked(_st("queued"))
    run = Run(daemon, port, parent=rd.Parent("a stand-in", gone.is_set),
              parent_poll_s=0.01, parent_grace_s=0.2)
    try:
        _until(lambda: any(c[0] == "follow" for c in daemon.calls), "the call to the daemon")
        gone.set()
        assert left.wait(DEADLINE)
        assert seen == {"code": rd.EXIT_PARENT}
    finally:
        release.set()
    run.join()


# ------------------------------------------------------------------ as a process
def _ready_piped(procs, tmp_path, daemon_port: int, port: int) -> subprocess.Popen:  # noqa: F811
    env = dict(os.environ, MODELHARBOR_AGENT_CONFIG=str(tmp_path / "no-such-agent.yml"))
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        env.pop(k, None)
    p = subprocess.Popen(
        [sys.executable, "-m", "modelharbor.agent.cli", "ready", "m",
         "--daemon", f"127.0.0.1:{daemon_port}", "--port", str(port), "--poll", "0.05",
         "--", sys.executable, "-c", "pass"],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    procs.append(p)
    return p


def test_ready_whose_pipes_lost_their_reader_exits_with_its_own_code(procs, tmp_path):  # noqa: F811
    """Every OS: the test is `ready`'s parent and closes the read ends of its stdout and
    stderr pipes while it waits; the move then fails. `ready` exits 3 (refused, failed),
    not 120: its last line and the flush at interpreter exit both meet the dead pipe."""
    port = _free_port()
    daemon = FakeDaemon([_st("queued", None, "waiting")])
    try:
        p = _ready_piped(procs, tmp_path, daemon.port, port)
        _until(lambda: _health(port), "the health answer", proc=p)
        p.stdout.close()
        p.stderr.close()
        daemon.answers = [_st("failed", None, "disk full")]
        assert p.wait(timeout=DEADLINE) == rd.EXIT_REFUSED
    finally:
        daemon.close()


# The issue as it ran: a stand-in llama-swap holds `ready`'s stdout and stderr pipes, reads
# neither, and is killed. Only the parent can read a child's exit status, so on Linux a
# subreaper above the stand-in collects `ready` once it is orphaned; Windows reads it
# through a handle (`Other`).
PIPED_PARENT = '''\
import subprocess, sys
child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
print(child.pid, flush=True)
sys.stdin.read()   # until killed
'''

REAPER = '''\
import ctypes, os, subprocess, sys, time
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(36, 1, 0, 0, 0) != 0:   # PR_SET_CHILD_SUBREAPER
    print("no-subreaper", flush=True)
    sys.exit(0)
parent = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True)
pid = int(parent.stdout.readline())
print(pid, flush=True)
sys.stdin.readline()          # the test says when
parent.kill()
parent.wait()
end = time.monotonic() + 60
while time.monotonic() < end:   # `ready` is ours once it has been orphaned
    try:
        got, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        time.sleep(0.05)
        continue
    if got == pid:
        print(os.waitstatus_to_exitcode(status), flush=True)
        sys.exit(0)
    time.sleep(0.05)
print("timeout", flush=True)
'''


def _ready_command(daemon_port: int, port: int) -> list[str]:
    return [sys.executable, "-m", "modelharbor.agent.cli", "ready", "m", "--daemon",
            f"127.0.0.1:{daemon_port}", "--port", str(port), "--poll", "0.05", "--",
            sys.executable, "-c", "pass"]


def _env(tmp_path: Path) -> dict:
    env = dict(os.environ, MODELHARBOR_AGENT_CONFIG=str(tmp_path / "no-such-agent.yml"))
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        env.pop(k, None)
    return env


@pytest.mark.skipif(sys.platform == "darwin",
                    reason="macOS has no subreaper: once its parent is killed, the exit "
                           "status of the orphaned `ready` reaches only launchd. The "
                           "in-process tests and the closed-pipe test cover the same writes")
def test_ready_exits_7_when_a_parent_holding_its_pipes_is_killed(procs, tmp_path):  # noqa: F811
    port = _free_port()
    daemon = FakeDaemon([_st("pending", None, "waits for approval")])
    (tmp_path / "parent.py").write_text(PIPED_PARENT, "utf-8")
    base = getattr(sys, "_base_executable", None) or sys.executable
    stand_in = [base, str(tmp_path / "parent.py"), *_ready_command(daemon.port, port)]
    ready_proc = None
    try:
        if os.name == "nt":
            p = subprocess.Popen(stand_in, env=_env(tmp_path), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
            procs.append(p)
            ready_proc = Other(int(p.stdout.readline()))
            _until(lambda: _health(port), "the health answer")
            p.kill()
            p.wait(timeout=DEADLINE)
            _until(ready_proc.gone, "`ready` to end")
            code = ready_proc.exit_code()
        else:
            (tmp_path / "reaper.py").write_text(REAPER, "utf-8")
            r = subprocess.Popen([base, str(tmp_path / "reaper.py"), *stand_in],
                                 env=_env(tmp_path), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True)
            procs.append(r)
            first = r.stdout.readline().strip()
            if first == "no-subreaper":
                pytest.skip("prctl(PR_SET_CHILD_SUBREAPER) refused here")
            ready_proc = Other(int(first))
            _until(lambda: _health(port), "the health answer")
            started = time.monotonic()
            r.stdin.write("go\n")
            r.stdin.flush()
            code = int(r.stdout.readline().strip())
            assert time.monotonic() - started < DEADLINE
        assert code == rd.EXIT_PARENT
        _until(lambda: rd.port_free("127.0.0.1", port), "the port to be free")
    finally:
        if ready_proc is not None:
            ready_proc.stop()
        daemon.close()

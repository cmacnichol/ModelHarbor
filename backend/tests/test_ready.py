"""`modelharbor-agent ready` (issue 75): the service's `/api/agent/ready` routes, the agent
daemon's loopback listener, and the `ready` command against a stand-in engine, with the test
standing in for llama-swap's health polling. Everything runs on loopback with ports the OS
chooses; databases, configs and tier folders are under pytest's temp folders. llama-swap
itself is not run."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from databases import database_url
from fastapi.testclient import TestClient
from sqlalchemy import select

from modelharbor.agent import executor
from modelharbor.agent import ready as rd
from modelharbor.agent.client import ServiceClient
from modelharbor.agent.config import ConfigError, load_config, parse_listen
from modelharbor.agent.listener import ReadyListener
from modelharbor.agent.local import Worker, copy_dir
from modelharbor.app import create_app
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    MoveRequest,
    Tier,
    utcnow,
)
from modelharbor.config import Settings, TierConfig
from modelharbor.db import new_session
from modelharbor.tiers import jobs as jobq

FAKE_TOKEN_ENV = "an-obviously-fake-agent-token"   # put in ready's environment, never sent
DEADLINE = 20.0   # generous: CI machines are slow; each wait polls every 20 ms


def _until(check, what: str, within: float = DEADLINE, proc: subprocess.Popen | None = None):
    end = time.monotonic() + within
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        if proc is not None and proc.poll() is not None:
            break   # `ready` ended: say how, rather than wait out the deadline
        time.sleep(0.02)
    detail = ""
    if proc is not None:
        if proc.poll() is None:
            proc.kill()
        _, err = proc.communicate(timeout=10)
        detail = f"; ready exited {proc.returncode}, stderr: {err!r}"
    raise AssertionError(f"timed out waiting for {what}{detail}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _health(port: int, path: str = "/health") -> tuple[int, dict] | None:
    """One poll as llama-swap makes it: None while nothing answers."""
    try:
        r = httpx.get(f"http://127.0.0.1:{port}{path}", timeout=2, trust_env=False)
    except httpx.HTTPError:
        return None
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


# ------------------------------------------------------------------ the service
@pytest.fixture
def env(tmp_path):
    """Three tiers in temp folders, the local agent doing their file work, and a host agent
    `ai-01` that reports reaching the serving tier: it asks, the local agent copies."""
    s = Settings(
        database_url=database_url(tmp_path),
        tiers=[TierConfig(name=n, level=i, role=r, host="local", root=str(tmp_path / n),
                          budget_gb=0.00001)
               for i, (n, r) in enumerate(
                   (("ssd", "serving"), ("flash", "ready"), ("archive", "archive")), start=1)],
    )
    s.llm.enabled = False
    for t in s.tiers:
        t.local_agent = True
        Path(t.root).mkdir()
    client = TestClient(create_app(s))
    _set(client, archive="off")
    token = _agent(client, "ai-01")
    sc = ServiceClient("http://testserver", token, http=client)
    # The agent's report marks the marker written; the local agent then expects it there.
    marker = sc.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
    executor.write_marker(tmp_path / "ssd", marker, "ssd")
    yield client, Worker(s), token, sc


def _agent(client, name: str, reach: bool = True) -> str:
    r = client.post("/api/agents", json={"name": name})
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    sc = ServiceClient("http://testserver", token, http=client)
    marker = sc.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
    tiers = {"ssd": {"path": "/x/ssd", "present": True, "marker": marker}} if reach else {}
    sc.hello({"protocol": 5, "tiers": tiers})
    return token


def _set(client, **changes):
    body = client.get("/api/automation").json()["settings"] | changes
    assert client.put("/api/automation", json=body).status_code == 200


def _add(alias: str, on: tuple[str, ...] = ("flash",), size: int = 2048) -> int:
    data = (alias.encode() * size)[:size]
    with new_session() as session:
        art = Artifact(alias=alias, repo=f"org/{alias}", format="mlx", revision="a" * 40,
                       total_bytes=size)
        session.add(art)
        art.files.append(ArtifactFile(path="model.safetensors", size=size,
                                      sha256=hashlib.sha256(data).hexdigest()))
        for name in on:
            tier = session.scalars(select(Tier).where(Tier.name == name)).one()
            target = copy_dir(tier, art) / "model.safetensors"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            session.add(Copy(artifact=art, tier=tier, path=str(copy_dir(tier, art)),
                             state=CopyState.verified))
        session.commit()
        return art.id


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _moves() -> list[MoveRequest]:
    with new_session() as session:
        rows = session.scalars(select(MoveRequest).order_by(MoveRequest.id)).all()
        session.expunge_all()
        return list(rows)


def test_a_verified_copy_on_the_serving_tier_is_ready_without_a_request(env):
    client, _, token, _ = env
    _add("m", on=("ssd", "flash"))
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token))
    assert r.status_code == 200, r.text
    assert r.json() | {"reason": None} == {"artifact": "m", "tier": "ssd", "ready": True,
                                          "move": None, "phase": "done", "reason": None,
                                          "progress": 1.0}
    assert _moves() == []


def test_ready_asks_for_a_one_time_move_from_agent_and_follows_it(env):
    client, worker, token, _ = env
    _add("m")
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token)).json()
    assert (r["ready"], r["tier"], r["phase"]) == (False, "ssd", "queued")
    move = client.get(f"/api/moves/{r['move']}").json()
    assert (move["source"], move["tier"], move["assign"], move["state"]) == (
        "agent", "ssd", False, "approved")
    again = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token))
    assert again.json()["move"] == r["move"] and len(_moves()) == 1   # asked once
    worker.tick()
    st = client.get("/api/agent/ready", params={"artifact": "m", "move": r["move"]},
                    headers=_auth(token)).json()
    assert (st["ready"], st["phase"], st["progress"]) == (True, "done", 1.0)
    arts = client.get("/api/catalog/artifacts").json()
    assert next(a for a in arts if a["label"] == "m")["assigned_tier"] is None  # no assign


def test_a_request_waiting_for_the_user_is_pending_until_approved(env):
    client, worker, token, _ = env
    _set(client, requests={"ui": "auto", "api": "auto", "agent": "propose", "mcp": "propose"})
    _add("m")
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token)).json()
    assert (r["ready"], r["phase"]) == (False, "pending")
    worker.tick()
    assert not (Path(worker.settings.tiers[0].root) / "hf").exists()  # nothing copied
    assert client.post(f"/api/moves/{r['move']}/approve").status_code == 200
    worker.tick()
    st = client.get("/api/agent/ready", params={"artifact": "m", "move": r["move"]},
                    headers=_auth(token)).json()
    assert st["ready"] is True


def test_refused_requests_say_why(env):
    client, _, token, _ = env

    def ask(body):
        return client.post("/api/agent/ready", json=body, headers=_auth(token))

    assert ask({"artifact": "nope"}).status_code == 404
    art = _add("old")
    with new_session() as session:   # retired: assigned to the archive tier
        session.get(Artifact, art).assigned_tier = session.scalars(
            select(Tier).where(Tier.name == "archive")).one()
        session.commit()
    r = ask({"artifact": "old"})
    assert r.status_code == 409 and "retired" in r.json()["detail"]
    _add("m")
    # Only an alias: no tier, assignment or source can be named.
    for extra in ({"tier": "flash"}, {"assign": True}, {"source": "api"}):
        assert ask({"artifact": "m"} | extra).status_code == 422
    _set(client, requests={"ui": "auto", "api": "auto", "agent": "off", "mcp": "off"})
    r = ask({"artifact": "m"})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]
    assert _moves() == []


def test_an_agent_must_reach_the_serving_tier_and_reads_only_its_own_requests(env):
    client, _, token, _ = env
    _add("m")
    other = _agent(client, "other", reach=False)
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(other))
    assert r.status_code == 403 and "does not reach the serving tier" in r.json()["detail"]
    move = client.post("/api/agent/ready", json={"artifact": "m"},
                       headers=_auth(token)).json()["move"]
    third = _agent(client, "third")
    r = client.get("/api/agent/ready", params={"artifact": "m", "move": move},
                   headers=_auth(third))
    assert r.status_code == 404
    assert client.post("/api/agent/ready", json={"artifact": "m"}).status_code == 401


def test_the_ready_routes_take_the_agent_token_and_it_is_no_admin_token(tmp_path,
                                                                        monkeypatch):
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", "not-a-real-admin-token")
    s = Settings(database_url=database_url(tmp_path),
                 tiers=[TierConfig(name="ssd", level=1, role="serving", host="local",
                                   root=str(tmp_path / "ssd")),
                        TierConfig(name="flash", level=2, host="local",
                                   root=str(tmp_path / "flash"))])
    s.llm.enabled = False
    client = TestClient(create_app(s))
    client.headers["X-Admin-Token"] = "not-a-real-admin-token"
    r = client.post("/api/agents", json={"name": "ai-01"})
    token = r.json()["token"]
    del client.headers["X-Admin-Token"]
    sc = ServiceClient("http://testserver", token, http=client)
    marker = sc.tiers(["ssd"])["tiers"]["ssd"]["marker_id"]
    sc.hello({"protocol": 5, "tiers": {"ssd": {"present": True, "marker": marker}}})
    _add("m")
    assert sc.ready("m")["phase"] == "queued"
    r = client.post("/api/moves", json={"artifact": "m", "tier": "ssd", "source": "agent"},
                    headers=_auth(token))
    assert r.status_code == 401


# ------------------------------------------------------------------ the daemon's listener
def test_ready_listen_must_be_a_loopback_address(tmp_path):
    for good, expected in (("127.0.0.1:8770", ("127.0.0.1", 8770)),
                           ("localhost:8770", ("localhost", 8770)),
                           ("[::1]:8770", ("::1", 8770))):
        assert parse_listen(good) == expected
    for bad in ("0.0.0.0:8770", "192.0.2.10:8770", "ai-01.example.lan:8770", "[::]:8770",
                "8770", "127.0.0.1:x", "127.0.0.1:70000"):
        with pytest.raises(ConfigError):
            parse_listen(bad)
    cfg = tmp_path / "agent.yml"
    cfg.write_text("service: http://127.0.0.1:1\nready_listen: 0.0.0.0:8770\n", "utf-8")
    with pytest.raises(ConfigError, match="loopback"):
        load_config(cfg)
    cfg.write_text("service: http://127.0.0.1:1\n", "utf-8")
    assert load_config(cfg).ready_listen is None   # off unless set


@pytest.fixture
def listener(env):
    client, worker, token, sc = env
    lst = ReadyListener(("127.0.0.1", 0), sc).start()
    yield env, lst.port
    lst.stop()


def _post(port: int, body, raw: bytes | None = None) -> httpx.Response:
    url = f"http://127.0.0.1:{port}/ready"
    if raw is not None:
        return httpx.post(url, content=raw, trust_env=False, timeout=10)
    return httpx.post(url, json=body, trust_env=False, timeout=10)


def test_the_listener_makes_only_a_one_time_move_to_the_serving_tier(listener):
    (client, _, _, _), port = listener
    _add("m")
    for body in ({"alias": "m", "tier": "flash"}, {"alias": "m", "assign": True},
                 {"alias": "m", "source": "api"}, {"artifact": "m"}, {"alias": 3}, ["m"]):
        r = _post(port, body)
        assert r.status_code == 400, body
    assert _post(port, None, raw=b"x" * 5000).status_code == 415   # not JSON
    big = httpx.post(f"http://127.0.0.1:{port}/ready", content=b"x" * 5000, trust_env=False,
                     headers={"Content-Type": "application/json"})
    assert big.status_code == 400
    # A browser's simple request (text/plain), or a name rebound to loopback: refused.
    plain = httpx.post(f"http://127.0.0.1:{port}/ready", content=b'{"alias": "m"}',
                       headers={"Content-Type": "text/plain"}, trust_env=False)
    assert plain.status_code == 415
    rebound = httpx.post(f"http://127.0.0.1:{port}/ready", json={"alias": "m"},
                         headers={"Host": f"evil.example.com:{port}"}, trust_env=False)
    assert rebound.status_code == 403
    base = f"http://127.0.0.1:{port}"
    assert httpx.get(base + "/api/moves", trust_env=False).status_code == 404
    assert httpx.put(base + "/ready", json={"alias": "m"}, trust_env=False).status_code == 405
    r = httpx.get(base + "/ready", params={"alias": "m", "tier": "flash"}, trust_env=False)
    assert r.status_code == 400
    assert _moves() == []

    r = _post(port, {"alias": "m"})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"alias", "ready", "move", "phase", "reason", "progress"}
    (req,) = _moves()
    assert (req.source, req.assign, req.tier_id) == ("agent", False, _tier_id("ssd"))
    st = httpx.get(base + "/ready", params={"alias": "m", "move": r.json()["move"]},
                   trust_env=False).json()
    assert (st["alias"], st["ready"]) == ("m", False)


@pytest.mark.parametrize("content_type", ["text/plain", "application/json"])
def test_a_refused_body_is_read_so_the_answer_is_not_reset(listener, content_type):
    """A refused request's body is read before the connection closes: a socket closed with
    unread data sends a reset, which can reach the caller before the answer and lose it
    (this test was flaky for that reason). A caller that reads late still gets it."""
    _, port = listener
    body = b"x" * 5000
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        # The headers first: the listener refuses on them and answers at once. The body
        # follows after the answer, as from a client still sending, and before this side
        # reads; on a connection already closed it would be met by a reset.
        conn.sendall(f"POST /ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                     f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
                     "\r\n".encode())
        time.sleep(0.3)
        conn.sendall(body)
        time.sleep(0.3)
        got = b""
        while chunk := conn.recv(65536):
            got += chunk
    status = 415 if content_type == "text/plain" else 400
    assert got.startswith(f"HTTP/1.1 {status}".encode()), got[:80]


def test_a_trickled_refused_body_does_not_hold_the_listener(listener, monkeypatch):
    """The drain stops at DRAIN_S in all, even when the caller keeps sending a byte at a
    time more often than that: the connection is closed, not held open."""
    from modelharbor.agent import listener as mod

    monkeypatch.setattr(mod, "DRAIN_S", 0.5)
    _, port = listener
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        conn.sendall(f"POST /ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                     "Content-Type: text/plain\r\nContent-Length: 100000\r\n\r\n".encode())
        start = time.monotonic()
        closed = None
        try:
            while time.monotonic() - start < 5:
                conn.sendall(b"x")
                time.sleep(0.05)
        except OSError:
            closed = time.monotonic() - start
    assert closed is not None and closed < 3, closed


def _tier_id(name: str) -> int:
    with new_session() as session:
        return session.scalars(select(Tier.id).where(Tier.name == name)).one()


def test_the_listener_passes_refusals_on_and_hides_the_services_token_errors(listener):
    (client, _, _, _), port = listener
    r = _post(port, {"alias": "nope"})
    assert r.status_code == 404 and "nope" in r.json()["error"]
    agent_id = next(a["id"] for a in client.get("/api/agents").json()["agents"]
                    if a["name"] == "ai-01")
    assert client.post(f"/api/agents/{agent_id}/revoke").status_code == 200
    r = _post(port, {"alias": "nope"})
    assert (r.status_code, r.json()) == (502, {"error": "the service answered 401"})


# ------------------------------------------------------------------ `ready`, in process
class Scripted:
    """A stand-in daemon: `make` answers `first`; each `follow` takes the next answer the
    test puts in `answers`, so the test decides when the state changes."""

    def __init__(self, first: dict):
        self.first, self.answers = first, queue.Queue()
        self.last = first
        self.calls: list[tuple] = []

    def make(self, alias):
        self.calls.append(("make", alias))
        if isinstance(self.first, Exception):
            raise self.first
        return self.first

    def follow(self, alias, move):
        self.calls.append(("follow", alias, move))
        try:
            answer = self.answers.get(timeout=0.05)
        except queue.Empty:
            return self.last
        if isinstance(answer, Exception):
            raise answer
        self.last = answer
        return answer


def _st(phase: str, progress: float | None = None, reason: str | None = None,
        ready: bool = False) -> dict:
    return {"alias": "m", "ready": ready, "move": 7, "phase": phase, "reason": reason,
            "progress": progress}


class Run:
    """Runs `ready` on a thread. `run` stands for the engine: it checks the port is free
    by binding it, then records the command."""

    def __init__(self, daemon, port: int | None, parent: rd.Parent | None = None, **opts):
        self.port, self.ran, self.code = port, None, None
        self.port_free_at_start = None
        self.parent = parent
        options = rd.Options(alias="m", command=["engine", "--port", str(port)], port=port,
                             **({"poll_s": 0.01} | opts))
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._go, args=(options, daemon), daemon=True)
        self.thread.start()

    def _go(self, options, daemon):
        self.code = rd.ready(options, daemon, self.stop, run=self._engine,
                             parent=getattr(self, "parent", None))

    def _engine(self, command, watch=None):
        if self.port is not None:
            self.port_free_at_start = rd.port_free("127.0.0.1", self.port)
        self.ran = command
        return 0

    def join(self) -> int | None:
        self.thread.join(DEADLINE)
        assert not self.thread.is_alive()
        return self.code


def test_already_ready_runs_the_command_at_once_without_listening():
    port = _free_port()
    daemon = Scripted(_st("done", 1.0, ready=True))
    run = Run(daemon, port)
    assert run.join() == 0
    assert run.ran == ["engine", "--port", str(port)] and run.port_free_at_start
    assert daemon.calls == [("make", "m")]


def test_not_ready_answers_health_with_rising_progress_then_runs_the_command():
    port = _free_port()
    daemon = Scripted(_st("queued", None, "waiting: the next worker pass queues its job"))
    run = Run(daemon, port)
    first = _until(lambda: _health(port), "the health answer")
    assert first == (503, {"progress": 0.0, "message": "m: queued: waiting: the next worker "
                                                        "pass queues its job"})
    assert _health(port, "/other")[0] == 404
    seen = []
    for p in (0.25, 0.5, 0.75):
        daemon.answers.put(_st("running", p, "copying"))
        status, body = _until(lambda p=p: (h := _health(port)) and h[1]["progress"] == p and h,
                              f"progress {p}")
        assert status == 503
        seen.append(body["progress"])
    assert seen == [0.25, 0.5, 0.75]
    daemon.answers.put(_st("queued", None, "in place"))   # no progress: the last one stays
    _until(lambda: (h := _health(port)) and "in place" in h[1]["message"], "no progress")
    assert _health(port)[1]["progress"] == 0.75
    assert run.ran is None
    daemon.answers.put(_st("done", 1.0, ready=True))
    assert run.join() == 0
    assert run.ran and run.port_free_at_start


@pytest.mark.parametrize("phase", ["blocked", "failed", "cancelled"])
def test_a_move_that_cannot_finish_exits_with_the_reason(phase, capsys):
    port = _free_port()
    daemon = Scripted(_st(phase, None, f"why it is {phase}"))
    run = Run(daemon, port)
    assert run.join() == rd.EXIT_REFUSED
    assert run.ran is None and rd.port_free("127.0.0.1", port)
    assert f"why it is {phase}" in capsys.readouterr().err


def test_a_refused_request_exits_with_the_reason(capsys):
    daemon = Scripted(rd.DaemonRefused(409, "m is assigned to archive (retired)"))
    run = Run(daemon, _free_port())
    assert run.join() == rd.EXIT_REFUSED and run.ran is None
    assert "retired" in capsys.readouterr().err


def test_pending_keeps_waiting_and_says_so_until_approved():
    port = _free_port()
    daemon = Scripted(_st("pending", None, "waits for the user's approval"))
    run = Run(daemon, port)
    status, body = _until(lambda: _health(port), "the health answer")
    assert status == 503 and "approval" in body["message"] and body["progress"] == 0.0
    time.sleep(0.2)
    assert run.ran is None and run.thread.is_alive()
    daemon.answers.put(_st("queued"))
    daemon.answers.put(_st("done", 1.0, ready=True))
    assert run.join() == 0 and run.ran


def test_the_timeout_exits_non_zero_and_leaves_the_request(capsys):
    port = _free_port()
    daemon = Scripted(_st("pending", None, "waits for the user's approval"))
    run = Run(daemon, port, timeout_s=0.3)
    assert run.join() == rd.EXIT_TIMEOUT and run.ran is None
    assert "the move request stays" in capsys.readouterr().err
    assert rd.port_free("127.0.0.1", port)


def test_an_unreachable_daemon_exits_without_running_the_command(capsys):
    daemon = rd.Daemon(("127.0.0.1", _free_port()), timeout=2)
    run = Run(daemon, _free_port())
    assert run.join() == rd.EXIT_DAEMON and run.ran is None
    assert "ready_listen" in capsys.readouterr().err


def test_a_daemon_lost_while_waiting_ends_the_wait_after_the_grace():
    port = _free_port()
    daemon = Scripted(_st("queued"))
    run = Run(daemon, port, grace_s=0.2)
    _until(lambda: _health(port), "the health answer")
    for _ in range(200):
        daemon.answers.put(rd.DaemonDown("the agent daemon did not answer"))
    assert run.join() == rd.EXIT_DAEMON and run.ran is None


def test_a_stop_while_waiting_ends_promptly_and_frees_the_port():
    port = _free_port()
    daemon = Scripted(_st("queued"))
    run = Run(daemon, port)
    _until(lambda: _health(port), "the health answer")
    run.stop.set()
    assert run.join() is not None and run.ran is None
    assert rd.port_free("127.0.0.1", port)


# ------------------------------------------------------------------ `ready`, as a process
ENGINE = '''\
import http.server, json, os, socketserver, sys
port = int(sys.argv[1])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        token = any(k in os.environ for k in ("MODELHARBOR_AGENT_TOKEN",
                                              "MODELHARBOR_AGENT_TOKEN_FILE"))
        body = json.dumps({"engine": True, "token_in_env": token}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
class S(http.server.HTTPServer):
    server_bind = socketserver.TCPServer.server_bind   # no reverse DNS lookup at start
S(("127.0.0.1", port), H).serve_forever()
'''


class FakeDaemon:
    """A stand-in daemon over real HTTP that records every request it gets."""

    def __init__(self, answers: list[dict]):
        self.answers, self.requests = list(answers), []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((self.command, self.path, dict(self.headers), body))
                answer = outer.answers[0] if len(outer.answers) == 1 else outer.answers.pop(0)
                data = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for p in started:
        if p.poll() is None:
            p.kill()
        p.wait(timeout=10)


def _ready_proc(procs, tmp_path, daemon_port: int, port: int, *extra: str,
                script: str = ENGINE) -> subprocess.Popen:
    engine = tmp_path / "engine.py"
    engine.write_text(script, "utf-8")
    env = dict(os.environ, MODELHARBOR_AGENT_TOKEN=FAKE_TOKEN_ENV,
               MODELHARBOR_AGENT_CONFIG=str(tmp_path / "no-such-agent.yml"))
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        env.pop(k, None)
    p = subprocess.Popen(
        [sys.executable, "-m", "modelharbor.agent.cli", "ready", "m",
         "--daemon", f"127.0.0.1:{daemon_port}", "--port", str(port), "--poll", "0.05",
         *extra, "--", sys.executable, str(engine), str(port)],
        env=env, stderr=subprocess.PIPE, text=True)
    procs.append(p)
    return p


def test_hold_stays_after_success_and_leaves_the_port_to_the_server(procs, tmp_path):
    port = _free_port()
    daemon = FakeDaemon([_st("queued"), _st("done", ready=True)])
    marker = tmp_path / "launched"
    script = """import os, socket, sys
from pathlib import Path
assert "MODELHARBOR_AGENT_TOKEN" not in os.environ
with socket.socket() as s:
    s.bind(("127.0.0.1", int(sys.argv[1])))
Path(__file__).with_name("launched").touch()
"""
    try:
        p = _ready_proc(procs, tmp_path, daemon.port, port, "--hold", script=script)
        _until(marker.exists, "the launch command", proc=p)
        with pytest.raises(subprocess.TimeoutExpired):
            p.wait(timeout=0.5)
        assert _health(port) is None
        p.terminate()
        code = p.wait(timeout=DEADLINE)
        if os.name != "nt":
            assert code == 143
    finally:
        daemon.close()


@pytest.mark.parametrize(("script", "expected"), [
    ("raise SystemExit(19)", 19),
    pytest.param("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", 143,
                 marks=pytest.mark.skipif(os.name == "nt", reason="POSIX signal status")),
])
def test_hold_passes_on_a_failed_start_without_waiting(procs, tmp_path, script, expected):
    daemon = FakeDaemon([_st("done", ready=True)])
    try:
        p = _ready_proc(procs, tmp_path, daemon.port, _free_port(), "--hold", script=script)
        assert p.wait(timeout=DEADLINE) == expected
    finally:
        daemon.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal handling")
def test_stopping_hold_during_launch_stops_the_child(procs, tmp_path):
    daemon = FakeDaemon([_st("done", ready=True)])
    marker = tmp_path / "launcher"
    script = """import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(__file__).with_name("launcher").write_text(str(os.getpid()))
time.sleep(60)
"""
    child = None
    try:
        p = _ready_proc(procs, tmp_path, daemon.port, _free_port(), "--hold", script=script)
        _until(lambda: marker.exists() and marker.stat().st_size, "the launcher PID", proc=p)
        child = Other(int(marker.read_text()))
        p.terminate()
        assert p.wait(timeout=DEADLINE) == 143
        assert child.gone()
    finally:
        if child is not None:
            child.stop()
        daemon.close()


def test_ready_runs_the_engine_on_the_same_port_and_never_sends_the_token(procs, tmp_path):
    port = _free_port()
    daemon = FakeDaemon([_st("queued", None, "waiting"), _st("running", 0.5, "copying"),
                         _st("running", 0.5, "copying"), _st("done", 1.0, ready=True)])
    try:
        p = _ready_proc(procs, tmp_path, daemon.port, port)
        answers = []

        def engine_up():
            h = _health(port)
            if h is not None:
                answers.append(h)
            return h is not None and h[0] == 200 and h

        status, body = _until(engine_up, "the engine's own health answer", proc=p)
        assert body == {"engine": True, "token_in_env": False}
        assert all(s == 503 for s, _ in answers[:-1])   # never 200 from ready
        assert p.poll() is None   # the engine runs in ready's place
    finally:
        daemon.close()
    assert [(m, path.split("?")[0]) for m, path, _, _ in daemon.requests][:2] == [
        ("POST", "/ready"), ("GET", "/ready")]
    for _, path, headers, body in daemon.requests:
        assert not any(k.lower() == "authorization" for k in headers)
        assert FAKE_TOKEN_ENV not in path + json.dumps(headers) + body.decode()
    assert json.loads(daemon.requests[0][3]) == {"alias": "m"}


def test_ready_terminated_while_waiting_exits_and_frees_the_port(procs, tmp_path):
    port = _free_port()
    daemon = FakeDaemon([_st("queued", None, "waiting")])
    try:
        p = _ready_proc(procs, tmp_path, daemon.port, port)
        _until(lambda: _health(port), "the health answer", proc=p)
        p.terminate()
        assert p.wait(timeout=DEADLINE) != 0
        _until(lambda: rd.port_free("127.0.0.1", port), "the port to be free")
    finally:
        daemon.close()


def test_ready_without_a_listener_configured_or_a_command_exits_non_zero(tmp_path):
    from modelharbor.agent.cli import main

    cfg = tmp_path / "agent.yml"
    cfg.write_text("service: http://127.0.0.1:1\n", "utf-8")
    assert main(["--config", str(cfg), "ready", "m", "--", "engine"]) == rd.EXIT_DAEMON
    assert main(["--config", str(cfg), "ready", "m"]) == rd.EXIT_USAGE


def test_end_to_end_through_the_listener_and_the_service(listener, procs, tmp_path):
    (client, worker, _, sc), daemon_port = listener
    _add("m")
    port = _free_port()
    p = _ready_proc(procs, tmp_path, daemon_port, port, "--timeout", str(DEADLINE * 3))
    status, body = _until(lambda: _health(port), "the health answer", proc=p)
    assert status == 503 and body["message"].startswith("m: ")
    (req,) = _moves()
    assert (req.source, req.assign, req.state) == ("agent", False, "approved")
    with sc._lock:   # one caller of the test client at a time
        worker.tick()
    _until(lambda: (h := _health(port)) and h[0] == 200, "the engine", proc=p)
    assert p.poll() is None
    assert client.get(f"/api/moves/{req.id}").json()["phase"] in ("done", "queued")


# ------------------------------------------------------------------ review fixes (PR 91)
def _ready_thread(daemon_port: int, alias: str = "m", **opts) -> Run:
    """`ready` in process against the real listener; `run` records instead of exec."""
    run = Run.__new__(Run)
    run.port, run.ran, run.code, run.port_free_at_start = None, None, None, None
    options = rd.Options(alias=alias, command=["engine"], poll_s=0.02, **opts)
    run.stop = threading.Event()
    run.thread = threading.Thread(
        target=run._go, args=(options, rd.Daemon(("127.0.0.1", daemon_port), timeout=10)),
        daemon=True)
    run.thread.start()
    return run


def test_a_removed_model_is_refused_while_its_serving_copy_is_still_verified(listener,
                                                                             capsys):
    (client, _, token, sc), port = listener
    art = _add("m", on=("ssd", "flash"))
    with sc._lock:
        r = client.post(f"/api/catalog/artifacts/{art}/remove", json={"confirm": "m"})
    assert r.status_code == 200, r.text
    assert _copies_on("m") == {"ssd": "verified", "flash": "verified"}   # jobs not run yet
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token))
    assert r.status_code == 409 and "being removed" in r.json()["detail"]
    run = _ready_thread(port)
    assert run.join() == rd.EXIT_REFUSED and run.ran is None
    assert "being removed" in capsys.readouterr().err


def test_a_model_removed_while_ready_waits_ends_the_wait(listener, capsys):
    (client, _, _, sc), port = listener
    _set(client, requests={"ui": "auto", "api": "auto", "agent": "propose", "mcp": "propose"})
    art = _add("m")
    run = _ready_thread(port)
    _until(lambda: _moves(), "the move request")
    with sc._lock:
        assert client.post(f"/api/catalog/artifacts/{art}/remove",
                           json={"confirm": "m"}).status_code == 200
    assert run.join() == rd.EXIT_REFUSED and run.ran is None
    assert "removed" in capsys.readouterr().err


def _copies_on(alias: str) -> dict[str, str]:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == alias)).one()
        return {c.tier.name: c.state.value for c in art.copies}


def _with_dependency(parent_on=("ssd", "flash"), dep_on=("flash",)) -> tuple[int, int]:
    """A model `m` on `parent_on` that needs a projector `m-proj` on `dep_on`."""
    from modelharbor.catalog.models import Dependency, DependencyKind
    parent, dep = _add("m", on=parent_on), _add("m-proj", on=dep_on, size=1024)
    with new_session() as session:
        session.add(Dependency(artifact_id=parent, requires_id=dep,
                               kind=DependencyKind.projector))
        session.commit()
    return parent, dep


def _dep_job(state, bytes_done: int = 0, detail: str | None = None) -> None:
    from modelharbor.catalog.models import JobState, TransferJob
    with new_session() as session:
        job = session.scalars(select(TransferJob).join(Artifact).where(
            Artifact.alias == "m-proj", TransferJob.op == "copy")).one()
        job.state, job.bytes_done, job.detail = JobState(state), bytes_done, detail
        session.commit()


def test_a_missing_dependency_is_requested_and_the_model_is_ready_only_with_it(env):
    client, worker, token, _ = env
    _with_dependency()
    r = client.post("/api/agent/ready", json={"artifact": "m"}, headers=_auth(token)).json()
    assert (r["ready"], r["phase"]) == (False, "queued") and r["move"] is not None
    assert r["progress"] is not None and r["progress"] < 1
    with new_session() as session:
        jobq.reconcile(session)   # queues the projector's copy; nothing runs it yet
    _dep_job("running", 512, "copying")   # the model is there, its projector half way
    st = client.get("/api/agent/ready", params={"artifact": "m", "move": r["move"]},
                    headers=_auth(token)).json()
    assert (st["ready"], st["phase"]) == (False, "running")
    assert "dependency m-proj" in st["reason"] and 0 < st["progress"] < 1
    _dep_job("queued")
    worker.tick()
    assert _copies_on("m-proj")["ssd"] == "verified"
    st = client.get("/api/agent/ready", params={"artifact": "m", "move": r["move"]},
                    headers=_auth(token)).json()
    assert (st["ready"], st["progress"]) == (True, 1.0)


def test_a_failed_dependency_ends_ready_with_its_reason(listener, capsys):
    (client, _, _, sc), port = listener
    _with_dependency()
    run = _ready_thread(port)
    _until(lambda: _moves(), "the move request")
    with sc._lock, new_session() as session:
        jobq.reconcile(session)
    with sc._lock:
        _dep_job("failed", detail="disk full")
    assert run.join() == rd.EXIT_REFUSED and run.ran is None
    err = capsys.readouterr().err
    assert "dependency m-proj" in err and "disk full" in err


# ------------------------------------------------------------------ the parent gone (issue 130)
def test_a_parent_gone_while_waiting_ends_the_wait_with_its_code_and_frees_the_port(capsys):
    """The watcher ends the wait at once: `poll_s` is long, so only the watcher can."""
    port = _free_port()
    gone = threading.Event()
    run = Run(Scripted(_st("queued")), port, parent=rd.Parent("a stand-in", gone.is_set),
              poll_s=30, parent_poll_s=0.01)
    _until(lambda: _health(port), "the health answer")
    started = time.monotonic()
    gone.set()
    assert run.join() == rd.EXIT_PARENT and run.ran is None
    assert time.monotonic() - started < 5
    assert rd.port_free("127.0.0.1", port)
    assert "has gone; the move request stays" in capsys.readouterr().err


def test_a_parent_gone_during_a_call_to_the_daemon_frees_the_port_and_leaves(monkeypatch,
                                                                             capsys):
    """A call to the daemon cannot be interrupted: past the grace, `ready` closes its
    listener and leaves, without waiting for the call to return."""
    port = _free_port()
    gone, release, left = threading.Event(), threading.Event(), threading.Event()
    seen: dict = {}

    class Blocked(Scripted):
        def follow(self, alias, move):
            self.calls.append(("follow", alias, move))
            release.wait(DEADLINE)
            return self.last

    def abandon(code: int) -> None:
        seen.update(code=code, port_free=rd.port_free("127.0.0.1", port),
                    in_call=not release.is_set())
        left.set()

    monkeypatch.setattr(rd, "abandon", abandon)
    daemon = Blocked(_st("queued"))
    run = Run(daemon, port, parent=rd.Parent("a stand-in", gone.is_set),
              parent_poll_s=0.01, parent_grace_s=0.2)
    try:
        _until(lambda: any(c[0] == "follow" for c in daemon.calls), "the call to the daemon")
        gone.set()
        assert left.wait(DEADLINE)
        assert seen == {"code": rd.EXIT_PARENT, "port_free": True, "in_call": True}
        assert "has gone; the move request stays" in capsys.readouterr().err
    finally:
        release.set()
    run.join()


def test_a_wait_that_ends_in_time_is_not_abandoned(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(rd, "abandon", calls.append)
    port = _free_port()
    gone = threading.Event()
    run = Run(Scripted(_st("queued")), port, parent=rd.Parent("a stand-in", gone.is_set),
              poll_s=30, parent_poll_s=0.01, parent_grace_s=0.2)
    _until(lambda: _health(port), "the health answer")
    gone.set()
    assert run.join() == rd.EXIT_PARENT
    time.sleep(0.5)
    assert calls == []


def test_a_parent_that_stays_changes_nothing():
    port = _free_port()
    daemon = Scripted(_st("queued"))
    run = Run(daemon, port, parent=rd.Parent("a stand-in", lambda: False), parent_poll_s=0.01)
    _until(lambda: _health(port), "the health answer")
    daemon.answers.put(_st("done", 1.0, ready=True))
    assert run.join() == 0 and run.ran


def test_the_watcher_calls_back_once_and_at_once_after_the_fact():
    gone = threading.Event()
    calls: list[str] = []
    watch = rd.ParentWatch(rd.Parent("a stand-in", gone.is_set), every_s=0.01)
    try:
        watch.on_gone(lambda: calls.append("first"))
        gone.set()
        assert watch.gone.wait(DEADLINE)
        _until(lambda: calls, "the callback")
        watch.on_gone(lambda: calls.append("late"))
        time.sleep(0.05)
        assert calls == ["first", "late"]
    finally:
        watch.close()


def test_the_real_parent_is_found_and_has_not_gone():
    parent = rd.Parent.of_this_process()
    assert parent is not None and not parent.gone()
    parent.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows exit codes")
def test_a_windows_status_code_is_passed_on_not_turned_into_minus_one():
    assert rd.exit_code(0xC000013A) == -1073741510   # STATUS_CONTROL_C_EXIT
    assert rd.exit_code(7) == 7


PARENT = '''\
import subprocess, sys
log = open(sys.argv[1], "w")
child = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=log)
print(child.pid, flush=True)
sys.stdin.read()   # until the test closes stdin, or kills this process
'''


class Other:
    """A process the test did not start itself, by pid. On Windows a handle is opened at
    once, so the test reads its end and exit code and a reused pid cannot fool it."""

    def __init__(self, pid: int):
        self.pid, self.handle = pid, None
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            self._k32 = rd._kernel32()
            self._k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                                     ctypes.POINTER(wintypes.DWORD))
            self._k32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
            # SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_TERMINATE
            self.handle = self._k32.OpenProcess(0x00100000 | 0x1000 | 0x0001, False, pid)
            assert self.handle, f"cannot open pid {pid}"

    def gone(self) -> bool:
        if self.handle is not None:
            return self._k32.WaitForSingleObject(self.handle, 0) == 0
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        try:   # a zombie nobody has reaped yet has ended too (Linux)
            with open(f"/proc/{self.pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            return False

    def exit_code(self) -> int | None:
        if self.handle is None:
            return None
        import ctypes
        from ctypes import wintypes
        code = wintypes.DWORD()
        assert self._k32.GetExitCodeProcess(self.handle, ctypes.byref(code))
        return code.value

    def stop(self) -> None:
        """Clean-up: end it if it is still there."""
        if self.gone():
            pass
        elif self.handle is not None:
            self._k32.TerminateProcess(self.handle, 1)
        else:
            import contextlib
            import signal
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
        if self.handle is not None:
            self._k32.CloseHandle(self.handle)
            self.handle = None


def _parent_of_ready(procs, tmp_path, daemon_port: int, port: int | None, launcher: str,
                     engine: list[str], *,
                     hold: bool = False) -> tuple[subprocess.Popen, Other, Path]:
    """A stand-in llama-swap: a process that starts `ready` and then waits on its stdin.
    It is run by the base interpreter, not a virtual environment's `python.exe` (on Windows
    a launcher whose job object would kill everything below it when it is killed)."""
    if launcher == "script":
        script = Path(sys.executable).with_name(
            "modelharbor-agent.exe" if os.name == "nt" else "modelharbor-agent")
        if not script.exists():
            pytest.skip(f"no console script at {script}")
        command = [str(script)]
    else:
        command = [sys.executable, "-m", "modelharbor.agent.cli"]
    command += ["ready", "m", "--daemon", f"127.0.0.1:{daemon_port}", "--poll", "0.05"]
    if port is not None:
        command += ["--port", str(port)]
    if hold:
        command.append("--hold")
    command += ["--", *engine]
    (tmp_path / "parent.py").write_text(PARENT, "utf-8")
    log = tmp_path / "ready.log"
    env = dict(os.environ, MODELHARBOR_AGENT_CONFIG=str(tmp_path / "no-such-agent.yml"))
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        env.pop(k, None)
    base = getattr(sys, "_base_executable", None) or sys.executable
    p = subprocess.Popen([base, str(tmp_path / "parent.py"), str(log), *command], env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    procs.append(p)
    line = p.stdout.readline()
    assert line.strip().isdigit(), f"the stand-in parent said {line!r}"
    return p, Other(int(line)), log


def test_hold_ends_when_the_parent_goes_after_launch(procs, tmp_path):
    daemon = FakeDaemon([_st("done", ready=True)])
    marker = tmp_path / "started"
    ready_proc = None
    try:
        p, ready_proc, log = _parent_of_ready(
            procs, tmp_path, daemon.port, None, "script",
            [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()",
             str(marker)], hold=True)
        _until(marker.exists, "the start command")
        _until(lambda: "holding" in log.read_text("utf-8"), "ready to hold")
        assert not ready_proc.gone()
        _end_parent(p, "killed")
        _until(ready_proc.gone, "ready to exit")
        assert "parent" in log.read_text("utf-8")
        if os.name == "nt":
            assert ready_proc.exit_code() == rd.EXIT_PARENT
    finally:
        if ready_proc is not None:
            ready_proc.stop()
        daemon.close()


def _end_parent(p: subprocess.Popen, how: str) -> None:
    if how == "killed":
        p.kill()
    else:
        p.stdin.close()   # it reads to the end and exits on its own
    p.wait(timeout=DEADLINE)


@pytest.mark.parametrize("how", ["exits", "killed"])
@pytest.mark.parametrize("launcher", ["module", "script"])
def test_ready_ends_and_frees_the_port_when_its_parent_has_gone(procs, tmp_path, how,
                                                                launcher):
    port = _free_port()
    daemon = FakeDaemon([_st("queued", None, "waiting")])
    ready_proc = None
    try:
        p, ready_proc, log = _parent_of_ready(procs, tmp_path, daemon.port, port, launcher,
                                              [sys.executable, "-c", "pass"])
        _until(lambda: _health(port), "the health answer")
        _end_parent(p, how)
        _until(ready_proc.gone, "`ready` to end")
        _until(lambda: rd.port_free("127.0.0.1", port), "the port to be free")
        _until(lambda: "has gone; the move request stays" in log.read_text("utf-8"),
               "the reason on standard error")
        if os.name == "nt":   # what a parent would have read: only Windows can tell here
            assert ready_proc.exit_code() == rd.EXIT_PARENT
    finally:
        if ready_proc is not None:
            ready_proc.stop()
        daemon.close()


@pytest.mark.skipif(os.name != "nt", reason="on POSIX the engine replaces `ready` (exec)")
@pytest.mark.parametrize("launcher", ["module", "script"])
def test_windows_the_engine_goes_with_ready_when_the_parent_has_gone(procs, tmp_path,
                                                                     launcher):
    pid_file = tmp_path / "engine.pid"
    engine = [sys.executable, "-c",
              "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); "
              "time.sleep(60)", str(pid_file)]
    daemon = FakeDaemon([_st("done", 1.0, ready=True)])
    others: list[Other] = []
    try:
        p, ready_proc, log = _parent_of_ready(procs, tmp_path, daemon.port, None, launcher,
                                              engine)
        others.append(ready_proc)
        text = _until(lambda: pid_file.exists() and pid_file.read_text().strip(),
                      "the engine's pid")
        engine_proc = Other(int(text))
        others.append(engine_proc)
        # The engine runs under the virtual environment's python.exe, a launcher: both go.
        launcher_pid = rd.windows_processes()[engine_proc.pid][0]
        others.append(Other(launcher_pid))
        time.sleep(0.3)
        assert not engine_proc.gone() and not ready_proc.gone()
        _end_parent(p, "killed")
        for other in others:
            _until(other.gone, f"pid {other.pid} to end")
        assert ready_proc.exit_code() == rd.EXIT_PARENT
        assert "has gone" in log.read_text("utf-8")
    finally:
        for other in others:
            other.stop()
        daemon.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows exit codes")
def test_windows_an_engine_status_code_reaches_the_caller_unchanged(procs, tmp_path):
    """An engine ended by Ctrl+Break exits with STATUS_CONTROL_C_EXIT; `ready` used to turn
    that into -1 (`sys.exit` cannot take 0xC000013A)."""
    daemon = FakeDaemon([_st("done", 1.0, ready=True)])
    try:
        p = subprocess.Popen(
            [sys.executable, "-m", "modelharbor.agent.cli", "ready", "m",
             "--daemon", f"127.0.0.1:{daemon.port}", "--",
             sys.executable, "-c", "import sys; sys.exit(-1073741510)"],
            env=dict(os.environ, MODELHARBOR_AGENT_CONFIG=str(tmp_path / "none.yml")),
            stderr=subprocess.PIPE, text=True)
        procs.append(p)
        p.wait(timeout=DEADLINE * 2)
        assert p.returncode == 0xC000013A, p.stderr.read()
    finally:
        daemon.close()


# ------------------------------------------------------------------ the front door's hooks
@pytest.fixture
def draft_pair(env):
    model = _add("target")
    draft = _add("matching-draft")
    _link(model, draft)
    return model, draft


def _link(model: int, needs: int, kind: DependencyKind = DependencyKind.draft) -> None:
    with new_session() as session:
        session.add(Dependency(artifact_id=model, requires_id=needs, kind=kind))
        session.commit()


def _prepare(client, token, alias, draft=None):
    return client.post("/api/agent/serving/prepare", headers=_auth(token),
                       json={"alias": alias, "draft": draft, "request_id": "smoke"})


def _inventory(sc) -> dict[str, dict]:
    return {m["alias"]: m for m in sc.serving_inventory()["models"]}


REV = "a" * 40


def test_inventory_lists_models_by_alias_with_every_matching_draft(env, draft_pair):
    _, _, _, sc = env
    model, _ = draft_pair
    _link(model, _add("other-draft", on=("ssd",)))
    gguf = _add("gguf-draft")
    _link(model, gguf)
    with new_session() as session:
        session.get(Artifact, gguf).format = "gguf"    # cannot draft for an MLX model
        session.commit()
    assert _inventory(sc) == {"target": {
        "alias": "target", "revision": f"target@{REV}", "format": "mlx", "engines": ["omlx"],
        "suggested_engines": [], "incompatible_engines": [], "bytes": 2048,
        "on_serving_tier": False, "dependencies": [],
        "drafts": [
            {"alias": "matching-draft", "revision": f"matching-draft@{REV}",
             "engines": ["omlx"], "incompatible_engines": [], "bytes": 2048,
             "on_serving_tier": False},
            {"alias": "other-draft", "revision": f"other-draft@{REV}", "engines": ["omlx"],
             "incompatible_engines": [], "bytes": 2048, "on_serving_tier": True,
             "file": "ssd/hf/org/other-draft"},
        ]}}


def test_inventory_lists_only_what_the_catalog_can_bring(env):
    _, _, _, sc = env
    _add("served")
    _add("no-copy", on=())
    retired, removed, old = _add("retired"), _add("removed"), _add("old")
    newer = _add("newer", on=())
    needs = _add("needs-projector", on=("ssd",))
    _link(needs, _add("projector"), DependencyKind.projector)
    with new_session() as session:
        session.get(Artifact, retired).assigned_tier = session.scalars(
            select(Tier).where(Tier.name == "archive")).one()
        session.get(Artifact, removed).removed_at = utcnow()
        session.get(Artifact, old).superseded_by_id = newer
        session.commit()
    found = _inventory(sc)
    assert set(found) == {"served", "needs-projector"}
    # The model is on the serving tier, what it always needs is not.
    assert found["needs-projector"]["on_serving_tier"] is False
    assert "files" not in found["needs-projector"]
    assert found["needs-projector"]["dependencies"] == [
        {"alias": "projector", "revision": f"projector@{REV}", "bytes": 2048, "role": "mmproj"}]


def test_prepare_brings_the_draft_only_when_it_is_named(env, draft_pair):
    from concurrent.futures import ThreadPoolExecutor

    client, worker, token, sc = env
    with ThreadPoolExecutor(max_workers=2) as pool:
        plain = list(pool.map(lambda _: _prepare(client, token, "target"), range(2)))
    assert [r.status_code for r in plain] == [202, 202]
    assert [m.members for m in _moves()] == [[]]    # the two calls share one move
    worker.tick()
    ready = _prepare(client, token, "target").json()
    assert ready["files"] == {"model": "ssd/hf/org/target"}
    assert ready["revisions"] == {"model": f"target@{REV}"}
    listed = _inventory(sc)["target"]
    assert listed["on_serving_tier"] and not listed["drafts"][0]["on_serving_tier"]

    r = _prepare(client, token, "target", "matching-draft")
    assert r.status_code == 202, r.text
    assert (r.json()["done_bytes"], r.json()["total_bytes"]) == (2048, 4096)
    assert _prepare(client, token, "target", "matching-draft").status_code == 202
    assert len(_moves()) == 2
    assert _prepare(client, token, "target").status_code == 200   # does not wait for a draft
    worker.tick()
    ready = _prepare(client, token, "target", "matching-draft")
    assert ready.status_code == 200, ready.text
    assert ready.json()["files"] == {"model": "ssd/hf/org/target",
                                     "draft": "ssd/hf/org/matching-draft"}
    assert ready.json()["revisions"] == {"model": f"target@{REV}",
                                         "draft": f"matching-draft@{REV}"}


def test_prepare_refuses_with_the_reason(env, draft_pair):
    client, _, token, _ = env
    _, draft = draft_pair
    _add("unrelated")

    def reason(alias, draft=None):
        r = _prepare(client, token, alias, draft)
        assert r.status_code == 409 and r.json()["state"] == "refused", r.text
        return r.json()["reason"]

    assert "unknown alias" in reason("nope")
    assert "not a draft that matches" in reason("target", "unrelated")
    with new_session() as session:
        session.get(Artifact, draft).format = "gguf"
        session.commit()
    assert "not a draft that matches" in reason("target", "matching-draft")
    assert _moves() == []
    _set(client, requests={"front_door": "propose"})
    assert "approval" in reason("target")
    assert _moves()[0].state == "pending"


@pytest.mark.parametrize("model, table", [
    ("M-Q4_K_M-trunk40.gguf", "M-PLE-FP8.gguf"),            # the table sorts first
    ("m-Q8_0-main.gguf", "engram/m-engram-Q8_0.gguf"),
])
def test_a_build_with_a_companion_table_is_not_offered(env, model, table):
    """The contract has no role for a table: neither file is passed off as the model."""
    client, _, token, sc = env
    build, draft, target = _add("build", on=("ssd",)), _add("draft-build"), _add("target")
    _link(target, draft)
    with new_session() as session:
        for art in (session.get(Artifact, build), session.get(Artifact, draft)):
            art.format = "gguf"
            art.files[0].path = model
            art.files.append(ArtifactFile(path=table, size=10, sha256="a" * 64))
        session.get(Artifact, target).format = "gguf"
        session.get(Artifact, target).files[0].path = "target-Q4_K_M.gguf"
        session.commit()
    found = _inventory(sc)
    assert set(found) == {"target"} and found["target"]["drafts"] == []
    refused = _prepare(client, token, "build")
    assert refused.status_code == 409 and table in refused.json()["reason"]
    assert _moves() == []


def _files(artifact: int, *paths: str, format: str = "mlx", folder: str | None = None) -> None:
    """Give it these files, and `folder` as its library folder, in the records only."""
    with new_session() as session:
        art = session.get(Artifact, artifact)
        art.format, art.folder = format, folder
        art.files.clear()
        session.flush()   # a new file may have the path of an old one
        art.files = [ArtifactFile(path=p, size=10, sha256="a" * 64) for p in paths]
        for copy in art.copies:
            copy.path = art.library_folder
        session.commit()


def _shown(client) -> dict[str, str | None]:
    """What the Library says of each model and the front door."""
    return {a["label"]: a["not_offered"] for a in client.get("/api/catalog/artifacts").json()}


BUILD = ("mlx-8bit/config.json", "mlx-8bit/model.safetensors")
MTP = ("mlx-8bit-mtp/config.json", "mlx-8bit-mtp/model.safetensors")


def _older_agent() -> None:
    """The serving tier's file work is `ai-01`'s, whose hello did not list `views`."""
    with new_session() as session:
        tier = session.scalars(select(Tier).where(Tier.name == "ssd")).one()
        tier.agent = session.scalars(select(Agent).where(Agent.name == "ai-01")).one()
        tier.local_agent = False
        session.commit()


@pytest.mark.parametrize("on", [("ssd",), ("flash",)])
@pytest.mark.parametrize("files, where, older", [
    (BUILD, "hf/org/build/mlx-8bit", True),
    (BUILD + MTP, "hf/org/build/mlx-8bit", True),            # with its bundled draft
    (("weights/config.json", "weights/model.safetensors"), "hf/org/build/weights", True),
    # No view can show these, whoever would make it. Nor is there a model at the top.
    (("LICENSE", *BUILD), "a folder inside hf/org/build", False),
    ((*BUILD, "mlx-4bit/config.json", "mlx-4bit/model.safetensors"),
     "a folder inside hf/org/build", False),
])
def test_an_mlx_build_omlx_cannot_reach_is_not_offered(env, on, files, where, older):
    client, _, token, sc = env
    if older:
        _older_agent()
    _files(_add("build", on=on), *files)
    assert _inventory(sc) == {}
    for draft in (None, "build"):
        refused = _prepare(client, token, "build", draft)
        assert refused.status_code == 409 and refused.json() == {
            "state": "refused", "reason": f"build cannot be served: its model files are in "
            f"{where}, and oMLX looks for models at most 2 folders below hf"}
    assert _moves() == []   # nothing is copied for it


@pytest.mark.parametrize("format, folder, files, model", [
    ("mlx", None, ("config.json", "model.safetensors"), "hf/org/m"),
    ("mlx", None, ("config.json", "model.safetensors", "1_Pooling/config.json"), "hf/org/m"),
    ("mlx", "hf/org/m@aaaaaaaa", ("config.json", "model.safetensors"), "hf/org/m@aaaaaaaa"),
    ("gguf", None, ("Q4_K_M/m-Q4_K_M.gguf",), "hf/org/m/Q4_K_M/m-Q4_K_M.gguf"),
    ("gguf", None, ("config.json", "m-Q4_K_M.gguf"), "hf/org/m/m-Q4_K_M.gguf"),
])
def test_a_model_its_engine_can_reach_is_still_offered(env, format, folder, files, model):
    client, _, token, sc = env
    _files(_add("m", on=("ssd",)), *files, format=format, folder=folder)
    assert _inventory(sc)["m"]["files"] == {"model": f"ssd/{model}"}
    assert _prepare(client, token, "m").json()["files"] == {"model": f"ssd/{model}"}


def test_a_build_is_judged_by_the_folder_its_serving_copy_has(env):
    """Not by its label or its other copies: the path the engine would get."""
    _, _, _, sc = env
    build = _add("build", on=("ssd", "flash"))
    _files(build, *BUILD)
    with new_session() as session:
        on_ssd = next(c for c in session.get(Artifact, build).copies if c.tier.name == "ssd")
        on_ssd.path = "hf/build"
        session.commit()
    assert _inventory(sc)["build"]["files"] == {"model": "ssd/hf/build/mlx-8bit"}


@pytest.mark.parametrize("format", ["mlx", "safetensors"])
@pytest.mark.parametrize("files, older", [(BUILD, True), (("LICENSE", *BUILD), False)])
def test_a_linked_draft_omlx_cannot_reach_is_not_listed(env, draft_pair, format, files, older):
    client, _, token, sc = env
    if older:
        _older_agent()
    model, draft = draft_pair
    _link(model, _add("other-draft"))
    _files(draft, *files, format=format)
    assert [d["alias"] for d in _inventory(sc)["target"]["drafts"]] == ["other-draft"]
    refused = _prepare(client, token, "target", "matching-draft")
    assert refused.status_code == 409
    assert "hf/org/matching-draft" in refused.json()["reason"]
    assert _moves() == []
    assert _prepare(client, token, "target").status_code == 202   # the model itself is served


def test_the_library_says_why_a_build_is_not_offered(env, draft_pair):
    client, _, token, _ = env
    _, draft = draft_pair
    gguf, retired, old = _add("gguf"), _add("retired"), _add("old")
    for build in (_add("build"), draft, retired, old):
        _files(build, *BUILD)
    _files(gguf, "Q4_K_M/m-Q4_K_M.gguf", format="gguf")
    with new_session() as session:
        session.get(Artifact, retired).assigned_tier = session.scalars(
            select(Tier).where(Tier.name == "archive")).one()
        session.get(Artifact, old).superseded_by_id = gguf
        session.commit()
    assert set(_shown(client).values()) == {None}   # no agent lists a front door
    _older_agent()

    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {"name": "berth", "type": "berth", "reachable": False, "models": []}]})
    assert r.status_code == 204, r.text
    shown = {alias: why for alias, why in _shown(client).items() if why}
    assert set(shown) == {"build", "matching-draft", "retired"}   # not the superseded one
    assert shown["build"] == ("its model files are in hf/org/build/mlx-8bit, and oMLX looks for "
                              "models at most 2 folders below hf")
    assert shown["retired"] == (
        "it is retired (assigned to the archive tier archive); Automatic or the serving tier ssd "
        "would offer it once this is solved too: retired cannot be served: its model files are in "
        "hf/org/retired/mlx-8bit, and oMLX looks for models at most 2 folders below hf")


def _front_door(client, token) -> None:
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {"name": "berth", "type": "berth", "reachable": False, "models": []}]})
    assert r.status_code == 204, r.text


def _assign_to(tier: str, *ids: int) -> None:
    with new_session() as session:
        to = session.scalars(select(Tier).where(Tier.name == tier)).one()
        for i in ids:
            session.get(Artifact, i).assigned_tier = to
        session.commit()


def test_the_library_says_that_an_assignment_keeps_a_model_back(env, draft_pair):
    client, _, token, sc = env
    model, _ = draft_pair
    assigned, pinned, loose = _add("assigned"), _add("pinned"), _add("loose-draft")
    with new_session() as session:
        session.get(Artifact, loose).role = "draft"
        session.commit()
    _assign_to("flash", assigned, model, loose)
    _assign_to("ssd", pinned)
    assert set(_shown(client).values()) == {None}   # no agent lists a front door
    _front_door(client, token)
    why = "it is assigned to flash; Automatic or the serving tier ssd would offer it"
    # A dependency follows its model and says nothing of its own. Automatic would not have a
    # draft offered either, linked or not.
    assert _shown(client) == {"assigned": why, "target": why, "matching-draft": None,
                              "pinned": None, "loose-draft": None}
    r = client.post("/api/catalog/automatic", json={"ids": [assigned, model]})
    assert r.status_code == 200, r.text
    assert set(_shown(client).values()) == {None}
    assert set(_inventory(sc)) == {"assigned", "target", "pinned"}


@pytest.mark.parametrize("files, format, needs, reason", [
    (("LICENSE", *BUILD), "mlx", None, "oMLX looks for models at most 2 folders below hf"),
    (("m-Q4_K_M.gguf", "mmproj-F16.gguf", "mmproj-Q8_0.gguf"), "gguf", None,
     "more than one projector in the lock"),
    (("Q4_K_M/m-Q4_K_M.gguf", "m-PLE-FP8.gguf"), "gguf", None, "companion table"),
    (("mmproj-F16.gguf",), "gguf", None, "has no GGUF target in its lock"),
    ((), "mlx", None, "has no files in its lock"),
    (("model.safetensors",), "mlx", "two", "more than one required tokenizer"),
    (("model.safetensors",), "mlx", "removed", "required tokenizer tok0 is unavailable"),
    # Only models and drafts get a view, so this part never does.
    (("model.safetensors",), "mlx", "too deep", "tok0 cannot be served: its model files are in"),
])
def test_a_second_reason_is_named_with_the_assignment_and_is_the_one_prepare_gives(
        env, files, format, needs, reason):
    client, _, token, _ = env
    _front_door(client, token)
    model = _add("m")
    _files(model, *files, format=format)
    deps = [_add(f"tok{i}") for i in range(2 if needs == "two" else 1)] if needs else []
    for dep in deps:
        _link(model, dep, DependencyKind.tokenizer)
    if needs == "removed":
        with new_session() as session:
            session.get(Artifact, deps[0]).removed_at = utcnow()
            session.commit()
    if needs == "too deep":
        _files(deps[0], *BUILD, format="safetensors")
    _assign_to("flash", model)
    first, _, second = _shown(client)["m"].partition(" once this is solved too: ")
    assert first == "it is assigned to flash; Automatic or the serving tier ssd would offer it"
    assert reason in second

    # Solved the first alone, the second stays, and prepare refuses for just that.
    r = client.post("/api/catalog/automatic", json={"ids": [model]})
    assert r.status_code == 200, r.text
    assert _shown(client)["m"] is not None
    refused = _prepare(client, token, "m")
    assert refused.status_code == 409 and refused.json()["reason"] == second


def test_a_bundled_draft_is_listed_under_the_models_own_alias(env, tmp_path):
    """Only a repository without an owner has its builds where oMLX looks: `hf/<repo>/<build>`."""
    _, _, _, sc = env
    model = _add("bundled", on=("ssd",))
    with new_session() as session:
        art = session.get(Artifact, model)
        art.repo = "bundled"
        art.copies[0].path = art.library_folder
        art.files[0].path = "mlx-8bit/model.safetensors"
        art.files.extend([
            ArtifactFile(path="mlx-8bit-mtp/config.json", size=10, sha256="a" * 64),
            ArtifactFile(path="mlx-8bit-mtp/model.safetensors", size=90, sha256="b" * 64),
        ])
        art.total_bytes += 100
        session.commit()

    listener = ReadyListener(("127.0.0.1", 0), sc, berth_token="test-hook",
                             roots={"ssd": tmp_path}).start()
    try:
        base = f"http://127.0.0.1:{listener.port}"
        assert httpx.get(base + "/v1/inventory", trust_env=False).status_code == 401
        auth = _auth("test-hook")
        main, mtp = (str(tmp_path / "ssd" / "hf/bundled" / f)
                     for f in ("mlx-8bit", "mlx-8bit-mtp"))
        out = httpx.get(base + "/v1/inventory", headers=auth, trust_env=False).json()
        assert "tier" not in out
        listed = out["models"][0]
        assert (listed["bytes"], listed["files"]) == (2048, {"model": main})
        assert listed["drafts"] == [{"alias": "bundled", "revision": f"bundled@{REV}",
                                     "engines": ["omlx"], "incompatible_engines": [],
                                     "bytes": 100,
                                     "on_serving_tier": True, "file": mtp}]

        def prepare(body):
            return httpx.post(base + "/v1/prepare", headers=auth, trust_env=False, json=body)

        r = prepare({"alias": "bundled", "draft": "bundled", "request_id": "smoke"})
        assert r.status_code == 200, r.text
        assert r.json() == {"state": "ready", "files": {"model": main, "draft": mtp},
                            "revisions": {"model": f"bundled@{REV}", "draft": f"bundled@{REV}"}}
        r = prepare({"alias": "bundled", "draft": None, "request_id": "smoke"})
        assert r.json()["files"] == {"model": main}
        assert prepare({"alias": "bundled", "request_id": "smoke"}).status_code == 400
        assert prepare({"name": "bundled", "request_id": "smoke"}).status_code == 400
    finally:
        listener.stop()
    assert _moves() == []


def test_the_listener_tells_a_refusal_from_no_answer(env, tmp_path):
    """Berth's hook contract: a 409 with its state is a refusal; 502 is no answer, and Berth
    then uses its cached inventory."""
    def ask(client):
        listener = ReadyListener(("127.0.0.1", 0), client, berth_token="test-hook",
                                 roots={"ssd": tmp_path}).start()
        try:
            base = f"http://127.0.0.1:{listener.port}"
            args = {"headers": _auth("test-hook"), "trust_env": False, "timeout": 30}
            return (httpx.get(base + "/v1/inventory", **args),
                    httpx.post(base + "/v1/prepare", **args,
                               json={"alias": "nope", "draft": None, "request_id": "smoke"}))
        finally:
            listener.stop()

    inventory, prepare = ask(env[3])
    assert inventory.status_code == 200
    assert prepare.status_code == 409
    assert prepare.json() == {"state": "refused", "reason": "unknown alias 'nope'"}

    def down(request):
        raise httpx.ConnectError("refused")

    with httpx.Client(transport=httpx.MockTransport(down)) as http:
        answers = ask(ServiceClient("http://service.example.lan", "x", http=http))
    assert [r.status_code for r in answers] == [502, 502]
    assert all("state" not in r.json() for r in answers)


def test_an_artifact_without_a_commit_is_named_by_its_lock(env):
    model = _add("m")
    with new_session() as session:
        art = session.get(Artifact, model)
        art.revision = None
        first = art.exact_revision
        assert first.startswith("m@lock-") and first == art.exact_revision
        art.files[0].sha256 = "c" * 64
        assert art.exact_revision != first

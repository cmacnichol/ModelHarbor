"""llama-swap models started through `modelharbor-agent ready <alias>` (issue 97, items 2,
3 and 5; docs/host-agent.md, step 10): the alias read from a `cmd`, the alias route to an
artifact for the in-use guard, precedence of the folder, `check`'s lines for unknown
aliases, and a key that may read only the endpoints the agent calls.

The llama-swap here is a stand-in HTTP server answering as its docs describe; none of it
was recorded from a live llama-swap."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_host_agent import (  # noqa: F401  (world is a fixture)
    _add_agent,
    _artifact,
    _assign,
    _auth,
    _host,
    _jobs,
    _markers,
    world,
)

from modelharbor.agent import engines
from modelharbor.agent.cli import build_parser, check_swap, cmd_check
from modelharbor.agent.client import Refused, ServiceClient, Unreachable
from modelharbor.agent.config import AgentConfig, Secrets
from modelharbor.agent.engines import Engine, adapters, swap
from modelharbor.agent.engines.swap import SwapConfigError, config_commands, ready_alias
from modelharbor.agent.spec import JobSpec
from modelharbor.catalog.models import Artifact, EngineState
from modelharbor.db import new_session

KEY = "swap-read-key"


@pytest.fixture(autouse=True)
def _fresh_counters():
    adapters.reset_counters()
    yield
    adapters.reset_counters()


# ------------------------------------------------------------------ the alias in a cmd
@pytest.mark.parametrize("cmd,alias", [
    ("modelharbor-agent ready --hold coder-large --port 9876 -- lms-serve", "coder-large"),
    ("modelharbor-agent ready coder-large --port ${PORT} -- llama-server --port ${PORT}",
     "coder-large"),
    # options before the alias, in both forms, and abbreviated as argparse allows
    ("modelharbor-agent ready --port ${PORT} --timeout 600 coder -- splash --profile p.yml",
     "coder"),
    ("modelharbor-agent ready --port=${PORT} --health-path=/health coder -- x", "coder"),
    ("modelharbor-agent ready --po 9000 --time 5 coder -- x", "coder"),
    # --config and -v before `ready`, --daemon and --config after it
    ("modelharbor-agent --config /etc/modelharbor/agent.yml -v ready coder -- x", "coder"),
    ("modelharbor-agent --config=/etc/a.yml ready --daemon 127.0.0.1:8770 coder -- x",
     "coder"),
    ("modelharbor-agent ready coder --daemon 127.0.0.1:8770 --config /etc/a.yml -- x",
     "coder"),
    # full paths, quoted, with spaces, on Windows and POSIX
    ('"/opt/my tools/bin/modelharbor-agent" ready coder -- x', "coder"),
    ("'/usr/local/bin/modelharbor-agent' ready coder -- x", "coder"),
    (r'"C:\Program Files\ModelHarbor\modelharbor-agent.exe" ready coder -- x.exe', "coder"),
    (r"C:\Tools\modelharbor-agent.exe ready coder -- x.exe", "coder"),
    ("/Users/<service-user>/.local/bin/MODELHARBOR-AGENT ready coder -- x", "coder"),
    # through a launcher, and as a module
    ("env A=1 modelharbor-agent ready coder -- x", "coder"),
    ("python -m modelharbor.agent.cli ready coder -- x", "coder"),
    # a multi-line cmd, as YAML's `|` gives it
    ("modelharbor-agent ready coder \\\n  --port ${PORT} \\\n  -- llama-server -m m.gguf",
     "coder"),
    # a list instead of a string
    (["modelharbor-agent", "ready", "coder", "--", "x"], "coder"),
    # not a ready command
    ("llama-server --port ${PORT} -m /opt/ai/models/hf/o/r/m.gguf", None),
    ("modelharbor-agent run --execute", None),
    ("modelharbor-agent check", None),
    # `--` ends ready's arguments: no alias before it, or the alias only in the command
    ("modelharbor-agent ready --port 9000 -- coder", None),
    ("modelharbor-agent ready -- llama-server", None),
    ("modelharbor-agent ready", None),
    # the engine command after `--` names the agent again: only the first counts
    ("modelharbor-agent ready a -- modelharbor-agent ready b -- x", "a"),
    ("not-modelharbor-agent ready coder -- x", None),
    ('modelharbor-agent ready "unclosed -- x', None),
    (None, None),
    (42, None),
])
def test_ready_alias_from_cmd(cmd, alias):
    assert ready_alias(cmd) == alias


def test_the_option_sets_match_the_commands_parser():
    """swap.py reads `ready`'s arguments by hand; its option sets are the parser's."""
    parser = build_parser()
    sub = next(a for a in parser._actions if a.choices and "ready" in a.choices)
    ready = sub.choices["ready"]

    def options(p, values: bool) -> set[str]:
        return {o for a in p._actions for o in a.option_strings
                if (a.nargs != 0) == values}

    assert options(ready, True) == set(swap.READY_VALUE_OPTIONS)
    assert options(parser, True) == set(swap.GLOBAL_VALUE_OPTIONS)
    assert options(parser, False) == set(swap.GLOBAL_FLAGS)
    assert options(ready, False) == set(swap.READY_FLAGS)
    assert [a.dest for a in ready._actions if not a.option_strings] == ["alias"]


def test_check_recognizes_a_launcher_macro_before_the_model_runs(fake_swap, tmp_path,
                                                               capsys, monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    cfg = tmp_path / "swap.yaml"
    cfg.write_text(
        "macros:\n  mh: /opt/tools/modelharbor-agent\n  daemon: 127.0.0.1:8770\n"
        "models:\n  chat:\n    cmd: >\n"
        "      ${mh} ready missing --daemon ${daemon} --port ${PORT} -- wrapper\n",
        encoding="utf-8",
    )
    code, out = _check(capsys, _engine(fake_swap, config=str(cfg)), FakeService(set()))
    assert code == 1
    assert _lines(out, "ready aliases") == ["missing (unknown)"]


def test_config_commands(tmp_path):
    p = tmp_path / "llama-swap.yaml"
    p.write_text("healthCheckTimeout: 1800\nmodels:\n"
                 "  coder:\n    cmd: modelharbor-agent ready coder -- x\n"
                 "  plain:\n    cmd: llama-server -m m.gguf\n"
                 "  odd: just-a-string\n", encoding="utf-8")
    assert config_commands(p) == {"coder": "modelharbor-agent ready coder -- x",
                                  "plain": "llama-server -m m.gguf", "odd": None}
    with pytest.raises(SwapConfigError, match="cannot read"):
        config_commands(tmp_path / "missing.yaml")
    p.write_text("models: [1, 2]\n", encoding="utf-8")
    with pytest.raises(SwapConfigError, match="not a mapping"):
        config_commands(p)
    p.write_text("models: {a: [\n", encoding="utf-8")
    with pytest.raises(SwapConfigError, match="not YAML"):
        config_commands(p)


# ------------------------------------------------------------------ a stand-in llama-swap
class FakeSwap:
    """llama-swap's `/running` and `/api/metrics/activity` behind a scoped key: those two
    answer with the key, `401` without it, and every other path answers `403` even with
    it (the key may read nothing else). `calls` keeps each path asked for."""

    def __init__(self, running: list[dict], key: str | None = KEY,
                 readable: tuple[str, ...] = ("/running", "/api/metrics/activity")):
        self.running, self.key, self.readable, self.calls = running, key, readable, []
        self.silent = False   # drops each connection without an answer
        swap_ = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def _answer(self) -> None:
                path = self.path.split("?", 1)[0]
                swap_.calls.append((self.command, path))
                if swap_.silent:
                    self.close_connection = True
                    return
                allowed = {"/running": {"running": swap_.running},
                           "/api/metrics/activity": []}
                sent = self.headers.get("Authorization")
                if swap_.key and sent != f"Bearer {swap_.key}":
                    status, body = 401, {"error": "unauthorized"}
                elif self.command == "GET" and path in allowed and path in swap_.readable:
                    status, body = 200, allowed[path]
                else:
                    status, body = 403, {"error": "forbidden for this key"}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _answer  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake_swap() -> Iterator[FakeSwap]:
    s = FakeSwap([])
    yield s
    s.close()


def _swap_config(tmp_path: Path, models: dict[str, str]) -> Path:
    p = tmp_path / "llama-swap.yaml"
    p.write_text("models:\n" + "".join(
        f"  {name}:\n    cmd: {json.dumps(cmd)}\n" for name, cmd in models.items()),
        encoding="utf-8")
    return p


def _engine(swap_: FakeSwap, **kw) -> dict:
    return {"name": "swap", "type": "llama-swap", "url": swap_.url, "key_env": "SWAP_KEY",
            **kw}


# ------------------------------------------------------------------ the adapter
def test_a_scoped_key_is_enough(fake_swap, monkeypatch, tmp_path):
    """Every endpoint but the two the agent reads answers 403 (and those two 401 without
    the key): the adapter still reads what is loaded, and calls nothing else."""
    monkeypatch.setenv("SWAP_KEY", KEY)
    fake_swap.running = [{"model": "coder", "state": "ready",
                          "cmd": "modelharbor-agent ready coder -- splash"}]
    r = engines.read(Engine.from_dict(_engine(fake_swap)), {})
    assert r["reachable"], r
    assert [(m["model"], m["alias"], m["loaded"]) for m in r["models"]] == \
        [("coder", "coder", True)]
    assert set(fake_swap.calls) == {("GET", "/running"), ("GET", "/api/metrics/activity")}
    assert engines.loaded_under([r], "ssd", "hf/x/y", alias="coder")

    # Without the key the engine is not readable: not reachable, never "nothing loaded".
    monkeypatch.delenv("SWAP_KEY")
    r = engines.read(Engine.from_dict(_engine(fake_swap)), {})
    assert r["reachable"] is False and "401" in r["error"]


def test_a_key_that_cannot_read_the_activity_still_reads_what_is_loaded(monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    fake = FakeSwap([{"model": "c", "state": "ready",
                      "cmd": "modelharbor-agent ready c -- x"}], readable=("/running",))
    try:
        r = engines.read(Engine.from_dict(_engine(fake)), {})
    finally:
        fake.close()
    assert r["reachable"]
    m = r["models"][0]
    assert m["alias"] == "c" and m["loaded"] and m["requests"] is None


def _read(routes: dict, roots: dict, **kw) -> dict:
    def handle(request: httpx.Request) -> httpx.Response:
        hit = routes.get(request.url.path)
        return httpx.Response(404) if hit is None else httpx.Response(200, json=hit)
    e = Engine.from_dict({"name": "swap", "type": "llama-swap", "url": "http://swap", **kw})
    return engines.read(e, roots, httpx.Client(transport=httpx.MockTransport(handle)))


def test_the_cmd_comes_from_running_else_from_the_config_file(tmp_path):
    cfg = _swap_config(tmp_path, {"a": "modelharbor-agent ready a-alias -- x",
                                  "b": "modelharbor-agent ready b-config -- x"})
    running = {"running": [
        {"model": "a", "state": "ready"},                                  # config file
        {"model": "b", "state": "ready",
         "cmd": "modelharbor-agent ready b-running -- x"},                  # /running wins
        {"model": "c", "state": "ready"}]}                                 # neither
    by = {m["model"]: m for m in _read({"/running": running}, {}, config=str(cfg))["models"]}
    assert (by["a"]["alias"], by["b"]["alias"], by["c"]["alias"]) == \
        ("a-alias", "b-running", None)


def test_an_unreadable_config_file_reads_as_not_reachable(tmp_path):
    r = _read({"/running": {"running": []}}, {}, config=str(tmp_path / "missing.yaml"))
    assert r["reachable"] is False and "cannot read" in r["error"]


def test_a_folder_from_the_command_or_models_is_reported_beside_the_alias(tmp_path):
    roots = {"ssd": tmp_path / "ssd"}
    path = roots["ssd"] / "hf" / "o" / "r" / "m.gguf"
    running = {"running": [
        {"model": "m", "state": "ready",
         "cmd": f"modelharbor-agent ready m -- llama-server -m {path.as_posix()}"},
        {"model": "n", "state": "ready", "cmd": "modelharbor-agent ready n -- splash"}]}
    by = {m["model"]: m for m in _read({"/running": running}, roots,
                                       models={"n": "ssd:hf/o/n"})["models"]}
    assert (by["m"]["tier"], by["m"]["dir"], by["m"]["alias"]) == ("ssd", "hf/o/r", "m")
    assert (by["n"]["tier"], by["n"]["dir"], by["n"]["alias"]) == ("ssd", "hf/o/n", "n")


def test_loaded_under_by_alias_needs_a_loaded_model():
    report = {"reachable": True, "models": [
        {"model": "a", "alias": "a", "loaded": False, "tier": None, "dir": None}]}
    assert not engines.loaded_under([report], "ssd", "hf/o/a", alias="a")
    report["models"][0]["loaded"] = True
    assert engines.loaded_under([report], "ssd", "hf/o/a", alias="a")
    assert not engines.loaded_under([report], "ssd", "hf/o/a", alias="b")
    assert not engines.loaded_under([report], "ssd", "hf/o/a")
    assert not engines.loaded_under([{**report, "reachable": False}], "ssd", "x", alias="a")


def test_a_remove_job_description_carries_the_alias():
    spec = JobSpec.from_dict({"job": 1, "claim": "c", "op": "remove",
                              "dest": {"tier": "ssd", "dir": "hf/o/a"}, "alias": "a"})
    assert spec.alias == "a" and spec.to_dict()["alias"] == "a"
    old = JobSpec.from_dict({"job": 1, "claim": "c", "op": "remove",
                             "dest": {"tier": "ssd", "dir": "hf/o/a"}})
    assert old.alias is None


# ------------------------------------------------------------------ end to end
def _wrapper_world(client, roots, tmp_path, fake, monkeypatch, aliases: dict[str, str]):
    """An agent watching the stand-in llama-swap, whose config starts each model through
    `ready` with a wrapper command and no -m."""
    monkeypatch.setenv("SWAP_KEY", KEY)
    _, token = _add_agent(client)
    _markers(client, token, roots)
    cfg = _swap_config(tmp_path, {model: f"modelharbor-agent ready {alias} --port ${{PORT}} "
                                         "-- splash-wrapper --port ${PORT}"
                                  for model, alias in aliases.items()})
    agent = _host(client, token, roots)
    agent.cfg.engines = [_engine(fake, config=str(cfg))]
    agent.hello()
    return agent, token


def _artifact_view(client, art: int) -> dict:
    return next(x for x in client.get("/api/catalog/artifacts").json() if x["id"] == art)


def test_a_wrapper_engine_started_through_ready_is_in_use(world, tmp_path, fake_swap,  # noqa: F811
                                                          monkeypatch):
    client, _, roots = world
    agent, _ = _wrapper_world(client, roots, tmp_path, fake_swap, monkeypatch,
                              {"coder": "m"})
    art = _artifact(roots, on="ssd")
    fake_swap.running = [{"model": "coder", "state": "ready"}]   # no cmd in /running

    # The fresh read before a removal: the service has no engine report yet, so it lets
    # the removal out of ssd run; the agent reads llama-swap again and releases it.
    _assign(client, art, "flash")
    assert agent.once() is True
    assert _jobs(client)[0][:3] == ("copy", "flash", "done")
    from modelharbor.tiers import jobs as jobq
    with new_session() as session:  # the worker's next pass
        jobq.reconcile(session)
    assert agent.once() is True
    remove = next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "remove")
    assert remove["state"] == "queued" and "loaded" in remove["detail"]
    assert (roots["ssd"] / "hf/org/m/model.safetensors").is_file()

    # The engine report ties the model to the artifact by its alias: in use for the guard.
    agent.client.engines(agent.engine_reports(), 15)
    a = _artifact_view(client, art)
    assert a["loaded_on"] == ["swap"]
    from modelharbor.tiers.state import in_use_ids
    with new_session() as session:
        assert art in in_use_ids(session)
    names = client.get("/api/agents").json()["agents"][0]["engines"]
    assert names == [{"engine": "swap", "model": "coder", "artifact": "m", "loaded": True,
                      "busy": False}]
    assert set(fake_swap.calls) == {("GET", "/running"), ("GET", "/api/metrics/activity")}

    # Stopped: no longer in use.
    fake_swap.running = []
    agent.client.engines(agent.engine_reports(), 15)
    assert _artifact_view(client, art)["loaded_on"] == []


def test_a_wrapper_engine_that_drops_the_fresh_read_keeps_its_model(
        world, tmp_path, fake_swap, monkeypatch):  # noqa: F811
    """The model was loaded after the last report, and the engine does not answer the fresh
    read (issue 295)."""
    client, _, roots = world
    agent, _ = _wrapper_world(client, roots, tmp_path, fake_swap, monkeypatch,
                              {"coder": "m"})
    art = _artifact(roots, on="ssd")
    _assign(client, art, "flash")
    assert agent.once() is True
    agent.poll_engines()   # nothing loaded yet
    from modelharbor.tiers import jobs as jobq
    with new_session() as session:
        jobq.reconcile(session)
    fake_swap.running = [{"model": "coder", "state": "ready"}]
    fake_swap.silent = True
    assert agent.once() is True
    remove = next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "remove")
    assert remove["state"] == "queued" and "swap did not answer" in remove["detail"]
    assert (roots["ssd"] / "hf/org/m/model.safetensors").is_file()


def test_unidentified_fresh_load_releases_removal(world, tmp_path, fake_swap,  # noqa: F811
                                                  monkeypatch):
    client, _, roots = world
    agent, _ = _wrapper_world(client, roots, tmp_path, fake_swap, monkeypatch,
                              {"ghost": "no-such-alias"})
    art = _artifact(roots, on="ssd")
    _assign(client, art, "flash")
    assert agent.once()
    _assign(client, art, "flash")
    # No report has reached the service yet. The pre-removal read sees the unknown load.
    fake_swap.running = [{"model": "ghost", "state": "ready"}]
    assert agent.once()
    remove = next(j for j in client.get("/api/jobs").json()["jobs"] if j["op"] == "remove")
    assert remove["state"] == "queued" and "unknown loaded model" in remove["detail"]
    assert (roots["ssd"] / "hf/org/m/model.safetensors").is_file()


def test_an_unknown_alias_adds_nothing_and_is_no_error(world, tmp_path, fake_swap,  # noqa: F811
                                                       monkeypatch):
    client, _, roots = world
    agent, token = _wrapper_world(client, roots, tmp_path, fake_swap, monkeypatch,
                                  {"ghost": "no-such-alias"})
    art = _artifact(roots, on="ssd")
    fake_swap.running = [{"model": "ghost", "state": "ready"}]
    r = client.post("/api/agent/engines", headers=_auth(token),
                    json={"engines": agent.engine_reports(), "interval_s": 15})
    assert r.status_code == 204, r.text
    assert _artifact_view(client, art)["loaded_on"] == []
    with new_session() as session:
        row = session.scalars(select(EngineState)).one()
        assert (row.model, row.artifact_id, row.loaded) == ("ghost", None, True)
    # Not a string, or longer than an alias can be: ignored the same way.
    for alias in (7, "x" * 500):
        r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
            {"name": "swap", "type": "llama-swap",
             "models": [{"model": "g", "alias": alias, "loaded": True}]}]})
        assert r.status_code == 204, r.text
    assert _artifact_view(client, art)["loaded_on"] == []


def test_the_folder_wins_over_the_alias(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    m = _artifact(roots, on="ssd", alias="m")
    other = _artifact(roots, on="ssd", alias="other")

    def report(**model) -> None:
        r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
            {"name": "swap", "type": "llama-swap",
             "models": [{"model": "x", "loaded": True, **model}]}]})
        assert r.status_code == 204, r.text

    report(tier="ssd", dir="hf/org/m", alias="other")
    assert (_artifact_view(client, m)["loaded_on"],
            _artifact_view(client, other)["loaded_on"]) == (["swap"], [])
    # A folder that names no copy: the alias decides (fail safe).
    report(tier="ssd", dir="hf/org/nothing-here", alias="other")
    assert (_artifact_view(client, m)["loaded_on"],
            _artifact_view(client, other)["loaded_on"]) == ([], ["swap"])


def test_a_removed_artifact_is_still_guarded_by_its_alias(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    art = _artifact(roots, on="ssd")
    with new_session() as session:
        from modelharbor.catalog.models import utcnow
        session.get(Artifact, art).removed_at = utcnow()
        session.commit()
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {"name": "swap", "type": "llama-swap",
         "models": [{"model": "x", "alias": "m", "loaded": True}]}]})
    assert r.status_code == 204
    from modelharbor.tiers.state import in_use_ids
    with new_session() as session:
        assert art in in_use_ids(session)


def test_an_alias_guards_the_older_revision_it_may_have_loaded(world):  # noqa: F811
    """An alias says nothing of the revision: an engine started before the alias moved
    reads the older revision's files, which a newer copy would replace in place."""
    from modelharbor.catalog.models import TransferJob
    from modelharbor.tiers import jobs as jobq
    from modelharbor.tiers.state import in_use_ids

    client, _, roots = world
    _, token = _add_agent(client)
    old = _artifact(roots, on="ssd")
    new = _artifact(roots, on="flash", alias="m2")
    with new_session() as session:
        # m2 is the newer revision of m: same alias and repo.
        a_old, a_new = session.get(Artifact, old), session.get(Artifact, new)
        a_old.superseded_by_id = a_new.id
        session.flush()
        a_new.alias, a_new.repo, a_new.revision = "m", "org/m", "b" * 40
        session.commit()
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {"name": "swap", "type": "llama-swap",
         "models": [{"model": "x", "alias": "m", "loaded": True, "requests": 3}]}]})
    assert r.status_code == 204, r.text
    with new_session() as session:
        assert {old, new} <= in_use_ids(session)
        job = TransferJob(artifact_id=new, tier_id=session.get(Artifact, old).copies[0].tier_id,
                          op="copy", state="queued", rule="assign", reason="test")
        session.add(job)
        session.flush()
        why = jobq.blocked(session, job)
        assert why and "older revision" in why and "in use" in why
        session.rollback()
    # Usage is counted once, for the current revision.
    assert _artifact_view(client, new)["requests_30d"] == 3
    assert _artifact_view(client, old)["requests_30d"] == 0
    # Unloaded: neither stays guarded.
    r = client.post("/api/agent/engines", headers=_auth(token), json={"engines": [
        {"name": "swap", "type": "llama-swap", "models": []}]})
    assert r.status_code == 204
    with new_session() as session:
        assert not {old, new} & in_use_ids(session)


# ------------------------------------------------------------------ the aliases route
def test_the_aliases_route(world):  # noqa: F811
    client, _, roots = world
    _, token = _add_agent(client)
    _artifact(roots, on="ssd", alias="live")
    gone = _artifact(roots, on="ssd", alias="gone")
    with new_session() as session:
        from modelharbor.catalog.models import utcnow
        session.get(Artifact, gone).removed_at = utcnow()
        session.commit()
    service = ServiceClient("http://testserver", token, http=client)
    assert service.aliases(["live", "gone", "never"]) == {
        "known": ["live"], "unknown": ["gone", "never"]}
    assert client.get("/api/agent/aliases", params={"name": "live"}).status_code == 401
    r = client.get("/api/agent/aliases", headers=_auth(token),
                   params={"name": [f"a{i}" for i in range(501)]})
    assert r.status_code == 422


# ------------------------------------------------------------------ check
class FakeService:
    def __init__(self, known: set[str] | None = None, down: bool = False):
        self.known, self.down, self.asked = known or set(), down, []

    def tiers(self, names):
        if self.down:
            raise Unreachable("connection refused")
        return {"tiers": {}}

    def aliases(self, names):
        self.asked.append(list(names))
        if self.down:
            raise Unreachable("connection refused")
        return {"known": sorted(set(names) & self.known),
                "unknown": sorted(set(names) - self.known)}


SECRETS = Secrets(token="t", origin="MODELHARBOR_AGENT_TOKEN")


def _check(capsys, engine: dict, service, http: httpx.Client | None = None) -> tuple[int, str]:
    cfg = AgentConfig(service="http://testserver", name="ai-01", tiers={},
                      engines=[engine])
    code = cmd_check(cfg, SECRETS, client=service, engine_http=http)
    return code, capsys.readouterr().out


def _lines(out: str, key: str) -> list[str]:
    return [line.split(":", 1)[1].strip() for line in out.splitlines()
            if line.strip().startswith(key + ":")]


def test_check_known_aliases_pass(fake_swap, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    cfg = _swap_config(tmp_path, {"coder": "modelharbor-agent ready coder-large -- x",
                                  "chat": "modelharbor-agent ready chat-small -- x",
                                  "plain": "llama-server -m m.gguf"})
    code, out = _check(capsys, _engine(fake_swap, config=str(cfg)),
                       FakeService({"coder-large", "chat-small"}))
    assert code == 0, out
    assert "engine swap" in out
    assert _lines(out, "reached") == ["yes"]
    assert _lines(out, "config file") == [f"{cfg} (3 models, 2 through `ready`)"]
    assert _lines(out, "ready aliases") == ["chat-small (known), coder-large (known)"]
    assert _lines(out, "warning") == []


def test_check_unknown_aliases_warn_and_fail(fake_swap, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    cfg = _swap_config(tmp_path, {"coder": "modelharbor-agent ready coder-large -- x",
                                  "old": "modelharbor-agent ready old-coder -- x"})
    # A running model whose cmd /running gives is checked too.
    fake_swap.running = [{"model": "tmp", "state": "ready",
                          "cmd": "modelharbor-agent ready scratch -- x"}]
    service = FakeService({"coder-large"})
    code, out = _check(capsys, _engine(fake_swap, config=str(cfg)), service)
    assert code == 1
    assert service.asked == [["coder-large", "old-coder", "scratch"]]
    assert _lines(out, "ready aliases") == [
        "coder-large (known), old-coder (unknown), scratch (unknown)"]
    warnings = _lines(out, "warning")
    assert len(warnings) == 2
    assert warnings[0].startswith("old-coder (llama-swap model old): the service has no "
                                  "current model of that alias")
    assert "drifted from the registry" in warnings[0]
    assert warnings[1].startswith("scratch (llama-swap model tmp)")


def test_check_an_unreachable_engine_is_reported_and_not_a_failure(tmp_path, capsys):
    cfg = _swap_config(tmp_path, {"coder": "modelharbor-agent ready coder-large -- x"})

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)
    down = httpx.Client(transport=httpx.MockTransport(refuse))
    engine = {"name": "swap", "type": "llama-swap", "url": "http://127.0.0.1:9", "config":
              str(cfg)}
    code, out = _check(capsys, engine, FakeService({"coder-large"}), down)
    assert code == 0, out
    assert _lines(out, "reached")[0].startswith("no (ConnectError")
    assert _lines(out, "ready aliases") == ["coder-large (known)"]

    # Unreachable and no config file: nothing to check, still not a failure.
    code, out = _check(capsys, {**engine, "config": None}, FakeService(), down)
    assert code == 0
    assert _lines(out, "config file")[0].startswith("not set: llama-swap's API gives a model's "
                                               "command only while it runs")
    assert _lines(out, "ready aliases") == ["none found"]


def test_check_an_unreadable_config_file_fails(fake_swap, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    code, out = _check(capsys, _engine(fake_swap, config=str(tmp_path / "missing.yaml")),
                       FakeService())
    assert code == 1
    assert _lines(out, "config file")[0].startswith("cannot read")
    assert "not reachable until its config file can be read" in _lines(out, "warning")[0]


def test_check_with_the_service_down_lists_the_aliases_unchecked(fake_swap, tmp_path,
                                                                  capsys, monkeypatch):
    monkeypatch.setenv("SWAP_KEY", KEY)
    cfg = _swap_config(tmp_path, {"coder": "modelharbor-agent ready coder-large -- x"})
    service = FakeService(down=True)
    code, out = _check(capsys, _engine(fake_swap, config=str(cfg)), service)
    assert code == 1   # the service not answering already fails `check`
    assert _lines(out, "ready aliases") == [
        "coder-large (not checked: the service did not answer)"]
    assert service.asked == []


def test_check_against_the_service(world, fake_swap, tmp_path, monkeypatch):  # noqa: F811
    """`check_swap` with the real client and route, in process."""
    client, _, roots = world
    monkeypatch.setenv("SWAP_KEY", KEY)
    _, token = _add_agent(client)
    _artifact(roots, on="ssd", alias="m")
    cfg = _swap_config(tmp_path, {"a": "modelharbor-agent ready m -- x",
                                  "b": "modelharbor-agent ready gone -- x"})
    service = ServiceClient("http://testserver", token, http=client)
    lines, ok = check_swap(_engine(fake_swap, config=str(cfg)), service, True)
    assert not ok
    assert "  ready aliases: gone (unknown), m (known)" in lines

    class Old:
        def aliases(self, names):
            raise Refused(404, "Not Found")
    lines, ok = check_swap(_engine(fake_swap, config=str(cfg)), Old(), True)
    assert not ok and lines[-1].endswith("(not checked: the service: 404: Not Found)")


def test_other_engine_types_get_no_block(tmp_path, capsys):
    code, out = _check(capsys, {"name": "llama", "type": "llama-server",
                                "url": "http://127.0.0.1:9"}, FakeService())
    assert code == 0 and "engine llama" not in out

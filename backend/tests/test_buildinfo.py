"""Which build this is (issue 344): one version, and the commit a build was made from, at the
command line, in the API and as a host agent reports it."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_host_agent import _add_agent, _host, world  # noqa: F401

from modelharbor import __version__, app, buildinfo, mcp_server
from modelharbor.agent import cli
from modelharbor.agent.spec import MIN_PROTOCOL, PROTOCOL
from modelharbor.catalog.models import Agent
from modelharbor.db import new_session

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
COMMIT = "5f" * 20


@pytest.fixture
def built(monkeypatch) -> buildinfo.Build:
    """This process as a build of COMMIT."""
    build = buildinfo.Build("0.1.0", COMMIT, None)
    monkeypatch.setattr(buildinfo, "THIS", build)
    return build


# ------------------------------------------------------------------ the version
def test_the_version_has_one_source(client):
    pyproject = tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))
    assert __version__ == buildinfo.THIS.version == pyproject["project"]["version"]
    assert client.app.version == client.get("/api/health").json()["version"] == __version__
    # The UI shows what the service says, so its package holds no version that could differ.
    package = json.loads((REPO / "frontend" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((REPO / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert "version" not in package
    assert "version" not in lock and "version" not in lock["packages"][""]


# ------------------------------------------------------------------ the stamp
@pytest.mark.parametrize(("stamp", "commit", "note", "text", "semver"), [
    (None, None, buildinfo.CHECKOUT, f"0.1.0 (commit not known: {buildinfo.CHECKOUT})", "0.1.0"),
    ({"commit": COMMIT, "modified": False}, COMMIT, None, f"0.1.0 (commit {COMMIT})",
     f"0.1.0+{COMMIT}"),
    ({"commit": COMMIT, "modified": True}, COMMIT, buildinfo.MODIFIED,
     f"0.1.0 (commit {COMMIT}, {buildinfo.MODIFIED})", f"0.1.0+{COMMIT}.modified"),
    ({"commit": None, "modified": False}, None, buildinfo.NOT_RECORDED,
     f"0.1.0 (commit not known: {buildinfo.NOT_RECORDED})", "0.1.0"),
    ({"commit": "main"}, None, buildinfo.NOT_RECORDED,
     f"0.1.0 (commit not known: {buildinfo.NOT_RECORDED})", "0.1.0"),
    ("not json", None, buildinfo.NOT_RECORDED,
     f"0.1.0 (commit not known: {buildinfo.NOT_RECORDED})", "0.1.0"),
])
def test_a_build_says_its_commit_and_a_checkout_says_it_is_one(tmp_path, stamp, commit, note,
                                                               text, semver):
    path = tmp_path / "_build.json"
    if stamp is not None:
        path.write_text(stamp if isinstance(stamp, str) else json.dumps(stamp), encoding="utf-8")
    build = buildinfo.read(path, "0.1.0")
    assert (build.commit, build.commit_note) == (commit, note)
    assert build.text() == text
    assert build.semver() == semver


def test_the_tests_run_from_a_checkout_and_no_commit_is_invented(client):
    assert client.get("/api/health").json()["commit"] is None
    assert client.get("/api/health").json()["commit_note"] == buildinfo.CHECKOUT


# ------------------------------------------------------------------ where it is reported
@pytest.mark.parametrize("parser", [app.build_parser, mcp_server.build_parser, cli.build_parser])
def test_every_command_prints_its_version(built, parser, capsys):
    p = parser()
    with pytest.raises(SystemExit) as done:
        p.parse_args(["--version"])
    assert done.value.code == 0
    assert capsys.readouterr().out.split() == f"{p.prog} {built.text()}".split()


def test_health_and_the_local_agent_report_the_services_build(built, client):
    want = {"version": "0.1.0", "commit": COMMIT, "commit_note": None}
    health, local = client.get("/api/health").json(), client.get("/api/agents").json()["local"]
    assert {k: health[k] for k in want} == want
    assert {k: local[k] for k in want} == want


def test_the_mcp_server_gives_its_build_in_the_handshake(built):
    with httpx.Client(base_url="http://127.0.0.1:1") as service:   # never called
        server = mcp_server.http_app(mcp_server.build(service), "127.0.0.1", None)
        with TestClient(server, base_url="http://127.0.0.1:8766") as client:
            r = client.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                                "protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "test", "version": "0"}}})
    assert f'"version":"0.1.0+{COMMIT}"' in r.text.replace(" ", "")


def _reported(client, agent_id: int) -> tuple:
    [a] = [a for a in client.get("/api/agents").json()["agents"] if a["id"] == agent_id]
    return a["version"], a["commit"], a["commit_note"]


def test_a_host_agent_reports_its_build_at_hello(built, world):  # noqa: F811
    client, _, roots = world
    agent_id, token = _add_agent(client)
    assert _reported(client, agent_id) == (None, None, None)
    _host(client, token, roots).hello()
    assert _reported(client, agent_id) == (__version__, COMMIT, None)


def test_versions_that_do_not_know_the_commit_go_on_working(world):  # noqa: F811
    """An older agent sends no commit, and one that was newer before leaves none behind. An
    older service takes a hello with fields it does not know: the model ignores them."""
    client, _, _ = world
    agent_id, token = _add_agent(client)
    auth = {"Authorization": f"Bearer {token}"}

    def hello(**more) -> None:
        r = client.post("/api/agent/hello", headers=auth,
                        json={"version": "0.1.0", "protocol": PROTOCOL, **more})
        assert r.status_code == 200, r.text

    hello(commit=COMMIT, commit_note="x" * 500, from_a_later_version={"a": 1})
    version, commit, note = _reported(client, agent_id)
    assert (version, commit) == ("0.1.0", COMMIT)
    assert note == "x" * Agent.commit_note.type.length   # display text: cut to its column
    hello()
    assert _reported(client, agent_id) == ("0.1.0", None, None)
    with new_session() as session:
        assert session.get(Agent, agent_id).protocol == PROTOCOL


# ------------------------------------------------------------------ the wheel build hook
def _git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.lan", "-c",
         "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def hook(tmp_path, monkeypatch):
    """backend/hatch_build.py on a project of its own, with a stand-in for hatchling's base
    class (hatchling is there only while a wheel is built)."""
    interface = types.ModuleType("hatchling.builders.hooks.plugin.interface")
    interface.BuildHookInterface = object
    for name in ("hatchling", "hatchling.builders", "hatchling.builders.hooks",
                 "hatchling.builders.hooks.plugin"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, interface.__name__, interface)
    monkeypatch.delenv("MODELHARBOR_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("MODELHARBOR_REQUIRE_UI", raising=False)
    spec = importlib.util.spec_from_file_location("hatch_build", BACKEND / "hatch_build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    project = tmp_path / "project"
    for folder in ("backend", "frontend", "docs"):
        (project / folder).mkdir(parents=True)
        (project / folder / "file.txt").write_text("1\n", encoding="utf-8")

    def stamp(target: str = "wheel", version: str = "standard") -> dict | None:
        h = module.WheelBuildHook()
        h.root, h.target_name = str(project / "backend"), target
        h.app = types.SimpleNamespace(display_warning=lambda message: None)
        data: dict = {"force_include": {}}
        h.initialize(version, data)
        files = {to: Path(path) for path, to in data["force_include"].items()}
        path = files.get("modelharbor/_build.json")
        found = json.loads(path.read_text(encoding="utf-8")) if path else None
        h.finalize(version, data, "")
        assert path is None or not path.exists()   # nothing is left behind
        return found

    return project, stamp


def _commit_all(project: Path) -> str:
    _git(project, "init", "-q")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "one")
    return _git(project, "rev-parse", "HEAD")


def test_a_wheel_from_a_checkout_carries_its_commit(hook):
    project, stamp = hook
    commit = _commit_all(project)
    assert stamp() == {"commit": commit, "modified": False}
    # Only what goes into the wheel counts: the backend and the UI.
    (project / "docs" / "file.txt").write_text("2\n", encoding="utf-8")
    assert stamp() == {"commit": commit, "modified": False}
    (project / "frontend" / "new.txt").write_text("2\n", encoding="utf-8")
    assert stamp() == {"commit": commit, "modified": True}


def test_an_editable_install_or_a_source_archive_gets_no_stamp(hook):
    project, stamp = hook
    _commit_all(project)
    assert stamp(version="editable") is None
    assert stamp(target="sdist") is None


def test_a_build_without_git_uses_the_commit_it_is_given(hook, monkeypatch):
    _, stamp = hook
    assert stamp() == {"commit": None, "modified": False}
    monkeypatch.setenv("MODELHARBOR_BUILD_COMMIT", COMMIT)
    assert stamp() == {"commit": COMMIT, "modified": False}
    for wrong in ("main", COMMIT[:12], "C:/somewhere", COMMIT.upper()):
        monkeypatch.setenv("MODELHARBOR_BUILD_COMMIT", wrong)
        with pytest.raises(RuntimeError, match="40"):
            stamp()


def test_another_repository_around_the_source_is_not_its_commit(hook):
    """A source archive unpacked somewhere inside another Git repository."""
    project, stamp = hook
    other = project.parent
    (other / "other.txt").write_text("1\n", encoding="utf-8")
    _commit_all(other)
    assert stamp() == {"commit": None, "modified": False}


def test_what_git_says_goes_before_the_commit_given(hook, monkeypatch):
    project, stamp = hook
    commit = _commit_all(project)
    monkeypatch.setenv("MODELHARBOR_BUILD_COMMIT", COMMIT)
    assert stamp()["commit"] == commit


# ------------------------------------------------------------------ the release checklist
def test_the_release_checklist_names_the_protocol_in_force():
    text = (REPO / "docs" / "releasing.md").read_text(encoding="utf-8")
    assert re.search(rf"speaks protocol {PROTOCOL}\b", text)
    assert re.search(rf"below protocol {MIN_PROTOCOL}\b", text)

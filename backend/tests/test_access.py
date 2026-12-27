"""The admin rule (api/auth.py): with an admin token set, every route that is not a read
needs it, except a short listed set; without one, nothing is checked."""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from fastapi.routing import APIRoute
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from starlette.routing import BaseRoute, Mount, Route

from modelharbor.api.auth import AGENT_PREFIX, OPEN_WRITES, READ_METHODS, current_agent, is_open
from modelharbor.catalog.models import MoveRequest
from modelharbor.db import Base, new_session
from modelharbor.mcp_server import build

TOKEN = "not-a-real-admin-token"   # an obviously fake token
ADMIN_NEEDED = "this needs the admin token"


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)


def _url(path: str) -> str:
    """A concrete URL for a route's path template: every parameter filled in."""
    path = re.sub(r"\{[^}]+:path\}", "org/x", path)
    return re.sub(r"\{[^}]+\}", "1", path)


def _uses(dependant, call) -> bool:
    return any(d.call is call or _uses(d, call) for d in dependant.dependencies)


def _all_routes(app) -> list[tuple[str, BaseRoute]]:
    """Every route of the app as (full path, route), the included routers' routes among
    them: newer FastAPI keeps an included router as one entry of `app.routes`."""
    out = []
    for r in app.routes:
        contexts = getattr(r, "effective_route_contexts", None)
        if contexts is None:
            out.append((getattr(r, "path", ""), r))
        else:
            out.extend((c.path, c.original_route) for c in contexts())
    return out


def _routes(client) -> list[APIRoute]:
    return [r for _, r in _all_routes(client.app) if isinstance(r, APIRoute)]


def _refused(r) -> bool:
    return r.status_code == 401 and r.json().get("detail") == ADMIN_NEEDED


# ------------------------------------------------------------------ every route
def test_every_route_is_a_read_protected_or_a_listed_exception(client, admin):
    """Walks the app's routes. A route a request without the admin token reaches must be a
    read or on the exception list; anything else that is not an API route (a websocket, a
    mounted app other than the built UI) fails the test, so nothing new is added open."""
    seen: set[tuple[str, str]] = set()
    routes = _all_routes(client.app)
    assert len(routes) > 50
    for full, route in routes:
        if isinstance(route, Mount):
            assert route.name == "ui", f"unexpected mounted app at {route.path}"
            continue
        if not isinstance(route, APIRoute):
            # FastAPI's own pages (/docs, /openapi.json) are reads; anything else, such as
            # a websocket, is a route this rule does not see.
            assert isinstance(route, Route) and route.methods <= READ_METHODS, route
            continue
        # The rule matches the route's own path, which must be the whole path.
        assert route.path == full, (route.path, full)
        for method in sorted(route.methods - READ_METHODS):
            seen.add((method, route.path))
            for headers in ({}, {"X-Admin-Token": "wrong"}, {"Authorization": "Bearer wrong"}):
                r = client.request(method, _url(route.path), headers=headers)
                if is_open(method, route.path):
                    assert not _refused(r), (method, route.path)
                else:
                    assert _refused(r), (method, route.path, headers, r.status_code, r.text)
            if route.path.startswith(AGENT_PREFIX):
                # Open to the admin rule only because an agent token guards it instead.
                assert _uses(route.dependant, current_agent), route.path
    # No stale exception: each names a route that exists.
    assert set(OPEN_WRITES) <= seen, set(OPEN_WRITES) - seen


def test_the_exception_list_is_this_one_and_says_why(client):
    """Adding an exception means changing this test too, with its reason in api/auth.py."""
    assert set(OPEN_WRITES) == {("POST", "/api/tiers/evaluate")}
    assert all(OPEN_WRITES.values()) and AGENT_PREFIX == "/api/agent/"
    agent_routes = [r.path for r in _routes(client) if r.path.startswith(AGENT_PREFIX)]
    assert agent_routes and all(p.startswith("/api/agent/") for p in agent_routes)


def _snapshot() -> dict[str, list]:
    with new_session() as session:
        return {t.name: sorted(map(repr, session.execute(select(t)).all()))
                for t in Base.metadata.sorted_tables}


def test_no_read_changes_anything(client):
    """A GET is open with an admin token set, so none may write: every GET route, called with
    data in the catalog, leaves every table as it was."""
    assert client.post("/api/catalog/import/registry").status_code == 200
    before = _snapshot()
    for route in _routes(client):
        if "GET" in route.methods and not route.path.startswith(AGENT_PREFIX):
            client.get(_url(route.path))
            assert _snapshot() == before, route.path


# ------------------------------------------------------------------ one route per router
def _artifact_id(client) -> int:
    return next(a["id"] for a in client.get("/api/catalog/artifacts").json()
                if a["label"] == "big")


def _calls(client) -> list[tuple[str, str, object, set[int]]]:
    """One representative state-changing route per router: method, path, body, and the
    answers that mean the request got past the rule."""
    art = _artifact_id(client)
    hw = {"memory_gb": 64, "memory_budget_gb": 48}
    auto = client.get("/api/automation").json()["settings"]
    return [
        ("post", "/api/catalog/import/registry", None, {200}),
        ("patch", f"/api/catalog/artifacts/{art}", {"note": "hello"}, {200}),
        ("put", "/api/settings/hardware", hw, {200}),
        ("put", "/api/automation", auto, {200}),
        ("post", "/api/moves", {"artifact": "big", "tier": "nas-flash", "assign": True,
                                "source": "api"}, {201}),
        ("post", "/api/usage", {"artifact": "big"}, {204}),
        ("post", "/api/jobs/999/cancel", None, {404}),
        ("post", "/api/found/999/ignore", None, {404}),
        ("post", "/api/scans/999/cancel", None, {404}),
        # Past the rule: the fake source lists no files, so the download itself is refused.
        ("post", "/api/downloads", {"repo": "org/x", "variant": "Q4_K_M"}, {422}),
        ("post", "/api/agents", {"name": "ai-01"}, {201}),
        ("post", "/api/tiers", {"name": "nas-cold", "level": 5}, {201}),
        ("delete", "/api/settings/hardware", None, {200}),
    ]


def _send(client, method, path, body, headers):
    kw = {"headers": headers}
    if body is not None:
        kw["json"] = body
    return getattr(client, method)(path, **kw)


def test_each_router_refuses_a_change_without_the_token(client, admin):
    client.post("/api/catalog/import/registry", headers={"X-Admin-Token": TOKEN})
    for method, path, body, _ in _calls(client):
        for headers in ({}, {"X-Admin-Token": "wrong"}, {"Authorization": "Bearer wrong"},
                        {"X-Admin-Token": TOKEN.upper()}):
            r = _send(client, method, path, body, headers)
            assert _refused(r), (method, path, headers, r.status_code)
    # Nothing changed.
    assert client.get("/api/settings").json()["hardware"]["source"] == "config"
    with new_session() as session:
        assert session.scalars(select(MoveRequest)).first() is None
    assert client.get("/api/agents").json()["agents"] == []


@pytest.mark.parametrize("headers", [{"X-Admin-Token": TOKEN},
                                     {"Authorization": f"Bearer {TOKEN}"}],
                         ids=["header", "bearer"])
def test_each_router_takes_the_token(client, admin, headers):
    client.post("/api/catalog/import/registry", headers=headers)
    for method, path, body, ok in _calls(client):
        r = _send(client, method, path, body, headers)
        assert r.status_code in ok, (method, path, r.status_code, r.text)


def test_without_an_admin_token_nothing_is_checked(client, monkeypatch):
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    client.post("/api/catalog/import/registry")
    for method, path, body, ok in _calls(client):
        r = _send(client, method, path, body, {})
        assert r.status_code in ok, (method, path, r.status_code, r.text)


# ------------------------------------------------------------------ the assistant
ASSISTANT = (("/api/assistant/summarize", {"repo": "org/x"}),
             ("/api/assistant/recommend", {"repo": "org/x"}),
             ("/api/assistant/search", {"text": "a small coder"}),
             ("/api/assistant/explain", {"proposal": {}}))


def test_the_assistant_needs_the_token(client, admin):
    """Each assistant call reaches the LLM gateway and can carry the user's notes, so it
    needs the token like any change. The assistant is off in these tests: past the rule it
    answers 503."""
    for path, body in ASSISTANT:
        for headers in ({}, {"X-Admin-Token": "wrong"}, {"Authorization": "Bearer wrong"}):
            assert _refused(client.post(path, json=body, headers=headers)), (path, headers)
        for headers in ({"X-Admin-Token": TOKEN}, {"Authorization": f"Bearer {TOKEN}"}):
            r = client.post(path, json=body, headers=headers)
            assert r.status_code == 503, (path, r.status_code, r.text)


def test_without_an_admin_token_the_assistant_is_open(client, monkeypatch):
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    for path, body in ASSISTANT:
        assert client.post(path, json=body).status_code == 503, path


# ------------------------------------------------------------------ the exceptions
def test_the_exceptions_work_without_the_token(client, admin):
    r = client.post("/api/tiers/evaluate", json={"kind": "schedule"})
    assert r.status_code == 200 and "actions" in r.json()
    # Reads stay open.
    for path in ("/api/live", "/api/health", "/api/tiers", "/api/catalog/artifacts", "/api/jobs",
                 "/api/settings", "/api/automation", "/api/moves", "/api/agents"):
        assert client.get(path).status_code == 200, path


def test_agent_routes_take_an_agent_token_not_the_admin_token(client, admin):
    r = client.post("/api/agents", json={"name": "ai-01"}, headers={"X-Admin-Token": TOKEN})
    assert r.status_code == 201
    agent_token = r.json()["token"]
    r = client.post("/api/agent/ping", json={}, headers={"Authorization": f"Bearer {agent_token}"})
    assert r.status_code == 200, r.text
    # The admin token is no agent token, and no agent token is the admin token.
    r = client.post("/api/agent/ping", json={}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 401 and r.json()["detail"] == "unknown agent token"
    r = client.post("/api/tiers", json={"name": "x", "level": 7},
                    headers={"Authorization": f"Bearer {agent_token}"})
    assert _refused(r)


# ------------------------------------------------------------------ MCP
def _mcp(client, token: str | None):
    """The MCP server over the app, sending the admin token as `modelharbor-mcp` does when
    MODELHARBOR_ADMIN_TOKEN is in its environment."""
    if token:
        client.headers["X-Admin-Token"] = token
    return build(client)


def test_mcp_reads_stay_open_and_its_changes_need_the_token(client, admin):
    client.post("/api/catalog/import/registry", headers={"X-Admin-Token": TOKEN})
    server = _mcp(client, None)
    tiers = asyncio.run(server.call_tool("list_tiers", {}))
    assert not tiers.is_error
    models = asyncio.run(server.call_tool("list_models", {}))
    assert not models.is_error
    for name, args in (("request_move", {"model": "big", "tier": "nas-flash", "keep": True}),
                       ("report_usage", {"model": "big"})):
        with pytest.raises(ToolError, match="MODELHARBOR_ADMIN_TOKEN"):
            asyncio.run(server.call_tool(name, args))
    with new_session() as session:
        assert session.scalars(select(MoveRequest)).first() is None

    # With the token the request is made, and still waits for the user: the token does not
    # change the rule for requests from MCP clients.
    server = _mcp(client, TOKEN)
    r = asyncio.run(server.call_tool("request_move",
                                     {"model": "big", "tier": "nas-flash", "keep": True}))
    assert not r.is_error
    with new_session() as session:
        move = session.scalars(select(MoveRequest)).one()
        assert (move.source, move.state) == ("mcp", "pending")


def test_the_mcp_command_sends_the_token_from_its_environment(monkeypatch):
    """`modelharbor-mcp` reads the token from the environment, never an argument."""
    import modelharbor.mcp_server as m

    seen: dict = {}

    class Stop(Exception):
        pass

    def fake_build(c: httpx.Client):
        seen["token"] = c.headers.get("X-Admin-Token")
        raise Stop

    monkeypatch.setattr(m, "build", fake_build)
    monkeypatch.setattr("sys.argv", ["modelharbor-mcp"])
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    with pytest.raises(Stop):
        m.main()
    assert seen["token"] == TOKEN
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN")
    with pytest.raises(Stop):
        m.main()
    assert seen["token"] is None

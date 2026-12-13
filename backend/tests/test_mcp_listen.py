"""The MCP server's HTTP transport (issue 83): a non-loopback --host needs
MODELHARBOR_MCP_TOKEN, and with it set every request needs it as a bearer token.

The HTTP app is driven in-process with Starlette's test client: nothing listens on a port,
and the API client is a stub that fails the test if anything reaches it."""

from __future__ import annotations

import sys

import httpx
import pytest
from starlette.testclient import TestClient

from modelharbor import mcp_server
from modelharbor.listen import ListenRefused
from modelharbor.mcp_server import MCP_TOKEN_ENV, build, check_listen, client_token, http_app

TOKEN = "test-mcp-token"
LOOPBACK = ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"]
NON_LOOPBACK = ["0.0.0.0", "::", "192.0.2.10", "harbor.example.lan"]


def _no_service(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"the MCP server reached the API: {request.url}")


def _server():
    return build(httpx.Client(base_url="http://192.0.2.1:8765",
                              transport=httpx.MockTransport(_no_service)))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv(MCP_TOKEN_ENV, raising=False)
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    return monkeypatch


# ------------------------------------------------------------------ the refusal matrix
@pytest.mark.parametrize("host", LOOPBACK)
def test_loopback_without_token_starts(host):
    check_listen(host, None)


@pytest.mark.parametrize("host", LOOPBACK)
def test_loopback_with_token_starts(host):
    check_listen(host, TOKEN)


@pytest.mark.parametrize("host", NON_LOOPBACK)
def test_non_loopback_without_token_refuses(host):
    with pytest.raises(ListenRefused) as refused:
        check_listen(host, None)
    message = str(refused.value)
    assert MCP_TOKEN_ENV in message and host in message
    assert refused.value.code == message  # SystemExit prints it and exits non-zero


@pytest.mark.parametrize("host", NON_LOOPBACK)
def test_non_loopback_with_token_starts(host):
    check_listen(host, TOKEN)


def test_empty_token_counts_as_not_set(env):
    env.setenv(MCP_TOKEN_ENV, "")
    assert client_token() is None
    env.setenv(MCP_TOKEN_ENV, TOKEN)
    assert client_token() == TOKEN


# ------------------------------------------------------------------ main()
def _main(env, *args: str) -> list[dict]:
    """Runs main() with uvicorn and stdio replaced; returns what would have been served."""
    served: list[dict] = []
    import uvicorn

    env.setattr(uvicorn, "run", lambda app, **kw: served.append({"app": app, **kw}))
    env.setattr(mcp_server.MCPServer, "run",
                lambda self, transport, **kw: served.append({"transport": transport}))
    env.setattr(sys, "argv", ["modelharbor-mcp", "--url", "http://192.0.2.1:8765", *args])
    mcp_server.main()
    return served


def test_main_refuses_non_loopback_without_token_before_listening(env, capsys):
    env.setenv(MCP_TOKEN_ENV, "")
    with pytest.raises(SystemExit) as refused:
        _main(env, "--transport", "streamable-http", "--host", "0.0.0.0")
    assert refused.value.code and MCP_TOKEN_ENV in str(refused.value.code)


def test_main_listens_on_non_loopback_with_token(env):
    env.setenv(MCP_TOKEN_ENV, TOKEN)
    [served] = _main(env, "--transport", "streamable-http", "--host", "192.0.2.10",
                     "--port", "18766")
    assert served["host"] == "192.0.2.10" and served["port"] == 18766


def test_main_stdio_ignores_host_and_token(env):
    assert _main(env, "--host", "0.0.0.0") == [{"transport": "stdio"}]


def test_help_names_the_variable_not_a_value(env, capsys):
    env.setenv(MCP_TOKEN_ENV, TOKEN)
    env.setattr(sys, "argv", ["modelharbor-mcp", "--help"])
    with pytest.raises(SystemExit):
        mcp_server.main()
    out = capsys.readouterr().out
    assert MCP_TOKEN_ENV in out and TOKEN not in out


# ------------------------------------------------------------------ the bearer check
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "test", "version": "0"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def _post(client: TestClient, headers: dict[str, str] | None = None) -> httpx.Response:
    return client.post("/mcp", json=INITIALIZE, headers=ACCEPT | (headers or {}))


@pytest.fixture
def guarded():
    with TestClient(http_app(_server(), "127.0.0.1", TOKEN),
                    base_url="http://127.0.0.1:8766") as client:
        yield client


@pytest.mark.parametrize("headers", [
    None,
    {"Authorization": "Bearer wrong-token"},
    {"Authorization": f"Bearer {TOKEN}x"},
    {"Authorization": f"Basic {TOKEN}"},
    {"Authorization": TOKEN},
    {"Authorization": "Bearer "},
    {"X-Admin-Token": TOKEN},
])
def test_request_without_the_right_bearer_token_gets_401(guarded, headers):
    r = _post(guarded, headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in r.text


def test_every_method_and_path_needs_the_token(guarded):
    for method, path in [("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", "/"),
                         ("POST", "/elsewhere")]:
        assert guarded.request(method, path).status_code == 401, (method, path)


def test_request_with_the_right_bearer_token_is_served(guarded):
    r = _post(guarded, {"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert "modelharbor" in r.text  # the initialize result names the server


def test_without_a_token_loopback_works_as_before():
    with TestClient(http_app(_server(), "127.0.0.1", None),
                    base_url="http://127.0.0.1:8766") as client:
        r = _post(client)
    assert r.status_code == 200, r.text

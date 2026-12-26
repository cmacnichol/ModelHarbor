"""Which requests the service answers at all (api/origin.py): a change only from its own page,
an allowed origin or a client that is no browser, and only under a host name it knows.

The headers are the ones each way of reaching the service really sends. Vite's proxy, for
one, puts its target in `Host` and leaves the page's `Origin`."""

from __future__ import annotations

import asyncio
import logging
import sys

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import WebSocketDenialResponse
from test_access import _all_routes, _url

from modelharbor import app as app_module
from modelharbor import config
from modelharbor.agent.client import Refused, ServiceClient
from modelharbor.api.auth import READ_METHODS
from modelharbor.api.origin import OriginCheck
from modelharbor.app import create_app
from modelharbor.config import Settings, load_settings
from modelharbor.mcp_server import build

HOSTS, ORIGINS = "MODELHARBOR_ALLOWED_HOSTS", "MODELHARBOR_ALLOWED_ORIGINS"
TOKEN = "not-a-real-admin-token"
LOCAL = "http://127.0.0.1:8765"
NAMED = "http://harbor.example.lan"
FOREIGN = "https://page.example.com"
HARDWARE = {"memory_gb": 64, "memory_budget_gb": 48}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    """The service's own defaults: not even the name the other tests use is allowed."""
    for name in (HOSTS, ORIGINS, "MODELHARBOR_ADMIN_TOKEN", "MODELHARBOR_BEHIND_SSO_PROXY",
                 "MODELHARBOR_HOST"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def serve(settings):
    """A client of the service at `url`, the service listening on `listen`."""
    def start(url: str = LOCAL, listen: str = "127.0.0.1", hosts=(), origins=()) -> TestClient:
        s = Settings.model_validate(settings.model_dump() | {
            "allowed_hosts": list(hosts), "allowed_origins": list(origins)})
        return TestClient(create_app(s, listen=listen), base_url=url)
    return start


def _change(client: TestClient, headers: dict[str, str] | None = None):
    """The change the tests make: it writes one setting and needs nothing in the catalog."""
    return client.put("/api/settings/hardware", json=HARDWARE, headers=headers or {})


def _changed(client: TestClient) -> bool:
    return client.get("/api/settings").json()["hardware"]["source"] != "config"


def _refused(r, setting: str) -> bool:
    """403, and the answer names the setting in harbor.yml and in the environment."""
    detail = r.json()["detail"] if r.status_code == 403 else ""
    return setting in detail and f"MODELHARBOR_{setting.upper()}" in detail


# ------------------------------------------------------------------ the service's own page
OWN_PAGE = {
    "loopback address": (LOCAL, {"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"}),
    "localhost": ("http://localhost:8765",
                  {"Origin": "http://localhost:8765", "Sec-Fetch-Site": "same-origin"}),
    "IPv6 loopback": ("http://[::1]:8765",
                      {"Origin": "http://[::1]:8765", "Sec-Fetch-Site": "same-origin"}),
    "Vite's proxy": (LOCAL, {"Origin": "http://localhost:5173",
                             "Sec-Fetch-Site": "same-origin"}),
    "a browser without Fetch Metadata": (LOCAL, {"Origin": LOCAL}),
    "an ssh tunnel on another port": ("http://127.0.0.1:49152",
                                      {"Origin": "http://127.0.0.1:49152"}),
}


@pytest.mark.parametrize("url,headers", OWN_PAGE.values(), ids=OWN_PAGE)
def test_the_ui_works_on_the_loopback_address(serve, url, headers):
    client = serve(url)
    assert client.get("/api/health").status_code == 200
    r = _change(client, headers)
    assert r.status_code == 200, r.text
    assert _changed(client)


# Behind a proxy or on the network a browser sends Fetch Metadata over https only, so plain
# http leaves `Origin` alone to tell.
NETWORK_PAGE = {
    "a proxy that ends TLS": (NAMED, {"Origin": "https://harbor.example.lan",
                                      "Sec-Fetch-Site": "same-origin"}),
    "the same without Fetch Metadata": (NAMED, {"Origin": "https://harbor.example.lan"}),
    "TLS on another port": ("http://harbor.example.lan:8443",
                            {"Origin": "https://harbor.example.lan:8443"}),
    "a proxy trusted for its scheme": ("https://harbor.example.lan",
                                       {"Origin": "https://harbor.example.lan"}),
    "a published port, by name": ("http://harbor.example.lan:8080",
                                  {"Origin": "http://harbor.example.lan:8080"}),
    "a published port, by address": ("http://192.0.2.10:8080",
                                     {"Origin": "http://192.0.2.10:8080"}),
    "a name in capitals": ("http://harbor.example.lan",
                           {"Host": "Harbor.Example.LAN", "Origin": NAMED}),
}


@pytest.mark.parametrize("hosts", [(), ("harbor.example.lan", "192.0.2.10")],
                         ids=["upgraded", "allowed_hosts set"])
@pytest.mark.parametrize("url,headers", NETWORK_PAGE.values(), ids=NETWORK_PAGE)
def test_the_ui_works_on_the_network(serve, url, headers, hosts):
    client = serve(url, listen="0.0.0.0", hosts=hosts)
    assert client.get("/api/health").status_code == 200
    r = _change(client, headers)
    assert r.status_code == 200, r.text


# ------------------------------------------------------------------ other pages
FOREIGN_PAGE = {
    "another site": {"Origin": FOREIGN, "Sec-Fetch-Site": "cross-site"},
    "another site, without Fetch Metadata": {"Origin": FOREIGN},
    "another site, without Origin": {"Sec-Fetch-Site": "cross-site"},
    "another port of this machine": {"Origin": "http://localhost:3000",
                                     "Sec-Fetch-Site": "same-site"},
    "another port, without Fetch Metadata": {"Origin": "http://127.0.0.1:3000"},
    "no address of its own": {"Origin": "null"},
    "no address of its own, cross-site": {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
    "a browser extension": {"Origin": "chrome-extension://abcdefgh", "Sec-Fetch-Site": "none"},
    "a longer name": {"Origin": "http://127.0.0.1:8765.example.com"},
    "user information": {"Origin": "http://127.0.0.1:8765@page.example.com"},
    "an unknown value": {"Origin": LOCAL, "Sec-Fetch-Site": "elsewhere"},
}


@pytest.mark.parametrize("headers", FOREIGN_PAGE.values(), ids=FOREIGN_PAGE)
def test_a_change_from_another_page_is_refused(serve, headers):
    client = serve()
    r = _change(client, headers)
    assert _refused(r, "allowed_origins"), (r.status_code, r.text)
    assert not _changed(client)
    # A read tells a page of another site nothing: no answer carries a CORS header.
    r = client.get("/api/settings", headers=headers)
    assert r.status_code == 200
    r = client.options("/api/settings/hardware",
                       headers=headers | {"Access-Control-Request-Method": "PUT"})
    assert not [h for h in r.headers if h.startswith("access-control-")]


def test_the_scheme_and_the_port_count(serve):
    """Only `https` in place of the `http` the service sees is accepted: a proxy ended TLS.
    A plain-http page is never the page of a service reached over https."""
    secure = serve("https://harbor.example.lan", listen="0.0.0.0")
    assert _refused(_change(secure, {"Origin": NAMED}), "allowed_origins")
    plain = serve(NAMED, listen="0.0.0.0")
    for origin in ("http://harbor.example.lan:8080", "https://harbor.example.lan:8443",
                   "http://example.lan", "http://other.harbor.example.lan"):
        assert _refused(_change(plain, {"Origin": origin}), "allowed_origins"), origin


def test_every_route_that_is_not_a_read_refuses_another_page(serve):
    """The routes an admin token leaves open among them (Evaluate, the agent protocol)."""
    client = serve()
    seen = 0
    for path, route in _all_routes(client.app):
        for method in sorted((getattr(route, "methods", None) or set()) - READ_METHODS):
            r = client.request(method, _url(path), headers={"Origin": FOREIGN})
            assert _refused(r, "allowed_origins"), (method, path, r.status_code)
            seen += 1
    assert seen > 40


def test_the_admin_token_is_still_needed_and_does_not_let_another_page_in(serve, env):
    env.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    client = serve()
    own, token = {"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"}, {"X-Admin-Token": TOKEN}
    assert _change(client, own).status_code == 401
    assert _change(client).status_code == 401
    assert _refused(_change(client, token | {"Origin": FOREIGN}), "allowed_origins")
    assert _change(client, own | token).status_code == 200


def test_an_allowed_origin_may_change_things(serve):
    """What a proxy that does not pass the original host needs, over plain http."""
    client = serve(origins=["http://harbor.example.lan:80/"])
    for headers in ({"Origin": NAMED}, {"Origin": NAMED, "Sec-Fetch-Site": "cross-site"}):
        assert _change(client, headers).status_code == 200, headers
    for origin in ("https://harbor.example.lan", "http://harbor.example.lan:8080", "null"):
        assert _refused(_change(client, {"Origin": origin}), "allowed_origins"), origin


# ------------------------------------------------------------------ clients that are no browser
@pytest.mark.parametrize("url,listen,hosts", [
    (LOCAL, "127.0.0.1", ()), (NAMED, "0.0.0.0", ()), (NAMED, "0.0.0.0", ("harbor.example.lan",))],
    ids=["loopback", "network, upgraded", "network, allowed_hosts set"])
def test_clients_that_send_no_origin_work_as_before(serve, url, listen, hosts):
    client = serve(url, listen, hosts)
    assert _change(client).status_code == 200    # curl
    token = client.post("/api/agents", json={"name": "ai-01"}).json()["token"]
    ServiceClient(url, token, http=client).ping({})
    # The MCP server: a read, and a change that gets as far as the service's own answer.
    server = build(client)
    assert not asyncio.run(server.call_tool("list_tiers", {})).is_error
    with pytest.raises(ToolError, match="404"):
        asyncio.run(server.call_tool("request_move", {"model": "absent", "tier": "nas-flash",
                                                      "keep": True}))


def test_an_agent_reads_which_setting_is_missing(serve):
    agent = ServiceClient(NAMED, "not-a-real-token", http=serve(NAMED))
    with pytest.raises(Refused, match="allowed_hosts") as refused:
        agent.tiers([])
    assert refused.value.status == 403


# ------------------------------------------------------------------ the Host header
@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost", "LOCALHOST:5173", "localhost.",
                                  "127.0.0.2", "[::1]:8765", "[0:0:0:0:0:0:0:1]"])
def test_the_loopback_names_are_always_known(serve, host):
    for client in (serve(), serve(hosts=["harbor.example.lan"]),
                   serve(listen="0.0.0.0", hosts=["harbor.example.lan"])):
        assert client.get("/api/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", [
    "page.example.com", "page.example.com:8765", "192.0.2.10:8765", "localhost.example.com",
    "127.0.0.1.example.com", "page.example.com@127.0.0.1", "127.0.0.1/", "[::1", "::1", "*"])
def test_an_unknown_host_is_refused_reads_included(serve, host):
    """A page whose name was made to resolve to the loopback address (DNS rebinding) is the
    service's own page to the browser: only its name gives it away."""
    client = serve()
    for path in ("/api/health", "/api/catalog/artifacts", "/", "/docs", "/openapi.json"):
        r = client.get(path, headers={"Host": host})
        assert _refused(r, "allowed_hosts"), (path, r.status_code)
    r = _change(client, {"Host": host, "Origin": f"http://{host}",
                         "Sec-Fetch-Site": "same-origin"})
    assert _refused(r, "allowed_hosts") and not _changed(client)


def test_the_answer_gives_the_name_as_allowed_hosts_takes_it(serve):
    r = serve().get("/api/health", headers={"Host": "Harbor.example.lan:8765"})
    assert "'harbor.example.lan'" in r.json()["detail"]


def test_allowed_hosts_are_known_and_no_other(serve):
    client = serve(listen="0.0.0.0", hosts=["Harbor.example.lan.", "192.0.2.10", "2001:db8::a"])
    for host in ("harbor.example.lan", "harbor.example.lan:8765", "192.0.2.10:8080",
                 "[2001:db8:0::a]:8765"):
        assert client.get("/api/health", headers={"Host": host}).status_code == 200, host
    for host in ("other.example.lan", "sub.harbor.example.lan", "192.0.2.11"):
        r = client.get("/api/health", headers={"Host": host})
        assert _refused(r, "allowed_hosts"), host


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.name == "modelharbor" and r.levelno >= logging.WARNING
            and "allowed_hosts" in r.getMessage()]


@pytest.mark.parametrize("listen,behind_proxy", [("0.0.0.0", ""), ("192.0.2.10", ""),
                                                 ("::", ""), ("127.0.0.1", "true")])
def test_an_upgraded_network_service_keeps_answering_and_warns(serve, env, caplog, listen,
                                                               behind_proxy):
    env.setenv("MODELHARBOR_BEHIND_SSO_PROXY", behind_proxy)
    with caplog.at_level(logging.WARNING, logger="modelharbor"):
        client = serve(NAMED, listen=listen)
    [warning] = _warnings(caplog)
    assert HOSTS in warning
    assert client.get("/api/health").status_code == 200
    assert _change(client).status_code == 200
    # The rule about pages holds all the same.
    assert _refused(_change(client, {"Origin": FOREIGN}), "allowed_origins")


def test_no_warning_once_the_names_are_set_or_on_loopback(serve, caplog):
    with caplog.at_level(logging.WARNING, logger="modelharbor"):
        serve(listen="0.0.0.0", hosts=["harbor.example.lan"])
        serve()
    assert _warnings(caplog) == []


# ------------------------------------------------------------------ without a Host, websockets
def _asgi(check: OriginCheck, headers: list[tuple[bytes, bytes]], method: str = "GET") -> int:
    """The status of one request handed to the check as the server would."""
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    asyncio.run(check({"type": "http", "method": method, "path": "/", "scheme": "http",
                       "headers": headers}, receive, send))
    return sent[0]["status"]


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})


def test_a_request_without_a_host_is_no_browser():
    """HTTP/1.0 health checks send none; every browser sends one."""
    check = OriginCheck(_ok, Settings(), "127.0.0.1")
    assert _asgi(check, []) == 200
    assert _asgi(check, [(b"host", b"page.example.com")]) == 403
    assert _asgi(check, [(b"origin", LOCAL.encode())], "POST") == 403


def test_a_websocket_is_checked_like_a_change():
    """There is none today; one added later is not open to every page."""
    async def echo(websocket):
        await websocket.accept()
        await websocket.close()

    app = Starlette(routes=[WebSocketRoute("/ws", echo)])
    app.add_middleware(OriginCheck, settings=Settings(), listen="127.0.0.1")
    client, local = TestClient(app), {"Host": "127.0.0.1:8765"}
    with client.websocket_connect("/ws", headers=local | {"Origin": LOCAL}):
        pass
    for headers in (local | {"Origin": FOREIGN}, {"Host": "page.example.com"}):
        with (pytest.raises(WebSocketDenialResponse) as refused,
              client.websocket_connect("/ws", headers=headers)):
            pass
        assert refused.value.status_code == 403


# ------------------------------------------------------------------ configuration
def test_the_settings_come_from_the_file_and_the_environment_overrides_them(tmp_path, env):
    path = tmp_path / "harbor.yml"
    path.write_text("allowed_hosts: [harbor.example.lan]\n"
                    "allowed_origins: ['https://harbor.example.lan']\n", encoding="utf-8")
    s = load_settings(path)
    assert (s.allowed_hosts, s.allowed_origins) == (["harbor.example.lan"],
                                                    ["https://harbor.example.lan"])
    env.setenv(HOSTS, " 192.0.2.10, Harbor-2.example.lan ,")
    env.setenv(ORIGINS, "http://harbor-2.example.lan:8080")
    s = load_settings(path)
    assert (s.allowed_hosts, s.allowed_origins) == (["192.0.2.10", "harbor-2.example.lan"],
                                                    ["http://harbor-2.example.lan:8080"])
    env.setenv(HOSTS, "")     # set to nothing counts as not set
    assert load_settings(path).allowed_hosts == ["harbor.example.lan"]


@pytest.mark.parametrize("key,value", [
    ("allowed_hosts", "https://harbor.example.lan"), ("allowed_hosts", "harbor.example.lan:8765"),
    ("allowed_hosts", "harbor.example.lan/ui"), ("allowed_hosts", "*"),
    ("allowed_hosts", "*.example.lan"), ("allowed_hosts", ""),
    ("allowed_origins", "harbor.example.lan"), ("allowed_origins", "null"),
    ("allowed_origins", "*"), ("allowed_origins", "https://harbor.example.lan/ui"),
    ("allowed_origins", "ftp://harbor.example.lan")])
def test_an_entry_that_could_never_match_stops_the_start(key, value):
    with pytest.raises(ValueError, match=key):
        Settings.model_validate({key: [value]})


@pytest.mark.parametrize("args,listen", [([], "127.0.0.1"), (["--host", "0.0.0.0"], "0.0.0.0"),
                                         (["--host", "0.0.0.0", "--reload"], "0.0.0.0")])
def test_the_command_tells_the_app_where_it_listens(tmp_path, env, caplog, args, listen):
    """The address decides whether an unknown host is refused, so `--host` must reach the app,
    with --reload through the environment of the process that builds it."""
    env.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    env.setenv("MODELHARBOR_HOST", "")   # so that what --reload sets is undone afterwards
    env.setenv(config.HOME_ENV, str(tmp_path))
    env.delenv(config.CONFIG_ENV, raising=False)
    env.delenv("MODELHARBOR_DATABASE_URL", raising=False)
    served: list[TestClient] = []

    def run(app, **kw):
        assert kw["host"] == listen
        served.append(TestClient(create_app() if isinstance(app, str) else app, base_url=NAMED))

    env.setattr("uvicorn.run", run)
    env.setattr(sys, "argv", ["modelharbor", *args])
    config.get_settings.cache_clear()
    try:
        app_module.main()
    finally:
        config.get_settings.cache_clear()
    status = served[0].get("/api/health").status_code
    assert status == (403 if listen == "127.0.0.1" else 200)

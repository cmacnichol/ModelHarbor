"""Signing in with OIDC (modelharbor/oidc.py, api/signin.py) against a provider made here, which
signs with a real key pair, and what a session is good for (api/auth.py)."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pydantic import ValidationError

from modelharbor.app import create_app
from modelharbor.config import OidcConfig
from modelharbor.oidc import SignIn

ISSUER = "https://auth.example.lan/application/o/modelharbor/"
PUBLIC = "https://harbor.example.lan"
SECRET = "not-a-real-client-secret"
TOKEN = "not-a-real-admin-token"
NEEDED = "this needs a sign-in or the admin token"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Provider:
    """The provider's side: it answers the service, and `authorize` stands for the person who
    signs in there."""

    def __init__(self) -> None:
        self.claims: dict = {"sub": "u1", "name": "Alex Example", "groups": ["harbor-admins"]}
        self.key, self.alg, self.kid = KEY, "RS256", "k1"
        self.discovery: dict = {}
        self.userinfo: dict | None = None
        self.down = False
        self.codes: dict[str, dict] = {}
        self.token_requests: list[httpx.Request] = []

    def authorize(self, url: str) -> dict[str, str]:
        assert url.startswith(ISSUER + "authorize?")
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert q["response_type"] == "code" and q["client_id"] == "modelharbor"
        assert q["redirect_uri"] == f"{PUBLIC}/api/auth/callback"
        assert q["scope"].split()[0] == "openid" and q["code_challenge_method"] == "S256"
        code = f"code-{len(self.codes)}"
        self.codes[code] = q
        return {"code": code, "state": q["state"]}

    def answer(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        url = str(request.url)
        if url == ISSUER + ".well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER, "authorization_endpoint": ISSUER + "authorize",
                "token_endpoint": ISSUER + "token", "jwks_uri": ISSUER + "jwks",
                "userinfo_endpoint": ISSUER + "userinfo",
                "token_endpoint_auth_methods_supported": ["client_secret_post"]}
                | self.discovery)
        if url == ISSUER + "jwks":
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            return httpx.Response(200, json={"keys": [jwk | {"kid": "k1", "use": "sig"}]})
        if url == ISSUER + "userinfo":
            assert request.headers["authorization"] == "Bearer access"
            return httpx.Response(200, json=self.userinfo)
        assert url == ISSUER + "token"
        self.token_requests.append(request)
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        q = self.codes.pop(form["code"], None)
        challenge = hashlib.sha256(form["code_verifier"].encode()).digest()
        if (q is None or q["redirect_uri"] != form["redirect_uri"] or q["code_challenge"]
                != base64.urlsafe_b64encode(challenge).decode().rstrip("=")):
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "modelharbor", "iat": now, "exp": now + 300,
                  "nonce": q["nonce"]} | self.claims
        token = jwt.encode(claims, self.key, algorithm=self.alg, headers={"kid": self.kid})
        return httpx.Response(200, json={"id_token": token, "access_token": "access"})


@pytest.fixture
def provider():
    return Provider()


def config(**kw) -> OidcConfig:
    return OidcConfig(**{"issuer": ISSUER, "client_id": "modelharbor", "public_url": PUBLIC,
                         "allowed_group": "harbor-admins"} | kw)


@pytest.fixture
def make(settings, provider, monkeypatch):
    """A browser at the service. No admin token unless a test sets one."""
    monkeypatch.delenv("MODELHARBOR_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("MODELHARBOR_OIDC_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("MODELHARBOR_ALLOWED_HOSTS", "harbor.example.lan")

    def _make(**kw) -> TestClient:
        settings.oidc = config(**kw)
        settings.allowed_hosts = ["harbor.example.lan"]
        app = create_app(settings)
        app.state.signin.transport = httpx.MockTransport(provider.answer)
        return TestClient(app, base_url=PUBLIC, follow_redirects=False)

    return _make


@pytest.fixture
def browser(make):
    return make()


def start(browser, provider, next_page="") -> dict[str, str]:
    r = browser.get("/api/auth/login", params={"next": next_page})
    assert r.status_code == 302, r.text
    return provider.authorize(r.headers["location"])


def sign_in(browser, provider, next_page=""):
    return browser.get("/api/auth/callback", params=start(browser, provider, next_page))


def change(browser, **kw):
    return browser.put("/api/settings/hardware", json={"memory_gb": 64, "memory_budget_gb": 48},
                       **kw)


def refused(r) -> bool:
    return r.status_code == 401 and r.json()["detail"] == NEEDED


# ------------------------------------------------------------------ signing in and out
def test_a_member_signs_in_changes_something_and_signs_out(browser, provider):
    assert browser.get("/api/auth/session").json() == {"available": True, "name": None}
    assert refused(change(browser))
    r = sign_in(browser, provider, "library?q=a%20b")
    assert (r.status_code, r.headers["location"]) == (302, "/#library?q=a%20b")
    assert browser.get("/api/auth/session").json() == {"available": True, "name": "Alex Example"}
    assert change(browser).status_code == 200
    held = browser.cookies["__Host-modelharbor-session"]
    r = browser.post("/api/auth/logout")
    assert r.status_code == 204
    assert browser.get("/api/auth/session").json()["name"] is None
    assert refused(change(browser)) and held


def test_the_cookies_are_out_of_reach_of_pages_and_of_other_hosts(browser, provider):
    login = browser.get("/api/auth/login")
    done = browser.get("/api/auth/callback",
                       params=provider.authorize(login.headers["location"]))
    for r, name in ((login, "__Host-modelharbor-signin="), (done, "__Host-modelharbor-session=")):
        [cookie] = [c for c in r.headers.get_list("set-cookie") if c.startswith(name)]
        for part in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
            assert part in cookie, cookie
        assert "Domain" not in cookie
    # The sign-in under way is over.
    assert "__Host-modelharbor-signin" not in browser.cookies


def test_reads_stay_open_without_a_sign_in(browser):
    for path in ("/api/health", "/api/tiers", "/api/catalog/artifacts", "/api/settings"):
        assert browser.get(path).status_code == 200, path
    assert browser.post("/api/tiers/evaluate", json={"kind": "schedule"}).status_code == 200


@pytest.mark.parametrize("methods", [["client_secret_basic", "client_secret_post"],
                                     ["client_secret_basic"], None])
def test_the_client_secret_goes_the_way_the_provider_takes(browser, provider, methods):
    provider.discovery = {"token_endpoint_auth_methods_supported": methods}
    assert sign_in(browser, provider).status_code == 302
    [request] = provider.token_requests
    posted = SECRET in request.content.decode()
    assert posted == ("client_secret_post" in (methods or []))
    assert ("authorization" in request.headers) != posted


# ------------------------------------------------------------------ who may not
@pytest.mark.parametrize("groups", [[], ["others"], "harbor-admins-2", None, {"harbor-admins": 1}])
def test_somebody_outside_the_group_is_not_let_in(browser, provider, groups):
    provider.claims["groups"] = groups
    r = sign_in(browser, provider)
    assert r.status_code == 403 and "not in the group" in r.text
    assert browser.get("/api/auth/session").json()["name"] is None
    assert refused(change(browser))


def test_groups_from_userinfo_count_only_for_the_same_person(browser, provider):
    del provider.claims["groups"]
    provider.userinfo = {"sub": "u1", "groups": ["harbor-admins"]}
    assert sign_in(browser, provider).status_code == 302
    browser.cookies.clear()
    provider.userinfo["sub"] = "u2"
    assert sign_in(browser, provider).status_code == 403


@pytest.mark.parametrize("claims", [
    {"iss": "https://other.example.lan/"}, {"aud": "another-app"}, {"nonce": "another"},
    {"exp": int(time.time()) - 3600}, {"azp": "another-app"},
], ids=lambda c: next(iter(c)))
def test_an_id_token_that_is_not_for_this_sign_in_is_refused(browser, provider, claims):
    provider.claims |= claims
    r = sign_in(browser, provider)
    assert r.status_code == 502 and "did not pass the checks" in r.text
    assert refused(change(browser))


@pytest.mark.parametrize(("key", "alg", "kid"), [
    (OTHER_KEY, "RS256", "k1"), (KEY, "RS256", "k2"),
    (SECRET.ljust(32, "x"), "HS256", "k1"), (None, "none", "k1"),
], ids=["another key", "unknown key", "shared secret", "unsigned"])
def test_an_id_token_signed_otherwise_is_refused(browser, provider, key, alg, kid):
    provider.key, provider.alg, provider.kid = key, alg, kid
    assert sign_in(browser, provider).status_code == 502
    assert refused(change(browser))


# ------------------------------------------------------------------ a sign-in gone wrong
def test_only_the_browser_that_started_a_sign_in_finishes_it(browser, provider):
    """Otherwise a link could sign somebody in as another person."""
    answer = start(browser, provider)
    assert browser.get("/api/auth/callback",
                       params=answer | {"state": "another"}).status_code == 400
    answer = start(browser, provider)
    browser.cookies.clear()
    assert browser.get("/api/auth/callback", params=answer).status_code == 400
    assert not provider.token_requests


def test_a_code_works_once(browser, provider):
    answer = start(browser, provider)
    flow = browser.cookies["__Host-modelharbor-signin"]
    assert browser.get("/api/auth/callback", params=answer).status_code == 302
    browser.cookies.clear()
    again = browser.get("/api/auth/callback", params=answer,
                        headers={"Cookie": f"__Host-modelharbor-signin={flow}"})
    assert again.status_code == 502


def test_what_the_provider_says_is_not_shown(browser, provider):
    answer = start(browser, provider)
    r = browser.get("/api/auth/callback",
                    params={"state": answer["state"], "error": "<b>denied</b>"})
    assert r.status_code == 403 and "denied" not in r.text


def test_a_provider_that_is_away_or_another_one(browser, provider):
    provider.down = True
    r = browser.get("/api/auth/login")
    assert r.status_code == 502 and "did not answer" in r.text
    provider.down, provider.discovery = False, {"issuer": "https://other.example.lan/"}
    assert browser.get("/api/auth/login").status_code == 502
    provider.discovery = {"token_endpoint": "http://auth.example.lan/token"}
    assert browser.get("/api/auth/login").status_code == 502
    # Nothing of it was kept: the next try works.
    provider.discovery = {}
    assert sign_in(browser, provider).status_code == 302


def test_the_way_back_stays_on_this_site(browser, provider):
    for target in ("https://other.example.lan/", "//other.example.lan", "\r\nX-Other: 1"):
        r = sign_in(browser, provider, target)
        assert r.headers["location"].startswith("/#") and "x-other" not in r.headers


# ------------------------------------------------------------------ what a session is good for
def test_a_forged_altered_expired_or_foreign_session_is_refused(browser, provider, monkeypatch):
    signin: SignIn = browser.app.state.signin
    good = signin.session_value("Alex")
    head, body, mark = good.split(".")
    with monkeypatch.context() as m:
        m.setattr("modelharbor.oidc.time.time", lambda: time.monotonic())     # long ago
        old = signin.session_value("Alex")
    values = {
        "altered": f"{head}.{body[:-2]}AA.{mark}", "cut": f"{head}.{body}.",
        "expired": old, "empty": "", "text": "Alex",
        "another key": SignIn(signin.cfg, SECRET).session_value("Alex"),
        "unsigned": jwt.encode({"aud": "session", "exp": 9999999999, "name": "Alex"}, None,
                               algorithm="none"),
        # The cookie of a sign-in under way has the same signature and proves nothing.
        "a sign-in under way": signin._sign("signin", 600, name="Alex"),
    }
    for why, value in values.items():
        r = change(browser, headers={"Cookie": f"__Host-modelharbor-session={value}"})
        assert refused(r), why
    assert change(browser, headers={"Cookie": f"__Host-modelharbor-session={good}"}
                  ).status_code == 200


def test_another_page_cannot_use_the_session(browser, provider):
    sign_in(browser, provider)
    for headers in ({"Sec-Fetch-Site": "same-site", "Origin": "https://other.example.lan"},
                    {"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://other.example.lan"}):
        assert change(browser, headers=headers).status_code == 403, headers
    own = {"Sec-Fetch-Site": "same-origin", "Origin": PUBLIC}
    assert change(browser, headers=own).status_code == 200


def test_the_admin_token_still_works_beside_the_sign_in(browser, provider, monkeypatch):
    # Without one set, no token does.
    for headers in ({"X-Admin-Token": ""}, {"X-Admin-Token": TOKEN}, {"X-Admin-Token": "None"}):
        assert refused(change(browser, headers=headers))
    monkeypatch.setenv("MODELHARBOR_ADMIN_TOKEN", TOKEN)
    assert refused(change(browser)) and refused(change(browser, headers={"X-Admin-Token": "x"}))
    assert change(browser, headers={"X-Admin-Token": TOKEN}).status_code == 200
    assert change(browser, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    sign_in(browser, provider)
    assert change(browser).status_code == 200


def test_agents_need_their_own_token_whoever_is_signed_in(browser, provider):
    sign_in(browser, provider)
    r = browser.post("/api/agent/ping", json={})
    assert r.status_code == 401 and r.json()["detail"] == "an agent token is required"
    token = browser.post("/api/agents", json={"name": "ai-01"}).json()["token"]
    browser.cookies.clear()
    assert browser.post("/api/agent/ping", json={},
                        headers={"Authorization": f"Bearer {token}"}).status_code == 200


# ------------------------------------------------------------------ settings
def test_without_oidc_there_is_no_sign_in(client):
    assert client.get("/api/auth/session").json() == {"available": False, "name": None}
    for r in (client.get("/api/auth/login"), client.get("/api/auth/callback"),
              client.post("/api/auth/logout")):
        assert r.status_code == 404 and "not set up" in r.json()["detail"]


def test_the_client_secret_is_needed_at_start(settings, monkeypatch):
    monkeypatch.delenv("MODELHARBOR_OIDC_CLIENT_SECRET", raising=False)
    settings.oidc = config()
    with pytest.raises(SystemExit, match="MODELHARBOR_OIDC_CLIENT_SECRET"):
        create_app(settings)


@pytest.mark.parametrize("wrong", [
    {"issuer": "http://auth.example.lan/"}, {"issuer": "auth.example.lan"},
    {"public_url": "http://harbor.example.lan"}, {"public_url": PUBLIC + "/ui"},
    {"allowed_group": ""}, {"client_id": ""}, {"session_hours": 0},
])
def test_settings_that_cannot_work_or_are_unsafe_are_errors(wrong):
    with pytest.raises(ValidationError):
        config(**wrong)


def test_on_this_machine_http_will_do_and_the_scope_is_never_missing(make):
    cfg = config(issuer="http://localhost:9000/", public_url="http://127.0.0.1:8765/",
                 scopes=["groups"])
    assert cfg.public_url == "http://127.0.0.1:8765" and cfg.scopes == ["openid", "groups"]
    assert SignIn(cfg, SECRET).session_cookie == "modelharbor-session"

"""The agent's calls to the service (docs/host-agent.md, "Connection"). It only connects
out; the token goes as a bearer token and is never logged."""

from __future__ import annotations

import errno
import re
import socket
import ssl
import threading
import time
from typing import Any

import httpx


class Unreachable(Exception):
    """The service did not answer. The message says what failed, in plain words
    (`explain`); `service` is the address tried."""

    def __init__(self, reason: str, service: str | None = None):
        super().__init__(reason)
        self.service = service


_REFUSED = {errno.ECONNREFUSED, 10061}                       # 10061: WSAECONNREFUSED
_UNREACHABLE = {errno.EHOSTUNREACH, errno.ENETUNREACH, 10065, 10051}
_SSL_TAG = re.compile(r"^\[SSL(?:: [A-Z_]+)?\]\s*")
_SSL_WHERE = re.compile(r"\s*\(_ssl\.c:\d+\)$")


def _ssl_text(e: BaseException | str) -> str:
    """The reason in an ssl error's text, without its `[SSL: ...]` tag and C source line."""
    if isinstance(e, BaseException):
        e = str(e.args[1]) if len(e.args) > 1 else str(e)
    text = _SSL_WHERE.sub("", _SSL_TAG.sub("", " ".join(e.split())))
    return text or "the TLS handshake failed"


def _causes(e: BaseException) -> list[BaseException]:
    """`e` and the errors behind it (httpx's error, its transport's, the socket's)."""
    seen: list[BaseException] = []
    cur: BaseException | None = e
    while cur is not None and cur not in seen and len(seen) < 10:
        seen.append(cur)
        cur = cur.__cause__ or cur.__context__
    return seen


_BEARER = re.compile(r"(?i)\bBearer\s+\S+")
HEADER_TOKEN = "the token holds a character that cannot be sent in a header"
_SENDABLE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?")


def token_sendable(token: str) -> bool:
    """Whether the token can go in the Authorization header: printable ASCII, with no
    whitespace at either end (httpx encodes header values as ASCII; h11 refuses control
    characters)."""
    return _SENDABLE.fullmatch(token) is not None


def explain(e: Exception, host: str | None = None, secret: str | None = None) -> str:
    """What failed when a request got no answer, in plain words and never only an
    exception's class name (issue 156). Never the token: an error from building the
    request (h11 quotes a refused header whole) gets fixed words, and every reason has
    `secret` and any `Bearer ...` value taken out before it is returned."""
    reason = _explain(e, host)
    if secret and secret.strip():
        reason = reason.replace(secret, "<token>").replace(secret.strip(), "<token>")
    return _BEARER.sub("Bearer <token>", reason)


def _explain(e: Exception, host: str | None) -> str:
    if isinstance(e, httpx.LocalProtocolError):
        return HEADER_TOKEN if "header" in str(e).lower() else \
            "the request could not be sent (refused before it left this machine)"
    chain = _causes(e)
    for c in chain:
        if isinstance(c, ssl.SSLError):
            return f"TLS failure: {_ssl_text(c)}"
        if isinstance(c, socket.gaierror):
            return f"the name {host} does not resolve" if host else "the name does not resolve"
        if isinstance(c, ConnectionRefusedError):
            return "connection refused"
        if isinstance(c, OSError) and c.errno in _REFUSED:
            return "connection refused"
        if isinstance(c, OSError) and c.errno in _UNREACHABLE:
            return "no route to host"
    if isinstance(e, httpx.ConnectTimeout):
        return "timed out connecting"
    if isinstance(e, httpx.TimeoutException):
        return "connected, but no answer came in time"
    if isinstance(e, httpx.RemoteProtocolError):
        return "the connection closed without an HTTP answer"
    if isinstance(e, (httpx.UnsupportedProtocol, httpx.InvalidURL)):
        return "not an address it can connect to (it must start with http:// or https://)"
    text = " ".join(str(e).split())
    low = text.lower()
    if "refused" in low or "10061" in low:
        return "connection refused"
    if "getaddrinfo" in low or "name or service not known" in low or "nodename nor" in low:
        return f"the name {host} does not resolve" if host else "the name does not resolve"
    if "ssl" in low or "certificate" in low:
        return f"TLS failure: {_ssl_text(text)}"
    kind = {httpx.ConnectError: "could not connect", httpx.ReadError: "the connection broke",
            httpx.WriteError: "the connection broke"}.get(type(e), "no answer")
    return f"{kind}: {text}" if text else f"{kind} ({type(e).__name__})"


class Refused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


def _roles(roles: str | None) -> dict | None:
    return None if roles is None else {"roles": roles}


class ServiceClient:
    def __init__(self, service: str, token: str, http: httpx.Client | None = None,
                 timeout: float = 30):
        self.service = service.rstrip("/")
        try:
            self._host: str | None = httpx.URL(self.service).host or None
        except httpx.InvalidURL:
            self._host = None
        self._http = http or httpx.Client(timeout=timeout)
        self._token = token     # only to take it out of an error's text (`explain`)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._lock = threading.Lock()  # one call at a time over the shared client

    def _call(self, method: str, path: str, body: dict | None = None,
              params: dict | None = None) -> tuple[int, Any]:
        try:
            with self._lock:
                r = self._http.request(method, self.service + path, json=body, params=params,
                                       headers=self._headers)
        except httpx.HTTPError as e:
            raise Unreachable(explain(e, self._host, self._token), self.service) from None
        except UnicodeEncodeError:
            # httpx encodes header values as ASCII; the error is not an httpx one. Its text
            # names the character, so it is not kept (`from None`).
            raise Unreachable(HEADER_TOKEN, self.service) from None
        if r.status_code == 204:
            return 204, None
        try:
            data = r.json()
        except ValueError:
            data = {"detail": r.text[:200]}
        if (path == "/api/agent/serving/prepare" and r.status_code == 409
                and isinstance(data, dict) and data.get("state") == "refused"):
            return 409, data
        if r.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            raise Refused(r.status_code, str(detail))
        return r.status_code, data

    def serving_inventory(self, roles: str | None = None) -> dict:
        """`roles`: what the front door says it knows, as it wrote it; None when it does not."""
        return self._call("GET", "/api/agent/serving/inventory", params=_roles(roles))[1]

    def serving_prepare(self, body: dict, roles: str | None = None) -> tuple[int, dict]:
        return self._call("POST", "/api/agent/serving/prepare", body, _roles(roles))

    def hello(self, body: dict) -> dict:
        return self._call("POST", "/api/agent/hello", body)[1]

    def access(self, tiers: dict[str, dict]) -> dict:
        """The scheduled tier report: presence, reach and the read and write checks."""
        return self._call("POST", "/api/agent/access", {"tiers": tiers})[1]

    def tiers(self, names: list[str]) -> dict:
        return self._call("GET", "/api/agent/tiers", params={"names": ",".join(names)})[1]

    def aliases(self, names: list[str]) -> dict:
        """Which of these aliases the service knows (`check`)."""
        return self._call("GET", "/api/agent/aliases", params={"name": names})[1]

    def ping(self, body: dict) -> dict:
        return self._call("POST", "/api/agent/ping", body)[1]

    def read_test(self, tier: str) -> dict:
        """Whether a read test of the tier has to wait, and how full its drive may get."""
        return self._call("GET", "/api/agent/read-test", params={"tier": tier})[1]

    def next_job(self) -> dict | None:
        return self._call("GET", "/api/agent/jobs/next")[1]

    def claim(self, cleaned: list[int]) -> dict | None:
        return self._call("POST", "/api/agent/jobs/claim",
                          {"cleaned": cleaned, "asks": True})[1]

    def progress(self, job: int, claim: str, bytes_done: int, step: str | None) -> dict:
        return self._call("POST", f"/api/agent/jobs/{job}/progress",
                          {"claim": claim, "bytes_done": bytes_done, "step": step})[1]

    def serving_guard(self, job: int, claim: str, reports: list[dict],
                      released: list[str]) -> tuple[str | None, list[str]]:
        """Why the job must not change serving files now, or None, and the aliases the front
        door has to release first (dispatch.go_ahead)."""
        out = self._call("POST", f"/api/agent/jobs/{job}/progress",
                         {"claim": claim, "guard_reports": reports, "released": released})[1]
        if out.get("cancel"):
            return "job cancelled", []
        return (out.get("guard", "the service did not confirm the serving guard"),
                out.get("release") or [])

    def finish(self, job: int, claim: str, result: dict) -> dict:
        return self._call("POST", f"/api/agent/jobs/{job}/finish",
                          {"claim": claim, "result": result})[1]

    def claim_scan(self) -> dict | None:
        return self._call("POST", "/api/agent/scans/claim", {})[1]

    def scan_progress(self, scan: int, claim: str, step: str | None) -> dict:
        return self._call("POST", f"/api/agent/scans/{scan}/progress",
                          {"claim": claim, "step": step})[1]

    def scan_report(self, scan: int, claim: str, page: int, found: list[dict],
                    final: bool = False, error: str | None = None) -> dict:
        return self._call("POST", f"/api/agent/scans/{scan}/report",
                          {"claim": claim, "page": page, "found": found, "final": final,
                           "error": error})[1]

    def ready(self, alias: str) -> dict:
        """Make `alias` ready on the serving tier (a one-time move request, source agent)."""
        return self._call("POST", "/api/agent/ready", {"artifact": alias})[1]

    def ready_status(self, alias: str, move: int | None) -> dict:
        params: dict = {"artifact": alias}
        if move is not None:
            params["move"] = move
        return self._call("GET", "/api/agent/ready", params=params)[1]

    def claim_refresh(self, name: str, url: str) -> dict | None:
        return self._call("POST", "/api/agent/engines/refresh", {"name": name, "url": url})[1]

    def finish_refresh(self, claim: str, change: str, ok: bool) -> None:
        self._call("POST", "/api/agent/engines/refreshed",
                   {"claim": claim, "change": change, "ok": ok})

    def claim_views(self, force: bool) -> dict | None:
        """The views the serving tier needs, when this agent is to make them now."""
        return self._call("POST", "/api/agent/views/claim", {"force": force})[1]

    def report_views(self, claim: str, made: list[str], problems: dict[str, str]) -> None:
        self._call("POST", "/api/agent/views/report",
                   {"claim": claim, "made": made, "problems": problems})

    def engines(self, reports: list[dict], interval_s: float) -> None:
        self._call("POST", "/api/agent/engines",
                   {"engines": reports, "interval_s": interval_s})


def wait(stop: threading.Event, seconds: float) -> bool:
    """Sleep up to `seconds`; True when asked to stop meanwhile."""
    return stop.wait(max(seconds, 0))


def monotonic() -> float:
    return time.monotonic()

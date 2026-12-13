"""The agent's calls to the service (docs/host-agent.md, "Connection"). It only connects
out; the token goes as a bearer token and is never logged."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx


class Unreachable(Exception):
    """The service did not answer."""


class Refused(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class ServiceClient:
    def __init__(self, service: str, token: str, http: httpx.Client | None = None,
                 timeout: float = 30):
        self.service = service.rstrip("/")
        self._http = http or httpx.Client(timeout=timeout)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._lock = threading.Lock()  # one call at a time over the shared client

    def _call(self, method: str, path: str, body: dict | None = None,
              params: dict | None = None) -> tuple[int, Any]:
        try:
            with self._lock:
                r = self._http.request(method, self.service + path, json=body, params=params,
                                       headers=self._headers)
        except httpx.HTTPError as e:
            raise Unreachable(type(e).__name__) from e
        if r.status_code == 204:
            return 204, None
        try:
            data = r.json()
        except ValueError:
            data = {"detail": r.text[:200]}
        if r.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            raise Refused(r.status_code, str(detail))
        return r.status_code, data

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

    def next_job(self) -> dict | None:
        return self._call("GET", "/api/agent/jobs/next")[1]

    def claim(self, cleaned: list[int]) -> dict | None:
        return self._call("POST", "/api/agent/jobs/claim", {"cleaned": cleaned})[1]

    def progress(self, job: int, claim: str, bytes_done: int, step: str | None) -> dict:
        return self._call("POST", f"/api/agent/jobs/{job}/progress",
                          {"claim": claim, "bytes_done": bytes_done, "step": step})[1]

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

    def engines(self, reports: list[dict], interval_s: float) -> None:
        self._call("POST", "/api/agent/engines",
                   {"engines": reports, "interval_s": interval_s})


def wait(stop: threading.Event, seconds: float) -> bool:
    """Sleep up to `seconds`; True when asked to stop meanwhile."""
    return stop.wait(max(seconds, 0))


def monotonic() -> float:
    return time.monotonic()

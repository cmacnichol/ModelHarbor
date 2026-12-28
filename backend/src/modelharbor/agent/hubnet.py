"""How requests to the source pick an address family (issue 96), and when they are given up.

A source host may resolve to IPv6 addresses first on a machine where IPv6 does not route.
The HTTP client then tries every IPv6 address in turn, each for its whole connect timeout,
before it reaches an IPv4 one: minutes, with nothing said. `FamilyFallback` checks first.
For a host with both kinds of address it opens one short test connection over IPv6; when
that fails and IPv4 connects, requests to that host go over IPv4 until the answer expires.
When neither connects it fails at once with a reason, in place of a long wait.

`install()` makes `huggingface_hub` use it, for the service's reads and an agent's
downloads alike. A request that a proxy from the environment (HTTPS_PROXY, ALL_PROXY)
carries still goes through that proxy and is not checked here. Large files fetched
through Xet use that library's own client, which this does not change.

The client itself (`HubClient`) sees every request, one that a proxy carries included. It
gives a request that names no timeout both of ours, since `huggingface_hub` sends metadata
requests with none at all (issue 313), and it ends a read inside `sources.base.no_waiting`
at its first `429` with `SourceRateLimited`, where the library would sleep out the delay
(issue 155).
"""

from __future__ import annotations

import datetime as dt
import email.utils
import ipaddress
import logging
import socket
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx2

from modelharbor.sources.base import SourceRateLimited, waits_on_rate_limit

log = logging.getLogger(__name__)

PROBE_S = 3.0        # how long one test connection may take
PROBE_V6 = 2         # how many IPv6 addresses are tested before IPv6 counts as down
PROBE_V4 = 4         # how many IPv4 addresses are tested before the host counts as down
CONNECT_S = 10.0     # connect timeout of a request that names none
READ_S = 30.0        # how long the source may be silent in a request that names no timeout
REMEMBER_S = 600.0   # how long a host's answer is kept before it is checked again

Address = tuple[socket.AddressFamily, tuple]
Resolve = Callable[[str, int], Sequence[Address]]
Connect = Callable[[Address, float], bool]


def _resolve(host: str, port: int) -> Sequence[Address]:
    return [(family, sockaddr) for family, _, _, _, sockaddr
            in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _connect(address: Address, timeout: float) -> bool:
    family, sockaddr = address
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sockaddr)
        return True
    except OSError:
        return False


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a 429 or 503 answer asks to wait: its `RateLimit` header's reset (the
    Hub's), else a `Retry-After` given in seconds or as a date, else None."""
    try:
        from huggingface_hub.utils._http import parse_ratelimit_headers

        info = parse_ratelimit_headers(headers)
        if info is not None:
            return float(info.reset_in_seconds)
    except (ImportError, ValueError):  # pragma: no cover - another huggingface_hub
        pass
    value = headers.get("retry-after", "")
    try:
        wait = float(value)
    except ValueError:
        try:
            until = email.utils.parsedate_to_datetime(value)
            return max((until - dt.datetime.now(dt.UTC)).total_seconds(), 0.0)
        except (TypeError, ValueError):   # no date, or one without a time zone
            return None
    return wait if wait >= 0 else None


def _is_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class FamilyFallback(httpx2.BaseTransport):
    """Send a request over `ipv4` when the host's IPv6 addresses do not connect and its
    IPv4 ones do; over `default` otherwise."""

    def __init__(self, default: httpx2.BaseTransport, ipv4: httpx2.BaseTransport, *,
                 resolve: Resolve = _resolve, connect: Connect = _connect,
                 clock: Callable[[], float] = time.monotonic):
        self._default, self._ipv4 = default, ipv4
        self._resolve, self._connect, self._clock = resolve, connect, clock
        self._known: dict[tuple[str, int], tuple[bool, float]] = {}  # -> (use IPv4, until)
        self._lock = threading.Lock()

    def use_ipv4(self, host: str, port: int) -> bool:
        """Whether requests to host:port go over IPv4 only. Raises `httpx2.ConnectError`
        when the host has both kinds of address and none of those tested connects."""
        if _is_literal(host):
            return False
        key = (host.lower(), port)
        with self._lock:
            known = self._known.get(key)
        if known and known[1] > self._clock():
            return known[0]
        try:
            addresses = self._resolve(host, port)
        except OSError:
            return False  # the request itself reports the name that does not resolve
        v6 = [a for a in addresses if a[0] == socket.AF_INET6]
        v4 = [a for a in addresses if a[0] == socket.AF_INET]
        ipv4_only = False
        if v6 and v4 and not self._any(v6[:PROBE_V6]):
            # One address that is down does not make the host down: try the others.
            if not self._any(v4[:PROBE_V4]):
                tried = len(v6[:PROBE_V6]) + len(v4[:PROBE_V4])
                raise httpx2.ConnectError(
                    f"could not connect to {host} over IPv6 or IPv4 "
                    f"({tried} addresses tried, {PROBE_S:g} seconds each)")
            ipv4_only = True
            if not (known and known[0]):
                log.warning("%s does not connect over IPv6 from this machine; using IPv4 "
                            "for it (checked again in %d minutes)", host, REMEMBER_S // 60)
        elif known and known[0]:
            log.info("%s connects over IPv6 again", host)
        with self._lock:
            self._known[key] = (ipv4_only, self._clock() + REMEMBER_S)
        return ipv4_only

    def _any(self, addresses: Sequence[Address]) -> bool:
        return any(self._connect(a, PROBE_S) for a in addresses)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        url = request.url
        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            ipv4 = self.use_ipv4(url.host, port)
        except httpx2.ConnectError as e:
            e.request = request
            raise
        return (self._ipv4 if ipv4 else self._default).handle_request(request)

    def close(self) -> None:
        self._default.close()
        self._ipv4.close()


class SourceTimeout(TimeoutError):
    """The source did not connect, or was silent, for longer than a request may wait that
    named no timeout. Not one of the client's own errors: `huggingface_hub` repeats those,
    a search or a commit list five more times, which would make the wait six times as long.
    `sources.huggingface.source_error` makes it a `SourceUnavailable`."""


class HubClient(httpx2.Client):
    """The client with what holds for every request, whichever route carries it: our
    timeouts where the request names none, and an end at a rate limit inside `no_waiting`.
    A transport would not do: a proxy's requests pass by `FamilyFallback`, and an answer
    that stops half way is read after the transport returned."""

    def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        named = request.extensions.get("timeout") or {}
        # Sent with `timeout=None`, as every metadata read is. A request that gives no
        # timeout has this client's default, with a connect timeout: the token a download
        # through Xet asks for, which the library may repeat like the download's others.
        unbounded = named.get("connect") is None
        limits = dict(named)
        for kind, seconds in (("connect", CONNECT_S), ("read", READ_S)):
            if limits.get(kind) is None:
                limits[kind] = seconds
        request.extensions = {**request.extensions, "timeout": limits}
        try:
            response = super().send(request, **kwargs)
        except httpx2.TimeoutException as e:
            if not unbounded:
                raise
            raise SourceTimeout(
                f"timed out: no connection within {limits['connect']:g} seconds"
                if isinstance(e, httpx2.ConnectTimeout) else
                f"timed out: nothing received for {limits['read']:g} seconds") from e
        if response.status_code == 429 and not waits_on_rate_limit():
            # `huggingface_hub` would sleep out the delay and retry, holding the caller for
            # minutes (issue 155); inside `no_waiting` the caller hears of it at once.
            wait = retry_after(response.headers)
            response.close()
            raise SourceRateLimited(
                f"the source answered 429 Too Many Requests for {response.request.url.path}"
                + (f"; it asks to wait {wait:g} seconds" if wait is not None else ""), wait)
        return response


def client() -> HubClient:
    """The client `huggingface_hub` uses: its own defaults, our timeouts for requests that
    name none, the end at a rate limit, and the address-family check."""
    from huggingface_hub.utils._http import hf_request_event_hook

    made = HubClient(
        event_hooks={"request": [hf_request_event_hook]},
        follow_redirects=True,
        timeout=httpx2.Timeout(None, connect=CONNECT_S),
    )
    # The check wraps only the transport of direct requests. Passing `transport=` to the
    # client would turn off its proxies from the environment, so the client is built
    # first, with those routes, and its direct transport is replaced afterwards.
    made._transport = FamilyFallback(made._transport,
                                     httpx2.HTTPTransport(local_address="0.0.0.0"))
    return made


_installed = False


def install() -> None:
    """Make `huggingface_hub` build its client with `client`. Safe to call again."""
    global _installed
    if _installed:
        return
    from huggingface_hub import set_client_factory

    set_client_factory(client)
    _installed = True

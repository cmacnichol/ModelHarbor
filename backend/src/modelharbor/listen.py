"""Shared by the commands that listen on a port (`modelharbor`, `modelharbor-mcp`): which
listen addresses stay on this machine, the refusal to start on any other without a token
(docs/plan.md, "Access control"), and how the names in `Host` and `Origin` headers read."""

from __future__ import annotations

import ipaddress
import re


class ListenRefused(SystemExit):
    """Exits non-zero before listening; SystemExit prints the message."""


def is_loopback(host: str) -> bool:
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        return False  # a host name or a wildcard: assume it reaches the network


_AUTHORITY = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9_.-]+))(?::([0-9]{1,5}))?")
_DEFAULT_PORT = {"http": 80, "https": 443}


def parse_host(text: str) -> tuple[str, int | None] | None:
    """The name and port of a `Host` header, the name as it compares: lower case, without
    brackets or a final dot. None when the text is not one."""
    m = _AUTHORITY.fullmatch(text)
    if m is None:
        return None
    name = (m[1] or m[2]).lower().removesuffix(".")
    try:
        name = str(ipaddress.ip_address(name))   # one spelling per IPv6 address
    except ValueError:
        if m[1] or not name:
            return None
    return name, int(m[3]) if m[3] else None


def origin_of(scheme: str, host: tuple[str, int | None]) -> tuple[str, str, int]:
    return scheme, host[0], host[1] or _DEFAULT_PORT[scheme]


def parse_origin(text: str) -> tuple[str, str, int] | None:
    """Scheme, name and port of an `Origin` header, with the scheme's own port when it names
    none. None for one that is no web address, `null` among them."""
    scheme, _, rest = text.partition("://")
    host = parse_host(rest)
    return origin_of(scheme, host) if scheme in _DEFAULT_PORT and host else None

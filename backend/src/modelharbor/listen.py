"""Shared by the commands that listen on a port (`modelharbor`, `modelharbor-mcp`): which
listen addresses stay on this machine, and the refusal to start on any other without a token
(docs/plan.md, "Access control")."""

from __future__ import annotations

import ipaddress


class ListenRefused(SystemExit):
    """Exits non-zero before listening; SystemExit prints the message."""


def is_loopback(host: str) -> bool:
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        return False  # a host name or a wildcard: assume it reaches the network

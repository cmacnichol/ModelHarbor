"""Access checks: the admin token for every route that is not a read, and agent tokens for
the routes agents call (docs/host-agent.md, "Connection"; coverage: docs/plan.md, Known
gaps, "Access control").

The admin rule is applied once, to the whole app (`create_app`), so a new route is protected
by default: with MODELHARBOR_ADMIN_TOKEN set, any method but GET, HEAD and OPTIONS needs the
token unless the route is on the short list of exceptions below. Without the token set
nothing is checked."""

from __future__ import annotations

import hashlib
import hmac
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Agent, utcnow
from modelharbor.db import get_session


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


def require_admin(request: Request) -> None:
    """With MODELHARBOR_ADMIN_TOKEN set, the request needs it (as `X-Admin-Token` or a
    bearer token). Without it, the service listens on localhost only unless it is behind a
    reverse proxy whose single sign-on covers its routes (plan, "Access control")."""
    expected = request.app.state.settings.admin_token
    if not expected:
        return
    given = request.headers.get("x-admin-token") or _bearer(request) or ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "this needs the admin token")


def current_agent(request: Request,
                  session: Annotated[Session, Depends(get_session)]) -> Agent:
    """The agent a call comes from, by its bearer token. A revoked or unknown token is
    refused, whatever the rest of the API does about access control."""
    token = _bearer(request)
    if not token:
        raise HTTPException(401, "an agent token is required")
    digest = token_sha256(token)
    agent = session.scalar(select(Agent).where(Agent.token_sha256 == digest))
    if agent is None or not hmac.compare_digest(agent.token_sha256, digest):
        raise HTTPException(401, "unknown agent token")
    if agent.revoked:
        raise HTTPException(401, "this agent's token was revoked")
    agent.last_seen = utcnow()
    session.commit()
    return agent


# Methods that read. A GET must change nothing (none does: tests/test_access.py).
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Routes that are not reads yet stay open with an admin token set, each for its reason.
# tests/test_access.py fails on any other route that a request without the token reaches.
OPEN_WRITES: dict[tuple[str, str], str] = {
    # Evaluate on the Tiers page: computes a proposal and returns it; it writes nothing.
    ("POST", "/api/tiers/evaluate"): "changes nothing",
    # The assistant only returns text: it reads the catalog, settings and the source, calls
    # the LLM gateway, and writes no row, cache or usage record. Nothing approves on it.
    ("POST", "/api/assistant/summarize"): "returns text only",
    ("POST", "/api/assistant/recommend"): "returns text only",
    ("POST", "/api/assistant/search"): "returns text only",
    ("POST", "/api/assistant/explain"): "returns text only",
}
# The host agent protocol: every route under it requires an agent token (`current_agent`)
# instead, so a host agent never holds the admin token.
AGENT_PREFIX = "/api/agent/"


def route_path(request: Request) -> str:
    """The path template of the route a request matched (`/api/jobs/{job_id}/cancel`), or
    the raw path when there is none."""
    route = request.scope.get("route")
    return getattr(route, "path", None) or request.url.path


def is_open(method: str, path: str) -> bool:
    """Whether a route with this method and path template is open with an admin token set."""
    return (method.upper() in READ_METHODS or (method.upper(), path) in OPEN_WRITES
            or path.startswith(AGENT_PREFIX))


def admin_rule(request: Request) -> None:
    """The one access rule, a dependency of the whole app: with an admin token set, every
    route that is not a read and not an exception needs it."""
    if not is_open(request.method, route_path(request)):
        require_admin(request)


# For a route the rule leaves open that must still need the token (a read, for example).
# None does today; the rule covers every route that changes something.
AdminDep = Depends(require_admin)

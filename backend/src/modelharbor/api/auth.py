"""Access checks: the admin token for routes that hand out tokens, change a tier or remove
a model, and agent tokens for the routes agents call (docs/host-agent.md, "Connection")."""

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
    """With MODELHARBOR_ADMIN_TOKEN set, these routes need it (as `X-Admin-Token` or a
    bearer token). Without it, the service listens on localhost only unless it is behind a
    reverse proxy whose single sign-on covers these routes (plan, "Access control")."""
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


AdminDep = Depends(require_admin)

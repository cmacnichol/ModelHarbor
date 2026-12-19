"""One pending oMLX rescan per engine, coalescing changes to the single serving tier."""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets
from dataclasses import dataclass

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from modelharbor.catalog.models import (
    Artifact,
    Copy,
    CopyState,
    EngineStatus,
    Tier,
    TierRole,
    utcnow,
)


@dataclass
class Refresh:
    claim: str
    change: str
    immediate: bool


def placements(session: Session) -> dict[str, tuple[str, str]]:
    """Only verified MLX placements from successful serving transfers still present."""
    rows = session.execute(select(Copy.discovery_id, Tier.name, Copy.path)
                           .join(Tier, Tier.id == Copy.tier_id)
                           .join(Artifact, Artifact.id == Copy.artifact_id)
                           .where(Tier.role == TierRole.serving, Artifact.format == "mlx",
                                  Copy.state == CopyState.verified, Copy.discovery_id.is_not(None)))
    return {key: (tier, path) for key, tier, path in rows}


def check_inventory(session: Session, row: EngineStatus, seen: set[tuple[str, str]]) -> None:
    """Check only reports after a successful reload. Keep normal guard polling intact."""
    if row.discovery_polls is None or pending(row, serving_change(session)):
        return
    # Compare on polls 1, 2, 4, 8, then every eight. Restart on progress.
    polls = row.discovery_polls + 1
    row.discovery_polls = polls
    if polls not in (1, 2, 4) and polls % 8:
        return
    expected = placements(session)
    known = set(row.discovered or ())
    confirmed = {key for key, folder in expected.items()
                 if key in known or folder in seen or _inside(folder, seen)}
    row.discovered = sorted(confirmed)
    if len(confirmed) == len(expected):
        row.discovery_polls = None
    elif confirmed - known:
        row.discovery_polls = 0


def _inside(placement: tuple[str, str], seen: set[tuple[str, str]]) -> bool:
    """Whether the engine listed a folder inside this placement's library folder: a build
    folder of the repository (issue 249). Builds of one repository share the library folder,
    so one of them listed confirms the placement of each."""
    tier, folder = placement
    prefix = folder.replace("\\", "/").strip("/").lower() + "/"
    return any(t == tier and d.replace("\\", "/").strip("/").lower().startswith(prefix)
               for t, d in seen)


def pending(row: EngineStatus, change: str | None) -> str | None:
    """Bind a UI confirmation to the exact endpoint and observed serving change."""
    if row.type != "omlx" or not change:
        return None
    identity = (row.id, row.agent_id, row.engine, row.url, change)
    token = hashlib.sha256(repr(identity).encode()).hexdigest()[:32]
    return token if row.refreshed_change != token else None


def approved(row: EngineStatus, token: str, now: dt.datetime) -> bool:
    return bool(row.refresh_approval == token and row.approval_until and row.approval_until > now)


def approve(session: Session, engine_id: int, token: str) -> bool:
    """A short-lived, single-use exception to waiting for an idle engine."""
    row = session.get(EngineStatus, engine_id)
    if not row or pending(row, serving_change(session)) != token:
        return False
    now = utcnow()
    got = session.execute(update(EngineStatus).where(
        EngineStatus.id == row.id, EngineStatus.refreshed_change.is_distinct_from(token),
        or_(EngineStatus.refresh_until.is_(None), EngineStatus.refresh_until <= now)
    ).values(refresh_approval=token, approval_until=now + dt.timedelta(minutes=1)))
    session.commit()
    return bool(got.rowcount)


def serving_change(session: Session) -> str | None:
    return session.scalar(select(Tier.serving_change).where(Tier.role == TierRole.serving))


def claim(session: Session, agent_id: int | None, name: str, url: str) -> Refresh | None:
    """Commit a short lease before the agent makes any engine calls."""
    row = session.scalar(select(EngineStatus).where(
        EngineStatus.agent_id == agent_id, EngineStatus.engine == name,
        EngineStatus.type == "omlx", EngineStatus.url == url
    ).execution_options(populate_existing=True))
    if not row or not (change := pending(row, serving_change(session))):
        return None
    now = utcnow()
    task = Refresh(secrets.token_hex(16), change, approved(row, change, now))
    # Consume approval on dispatch, including when the response or the agent is lost.
    got = session.execute(update(EngineStatus).where(
        EngineStatus.id == row.id, EngineStatus.refreshed_change.is_distinct_from(change),
        EngineStatus.url == url, EngineStatus.refresh_approval == row.refresh_approval,
        or_(EngineStatus.refresh_until.is_(None), EngineStatus.refresh_until <= now)
    ).values(refresh_claim=task.claim, refresh_until=now + dt.timedelta(minutes=1),
             refresh_approval=None, approval_until=None))
    session.commit()
    return task if got.rowcount else None


def finish(session: Session, agent_id: int | None, claim: str, change: str, ok: bool) -> None:
    """An old acknowledgement cannot consume a later change or another agent's lease."""
    stmt = update(EngineStatus).where(
        EngineStatus.agent_id == agent_id, EngineStatus.refresh_claim == claim,
        EngineStatus.type == "omlx").values(refresh_claim=None, refresh_until=None)
    if ok:
        stmt = stmt.values(refreshed_change=change, discovery_polls=0)
    session.execute(stmt)
    session.commit()

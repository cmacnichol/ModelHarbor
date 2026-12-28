"""One pending oMLX rescan per engine, coalescing changes to the single serving tier.

An oMLX behind a front door (`front_door:` in its entry) is never refreshed from here: the
front door has it rescan when a request needs a model it does not list (issue 242)."""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog import limits
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    EngineStatus,
    Tier,
    TierRole,
    utcnow,
)
from modelharbor.sources.variants import build_folder


@dataclass
class Refresh:
    claim: str
    change: str
    immediate: bool


def placements(session: Session) -> dict[str, tuple[str, str]]:
    """Only verified MLX placements from successful serving transfers still present, of
    builds oMLX can list."""
    rows = session.execute(select(Copy.discovery_id, Tier.name, Copy.path, Artifact)
                           .join(Tier, Tier.id == Copy.tier_id)
                           .join(Artifact, Artifact.id == Copy.artifact_id)
                           .where(Tier.role == TierRole.serving, Artifact.format == "mlx",
                                  Copy.state == CopyState.verified, Copy.discovery_id.is_not(None))
                           .options(selectinload(Artifact.files)))
    return {key: (tier, path) for key, tier, path, artifact in rows if _listable(artifact)}


def _listable(artifact: Artifact) -> bool:
    """Whether oMLX can list this build at all: it takes a folder for a model only when that
    folder itself holds a `config.json` (seen in 0.8.9). An image model that keeps each part
    in a folder of its own has none, and waiting for it would never end (issue 386)."""
    files = {f.path for f in artifact.files}
    return str(PurePosixPath(build_folder(files) or "") / "config.json") in files


def named_door(engine: str, listed: Iterable[object] | None) -> str | None:
    """The front door this engine's entry names in its agent's configuration."""
    for entry in listed or ():
        if isinstance(entry, Mapping) and str(entry.get("name")) == engine:
            return str(entry.get("front_door") or "").strip() or None
    return None


def _listed_door(session: Session, row: EngineStatus, local: Iterable[object]) -> str | None:
    if row.agent_id is None:
        return named_door(row.engine, local)
    agent = session.get(Agent, row.agent_id)
    return named_door(row.engine, agent.engines if agent else None)


def front_door(session: Session, row: EngineStatus,
               local: Iterable[object] = ()) -> str | None:
    """The front door this engine is behind, by its agent's configuration or its last
    report. Either is enough: an agent older than `front_door:` lists it and never reports
    it, and a report can be older than the configuration. `local` is `engines` in
    harbor.yml, which the database does not hold."""
    return _listed_door(session, row, local) or row.front_door


def note_front_door(session: Session, row: EngineStatus, reported: str | None) -> None:
    """Keep which front door the engine is behind, from each report. No approval outlives
    a time behind one. Changes made meanwhile were never acknowledged, so once it is gone
    they are pending again as one refresh, which then has to confirm every placement anew:
    what was seen behind the front door may be an older listing of a replaced folder."""
    door = limits.cut(reported or _listed_door(session, row, ()), EngineStatus.front_door)
    left = row.front_door and not door
    if row.front_door or door:
        row.refresh_approval = row.approval_until = None
    row.front_door = door
    if left and pending(row, serving_change(session)):
        row.discovered = None


def check_inventory(session: Session, row: EngineStatus, seen: set[tuple[str, str]]) -> None:
    """Check only reports after a successful reload. Keep normal guard polling intact.
    A front door has its engine rescan without telling us, so there every report counts."""
    if row.front_door:
        row.discovered = sorted(_confirmed(placements(session), row, seen))
        return
    if row.discovery_polls is None or pending(row, serving_change(session)):
        return
    # Compare on polls 1, 2, 4, 8, then every eight. Restart on progress.
    polls = row.discovery_polls + 1
    row.discovery_polls = polls
    if polls not in (1, 2, 4) and polls % 8:
        return
    expected = placements(session)
    known = set(row.discovered or ())
    confirmed = _confirmed(expected, row, seen)
    row.discovered = sorted(confirmed)
    if len(confirmed) == len(expected):
        row.discovery_polls = None
    elif confirmed - known:
        row.discovery_polls = 0


def _confirmed(expected: dict[str, tuple[str, str]], row: EngineStatus,
               seen: set[tuple[str, str]]) -> set[str]:
    known = set(row.discovered or ())
    return {key for key, folder in expected.items()
            if key in known or folder in seen or _inside(folder, seen)}


def unlisted(session: Session, row: EngineStatus) -> list[str]:
    """The serving-tier folders this engine has not been seen to list."""
    known = set(row.discovered or ())
    return sorted(path for key, (_, path) in placements(session).items() if key not in known)


def unlisted_views(session: Session, row: EngineStatus) -> list[str]:
    """The aliases whose views this engine has not been seen to list, when it lists none at
    all: it was most likely never given the views folder (issue 268). Empty otherwise."""
    from modelharbor.tiers import views

    known, there = set(row.discovered or ()), placements(session)
    rows = [c for c in session.scalars(select(Copy).where(Copy.discovery_id.in_(there)))
            if views.any_shown(c)]
    if any(c.discovery_id in known for c in rows):
        return []
    return sorted(c.artifact.alias for c in rows)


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


CHANGED = "Refresh already running or changed. Check the Engines page."


def approve(session: Session, engine_id: int, token: str,
            local: Iterable[object] = ()) -> str | None:
    """A short-lived, single-use exception to waiting for an idle engine. Returns why it
    was refused, or None. `local` is as for `front_door`."""
    row = session.get(EngineStatus, engine_id)
    if row and (door := front_door(session, row, local)):
        return (f"{row.engine} is behind the front door {door}, which has it look for new "
                "models when a request needs one. ModelHarbor does not refresh it.")
    if not row or pending(row, serving_change(session)) != token:
        return CHANGED
    now = utcnow()
    got = session.execute(update(EngineStatus).where(
        EngineStatus.id == row.id, EngineStatus.refreshed_change.is_distinct_from(token),
        or_(EngineStatus.refresh_until.is_(None), EngineStatus.refresh_until <= now)
    ).values(refresh_approval=token, approval_until=now + dt.timedelta(minutes=1)))
    session.commit()
    return None if got.rowcount else CHANGED


def serving_change(session: Session) -> str | None:
    return session.scalar(select(Tier.serving_change).where(Tier.role == TierRole.serving))


def claim(session: Session, agent_id: int | None, name: str, url: str) -> Refresh | None:
    """Commit a short lease before the agent makes any engine calls."""
    row = session.scalar(select(EngineStatus).where(
        EngineStatus.agent_id == agent_id, EngineStatus.engine == name,
        EngineStatus.type == "omlx", EngineStatus.url == url
    ).execution_options(populate_existing=True))
    if not row or front_door(session, row) \
            or not (change := pending(row, serving_change(session))):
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

"""A dependency follows the models that use it.

A dependency (a draft, a projector, a tokenizer, an adapter) has no tier choice of its own
while a current artifact depends on it: its assignment is the hottest assignment among
those artifacts. Hottest runs serving tier, automatic, ready tiers by level, archive tier,
so a draft shared by a pinned model and a ready one stays on the serving tier, and one
used by an automatic model stays automatic (a demand promotion takes it along).

The rule runs after every flush that touched an artifact or a dependency, so every way an
assignment is written (the Library, a move request, a download, an import, a registry
import) ends the same. A dependency of a dependency follows too.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import event, select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import Artifact, Dependency, Tier, TierRole

_FLAG = "modelharbor.follow"


def _rank(tier: Tier | None) -> tuple[int, int]:
    if tier is None:
        return (1, 0)
    if tier.role == TierRole.serving:
        return (0, tier.level)
    if tier.role == TierRole.archive:
        return (3, tier.level)
    return (2, tier.level)


def dependents(session: Session) -> dict[int, list[Artifact]]:
    """Current artifacts in the library that depend on each artifact: required id ->
    dependents. A removed artifact no longer decides its dependencies' tier."""
    out: dict[int, list[Artifact]] = {}
    rows = session.scalars(select(Artifact).where(Artifact.superseded_by_id.is_(None),
                                                  Artifact.removed_at.is_(None))
                           .options(selectinload(Artifact.dependencies))).all()
    for a in rows:
        for d in a.dependencies:
            if d.requires_id != a.id:
                out.setdefault(d.requires_id, []).append(a)
    return out


@dataclass(frozen=True)
class _Place:
    """What a dependency takes from the artifacts that use it."""

    tier: Tier | None
    retired_by_user: bool | None


def _places(session: Session, users: dict[int, list[Artifact]]) -> dict[int, _Place]:
    """Where each user and each current dependency is assigned now."""
    arts = {a.id: a for using in users.values() for a in using}
    for dep_id in users:
        dep = arts.get(dep_id) or session.get(Artifact, dep_id)
        if dep is not None and not dep.superseded:
            arts[dep_id] = dep
    # By id: a caller may have set the id without the relationship.
    return {i: _Place(session.get(Tier, a.assigned_tier_id) if a.assigned_tier_id else None,
                      a.retired_by_user) for i, a in arts.items()}


def _settle(users: dict[int, list[Artifact]], places: dict[int, _Place]) -> None:
    """Give each dependency in `places` what its users' places make of it."""
    for _ in range(10):   # a dependency of a dependency settles in a few passes
        moved = False
        for dep_id, using in users.items():
            if dep_id not in places:
                continue
            by = [places[a.id] for a in using]
            # Retired by the user only when every model that uses it was (issue 267).
            want = _Place(min((p.tier for p in by), key=_rank),
                          all(p.retired_by_user for p in by) or None)
            if places[dep_id] != want:
                places[dep_id], moved = want, True
        if not moved:
            break


def follow_dependents(session: Session) -> list[str]:
    """Set each current dependency's assignment from the artifacts that use it. Returns the
    aliases that changed."""
    users = dependents(session)
    places = _places(session, users)
    _settle(users, places)
    changed: list[str] = []
    for dep_id in users:
        if dep_id not in places:
            continue
        dep, want = session.get(Artifact, dep_id), places[dep_id]
        if dep.retired_by_user != want.retired_by_user:
            dep.retired_by_user = want.retired_by_user
        if dep.assigned_tier_id != (want.tier.id if want.tier else None):
            dep.assigned_tier_id = want.tier.id if want.tier else None
            if "assigned_tier" in dep.__dict__:
                dep.assigned_tier = want.tier
            if dep.alias not in changed:
                changed.append(dep.alias)
    return changed


def becoming_automatic(session: Session, ids: Collection[int]) -> set[int]:
    """The dependencies that would become automatic with the artifacts `ids`. Nothing else can
    happen to one: automatic is hotter than any tier but the serving one, and a dependency
    another model keeps there stays. Changes nothing."""
    users = dependents(session)
    places = _places(session, users)
    before = dict(places)
    places |= {i: _Place(None, None) for i in ids}
    _settle(users, places)
    return {i for i in users if i in places and i not in ids
            and places[i].tier is None and before[i].tier is not None}


@event.listens_for(Session, "after_flush")
def _note(session: Session, _ctx) -> None:
    touched = (*session.new, *session.dirty, *session.deleted)
    if any(isinstance(o, (Artifact, Dependency)) for o in touched):
        session.info[_FLAG] = True


@event.listens_for(Session, "after_flush_postexec")
def _follow(session: Session, _ctx) -> None:
    # Changes made here are written by the next flush; a commit flushes until clean.
    if session.info.pop(_FLAG, False):
        with session.no_autoflush:
            follow_dependents(session)

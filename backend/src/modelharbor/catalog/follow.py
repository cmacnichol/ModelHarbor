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


def follow_dependents(session: Session) -> list[str]:
    """Set each current dependency's assignment from the artifacts that use it. Returns the
    aliases that changed."""
    users = dependents(session)
    changed: list[str] = []
    for _ in range(10):   # a dependency of a dependency settles in a few passes
        moved = False
        for dep_id, using in users.items():
            dep = session.get(Artifact, dep_id)
            if dep is None or dep.superseded:
                continue
            # By id: a caller may have set the id without the relationship.
            want = min((session.get(Tier, a.assigned_tier_id) if a.assigned_tier_id else None
                        for a in using), key=_rank)
            # Retired by the user only when every model that uses it was (issue 267).
            by_user = all(a.retired_by_user for a in using) or None
            if dep.retired_by_user != by_user:
                dep.retired_by_user = by_user
                moved = True   # for its own dependencies
            if dep.assigned_tier_id != (want.id if want else None):
                dep.assigned_tier_id = want.id if want else None
                if "assigned_tier" in dep.__dict__:
                    dep.assigned_tier = want
                moved = True
                if dep.alias not in changed:
                    changed.append(dep.alias)
        if not moved:
            break
    return changed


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

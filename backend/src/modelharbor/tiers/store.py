"""User-managed tiers: seeding, validation and changes. See docs/tiering.md, "Tiers"."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from modelharbor.catalog.models import TIER_LEVELS, Artifact, Copy, Tier
from modelharbor.config import Settings


class TierError(ValueError):
    """A tier change that breaks a rule; `conflict` marks clashes with existing tiers."""

    def __init__(self, message: str, conflict: bool = False):
        super().__init__(message)
        self.conflict = conflict


@dataclass
class TierChange:
    name: str | None = None
    level: int | None = None
    host: str | None = None
    root: str | None = None
    budget_gb: float | None = None
    clear_budget: bool = False
    high_water: float | None = None
    low_water: float | None = None
    swap: bool = False  # moving to a taken level swaps with the tier there


def list_tiers(session: Session) -> list[Tier]:
    return list(session.scalars(select(Tier).order_by(Tier.level)))


def seed_from_config(session: Session, settings: Settings) -> int:
    """Create the configured initial tiers when the database has none. Returns the count."""
    if session.scalar(select(func.count()).select_from(Tier)):
        return 0
    for t in settings.tiers:
        session.add(Tier(name=t.name, level=t.level, host=t.host, root=t.root,
                         budget_gb=t.budget_gb, high_water=t.high_water, low_water=t.low_water))
    session.commit()
    return len(settings.tiers)


def copy_count(session: Session, tier: Tier) -> int:
    query = select(func.count()).select_from(Copy).where(Copy.tier_id == tier.id)
    return session.scalar(query) or 0


def _check(session: Session, tier: Tier) -> None:
    if not tier.name or not tier.name.strip():
        raise TierError("a tier needs a name")
    if tier.level not in TIER_LEVELS:
        raise TierError("level must be between 1 and 10")
    if not 0 < tier.low_water < tier.high_water <= 1:
        raise TierError("water marks must satisfy 0 < low < high <= 1")
    if tier.budget_gb is not None and tier.budget_gb <= 0:
        raise TierError("budget must be positive, or unset")
    for other in list_tiers(session):
        if other.id == tier.id:
            continue
        if other.name == tier.name:
            raise TierError(f"a tier named {tier.name} already exists", conflict=True)
        if other.level == tier.level:
            raise TierError(f"Tier {tier.level} is already {other.name}", conflict=True)


def create_tier(session: Session, change: TierChange) -> Tier:
    tier = Tier(
        name=(change.name or "").strip(), level=change.level or 0, host=change.host or "",
        root=change.root or "", budget_gb=change.budget_gb,
        high_water=0.90 if change.high_water is None else change.high_water,
        low_water=0.80 if change.low_water is None else change.low_water,
    )
    _check(session, tier)
    session.add(tier)
    session.commit()
    return tier


def update_tier(session: Session, tier: Tier, change: TierChange) -> Tier:
    """Rename, re-level or re-budget a tier. Copies follow the tier, so renaming is safe."""
    with session.no_autoflush:
        old_level = tier.level
        if change.swap and change.level is not None and change.level != old_level:
            other = session.scalar(select(Tier).where(Tier.level == change.level))
            if other is not None and other.id != tier.id:
                other.level = old_level
        for field in ("name", "level", "host", "root", "budget_gb", "high_water", "low_water"):
            value = getattr(change, field)
            if value is not None:
                setattr(tier, field, value.strip() if isinstance(value, str) else value)
        if change.clear_budget:
            tier.budget_gb = None
        try:
            _check(session, tier)
        except TierError:
            session.rollback()
            raise
    session.commit()
    return tier


def delete_tier(session: Session, tier: Tier) -> None:
    """Remove a tier that holds no copies. Demote or retire its copies first."""
    n = copy_count(session, tier)
    if n:
        raise TierError(f"{tier.name} still holds {n} copies; move them first", conflict=True)
    if session.scalar(select(func.count()).select_from(Tier)) == 1:
        raise TierError("at least one tier is required", conflict=True)
    # Explicit, because SQLite enforces ON DELETE only with foreign keys switched on.
    session.execute(
        update(Artifact).where(Artifact.preferred_tier_id == tier.id).values(preferred_tier_id=None)
    )
    session.delete(tier)
    session.commit()

"""Build policy-engine inputs from config and the catalog."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import Artifact
from modelharbor.config import GB, Settings
from modelharbor.tiers.policy import ArtifactView, TierSpec


def tier_specs(settings: Settings) -> list[TierSpec]:
    return [
        TierSpec(
            name=t.name,
            rank=t.rank,
            budget_bytes=int(t.budget_gb * GB) if t.budget_gb is not None else None,
            high_water=t.high_water,
            low_water=t.low_water,
        )
        for t in settings.tiers
    ]


def artifact_views(session: Session, loaded: set[str] | None = None) -> list[ArtifactView]:
    """`loaded` is the set of aliases engines report as loaded (phase 1: engine polling)."""
    loaded = loaded or set()
    rows = session.scalars(
        select(Artifact).options(
            selectinload(Artifact.copies),
            selectinload(Artifact.dependencies),
        )
    ).all()
    by_id = {a.id: a.alias for a in rows}
    return [
        ArtifactView(
            alias=a.alias,
            bytes=a.total_bytes or 0,
            policy=a.storage_policy.value,  # type: ignore[arg-type]
            copies={c.tier: c.state.value for c in a.copies},  # type: ignore[misc]
            deps=[by_id[d.requires_id] for d in a.dependencies if d.requires_id in by_id],
            loaded=a.alias in loaded,
            protected=a.protected,
            last_used=a.last_used,
        )
        for a in rows
    ]

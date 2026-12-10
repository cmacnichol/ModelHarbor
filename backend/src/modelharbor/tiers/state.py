"""Build policy-engine inputs from config and the catalog."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import Artifact, EngineProfile, Workload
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


def in_use_ids(session: Session, loaded_ids: set[int] | None = None) -> set[int]:
    """Artifacts in use: reported loaded, or pointed to by a workload or an active engine
    profile. Dependencies are added by the policy engine."""
    ids = set(loaded_ids or ())
    ids.update(session.scalars(select(Workload.artifact_id)))
    ids.update(
        i for i in session.scalars(
            select(EngineProfile.artifact_id).where(EngineProfile.active.is_(True))
        ) if i is not None
    )
    return ids


def artifact_views(session: Session, loaded_ids: set[int] | None = None) -> list[ArtifactView]:
    """`loaded_ids` are artifacts engines report as loaded (agents, phase 1)."""
    rows = session.scalars(
        select(Artifact).options(
            selectinload(Artifact.copies),
            selectinload(Artifact.dependencies),
        )
    ).all()
    labels = {a.id: a.label for a in rows}
    busy = in_use_ids(session, loaded_ids)
    return [
        ArtifactView(
            alias=a.label,
            bytes=a.total_bytes or 0,
            policy=a.storage_policy.value,  # type: ignore[arg-type]
            copies={c.tier: c.state.value for c in a.copies},  # type: ignore[misc]
            deps=[labels[d.requires_id] for d in a.dependencies if d.requires_id in labels],
            in_use=a.id in busy,
            protected=a.protected,
            superseded=a.superseded,
            last_used=a.last_used,
        )
        for a in rows
    ]

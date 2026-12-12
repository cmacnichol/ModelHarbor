"""Build policy-engine inputs from config and the catalog."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    EngineProfile,
    Tier,
    TierRole,
    Workload,
)
from modelharbor.config import GB
from modelharbor.tiers.policy import ArtifactView, TierSpec
from modelharbor.tiers.store import list_tiers

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def reported_space(session: Session, tier: Tier) -> tuple[int | None, int | None]:
    """Free and total bytes of a tier's filesystem as an agent last reported them: the
    tier's own agent first, then the agent seen most recently. (None, None) when none does;
    the local agent does not report space."""
    agents = sorted(session.scalars(select(Agent).where(Agent.revoked.is_(False))),
                    key=lambda a: (a.id != tier.agent_id, -(a.last_seen or EPOCH).timestamp()))
    for agent in agents:
        info = (agent.tiers or {}).get(tier.name) or {}
        if info.get("free") is not None:
            return int(info["free"]), (int(info["total"]) if info.get("total") else None)
    return None, None


def tier_specs(session: Session) -> list[TierSpec]:
    out = []
    for t in list_tiers(session):
        free, total = reported_space(session, t) if t.role == TierRole.archive else (None, None)
        out.append(TierSpec(
            name=t.name,
            level=t.level,
            budget_bytes=int(t.budget_gb * GB) if t.budget_gb is not None else None,
            high_water=t.high_water,
            low_water=t.low_water,
            role=t.role,  # type: ignore[arg-type]
            free_bytes=free,
            total_bytes=total,
        ))
    return out


def in_use_ids(session: Session, loaded_ids: set[int] | None = None) -> set[int]:
    """Artifacts in use: reported loaded, or pointed to by a workload or an active engine
    profile. Dependencies are added by the policy engine."""
    from modelharbor.tiers.engines import loaded_ids as reported_loaded

    ids = set(loaded_ids or ())
    ids.update(reported_loaded(session))  # engines' reports (docs/host-agent.md, step 10)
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
            selectinload(Artifact.copies).selectinload(Copy.tier),
            selectinload(Artifact.dependencies),
            selectinload(Artifact.assigned_tier),
        # The worker keeps one session across jobs: read copies as they are now, not as
        # this session first loaded them.
        ).execution_options(populate_existing=True)
    ).all()
    labels = {a.id: a.label for a in rows}
    busy = in_use_ids(session, loaded_ids)
    return [
        ArtifactView(
            alias=a.label,
            bytes=a.total_bytes or 0,
            policy=a.storage_policy.value,  # type: ignore[arg-type]
            home=a.assigned_tier.name if a.assigned_tier else None,
            copies={c.tier.name: c.state.value for c in a.copies},  # type: ignore[misc]
            deps=[labels[d.requires_id] for d in a.dependencies if d.requires_id in labels],
            in_use=a.id in busy,
            protected=a.protected,
            superseded=a.superseded,
            last_used=a.last_used,
            hot_since=next(
                (c.verified_at for c in a.copies if c.tier.role == TierRole.serving), None
            ),
            local=a.source == "local",
            archive_approved=bool(a.archive_approved),
        )
        for a in rows
    ]

"""Build policy-engine inputs from config and the catalog."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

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


@dataclass(frozen=True)
class InUse:
    """One reason an artifact is in use (CONTEXT.md, "In use")."""

    kind: Literal["loaded", "profile", "workload", "dependency"]
    name: str  # the engine, "engine/profile", the workload, or the artifact that needs it


def in_use_reasons(session: Session,
                   loaded_ids: set[int] | None = None) -> dict[int, list[InUse]]:
    """Why each artifact is in use, directly: reported loaded, or pointed to by a workload
    or an active engine profile. The in-use guard reads the same rows (in_use_ids);
    dependencies are added by dependency_reasons and, for the guard, the policy engine."""
    from modelharbor.catalog.models import EngineState

    out: dict[int, list[InUse]] = {}

    def add(artifact_id: int | None, reason: InUse) -> None:
        if artifact_id is not None and reason not in out.setdefault(artifact_id, []):
            out[artifact_id].append(reason)

    for i in loaded_ids or ():
        add(i, InUse("loaded", "an engine"))
    # Engines' reports (docs/host-agent.md, step 10), by any agent, quiet ones included.
    for row in session.scalars(select(EngineState).where(EngineState.loaded.is_(True))):
        add(row.artifact_id, InUse("loaded", row.engine))
    for w in session.scalars(select(Workload)):
        add(w.artifact_id, InUse("workload", w.name))
    for p in session.scalars(select(EngineProfile).where(EngineProfile.active.is_(True))):
        add(p.artifact_id, InUse("profile", f"{p.engine}/{p.name}"))
    return out


def in_use_ids(session: Session, loaded_ids: set[int] | None = None) -> set[int]:
    """Artifacts in use: reported loaded, or pointed to by a workload or an active engine
    profile. Dependencies are added by the policy engine."""
    return set(in_use_reasons(session, loaded_ids))


def with_dependencies(session: Session,
                      direct: dict[int, list[InUse]]) -> dict[int, list[InUse]]:
    """`direct` plus, for everything an in-use artifact needs (transitively), a dependency
    reason naming the artifact that needs it: the closure the policy engine's in-use guard
    takes (Planner._in_use_closure)."""
    from modelharbor.catalog.models import Dependency

    needs: dict[int, list[int]] = {}
    for d in session.scalars(select(Dependency)):
        needs.setdefault(d.artifact_id, []).append(d.requires_id)
    labels = {a.id: a.label for a in session.scalars(select(Artifact))}
    out = {k: list(v) for k, v in direct.items()}
    seen: set[int] = set()
    stack = list(direct)
    while stack:
        user = stack.pop()
        if user in seen:
            continue
        seen.add(user)
        for dep in needs.get(user, []):
            reason = InUse("dependency", labels.get(user, "?"))
            if reason not in out.setdefault(dep, []):
                out[dep].append(reason)
            stack.append(dep)
    return out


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
            removed=a.removed,
        )
        for a in rows
    ]

"""Whether anything watches the engines on the serving tier: one rule, read by the Engines
page, the catalog, the removal preview and, through them, MCP (issue 309;
docs/host-agent.md, "Unwatched serving tier").

It only words what is not known. No guard, proposal or job reads it."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import Agent, Tier, TierRole
from modelharbor.config import Settings
from modelharbor.tiers import access, engines

LOCAL = "local"   # the local agent, as the Engines page names its host


@dataclass(frozen=True)
class Unwatched:
    tier: str
    hosts: list[str]   # the agents that work on the tier and list no engine; may be empty
    reason: str        # a clause, without a full stop


def _works_on(agent: Agent, tier: Tier) -> bool:
    """It is the tier's chosen agent, or maps the tier and may write it. A read-only mapping
    is how another host copies out of the tier: its engines are not this tier's."""
    return tier.agent_id == agent.id or (
        tier.name in (agent.tiers or {}) and access.read_only(tier, agent) is None)


def _has_front_door(listed: object) -> bool:
    return any(isinstance(e, dict) and e.get("type") == engines.FRONT_DOOR
               for e in listed or ())


def _reason(tier: str, hosts: list[str]) -> str:
    names = ["the local agent" if h == LOCAL else h for h in hosts]
    if not names:
        why = "no agent works on it"
    elif len(names) == 1:
        why = f"{names[0]} lists no engine"
    else:
        why = f"{', '.join(names[:-1])} and {names[-1]} list no engine"
    return (f"nothing watches the engines on the serving tier {tier}: {why}, and no agent "
            "lists a front door")


def serving_tier(session: Session, cfg: Settings) -> Unwatched | None:
    """None when there is no serving tier, or when it is watched: an agent that works on it
    lists an engine of any type, or any agent at all lists a front door. The local agent
    works on it where Local agent is ticked. A revoked or refused agent never counts. That an
    engine is listed is enough: whether it answers is the Engines page's own status."""
    tier = session.scalars(select(Tier).where(Tier.role == TierRole.serving)).first()
    if tier is None:
        return None
    local = [e.model_dump() for e in cfg.engines]
    if _has_front_door(local) or (tier.local_agent and local):
        return None
    hosts = [LOCAL] if tier.local_agent else []
    for agent in session.scalars(select(Agent).order_by(Agent.name)):
        if agent.revoked or agent.refused:
            continue
        if _has_front_door(agent.engines):
            return None
        if _works_on(agent, tier):
            if engines.listed(agent.engines):
                return None
            hosts.append(agent.name)
    return Unwatched(tier=tier.name, hosts=hosts, reason=_reason(tier.name, hosts))

"""Who may write a tier: one rule for the routing (tiers.dispatch) and for the copy routes the
policy engine is given (tiers.state.no_copy_routes), so the two never disagree (issue 32;
docs/host-agent.md, "Each tier chooses its agent").

An agent has a tier read-only when its own agent.yml says `read_only: true` for it, or when
the user set the pair read-only in the tier's settings on the Tiers page. The effective
access is the narrower of the two: the setting can take writing away, never give it."""

from __future__ import annotations

from modelharbor.catalog.models import Agent, Tier

AGENT_YML = "agent.yml"
TIERS_PAGE = "set on the Tiers page"


def why_read_only(info: dict | None, set_here: bool) -> str | None:
    """Why an agent whose last report of a tier is `info` may not write it: its agent.yml
    (AGENT_YML) or the user's setting (TIERS_PAGE), or None."""
    if (info or {}).get("read_only"):
        return AGENT_YML
    return TIERS_PAGE if set_here else None


def set_read_only(tier: Tier, agent: Agent | None) -> bool:
    """The user set this tier read-only for `agent` (None: the local agent)."""
    if agent is None:
        return bool(tier.local_read_only)
    return any(r.agent_id == agent.id for r in tier.read_only_rows)


def read_only(tier: Tier, agent: Agent | None) -> str | None:
    """Why `agent` (None: the local agent) may not write `tier`, or None. Says nothing about
    whether it reaches or may read the tier."""
    info = None if agent is None else (agent.tiers or {}).get(tier.name)
    return why_read_only(info, set_read_only(tier, agent))


def configured_writer(tier: Tier, agent: Agent | None) -> bool:
    """By configuration, not the moment: `agent` (None: the local agent) is one that writes
    `tier` once it is connected and its checks pass. The local agent where the tier has it
    ticked; a host agent that is not revoked and maps the tier, or has not said hello yet
    (given the benefit of the doubt); in each case unless it has the tier read-only."""
    if agent is None:
        return bool(tier.local_agent) and read_only(tier, None) is None
    if agent.revoked:
        return False
    if agent.last_hello is not None and tier.name not in (agent.tiers or {}):
        return False
    return read_only(tier, agent) is None

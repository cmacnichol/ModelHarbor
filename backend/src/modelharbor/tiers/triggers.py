"""Trigger sources (docs/tiering.md, Triggers).

Phase 0 defines the types and the watermark check. The scheduler (phase 4) and
agent watermark reports (phase 3) call `evaluate` with these triggers.
"""

from __future__ import annotations

from modelharbor.tiers.policy import TierSpec, Trigger


def manual(op: str | None = None, aliases: list[str] | None = None,
           tier: str | None = None) -> Trigger:
    if op not in (None, "promote", "demote"):
        raise ValueError("op must be promote, demote or omitted")
    return Trigger("manual", tuple(aliases or ()), op, tier)  # type: ignore[arg-type]


def demand(aliases: list[str]) -> Trigger:
    return Trigger("demand", tuple(aliases))


def schedule() -> Trigger:
    return Trigger("schedule")


def over_high_water(tiers: list[TierSpec], usage: dict[str, int]) -> list[str]:
    """Tiers whose reported usage is above the high-water mark → fire a watermark trigger."""
    return [
        t.name for t in tiers
        if t.budget_bytes is not None and usage.get(t.name, 0) > t.budget_bytes * t.high_water
    ]

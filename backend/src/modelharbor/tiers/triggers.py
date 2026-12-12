"""Trigger constructors and a high-water check (docs/tiering.md, "Rules").

There is no scheduler: the worker pass evaluates the rules on every pass with an
`automation` trigger (tiers.jobs), and the evaluate endpoint builds its trigger from the
request. Nothing calls these helpers yet; agents' free-space reports may use the
high-water check.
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

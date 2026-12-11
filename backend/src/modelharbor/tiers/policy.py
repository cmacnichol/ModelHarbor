"""Policy engine: catalog state + trigger -> proposal. Pure; no I/O.

Rules, guards and triggers are specified in docs/tiering.md. The engine only
proposes. Agents re-check guards when they execute an approved action.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Literal

Op = Literal["copy", "remove"]
TriggerKind = Literal["manual", "schedule", "watermark", "demand", "idle", "assignment",
                      "automation"]
# Rules the user switches on for the automation pass; the assignment rules always run in it.
AUTOMATION_RULES = ("demand", "idle", "pressure", "protected")
Policy = Literal["pinned", "cached", "nas-only", "archived"]
State = Literal["verified", "transferring", "partial", "missing"]

OCCUPYING: tuple[State, ...] = ("verified", "transferring", "partial")


@dataclass(frozen=True)
class TierSpec:
    name: str
    level: int  # 1 = hottest; higher is colder
    budget_bytes: int | None = None
    high_water: float = 0.90
    low_water: float = 0.80
    role: Literal["serving", "ready", "archive"] = "ready"


@dataclass
class ArtifactView:
    alias: str
    bytes: int
    policy: Policy = "cached"
    copies: dict[str, State] = field(default_factory=dict)  # tier -> state
    deps: list[str] = field(default_factory=list)
    # In use: reported loaded by an engine, or pointed to by an active engine profile or a
    # workload. The planner extends this to dependencies of in-use artifacts.
    in_use: bool = False
    protected: bool = False
    superseded: bool = False  # the alias has moved to a newer revision
    last_used: dt.datetime | None = None
    # When the serving-tier copy was verified. Idleness counts from the later of this and
    # last_used, so a fresh promotion is not demoted before it has had a chance to be used.
    hot_since: dt.datetime | None = None
    # The ready tier the user assigned, when policy is nas-only. Unset: any colder copy will do.
    home: str | None = None


@dataclass(frozen=True)
class Move:
    """An approved move request: get the artifact onto `tier`; when the tier is colder than
    where the artifact was, also remove its copies on hotter tiers once that copy verifies."""

    alias: str
    tier: str
    remove_hotter: bool = False
    asked_by: str = ""


@dataclass(frozen=True)
class Trigger:
    kind: TriggerKind
    aliases: tuple[str, ...] = ()  # demand and automation: artifacts wanted on the serving tier
    op: Literal["promote", "demote"] | None = None  # manual only
    tier: str | None = None  # manual demote target; defaults to the hottest tier
    # automation only
    rules: frozenset[str] = frozenset()  # which of AUTOMATION_RULES to evaluate
    moves: tuple[Move, ...] = ()         # approved move requests
    evict: bool = True                   # may a promotion remove other artifacts to fit?


@dataclass
class Action:
    op: Op
    alias: str
    tier: str
    bytes: int
    rule: str
    reason: str
    source_tier: str | None = None  # for copies
    # For a removal made only to fit a promotion: the alias being promoted to this tier.
    # Such a removal runs only once that promotion is approved.
    enables: str | None = None


@dataclass
class Blocked:
    op: Op
    alias: str
    tier: str
    rule: str
    reason: str


@dataclass
class Proposal:
    trigger: Trigger
    actions: list[Action] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    usage_before: dict[str, int] = field(default_factory=dict)
    usage_after: dict[str, int] = field(default_factory=dict)


class _Planner:
    def __init__(self, tiers: list[TierSpec], artifacts: list[ArtifactView], trigger: Trigger,
                 now: dt.datetime, idle_days: int):
        self.tiers = sorted(tiers, key=lambda t: t.level)
        self.tier = {t.name: t for t in self.tiers}
        serving = [t.name for t in self.tiers if t.role == "serving"]
        if len(serving) != 1:
            raise ValueError("exactly one serving tier is required")
        self.hot = serving[0]
        # Explicit: with no archive tier, nothing is retired and no tier is treated as one.
        self.archive = next((t.name for t in self.tiers if t.role == "archive"), None)
        self.arts = {a.alias: a for a in artifacts}
        self.now = now
        self.idle = dt.timedelta(days=idle_days)
        self.p = Proposal(trigger=trigger)
        # Planned state: tier -> set of aliases present (occupying space) after actions.
        self.present: dict[str, set[str]] = {t.name: set() for t in self.tiers}
        for a in artifacts:
            for tier, state in a.copies.items():
                if tier in self.present and state in OCCUPYING:
                    self.present[tier].add(a.alias)
        self.adding: set[tuple[str, str]] = set()  # (alias, tier) copies planned this run
        # An assignment approves moving that artifact only, so it never evicts others.
        self.may_evict = trigger.kind != "assignment" and trigger.evict
        self.in_use = self._in_use_closure()
        self.p.usage_before = self._usage_all()

    def _in_use_closure(self) -> set[str]:
        """In-use artifacts plus everything they depend on, transitively."""
        seen: set[str] = set()
        stack = [a.alias for a in self.arts.values() if a.in_use]
        while stack:
            alias = stack.pop()
            if alias in seen or alias not in self.arts:
                continue
            seen.add(alias)
            stack.extend(self.arts[alias].deps)
        return seen

    # ------------------------------------------------------------ helpers
    def _usage(self, tier: str) -> int:
        return sum(self.arts[a].bytes for a in self.present[tier] if a in self.arts)

    def _usage_all(self) -> dict[str, int]:
        return {t.name: self._usage(t.name) for t in self.tiers}

    def _limit(self, tier: str, water: str) -> int | None:
        spec = self.tier[tier]
        if spec.budget_bytes is None:
            return None
        return int(spec.budget_bytes * getattr(spec, water))

    def _state(self, alias: str, tier: str) -> State | None:
        return self.arts[alias].copies.get(tier)

    def _verified_colder(self, alias: str, tier: str) -> list[str]:
        level = self.tier[tier].level
        return [
            t.name for t in self.tiers
            if t.level > level and self._state(alias, t.name) == "verified"
            and alias in self.present[t.name]
        ]

    @staticmethod
    def _last_active(a: ArtifactView) -> dt.datetime | None:
        """The later of last use and arrival on the serving tier."""
        times = [t for t in (a.last_used, a.hot_since) if t is not None]
        return max(times) if times else None

    def _transferring(self, alias: str) -> bool:
        return any(s == "transferring" for s in self.arts[alias].copies.values())

    def _dependents_staying(self, alias: str, tier: str) -> list[str]:
        return sorted(
            a.alias for a in self.arts.values()
            if alias in a.deps and a.alias in self.present[tier]
        )

    def _block(self, op: Op, alias: str, tier: str, rule: str, reason: str) -> None:
        if not any(b.op == op and b.alias == alias and b.tier == tier for b in self.p.blocked):
            self.p.blocked.append(Blocked(op, alias, tier, rule, reason))

    # ------------------------------------------------------------ guards
    def removal_guard(self, alias: str, tier: str) -> str | None:
        a = self.arts[alias]
        if self._transferring(alias):
            return "a copy is transferring"
        if tier == self.hot and alias in self.in_use:
            return "in use" if a.in_use else "in use as a dependency"
        if tier == self.hot and a.policy == "pinned" and not a.superseded:
            return "pinned"
        if tier == self.archive and a.protected:
            return "protected: keeps its archive copy"
        if not self._verified_colder(alias, tier):
            return "no other verified copy on a colder tier"
        deps = self._dependents_staying(alias, tier)
        if deps:
            return f"required by {', '.join(deps)} on {tier}"
        return None

    # ------------------------------------------------------------ operations
    def remove(self, alias: str, tier: str, rule: str, reason: str,
               enables: str | None = None) -> bool:
        if alias not in self.present[tier]:
            return False
        why = self.removal_guard(alias, tier)
        if why:
            self._block("remove", alias, tier, rule, why)
            return False
        self.present[tier].discard(alias)
        self.p.actions.append(Action("remove", alias, tier, self.arts[alias].bytes, rule, reason,
                                     enables=enables))
        return True

    def _evictable(self, tier: str, keep: set[str]) -> list[str]:
        """Cached artifacts on a tier that could be removed, least-recently-used first."""
        cands = [
            self.arts[a] for a in self.present[tier]
            if a not in keep and (self.arts[a].policy == "cached" or self.arts[a].superseded)
            and (a, tier) not in self.adding and self.removal_guard(a, tier) is None
        ]
        floor = dt.datetime.min.replace(tzinfo=dt.UTC)
        cands.sort(key=lambda a: self._last_active(a) or floor)
        return [a.alias for a in cands]

    def make_room(self, tier: str, target: int, keep: set[str], rule: str,
                  enables: str | None = None) -> bool:
        """Remove LRU cached copies until usage <= target. All-or-nothing. `enables` names
        the promotion this makes room for, if that is the only reason."""
        usage = self._usage(tier)
        if usage <= target:
            return True
        chosen, freed = [], 0
        for alias in self._evictable(tier, keep):
            if usage - freed <= target:
                break
            chosen.append(alias)
            freed += self.arts[alias].bytes
        if usage - freed > target:
            return False
        for alias in chosen:
            why = f"make room on {tier} for {enables}" if enables else f"free space on {tier}"
            self.remove(alias, tier, rule, why, enables)
        return True

    def promote(self, alias: str, tier: str, rule: str, reason: str,
                _seen: set[str] | None = None) -> bool:
        seen = _seen if _seen is not None else set()
        if alias in seen:
            return True
        seen.add(alias)
        if alias not in self.arts:
            self.p.warnings.append(f"{alias}: not in the catalog")
            return False
        a = self.arts[alias]
        if a.superseded:
            self._block("copy", alias, tier, rule, "superseded by a newer revision")
            return False
        # Dependencies travel first.
        for dep in a.deps:
            if not self.promote(dep, tier, rule, f"dependency of {alias}", seen):
                self._block("copy", alias, tier, rule, f"dependency {dep} cannot be promoted")
                return False
        state = self._state(alias, tier)
        if alias in self.present[tier] and state in ("verified", "transferring"):
            return True
        if (alias, tier) in self.adding:
            return True
        if self._transferring(alias):
            self._block("copy", alias, tier, rule, "a copy is transferring")
            return False
        sources = self._verified_colder(alias, tier)
        if not sources:
            self._block("copy", alias, tier, rule, "no verified source copy on a colder tier")
            return False
        high = self._limit(tier, "high_water")
        if high is not None:
            keep = {alias, *a.deps} | {x for x, t in self.adding if t == tier}
            if self.may_evict:
                # Relief the tier needs anyway is plain pressure and does not wait for this
                # promotion; only the further removals are made for it.
                self.make_room(tier, high, keep, "pressure")
                fits = self.make_room(tier, high - a.bytes, keep, "pressure", enables=alias)
            else:
                fits = self._usage(tier) + a.bytes <= high
            if not fits:
                self._block("copy", alias, tier, rule,
                            f"not enough room on {tier} below the high-water mark")
                return False
        self.present[tier].add(alias)
        self.adding.add((alias, tier))
        self.p.actions.append(
            Action("copy", alias, tier, a.bytes, rule, reason, source_tier=sources[0])
        )
        return True

    # ------------------------------------------------------------ rules
    def rule_pinned(self) -> None:
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if (a.policy == "pinned" and not a.superseded
                    and self._state(a.alias, self.hot) != "verified"):
                self.promote(a.alias, self.hot, "pinned", "pinned artifact not on the hot tier")

    def rule_demand(self, aliases: tuple[str, ...]) -> None:
        for alias in aliases:
            a = self.arts.get(alias)
            if a is None:
                self.p.warnings.append(f"{alias}: not in the catalog")
            elif a.policy == "nas-only":
                self._block("copy", alias, self.hot, "demand", "policy is nas-only")
            elif a.policy == "archived" and self.p.trigger.kind != "manual":
                self._block("copy", alias, self.hot, "demand",
                            "archived; promote with a manual trigger")
            else:
                self.promote(alias, self.hot, "demand", "requested")

    def _assigned_tier(self, a: ArtifactView) -> str | None:
        """The tier an artifact assigned colder than the serving tier is to live on, when
        that tier exists."""
        if a.policy == "nas-only":
            return a.home if a.home in self.tier else None
        return self.archive if a.policy == "archived" else None

    def rule_policy_mismatch(self) -> None:
        """An artifact assigned colder than the serving tier loses its serving copy, but
        only once the copy on its assigned tier is verified: until then the serving copy
        stays (and may be the source of that copy)."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.policy not in ("nas-only", "archived") or a.alias not in self.present[self.hot]:
                continue
            target = self._assigned_tier(a)
            if target is not None and self._state(a.alias, target) != "verified":
                continue
            self.remove(a.alias, self.hot, "policy", f"policy is {a.policy}")

    def rule_idle(self) -> None:
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            idle_eligible = a.policy == "cached" or a.superseded
            if not idle_eligible or a.alias not in self.present[self.hot]:
                continue
            if (a.alias, self.hot) in self.adding:
                continue
            since = self._last_active(a)
            if since is None:
                self.remove(a.alias, self.hot, "idle", "never used")
            elif self.now - since >= self.idle:
                days = (self.now - since).days
                why = (f"unused for {days} days" if a.last_used is not None
                       else f"never used; on {self.hot} for {days} days")
                self.remove(a.alias, self.hot, "idle", why)

    def rule_home(self) -> None:
        """An artifact assigned to a ready tier gets a verified copy there; once it has one,
        its copies on hotter tiers go. Colder copies stay."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.policy != "nas-only" or a.home not in self.tier or a.superseded:
                continue
            state = self._state(a.alias, a.home)
            if state in (None, "missing"):
                self._copy_to(a, a.home, "assigned", f"assigned to {a.home}")
            elif state == "verified":
                level = self.tier[a.home].level
                for t in self.tiers:
                    if t.level < level and a.alias in self.present[t.name]:
                        self.remove(a.alias, t.name, "assigned", f"assigned to {a.home}")

    def rule_requests(self, moves: tuple[Move, ...]) -> None:
        """Approved move requests. Same shape as an assignment, for one move: copy to the
        tier; a move to a colder tier then removes the hotter copies. Guards apply."""
        for m in moves:
            a = self.arts.get(m.alias)
            if a is None or m.tier not in self.tier:
                self.p.warnings.append(f"move request for {m.alias}: artifact or tier is gone")
                continue
            why = f"move requested by {m.asked_by}" if m.asked_by else "move requested"
            if self._state(m.alias, m.tier) != "verified":
                if m.tier == self.hot:
                    self.promote(m.alias, m.tier, "request", why)
                else:
                    self._copy_to(a, m.tier, "request", why)
            elif m.remove_hotter:
                level = self.tier[m.tier].level
                for t in self.tiers:
                    if t.level < level and m.alias in self.present[t.name]:
                        self.remove(m.alias, t.name, "request", why)

    def rule_pressure(self) -> None:
        for t in self.tiers:
            high, low = self._limit(t.name, "high_water"), self._limit(t.name, "low_water")
            if high is None or low is None or self._usage(t.name) <= high:
                continue
            if t.name != self.hot:
                self.p.warnings.append(f"{t.name} is above its high-water mark; "
                                       "no automatic rule demotes from this tier")
                continue
            if not self.make_room(t.name, low, set(), "pressure"):
                # Free what we can, LRU first, then report.
                for alias in self._evictable(t.name, set()):
                    if self._usage(t.name) <= low:
                        break
                    self.remove(alias, t.name, "pressure", f"free space on {t.name}")
                self.p.warnings.append(f"{t.name} stays above its low-water mark")

    def _no_archive(self, what: str, wanted: bool) -> bool:
        if self.archive is None and wanted:
            self.p.warnings.append(f"no archive tier: {what}")
        return self.archive is None

    def rule_archive(self) -> None:
        if self._no_archive("archived artifacts stay where they are",
                            any(a.policy == "archived" for a in self.arts.values())):
            return
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.policy != "archived":
                continue
            state = self._state(a.alias, self.archive)
            if state is None or state == "missing":
                self._copy_to_archive(a, "archive", "archive policy")
            elif state == "verified":
                # Archive copy confirmed: warmer copies can go (guards still apply).
                for t in self.tiers:
                    if t.name != self.archive and a.alias in self.present[t.name]:
                        self.remove(a.alias, t.name, "archive", "archive copy verified")

    def _copy_to_archive(self, a: ArtifactView, rule: str, reason: str) -> None:
        self._copy_to(a, self.archive, rule, reason)

    def _copy_to(self, a: ArtifactView, tier: str, rule: str, reason: str) -> None:
        """Copy to a ready or archive tier from the nearest verified copy, in either direction."""
        if (a.alias, tier) in self.adding:
            return
        if self._transferring(a.alias):
            self._block("copy", a.alias, tier, rule, "a copy is transferring")
            return
        level = self.tier[tier].level
        src = sorted(
            (t for t in self.tiers
             # Never a copy this proposal removes: the removal may run first.
             if t.name != tier and self._state(a.alias, t.name) == "verified"
             and a.alias in self.present[t.name]),
            key=lambda t: abs(t.level - level),
        )
        if not src:
            self._block("copy", a.alias, tier, rule, "no verified source")
            return
        high = self._limit(tier, "high_water")
        if high is not None and self._usage(tier) + a.bytes > high:
            self._block("copy", a.alias, tier, rule,
                        f"not enough room on {tier} below the high-water mark")
            return
        self.present[tier].add(a.alias)
        self.adding.add((a.alias, tier))
        self.p.actions.append(Action("copy", a.alias, tier, a.bytes, rule, reason,
                                     source_tier=src[0].name))

    def rule_protected(self) -> None:
        """A protected artifact always keeps a verified archive copy."""
        if self._no_archive("protected artifacts have no archive copy",
                            any(a.protected for a in self.arts.values())):
            return
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.protected and self._state(a.alias, self.archive) in (None, "missing"):
                self._copy_to_archive(a, "protected", "protected artifacts keep an archive copy")

    # ------------------------------------------------------------ manual
    def manual(self, trig: Trigger) -> None:
        tier = trig.tier or self.hot
        for alias in trig.aliases:
            if alias not in self.arts:
                self.p.warnings.append(f"{alias}: not in the catalog")
            elif trig.op == "promote":
                self.promote(alias, tier, "manual", "requested")
            elif trig.op == "demote":
                if alias not in self.present[tier]:
                    self.p.warnings.append(f"{alias}: no copy on {tier}")
                else:
                    self.remove(alias, tier, "manual", "requested")


def evaluate(
    tiers: list[TierSpec],
    artifacts: list[ArtifactView],
    trigger: Trigger,
    now: dt.datetime | None = None,
    idle_days: int = 14,
) -> Proposal:
    """Return the proposal for one trigger. See docs/tiering.md for rule order."""
    if not tiers:
        raise ValueError("at least one tier is required")
    pl = _Planner(tiers, artifacts, trigger, now or dt.datetime.now(dt.UTC), idle_days)
    k = trigger.kind
    if k == "manual" and trigger.aliases:
        pl.manual(trigger)
    elif k == "demand":
        pl.rule_demand(trigger.aliases)
    elif k == "watermark":
        pass  # pressure only, below
    elif k == "idle":
        pl.rule_idle()
    elif k == "assignment":
        # Only what the user's tier assignments ask for; these run without further approval.
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_archive()
    elif k == "automation":
        # What runs in the background: the assignments, approved move requests, and the
        # rules the user switched on. Who may run unattended is decided by the caller.
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_archive()
        pl.rule_requests(trigger.moves)
        if "demand" in trigger.rules:
            pl.rule_demand(trigger.aliases)
        if "idle" in trigger.rules:
            pl.rule_idle()
        if "protected" in trigger.rules:
            pl.rule_protected()
    else:  # schedule, or manual without aliases: full evaluation
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_idle()
        pl.rule_archive()
        pl.rule_protected()
    if k != "assignment" and (k != "automation" or "pressure" in trigger.rules):
        pl.rule_pressure()
    pl.p.usage_after = pl._usage_all()
    return pl.p

"""Policy engine: catalog state + trigger -> proposal. Pure; no I/O.

Rules, guards and triggers are specified in docs/tiering.md. The engine only
proposes. Agents re-check guards when they execute an approved action.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from typing import Literal

# "download" only as rule `redownload`'s proposal, in place of a copy no agent can make.
# "trim" removes the files a copy has beyond its lock (`ArtifactView.extras`); the copy stays.
# "repair" adds the files of its lock a copy lacks (`ArtifactView.lacks`); the rest of it stays.
Op = Literal["copy", "remove", "download", "trim", "repair"]
TriggerKind = Literal["manual", "schedule", "watermark", "demand", "idle", "assignment",
                      "automation"]
# Rules the user switches on for the automation pass; the assignment rules always run in it.
AUTOMATION_RULES = ("demand", "idle", "pressure", "archive")
Policy = Literal["pinned", "cached", "nas-only", "archived"]
State = Literal["verified", "transferring", "partial", "missing"]

OCCUPYING: tuple[State, ...] = ("verified", "transferring", "partial")
# The rule that removes the copies of an artifact the user removed from the library.
REMOVE_MODEL = "remove-model"
REMOVED = "removed from the library"
# Downloading an artifact's locked commit from its source to a colder tier, in place of a
# copy that no configured agent can make (issue 33). Only ever proposed: nothing but the
# user approves it, whatever approved the action it replaces (docs/tiering.md, "Copy routing").
REDOWNLOAD = "redownload"
# The transferring guard's reason. Another transfer of the artifact is open, so it clears
# when that one ends: the move state reads it as a wait, not a block.
TRANSFERRING = "a copy is transferring"
# Rule 11: download the newer commit an update check found (decided outside this engine: it
# reads the source). Rule 12: copy an approved update to every tier that holds a verified
# copy of an older revision of its alias, replacing it in place (docs/tiering.md, "Updates").
UPDATE = "update"
UPDATE_COPY = "update-copy"
# Rule 13: remove the projector files the user gave up when choosing one for an artifact
# locked with several (docs/tiering.md, "Choosing one projector").
PROJECTOR = "projector"
# Rule 14: add the files missing from an entry at its own commit to every copy that lacks them
# (docs/tiering.md, "Files missing at the same commit").
UPDATE_FILES = "update-files"


@dataclass(frozen=True)
class TierSpec:
    name: str
    level: int  # 1 = hottest; higher is colder
    budget_bytes: int | None = None
    high_water: float = 0.90
    low_water: float = 0.80
    role: Literal["serving", "ready", "archive"] = "ready"
    # Free and total bytes of the tier's filesystem as an agent last reported them; None
    # when no agent reports it. Read for the archive tier only (docs/tiering.md, "Archive
    # space").
    free_bytes: int | None = None
    total_bytes: int | None = None
    unknown_load: str | None = None  # reason to keep existing serving copies


def archive_room(spec: TierSpec, used: int, planned: int = 0) -> tuple[int, str] | None:
    """What the archive tier can still take, and what limits it ("budget" or "reported"):
    up to its budget (100%, not the high-water mark) and up to the free space an agent
    reports, less the `planned` bytes not yet on its disk. None when neither is known. Copies
    and downloads to the archive both use this (docs/tiering.md, "Archive space")."""
    rooms = []
    if spec.budget_bytes is not None:
        rooms.append((spec.budget_bytes - used, "budget"))
    if spec.free_bytes is not None:
        rooms.append((spec.free_bytes - planned, "reported"))
    return min(rooms) if rooms else None


def size_text(n: float) -> str:
    """A byte count for a reason: in GB, or in MB below 1 GB (issue 124)."""
    return f"{n / 1e9:.1f} GB" if abs(n) >= 1e9 else f"{n / 1e6:.1f} MB"


def archive_wait(tier: str, room: tuple[int, str], need: int) -> str:
    """Why something of `need` bytes waits for room on the archive tier."""
    left, limit = size_text(max(room[0], 0)), size_text(need)
    if room[1] == "budget":
        return (f"waiting: does not fit on {tier}, {left} left in its budget and "
                f"{limit} needed")
    return (f"waiting: does not fit on {tier}, an agent reports {left} free and "
            f"{limit} needed")


def past_high_water(spec: TierSpec, used: int) -> str | None:
    """Why a tier is past its high-water mark, by its budget or by the free space an agent
    reports, or None when it is not."""
    if spec.budget_bytes is not None and used > spec.budget_bytes * spec.high_water:
        return (f"{spec.name} is past its high-water mark: {used / 1e9:.1f} of "
                f"{spec.budget_bytes / 1e9:.1f} GB used")
    if spec.free_bytes is not None and spec.total_bytes:
        full = 1 - spec.free_bytes / spec.total_bytes
        if full > spec.high_water:
            return (f"{spec.name} is past its high-water mark: its disk is {full:.0%} full, "
                    "as an agent reports")
    return None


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
    held: bool = False
    # For a superseded revision: the current artifact of the same alias and repository, whose
    # files share its folders on every tier.
    replaced_by: str | None = None
    # For a superseded revision: the tiers whose copy was already verified when that newer
    # revision became current. One imported or made later is there on purpose.
    displaced: set[str] = field(default_factory=set)
    last_used: dt.datetime | None = None
    # When the serving-tier copy was verified. Idleness counts from the later of this and
    # last_used, so a fresh promotion is not demoted before it has had a chance to be used.
    hot_since: dt.datetime | None = None
    # The ready tier the user assigned, when policy is nas-only. Unset: any colder copy will do.
    home: str | None = None
    local: bool = False  # a local artifact: no source to download it from again
    # The user's Download click approved a copy to the archive tier once the download
    # verifies (docs/tiering.md, rule 9).
    archive_approved: bool = False
    # Removed from the library by the user (Remove model, issue 30; Artifact.removed_at).
    # Rule `remove-model` removes every copy of it, the archive copy included and the last
    # copy included; no other rule copies, promotes or removes it.
    removed: bool = False
    # The lock names a commit and every file's sha256, so a download from the source can be
    # checked against it file by file. Read only for a download in place of a copy.
    lock_complete: bool = True
    # The user approved this artifact's update (a click on Update or Download of another
    # commit, an approved update proposal, or the update rule set to automatic): rule 12
    # copies it to every tier in `older_on`.
    update_approved: bool = False
    # Tiers where a superseded revision of the same alias and repository has a verified copy
    # (the copies a copy of this artifact there replaces in place), or one that a copy of
    # this artifact stopped replacing part way: both are partial there (state.py).
    older_on: list[str] = field(default_factory=list)
    # An existing copy job can lose its last source. Keep evaluating its destination
    # without creating work for a model that has never had a verified copy.
    pending_copies: set[str] = field(default_factory=set)
    required_deps: list[str] | None = None  # unconditional dependencies, when known
    # Dependencies that come along when they can and hold nothing up (a voice file).
    optional_deps: set[str] = field(default_factory=set)
    dependency_in_use: bool = False
    # Tier -> bytes of the files its copy has that the lock no longer lists: the projectors
    # the user gave up, whose removal the choice approved (rule `projector`).
    extras: dict[str, int] = field(default_factory=dict)
    # Tier -> path -> size of the lock's files its copy does not have yet (rule
    # `update-files`). The copy counts as verified all the same.
    lacks: dict[str, dict[str, int]] = field(default_factory=dict)
    # Tier -> bytes of the files a copy of this artifact there keeps, because the older revision
    # it replaces in place has them unchanged (tiers/reuse.py). They take no further room.
    kept: dict[str, int] = field(default_factory=dict)
    # In use only because a front door has it loaded, and the user retired it or removed the
    # model: its serving copy may go, once the front door released it (tiers/release.py).
    releasable: bool = False


@dataclass(frozen=True)
class Move:
    """An approved move request: get the artifact onto `tier`; when the tier is colder than
    where the artifact was, also remove its copies on hotter tiers once that copy verifies."""

    alias: str
    tier: str
    remove_hotter: bool = False
    asked_by: str = ""
    members: tuple[str, ...] | None = None  # exact dependencies for a scoped serving move
    # MoveRequest.off_serving: set when the move takes the artifact off the serving tier, and
    # True once it has, from when only its dependencies are left to take off.
    off_serving: bool | None = None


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


class SourceWait(Blocked):
    """A copy still wanted but without an eligible source. Keep its approval."""


class DependencyWait(Blocked):
    """A copy to the serving tier that waits only for another open transfer of an artifact it
    needs, as the transferring guard does for one of its own. Keep its approval."""


def waits_for_transfer(b: Blocked) -> bool:
    """Whether an open transfer is all that blocks the action, so that nobody has to act."""
    return isinstance(b, DependencyWait) or b.reason == TRANSFERRING


@dataclass
class Proposal:
    trigger: Trigger
    actions: list[Action] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    usage_before: dict[str, int] = field(default_factory=dict)
    usage_after: dict[str, int] = field(default_factory=dict)


def leaving_dependencies(alias: str, arts: Mapping[str, ArtifactView], tiers: list[TierSpec],
                         moves: tuple[Move, ...]) -> list[str]:
    """The dependencies that leave the serving tier next, after `alias`, a model a one-time
    move takes off it (issue 329): those there with no assigned tier and with a verified copy
    on a ready tier, that nothing there needs, nor a model an approved request brings there.
    An artifact needs every dependency linked to it, a draft included, so none leaves before
    `alias`, and a dependency's own go after it. The guards are not read here: a dependency
    one of them holds is still to leave."""
    hot = next((t.name for t in tiers if t.role == "serving"), None)
    ready = [t.name for t in tiers if t.role == "ready"]
    there = {a.alias for a in arts.values() if a.copies.get(hot) in OCCUPYING}
    needed = {d for x in there | {m.alias for m in moves if m.tier == hot} if x in arts
              for d in arts[x].deps}
    of_it = [alias]
    for x in of_it:   # grows while it is read: the dependencies of dependencies too
        of_it += [d for d in dict.fromkeys(arts[x].deps if x in arts else ())
                  if d not in of_it]
    return [d for d in of_it[1:] if d in there and d not in needed
            and arts[d].policy == "cached"
            and any(arts[d].copies.get(t) == "verified" for t in ready)]


class _Planner:
    def __init__(self, tiers: list[TierSpec], artifacts: list[ArtifactView], trigger: Trigger,
                 now: dt.datetime, idle_days: int,
                 no_copy: Mapping[tuple[str, str], str] | None = None,
                 copy_routes: AbstractSet[tuple[str, str]] | None = None):
        # (source tier, destination tier) -> why no configured agent copies between them.
        self.no_copy = dict(no_copy or {})
        # (source tier, destination tier) pairs some configured agent copies between. None:
        # not given, and any pair `no_copy` does not list counts as one.
        self.copy_routes = None if copy_routes is None else frozenset(copy_routes)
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
        # Bytes of serving-tier promotions this evaluation wanted but could not fit. With an
        # archive tier, pressure counts them as if they were planned (rule 4).
        self.wanted_room = 0
        # The artifacts the demand rule wants on the serving tier and that fit there (with
        # their dependencies): no promotion, pressure or idleness takes them off it in the
        # same evaluation (rule 2, issue 158).
        self.hot_keep: set[str] = set()
        self.p.usage_before = self._usage_all()

    def _in_use_closure(self) -> set[str]:
        """In-use artifacts plus everything they depend on, transitively."""
        seen: set[str] = set()
        stack = [a.alias for a in self.arts.values() if a.in_use or a.dependency_in_use]
        while stack:
            alias = stack.pop()
            if alias in seen or alias not in self.arts:
                continue
            seen.add(alias)
            a = self.arts[alias]
            stack.extend(a.deps if a.required_deps is None else a.required_deps)
        return seen

    # ------------------------------------------------------------ helpers
    def _older_there(self, alias: str, tier: str) -> set[str]:
        """The older revisions of `alias` on `tier` with files a copy of it there keeps."""
        if not self.arts[alias].kept.get(tier):
            return set()
        return {x for x in self.present[tier]
                if x in self.arts and self.arts[x].replaced_by == alias}

    def _takes(self, alias: str, tier: str, among: AbstractSet[str] | None = None) -> int:
        """Bytes a copy of `alias` takes on `tier` beside what is there: all of it, but for
        the files it keeps of an older revision there. `among` limits what counts as there."""
        a = self.arts[alias]
        older = self._older_there(alias, tier)
        shared = older if among is None else older & among
        return max(0, a.bytes - a.kept[tier]) if shared else a.bytes

    def _update_keeps(self, alias: str, tier: str) -> bool:
        """An older revision whose files a copy of the newer one, there or on its way, keeps:
        taking it off to make room would make that copy need them again."""
        new = self.arts[alias].replaced_by
        return (new in self.arts and new in self.present[tier]
                and alias in self._older_there(new, tier))

    def _usage(self, tier: str) -> int:
        return sum(self._takes(a, tier) + self.arts[a].extras.get(tier, 0)
                   - sum(self.arts[a].lacks.get(tier, {}).values())
                   for a in self.present[tier] if a in self.arts)

    def _usage_all(self) -> dict[str, int]:
        return {t.name: self._usage(t.name) for t in self.tiers}

    def _limit(self, tier: str, water: str) -> int | None:
        spec = self.tier[tier]
        if spec.budget_bytes is None:
            return None
        return int(spec.budget_bytes * getattr(spec, water))

    def _state(self, alias: str, tier: str) -> State | None:
        return self.arts[alias].copies.get(tier)

    def _lacks_copy(self, alias: str, tier: str) -> bool:
        """No verified copy on `tier` and none on its way there. A `partial` one counts as
        lacking: only a new copy makes it whole (issue 331). That a failed copy is not
        repeated by itself is up to its job (jobs.reconcile), not to the rules."""
        return self._state(alias, tier) not in ("verified", "transferring")

    def _verified_colder(self, alias: str, tier: str) -> list[str]:
        level = self.tier[tier].level
        return [
            t.name for t in self.tiers
            if t.level > level and self._state(alias, t.name) == "verified"
            and alias in self.present[t.name]
        ]

    def _stands_for(self, alias: str, other: str, tier: str) -> bool:
        """The copy on `other` has every file the one on `tier` has."""
        lacks = self.arts[alias].lacks
        return not lacks.get(other, {}).keys() - lacks.get(tier, {}).keys()

    def _whole_first(self, alias: str, tiers: list[str]) -> list[str]:
        """`tiers` in the order given, those whose copy has every file of the lock first."""
        return sorted(tiers, key=lambda t: bool(self.arts[alias].lacks.get(t)))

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
            if alias in (a.deps if tier != self.hot or a.required_deps is None else a.required_deps)
            and a.alias in self.present[tier]
        )

    def _block(self, op: Op, alias: str, tier: str, rule: str, reason: str,
               *, kind: type[Blocked] = Blocked) -> None:
        if self._blocked(op, alias, tier) is None:
            self.p.blocked.append(kind(op, alias, tier, rule, reason))

    def _blocked(self, op: Op, alias: str, tier: str) -> Blocked | None:
        return next((b for b in self.p.blocked
                     if b.op == op and b.alias == alias and b.tier == tier), None)

    def _cannot_come(self, alias: str, tier: str) -> bool:
        """No transfer that is open now ends what keeps `alias` off `tier`."""
        a = self.arts.get(alias)
        if a is None or a.removed or a.superseded:
            return True
        return (self._lacks_copy(alias, tier) and not self._transferring(alias)
                and not self._verified_colder(alias, tier))

    # ------------------------------------------------------------ guards
    def _held(self, alias: str, tier: str) -> str | None:
        """Guards that keep a copy where it is, whatever other copies exist. Every removal
        but rule `remove-model` goes through here."""
        a = self.arts[alias]
        if tier == self.archive:
            # ADR 0004: no rule, assignment or request removes an archive copy; only
            # removing the model from the library does (rule_removed, which skips this).
            return "an archive copy is removed only with its model"
        if a.removed:
            return "removed from the library: its copies go by Remove model only"
        if self._transferring(alias):
            return TRANSFERRING
        if self.tier[tier].unknown_load:
            return self.tier[tier].unknown_load
        if tier == self.hot and alias in self.in_use and not a.releasable:
            return "in use" if a.in_use else "in use as a dependency"
        if tier == self.hot and a.policy == "pinned" and not a.superseded:
            return "pinned"
        return None

    def _required(self, alias: str, tier: str) -> str | None:
        deps = self._dependents_staying(alias, tier)
        return f"required by {', '.join(deps)} on {tier}" if deps else None

    def removal_guard(self, alias: str, tier: str) -> str | None:
        why = self._held(alias, tier)
        if why:
            return why
        colder = self._verified_colder(alias, tier)
        if not colder and self._leftover(alias, tier) is None:
            return "no other verified copy on a colder tier"
        if colder and not any(self._stands_for(alias, t, tier) for t in colder):
            return "every verified copy on a colder tier still lacks files this one has"
        return self._required(alias, tier)

    def _leftover(self, alias: str, tier: str) -> str | None:
        """The one exception to the last-copy guard outside Remove model (issue 353): a
        copy the newer revision displaced, of a superseded revision neither held nor protected,
        on a tier the newer one is never copied to (it is retired, or assigned to a colder
        ready tier), once the newer one's archive copy is verified. Returns the rule whose
        assignment approves the removal, or None. Elsewhere rule 12 replaces the older copy in
        place, so it stays until then."""
        a = self.arts[alias]
        if (not a.superseded or a.held or a.protected or a.replaced_by is None
                or tier not in a.displaced):
            return None
        new = self.arts.get(a.replaced_by)
        if (new is None or new.removed or self.archive is None
                or self._state(new.alias, self.archive) != "verified"):
            return None
        if (new.alias in self.present[tier] or (new.alias, tier) in self.adding
                or tier in new.pending_copies):
            return None   # a copy of the newer revision is there, or on its way
        if new.policy == "archived":
            return "retire"
        if (new.policy == "nas-only" and new.home in self.tier
                and self.tier[tier].level < self.tier[new.home].level):
            return "assigned"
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
            and not self._update_keeps(a, tier)
            and not (tier == self.hot and a in self.hot_keep)
            # With an archive tier, a current artifact leaves the serving tier only for a
            # verified copy on a ready tier: never to live on the archive alone.
            and (tier != self.hot or self.archive is None or self.arts[a].superseded
                 or self._ready_copy(self.arts[a]) is not None)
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

    def _required_by(self, alias: str) -> list[str]:
        """The dependencies `alias` is not promoted without."""
        a = self.arts[alias]
        return [d for d in a.deps if d not in a.optional_deps]

    def promote(self, alias: str, tier: str, rule: str, reason: str,
                _seen: set[str] | None = None,
                members: tuple[str, ...] | None = None,
                keep_loaded: frozenset[str] = frozenset()) -> bool:
        seen = _seen if _seen is not None else set()
        if not self._promote(alias, tier, rule, reason, seen, members, keep_loaded):
            return False
        # After the model, so that it takes no room from it, and whatever comes of it.
        if members is None and alias in self.arts:
            a = self.arts[alias]
            for dep in sorted(a.optional_deps - seen):
                self.promote(dep, tier, rule, f"dependency of {alias}", seen,
                             keep_loaded=keep_loaded | {alias, *a.deps})
        return True

    def _promote(self, alias: str, tier: str, rule: str, reason: str, seen: set[str],
                 members: tuple[str, ...] | None, keep_loaded: frozenset[str]) -> bool:
        if alias in seen:
            return True
        seen.add(alias)
        if alias not in self.arts:
            self.p.warnings.append(f"{alias}: not in the catalog")
            return False
        a = self.arts[alias]
        if a.removed:
            self._block("copy", alias, tier, rule, REMOVED)
            return False
        if a.superseded:
            self._block("copy", alias, tier, rule, "superseded by a newer revision")
            return False
        # Dependencies travel first. One with another open transfer is waited for, and nothing
        # more is planned meanwhile; what no transfer ends is said all the same.
        deps = self._required_by(alias) if members is None else members
        held = None
        for dep in deps:
            if held is not None and not self._cannot_come(dep, tier):
                continue
            if self.promote(dep, tier, rule, f"dependency of {alias}", seen,
                            () if members is not None else None, keep_loaded):
                continue
            why = self._blocked("copy", dep, tier)
            if why is None or not waits_for_transfer(why):
                self._block("copy", alias, tier, rule, f"dependency {dep} cannot be promoted")
                return False
            held = dep
        if held is not None and not self._cannot_come(alias, tier):
            self._block("copy", alias, tier, rule, f"waiting: another transfer of {held}, "
                        "which it needs, must end first", kind=DependencyWait)
            return False
        state = self._state(alias, tier)
        if alias in self.present[tier] and state in ("verified", "transferring"):
            return True
        if (alias, tier) in self.adding:
            return True
        if self._transferring(alias):
            self._block("copy", alias, tier, rule, TRANSFERRING)
            return False
        sources = self._verified_colder(alias, tier)
        if not sources:
            self._block("copy", alias, tier, rule, "no verified source copy on a colder tier",
                        kind=SourceWait)
            return False
        high = self._limit(tier, "high_water")
        if high is not None:
            # A partial copy there is counted already, and the new copy replaces its files.
            need = 0 if alias in self.present[tier] else a.bytes
            keep = {alias, *deps, *keep_loaded} | {x for x, t in self.adding if t == tier}
            if self.may_evict:
                # Relief the tier needs anyway is plain pressure and does not wait for this
                # promotion; only the further removals are made for it.
                self.make_room(tier, high, keep, "pressure")
                need = min(need, self._takes(alias, tier))
                fits = self.make_room(tier, high - need, keep | self._older_there(alias, tier),
                                      "pressure", enables=alias)
                if not fits and 0 < need < a.bytes:
                    # Not beside the older revision: in its place, with every file.
                    need = a.bytes
                    fits = self.make_room(tier, high - need, keep, "pressure", enables=alias)
            else:
                need = min(need, self._takes(alias, tier))
                fits = self._usage(tier) + need <= high
            if not fits:
                self._block("copy", alias, tier, rule,
                            f"not enough room on {tier} below the high-water mark; "
                            + self._no_room(tier, keep))
                if tier == self.hot:
                    self.wanted_room += need
                return False
        # The hottest verified colder copy an agent copies from to this tier: with several
        # ready tiers, the hottest one that holds a copy, unless no configured agent reads it
        # and writes `tier`, when the next one is used. With none, the hottest; the job waits
        # and says why (docs/tiering.md, "Several ready tiers").
        # One that still lacks files of the lock is used only when no other can be: the new
        # copy then lacks the same ones, until rule 14 adds them.
        routed = self._whole_first(alias, [s for s in sources if (s, tier) not in self.no_copy])
        self.present[tier].add(alias)
        self.adding.add((alias, tier))
        self.p.actions.append(
            Action("copy", alias, tier, a.bytes, rule, reason, source_tier=(routed or sources)[0])
        )
        return True

    def _kept(self, alias: str, tier: str) -> str | None:
        """Why a promotion may not push `alias` off `tier` to make room (`_evictable`'s
        conditions), or None when it may."""
        a = self.arts[alias]
        why = self.removal_guard(alias, tier)
        if why:
            return why
        if (alias, tier) in self.adding:
            return "being copied there in this evaluation"
        if tier == self.hot and alias in self.hot_keep:
            return "wanted there by the demand rule"
        if self._update_keeps(alias, tier):
            return "its update keeps files of it"
        if a.policy != "cached" and not a.superseded:
            return f"policy is {a.policy}"
        if tier == self.hot and self.archive is not None and not a.superseded \
                and self._ready_copy(a) is None:
            return "no verified copy on a ready tier"
        return None

    def _no_room(self, tier: str, keep: set[str]) -> str:
        """What keeps a promotion from making room on `tier`: the user's settings, or the
        copies there that may not be removed and why."""
        if not self.may_evict:
            if self.p.trigger.kind == "assignment":
                return "an assignment removes no other model to make room"
            return ("a promotion removes other models to make room only while the pressure "
                    "rule is automatic and its time window is open")
        held = [f"{x} ({why})" for x in sorted(self.present[tier] - keep)
                if (why := self._kept(x, tier)) is not None]
        if not held:
            return "it does not fit even with every removable model taken off"
        more = f" and {len(held) - 5} more" if len(held) > 5 else ""
        return "nothing more can be removed: " + ", ".join(held[:5]) + more

    # ------------------------------------------------------------ rules
    def rule_pinned(self) -> None:
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if (a.policy == "pinned" and not a.superseded
                    and self._state(a.alias, self.hot) != "verified"):
                self.promote(a.alias, self.hot, "pinned", "pinned artifact not on the hot tier")

    def rule_demand(self, aliases: tuple[str, ...]) -> None:
        wanted: list[str] = []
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
                wanted.append(alias)
        ranked = sorted(wanted, key=self._demand_rank)
        chosen = self._plan_serving(ranked)
        for i, alias in enumerate(ranked):
            if alias in chosen or not self._promotable(alias):
                # A promotion that cannot happen says why without making any room.
                self.promote(alias, self.hot, "demand", "requested")
            elif alias not in self.present[self.hot] or self._lacks_copy(alias, self.hot):
                # It waits, and nothing is taken off for it (no `wanted_room`): until it is
                # used again, or what is ahead of it leaves.
                ahead = [x for x in ranked[:i] if x in chosen]
                why = (f"beside the models used more recently: {', '.join(ahead)}" if ahead
                       else self._no_room(self.hot, set(self._with_deps(alias))))
                self._block("copy", alias, self.hot, "demand",
                            f"not enough room on {self.hot} below the high-water mark; {why}")

    def _demand_rank(self, alias: str) -> tuple[float, bool, str]:
        """The demand rule's order: most recently used first; at a tie, a copy already on
        the serving tier first, so equal use moves nothing."""
        a = self.arts[alias]
        used = -a.last_used.timestamp() if a.last_used is not None else math.inf
        return used, alias not in self.present[self.hot], alias

    def _with_deps(self, alias: str) -> list[str]:
        """An artifact and everything it is not promoted without, transitively."""
        out: list[str] = []
        stack = [alias]
        while stack:
            x = stack.pop()
            if x in out or x not in self.arts:
                continue
            out.append(x)
            stack.extend(self._required_by(x))
        return out

    def _promotable(self, alias: str) -> bool:
        """Whether a promotion of `alias` to the serving tier could be planned at all,
        room aside (`promote`'s other checks), for it and every dependency it brings."""
        for x in self._with_deps(alias):
            a = self.arts[x]
            if a.removed or a.superseded:
                return False
            if x in self.present[self.hot] and not self._lacks_copy(x, self.hot):
                continue
            if self._transferring(x) or not self._verified_colder(x, self.hot):
                return False
        # A dependency missing from the catalog makes `promote` refuse too.
        return all(d in self.arts for x in self._with_deps(alias) for d in self.arts[x].deps)

    def _stays_hot(self, alias: str) -> bool:
        """A copy on the serving tier that no rule takes off in this evaluation."""
        a = self.arts[alias]
        return ((alias, self.hot) in self.adding
                or (a.policy != "cached" and not a.superseded)
                or self._held(alias, self.hot) is not None
                or self._required(alias, self.hot) is not None)

    def _plan_serving(self, ranked: list[str]) -> set[str]:
        """Which of the artifacts the demand rule wants belong on the serving tier: in the
        demand order, each that fits below the high-water mark beside what stays there and
        the ones before it (issue 158). Those and their dependencies are kept there
        (`hot_keep`); the others are neither promoted nor made room for. With no budget, or
        while a promotion may not push other artifacts out, every one is tried as before."""
        high = self._limit(self.hot, "high_water")
        if high is None or not self.may_evict:
            return set(ranked)
        counted = {x for x in self.present[self.hot] if self._stays_hot(x)}
        used = sum(self._takes(x, self.hot, counted) for x in counted)
        chosen: set[str] = set()
        for alias in ranked:
            if not self._promotable(alias):
                continue
            need = [x for x in self._with_deps(alias) if x not in counted]
            size = sum(self._takes(x, self.hot, counted) for x in need)
            if used + size > high:
                continue
            counted.update(need)
            used += size
            chosen.add(alias)
            self.hot_keep.update(self._with_deps(alias))
        return chosen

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
            if (a.alias, self.hot) in self.adding or a.alias in self.hot_keep:
                continue   # being promoted, or wanted there by the demand rule
            if self._update_keeps(a.alias, self.hot):
                continue   # a copy of the newer revision replaces it in place
            since = self._last_active(a)
            if since is None:
                self.take_off(a.alias, "idle", "never used")
            elif self.now - since >= self.idle:
                days = (self.now - since).days
                why = (f"unused for {days} days" if a.last_used is not None
                       else f"never used; on {self.hot} for {days} days")
                self.take_off(a.alias, "idle", why)

    def rule_home(self) -> None:
        """An artifact assigned to a ready tier gets a verified copy there, also when a copy
        stopped part way left it `partial` (issue 350); once it has one, its copies on hotter
        tiers go. Colder copies stay."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.policy != "nas-only" or a.home not in self.tier or a.superseded:
                continue
            state = self._state(a.alias, a.home)
            if (state == "partial" and a.home not in a.pending_copies
                    and "verified" not in a.copies.values()):
                continue   # a download that failed: its own Retry finishes it, not a copy
            if self._lacks_copy(a.alias, a.home):
                self._copy_to(a, a.home, "assigned", f"assigned to {a.home}")
            elif state == "verified":
                level = self.tier[a.home].level
                for t in self.tiers:
                    if t.level < level and a.alias in self.present[t.name]:
                        self.remove(a.alias, t.name, "assigned", f"assigned to {a.home}")

    def rule_requests(self, moves: tuple[Move, ...]) -> None:
        """Approved move requests. Same shape as an assignment, for one move: copy to the
        tier; a move to a colder tier then removes the hotter copies, and after the serving
        copy those of the dependencies nothing else there needs. Guards apply."""
        for m in moves:
            a = self.arts.get(m.alias)
            if a is None or m.tier not in self.tier:
                self.p.warnings.append(f"move request for {m.alias}: artifact or tier is gone")
                continue
            why = f"move requested by {m.asked_by}" if m.asked_by else "move requested"
            if m.tier == self.hot:
                # Also when the artifact is there already: a dependency missing there is
                # promoted (promote brings dependencies first and stops at a present copy).
                keep = frozenset((m.alias, *m.members)) if m.members is not None else frozenset()
                self.hot_keep.update(keep)
                self.promote(m.alias, m.tier, "request", why, members=m.members, keep_loaded=keep)
            elif self._state(m.alias, m.tier) != "verified":
                self._copy_to(a, m.tier, "request", why)
            elif m.remove_hotter:
                level = self.tier[m.tier].level
                for t in self.tiers:
                    if m.off_serving and t.name == self.hot:
                        continue   # it took that copy off: one there now came back since
                    if t.level < level and m.alias in self.present[t.name]:
                        self.remove(m.alias, t.name, "request", why)
        for m in moves:
            if m.off_serving is None:
                continue
            for dep in leaving_dependencies(m.alias, self.arts, self.tiers, moves):
                self.remove(dep, self.hot, "request", f"dependency of {m.alias}, taken off "
                                                      f"{self.hot} with it")

    def rule_pressure(self) -> None:
        for t in self.tiers:
            high, low = self._limit(t.name, "high_water"), self._limit(t.name, "low_water")
            if t.name == self.archive:
                # Nothing is removed from the archive to make room: past its mark, it warns.
                why = past_high_water(t, self._usage(t.name))
                if why:
                    self.p.warnings.append(f"{why}; nothing is removed from the archive "
                                           "to make room")
                continue
            if high is None or low is None:
                continue
            if t.name == self.hot and self.archive is not None:
                self._take_off_pressure(high, low)
                continue
            if self._usage(t.name) <= high:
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

    def _take_off_pressure(self, high: int, low: int) -> None:
        """Rule 4 with an archive tier: when the serving tier would cross its high-water
        mark, counting the promotions this evaluation planned or wanted, take least recently
        used automatic artifacts off it until it would be below low water."""
        usage = self._usage(self.hot) + self.wanted_room
        if usage <= high:
            return
        cands = [
            self.arts[a] for a in self.present[self.hot]
            if (self.arts[a].policy == "cached" or self.arts[a].superseded)
            and (a, self.hot) not in self.adding and a not in self.hot_keep
            and not self._update_keeps(a, self.hot)
            and self._held(a, self.hot) is None and self._required(a, self.hot) is None
        ]
        floor = dt.datetime.min.replace(tzinfo=dt.UTC)
        cands.sort(key=lambda a: (self._last_active(a) or floor, a.alias))
        leaving = 0
        for a in cands:
            if usage - leaving <= low:
                break
            if self.take_off(a.alias, "pressure", f"free space on {self.hot}"):
                leaving += a.bytes
        if usage - leaving > low:
            self.p.warnings.append(f"{self.hot} stays above its low-water mark")

    def _ready_copy(self, a: ArtifactView) -> str | None:
        """A ready tier that holds a verified copy this proposal keeps, hottest first."""
        return next((t.name for t in self.tiers if t.role == "ready"
                     and self._state(a.alias, t.name) == "verified"
                     and a.alias in self.present[t.name]), None)

    def _fits(self, tier: str, a: ArtifactView) -> str | None:
        """Why a copy of `a` does not fit on `tier`, or None. The archive takes copies up to
        its budget and the free space an agent reports; any other tier, up to high water.
        A partial copy of `a` there is counted already, and the new copy replaces its files."""
        need = self._takes(a.alias, tier)
        used = self._usage(tier) - (need if a.alias in self.present[tier] else 0)
        if tier != self.archive:
            high = self._limit(tier, "high_water")
            if high is not None and used + need > high:
                return f"not enough room on {tier} below the high-water mark"
            return None
        planned = sum(self._takes(x, t) for x, t in self.adding if t == tier)
        room = archive_room(self.tier[tier], used, planned)
        if room is not None and need > room[0]:
            return archive_wait(tier, room, need)
        return None

    def take_off(self, alias: str, rule: str, reason: str) -> bool:
        """Take an automatic artifact off the serving tier (rules 3 and 4). With no archive
        tier, or for a superseded artifact, that is removing the serving copy. Otherwise:
        remove it when a ready tier holds a verified copy; else copy it first to the hottest
        ready tier with room that an agent copies to (else the hottest with room), and the
        serving copy goes on a later pass, once that copy is verified. With no room on a ready
        tier, it waits. True when it is leaving."""
        a = self.arts[alias]
        if self.archive is None or a.superseded or self._ready_copy(a) is not None:
            return self.remove(alias, self.hot, rule, reason)
        ready = [t.name for t in self.tiers if t.role == "ready"]
        if any((alias, t) in self.adding for t in ready):
            return True
        why = self._held(alias, self.hot) or self._required(alias, self.hot)
        if why:
            self._block("remove", alias, self.hot, rule, why)
            return False
        # The hottest ready tier with room that a configured agent copies to from a verified
        # copy; with none, the hottest with room, where the copy becomes a proposed download
        # (docs/tiering.md, "Several ready tiers"; issue 90).
        rooms = [t for t in ready if self._fits(t, a) is None]
        land = next((t for t in rooms if self._routed(alias, t)), rooms[0] if rooms else None)
        if land is None:
            self._block("remove", alias, self.hot, rule,
                        f"waiting: no room on a ready tier to take it off {self.hot}" if ready
                        else f"waiting: no ready tier to take it off {self.hot} to")
            return False
        self._copy_to(a, land, rule, f"to take it off {self.hot}: {reason}")
        return (alias, land) in self.adding

    def _routed(self, alias: str, tier: str) -> bool:
        """Some configured agent copies `alias` to `tier` from a verified copy this proposal
        keeps, so a copy there can run. `no_copy` alone cannot say so: it leaves out a pair
        whose destination no agent writes, where no download could run either."""
        return any(t.name != tier and self._state(alias, t.name) == "verified"
                   and alias in self.present[t.name] and self._route(t.name, tier)
                   for t in self.tiers)

    def _route(self, source: str, dest: str) -> bool:
        if self.copy_routes is not None:
            return (source, dest) in self.copy_routes
        return (source, dest) not in self.no_copy

    def _current(self, a: ArtifactView) -> bool:
        """An artifact the archive keeps a copy of: not superseded and not removed."""
        return not a.superseded and not a.removed

    def _needs_archive(self, a: ArtifactView) -> bool:
        """Current, ready to archive or already pending, and with no whole archive copy yet."""
        archive = self.archive
        return (archive is not None and self._current(a)
                and self._lacks_copy(a.alias, archive)
                and (a.alias, archive) not in self.adding
                and (archive in a.pending_copies or "verified" in a.copies.values()))

    def rule_retire(self) -> None:
        """Rule 5: an artifact assigned to the archive tier keeps only its archive copy.
        When that copy exists, its working copies are removed; otherwise it is made first,
        also when a copy stopped part way left it `partial`. An older revision is not copied
        there: the archive folder it shares holds the newer one's files (issue 331)."""
        if self.archive is None:
            if any(a.policy == "archived" for a in self.arts.values()):
                self.p.warnings.append("no archive tier: archived artifacts stay where they are")
            return
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if a.policy != "archived":
                continue
            if self._current(a) and self._lacks_copy(a.alias, self.archive):
                self._copy_to(a, self.archive, "retire", "retired: assigned to the archive tier")
            elif self._state(a.alias, self.archive) == "verified":
                # Archive copy confirmed: the working copies go (guards still apply).
                for t in self.tiers:
                    if t.name != self.archive and a.alias in self.present[t.name]:
                        self.remove(a.alias, t.name, "retire", "retired; archive copy verified")

    def rule_leftovers(self) -> None:
        """An older revision's copy that no update will replace goes once the newer revision
        is verified on the archive tier (`_leftover`, issue 353)."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if not a.superseded:
                continue
            for t in self.tiers:
                if a.alias in self.present[t.name] and (rule := self._leftover(a.alias, t.name)):
                    self.remove(a.alias, t.name, rule,
                                "older revision; the newer one is verified on the archive tier")

    def rule_download_archive(self) -> None:
        """Rule 9: once a download to another tier verifies, its copy to the archive tier,
        approved by the same Download click."""
        if self.archive is None:
            return
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if (a.archive_approved and self._needs_archive(a)
                    and (self.archive in a.pending_copies or not self._transferring(a.alias))):
                self._copy_to(a, self.archive, "download", "archive copy of a download")

    def rule_update_copies(self) -> None:
        """Rule 12: an artifact whose update was approved, with a verified copy, is copied to
        every tier where an older revision of its alias has a verified copy and it has none,
        or only the part of one that a stopped copy left, from its nearest verified copy,
        replacing the older files in place. Approved by the
        update itself. Not for a removed, superseded or retired artifact; an artifact assigned
        to a ready tier is not copied to a tier hotter than that one (rule 8 would only take
        it off again). Budget and routing apply as to any copy (`_copy_to`); the in-use guard
        on the older revision holds the job when it runs (jobs.wait)."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if (not a.update_approved or not a.older_on or not self._current(a)
                    or a.policy == "archived"):
                continue
            home = self.tier.get(a.home) if a.policy == "nas-only" and a.home else None
            for t in self.tiers:
                if t.name not in a.pending_copies and "verified" not in a.copies.values():
                    continue
                if t.name not in a.older_on or (a.alias, t.name) in self.adding:
                    continue
                if home is not None and t.level < home.level:
                    continue
                if not self._lacks_copy(a.alias, t.name):
                    continue   # a copy is there or on its way
                self._copy_to(a, t.name, UPDATE_COPY,
                              f"update: replaces the older revision on {t.name}")

    def rule_archive(self) -> None:
        """Rule 6: every current artifact, dependencies and local artifacts included, gets a
        verified archive copy from its nearest verified copy. The hardest to replace first:
        protected and local artifacts, then those whose only copy is on the serving tier,
        then the rest; smallest first within each."""
        if self.archive is None:
            return

        def rank(a: ArtifactView) -> tuple[int, int, str]:
            verified = {t for t, s in a.copies.items() if s == "verified"}
            group = 0 if a.protected or a.local else 1 if verified == {self.hot} else 2
            return group, a.bytes, a.alias

        why = ("cannot be downloaded again", f"its only copy is on {self.hot}",
               "every model keeps an archive copy")
        for a in sorted((a for a in self.arts.values() if self._needs_archive(a)), key=rank):
            self._copy_to(a, self.archive, "archive", why[rank(a)[0]])

    def _copy_to(self, a: ArtifactView, tier: str, rule: str, reason: str) -> None:
        """Copy to a ready or archive tier from the nearest verified copy, in either direction."""
        if (a.alias, tier) in self.adding:
            return
        if a.removed:
            self._block("copy", a.alias, tier, rule, REMOVED)
            return
        if self._transferring(a.alias):
            self._block("copy", a.alias, tier, rule, TRANSFERRING)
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
            self._block("copy", a.alias, tier, rule, "no verified source", kind=SourceWait)
            return
        why = self._fits(tier, a)
        if why:
            self._block("copy", a.alias, tier, rule, why)
            return
        # A source no configured agent copies from to this tier is passed over for one
        # that has such an agent. With none, and the tier colder than every verified copy,
        # a download from the source takes the copy's place, as a proposal only.
        routed = [t for t in src if (t.name, tier) not in self.no_copy]
        if not routed and all(t.level < level for t in src):
            self._download_instead(a, tier, rule, reason, self.no_copy[(src[0].name, tier)])
            return
        self.present[tier].add(a.alias)
        self.adding.add((a.alias, tier))
        source = self._whole_first(a.alias, [t.name for t in routed or src])[0]
        self.p.actions.append(Action("copy", a.alias, tier, a.bytes, rule, reason,
                                     source_tier=source))

    def _no_source(self, a: ArtifactView) -> str | None:
        """Why an artifact cannot be downloaded again from its source, or None."""
        if a.local:
            return "a local artifact has no source to download it from again"
        if a.superseded:
            return "superseded: an older revision is not downloaded again"
        if not a.lock_complete:
            return ("its lock lacks a commit or a file's sha256, so a download could not be "
                    "checked against it")
        return None

    def _download_instead(self, a: ArtifactView, tier: str, rule: str, reason: str,
                          why: str) -> None:
        """No configured agent can copy `a` to the colder `tier` (`why` says what is
        missing). Propose downloading its locked commit from the source to that tier instead
        (rule `redownload`, which only the user approves), or, with no source, wait."""
        no = self._no_source(a)
        if no:
            self._block("copy", a.alias, tier, rule, f"waiting: {why}; {no}", kind=SourceWait)
            return
        self.present[tier].add(a.alias)
        self.adding.add((a.alias, tier))
        self.p.actions.append(Action(
            "download", a.alias, tier, a.bytes, REDOWNLOAD,
            f"download from the source in place of a copy ({reason}): {why}"))

    def rule_removed(self) -> None:
        """Remove model (issue 30): every copy of an artifact the user removed from the
        library is removed, on every tier, the archive copy last. This is the only rule that
        removes an archive copy or a last verified copy, and it does so only for an artifact
        whose `removed` is set, which only the user's Remove model sets. The other guards
        still apply and are checked again when the job runs."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if not a.removed:
                continue
            on = sorted((t for t in a.copies if t in self.tier), key=lambda t: self.tier[t].level)
            for tier in on:
                why = self._removed_guard(a, tier, [t for t in on if t != self.archive])
                if why:
                    self._block("remove", a.alias, tier, REMOVE_MODEL, why)
                    continue
                self.present[tier].discard(a.alias)
                self.p.actions.append(Action("remove", a.alias, tier, a.bytes, REMOVE_MODEL,
                                             "removed from the library by the user"))

    def _removed_guard(self, a: ArtifactView, tier: str, working: list[str]) -> str | None:
        """What keeps a removed artifact's copy on `tier` for now. Not the archive guard and
        not the last-copy guard: removing those is what Remove model is for."""
        if a.protected:
            return "protected: clear Protected first"
        if self._transferring(a.alias):
            return TRANSFERRING
        if self.tier[tier].unknown_load:
            return self.tier[tier].unknown_load
        if a.alias in self.in_use and not (tier == self.hot and a.releasable):
            return "in use" if a.in_use else "in use as a dependency"
        staying = [x for x in self._dependents_staying(a.alias, tier)
                   if not self.arts[x].removed]
        if staying:
            return f"required by {', '.join(staying)} on {tier}"
        if tier == self.archive and working:
            return "the archive copy goes last, once the other copies are removed"
        return None

    def rule_projector(self) -> None:
        """Choosing one projector (issue 280): the projector files the user gave up are
        removed from every copy that still has them, the archive copy's included. No copy
        goes: each keeps every file its lock lists, so neither the archive guard nor the
        last-copy guard is about this. A removed artifact's files go with its copies."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            for tier in sorted((t for t in a.extras if t in self.tier),
                               key=lambda t: self.tier[t].level):
                if a.removed or a.copies.get(tier) not in OCCUPYING:
                    continue
                why = self._extras_guard(a, tier)
                if why:
                    self._block("trim", a.alias, tier, PROJECTOR, why)
                    continue
                self.p.actions.append(Action("trim", a.alias, tier, a.extras[tier], PROJECTOR,
                                             "another projector was chosen for this model"))

    def _extras_guard(self, a: ArtifactView, tier: str) -> str | None:
        """What keeps the projector files the user gave up on `tier` for now."""
        if a.protected:
            return "protected: clear Protected first"
        if a.copies.get(tier) == "transferring":
            return TRANSFERRING
        if self.tier[tier].unknown_load:
            return self.tier[tier].unknown_load
        if tier == self.hot and a.alias in self.in_use:
            return "in use" if a.in_use else "in use as a dependency"
        return None

    def rule_missing_files(self) -> None:
        """Rule 14: a verified copy that lacks files of its lock gets those files and no other,
        from the nearest verified copy that has them all and that an agent copies from, else
        from the source. The approval was given when the lock was completed. Nothing is
        replaced or removed, so no guard on the copy is about this, and what it adds is not
        weighed against the budget (the agent checks the free space)."""
        for a in sorted(self.arts.values(), key=lambda a: a.alias):
            if not self._current(a):
                continue
            for tier in sorted((t for t in a.lacks if t in self.tier),
                               key=lambda t: self.tier[t].level):
                files = a.lacks[tier]
                if not files or self._state(a.alias, tier) != "verified":
                    continue
                level = self.tier[tier].level
                have = [t for t in self.tiers
                        if t.name != tier and self._state(a.alias, t.name) == "verified"
                        and a.alias in self.present[t.name] and self._route(t.name, tier)
                        and not files.keys() & a.lacks.get(t.name, {}).keys()]
                source = min(have, key=lambda t: abs(t.level - level), default=None)
                if source is None and a.local:
                    self._block("repair", a.alias, tier, UPDATE_FILES,
                                "waiting: a local artifact has no source to download the "
                                "missing files from")
                    continue
                n = len(files)
                self.p.actions.append(Action(
                    "repair", a.alias, tier, sum(files.values()), UPDATE_FILES,
                    f"{n} file{'' if n == 1 else 's'} missing from this copy",
                    source_tier=source.name if source is not None else None))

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
    no_copy: Mapping[tuple[str, str], str] | None = None,
    copy_routes: AbstractSet[tuple[str, str]] | None = None,
) -> Proposal:
    """Return the proposal for one trigger. See docs/tiering.md for rule order.

    `no_copy` maps (source tier, destination tier) to why no configured agent copies between
    them; a copy to a colder tier that only such pairs could make becomes a proposed
    download from the source (rule `redownload`) or, with no source, waits. `copy_routes`
    lists the pairs some configured agent does copy between; taking an artifact off the
    serving tier lands where one does (docs/tiering.md, "Several ready tiers")."""
    if not tiers:
        raise ValueError("at least one tier is required")
    pl = _Planner(tiers, artifacts, trigger, now or dt.datetime.now(dt.UTC), idle_days,
                  no_copy, copy_routes)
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
        pl.rule_removed()
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_retire()
        pl.rule_leftovers()
        pl.rule_download_archive()
        pl.rule_projector()
    elif k == "automation":
        # What runs in the background: the assignments, approved move requests, and the
        # rules the user switched on. Who may run unattended is decided by the caller.
        pl.rule_removed()   # first: its reasons win over another rule's for the same copy
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_retire()
        pl.rule_download_archive()
        pl.rule_requests(trigger.moves)
        pl.rule_update_copies()
        pl.rule_leftovers()   # after every rule that copies a newer revision
        pl.rule_projector()
        pl.rule_missing_files()
        if "demand" in trigger.rules:
            pl.rule_demand(trigger.aliases)
        if "idle" in trigger.rules:
            pl.rule_idle()
        if "archive" in trigger.rules:
            pl.rule_archive()
    else:  # schedule, or manual without aliases: full evaluation
        pl.rule_removed()
        pl.rule_pinned()
        pl.rule_policy_mismatch()
        pl.rule_home()
        pl.rule_idle()
        pl.rule_retire()
        pl.rule_download_archive()
        pl.rule_update_copies()
        pl.rule_leftovers()
        pl.rule_projector()
        pl.rule_missing_files()
        pl.rule_archive()
    if k != "assignment" and (k != "automation" or "pressure" in trigger.rules):
        pl.rule_pressure()
    pl.p.usage_after = pl._usage_all()
    return pl.p


# ------------------------------------------------------------------ move state
# What one move request is doing, for a client that follows it (docs/tiering.md, "Move
# requests", "Following a request"). Computed on read; nothing here is stored.
MovePhase = Literal["pending", "queued", "running", "waiting_room", "waiting_agent",
                    "blocked", "failed", "done", "cancelled"]
# Why a queued job is not handed out (dispatch.hand_out_wait): a guard that nothing queued
# clears, the in-use guard and no other one, removals queued or running on the tier that make
# room, or its turn (a back-off after an agent released it).
JobWait = Literal["guard", "in_use", "room", "turn"]


@dataclass(frozen=True)
class MoveStatus:
    phase: MovePhase
    reason: str | None = None
    progress: float | None = None  # bytes done / total of a running copy or download
    # Blocked by the in-use guard alone, which a coming engine report ends: nobody has to act,
    # so the front door is told to wait (issue 334).
    passes: bool = False
    # Nothing else is in the way of the step, and for a whole move of any of its steps: it
    # would go on now if the model were unloaded (issue 368). `passes` says less: an agent
    # may be missing too, and a move shows the step that passes before one that is running.
    unload: bool = False


# A move is shown by the step of it that most needs attention, in this order: a failure or
# a block stops it, the user's approval or an agent is needed, then it only waits. A block
# that passes by itself comes after the approval, which does not.
ATTENTION: tuple[MovePhase, ...] = ("failed", "blocked", "pending", "waiting_agent",
                                    "waiting_room", "running", "queued")


def move_status(steps: list[MoveStatus]) -> MoveStatus:
    """One approved move from its steps (the copy to its tier, then the removals of hotter
    copies): the step that most needs attention. No step left: it closes at the next
    worker pass. An unload is all it waits for only when that holds for every step."""
    def rank(step: MoveStatus) -> float:
        return ATTENTION.index("pending") + 0.5 if step.passes else ATTENTION.index(step.phase)

    shown = min(steps, key=rank, default=MoveStatus(
        "queued", "in place: the request closes at the next worker pass"))
    return replace(shown, unload=bool(steps) and all(s.unload for s in steps))


def blocked_step(b: Blocked) -> MoveStatus:
    """A step the policy engine reported blocked and that has no job. A transfer that is open,
    the artifact's own or that of one it needs, ends by itself; every other block lasts until
    something outside the queue changes (an engine unloads, the user changes a setting)."""
    if b.reason == TRANSFERRING:
        return MoveStatus("queued", "waiting: another transfer of this model must end first")
    return MoveStatus("queued" if waits_for_transfer(b) else "blocked", b.reason)


def job_step(state: str, wait: tuple[JobWait, str] | None, no_runner: str | None,
             detail: str | None, reason: str, bytes_done: int = 0,
             bytes_total: int = 0) -> MoveStatus:
    """One step that has a transfer job. `wait` is why a queued job is not handed out and
    `no_runner` why no agent can run it (each None when nothing stops it); a guard wins
    over a missing agent, which wins over waiting for room or for its turn."""
    if state == "proposed":
        return MoveStatus("pending", f"a job waits for the user's approval: {reason}")
    if state == "running":
        progress = min(bytes_done / bytes_total, 1.0) if bytes_total > 0 else None
        return MoveStatus("running", detail, progress)
    if state == "cancelling":
        return MoveStatus("queued", "waiting: a cancelled job is stopping")
    if state == "failed":
        return MoveStatus("failed", f"a job failed: {detail or 'no reason given'}; "
                                    "the user retries it")
    if wait is not None and wait[0] in ("guard", "in_use"):
        return MoveStatus("blocked", wait[1], passes=wait[0] == "in_use")
    if no_runner is not None:
        return MoveStatus("waiting_agent", no_runner)
    if wait is not None:
        return MoveStatus("waiting_room" if wait[0] == "room" else "queued", wait[1])
    return MoveStatus("queued", None)

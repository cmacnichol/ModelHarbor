"""Engine reports: which models engines have loaded, the profiles they serve, and how much
they are used (docs/host-agent.md, steps 10 and 11). The service side only: agents read the
engines (modelharbor.agent.engines) and send what they found.

A report names a model by where its files are, as a tier and a folder relative to the tier
root. The copy that owns that folder gives the artifact. Where that names no copy, a model
llama-swap started through `modelharbor-agent ready <alias>` is tied by its `alias` to the
alias's current artifact. What matches nothing is kept and shown as an unknown loaded
model. While loaded it guards removals and replacements on the serving tier.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from modelharbor.catalog import engine_support, limits
from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    EngineProfile,
    EngineState,
    EngineStatus,
    FrontDoorWorkload,
    Tier,
    TierRole,
    TransferJob,
    UsageEvent,
    UsageHour,
    utcnow,
)
from modelharbor.tiers import refresh, views

if TYPE_CHECKING:
    from modelharbor.tiers.state import InUse

log = logging.getLogger("modelharbor.engines")
# An engine's name is stored in four tables, a profile's name in one; both find rows again,
# so a longer one is refused, never cut (catalog/limits.py).
ENGINE_COLUMNS = (EngineState.engine, UsageHour.engine, EngineProfile.engine,
                  EngineStatus.engine)
PROFILE_COLUMNS = (EngineProfile.name,)
FRONT_DOOR = "berth"   # the engine type of a front door (ADR 0007)
# Where an engine's activity is read from (CONTEXT.md, "Engine endpoint").
ACTIVITY = ("api", "log")
# What a capability report may name (docs/host-agent.md, "Capability reports"), and the only
# version of it this service reads.
CAPABILITIES = ("loaded", "busy", "requests", "tokens", "backend", "refresh")
CAPABILITIES_VERSION = 1


@dataclass
class ModelReport:
    model: str                      # as the engine named it
    tier: str | None = None         # where its files are, when the agent could tell
    dir: str | None = None
    file: str | None = None
    alias: str | None = None        # the alias `ready` made ready for it (llama-swap)
    view: str | None = None         # the view it was listed under; `dir` is what that shows
    revision: str | None = None     # the exact artifact, as the inventory named it (Berth)
    backend: str | None = None      # the engine that really runs it, where the report says
    ran_on: list[str] | None = None     # a front door's own load: the types that finished it
    discovered: bool = False        # oMLX reported model_path under a tier root
    loaded: bool = True
    loading: bool = False           # counted as loaded, but not seen to have loaded yet
    busy: bool = False
    resident: bool = False          # a front door keeps it until the user clears the mark
    requests: int | None = None     # since the last report; None: the engine has no counter
    tokens_in: int = 0              # since the last report; 0 also when it has no counter
    tokens_out: int = 0

    def __post_init__(self) -> None:
        # A report is JSON from an agent: a null or non-number token count reads as 0.
        self.tokens_in = _count(self.tokens_in)
        self.tokens_out = _count(self.tokens_out)
        if not isinstance(self.backend, str) or not self.backend.strip():
            self.backend = None
        self.ran_on = [t for t in self.ran_on if isinstance(t, str)] \
            if isinstance(self.ran_on, list) else None


def _count(v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int | float | str):
        return 0
    try:
        return max(int(v), 0)
    except (ValueError, OverflowError):
        return 0


@dataclass
class BehindReport:
    """One engine behind a front door, as that said. `others`: the models in its memory that
    the front door did not load. None: not known, or not `told`, which is an older front door
    that never says."""

    name: str
    type: str | None = None
    reachable: bool = False
    others: list[ModelReport] | None = None
    told: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> BehindReport:
        others = data.get("others")
        return cls(
            name=limits.cut(str(data["name"]), EngineState.backend) or "?",
            type=data["type"] if isinstance(data.get("type"), str) else None,
            reachable=data.get("reachable") is True, told="others" in data,
            others=None if others is None else [
                ModelReport(str(m["model"]), m.get("tier"), m.get("dir"), m.get("file"),
                            view=m.get("view")) for m in others])


@dataclass
class EngineReport:
    name: str
    type: str
    reachable: bool = True
    loads: str | None = None
    models: list[ModelReport] = field(default_factory=list)
    workloads: list[dict] = field(default_factory=list)  # a front door's: name, alias, draft
    profile: str | None = None      # the profile an at-start engine was started with
    # How the engine is reached and read (the engine endpoint), for the Engines page only;
    # an agent before issue 139 sends none of them.
    url: str | None = None
    ui_url: str | None = None       # its web UI, only as the user configured it
    activity: str | None = None     # where its activity is read from: api | log
    front_door: str | None = None   # the front door on the same agent that it is behind
    error: str | None = None        # why it did not answer
    capabilities: dict | None = None  # what can be read from it; None: not known
    behind: list[BehindReport] | None = None    # a front door's engines; None: not said

    @classmethod
    def from_dict(cls, data: dict) -> EngineReport:
        def text(key: str) -> str | None:
            value = data.get(key)
            return None if value is None or value == "" else str(value)

        kind = str(data.get("type") or "unknown")
        reachable, error = bool(data.get("reachable", True)), text("error")
        workloads = data.get("workloads") if kind == FRONT_DOOR else []
        if reachable and not isinstance(workloads, list):
            # Not known is not none: its last report keeps guarding.
            reachable, error = False, "its report has no list of workloads"
        behind = None
        if reachable and kind == FRONT_DOOR and data.get("behind") is not None:
            try:
                behind = [BehindReport.from_dict(e) for e in data["behind"]]
            except (KeyError, TypeError, AttributeError):
                reachable, error = False, "its report on the engines behind it cannot be read"
        return cls(
            name=str(data["name"]), type=kind, reachable=reachable, behind=behind,
            workloads=[{"name": str(w["name"]), "alias": w["alias"], "draft": w["draft"]}
                       for w in workloads or []] if reachable else [], loads=data.get("loads"),
            profile=text("profile"), url=text("url"), ui_url=text("ui_url"),
            activity=text("activity"), error=error,
            capabilities=capabilities(data.get("capabilities")),
            front_door=None if kind == FRONT_DOOR else text("front_door"),
            models=[ModelReport(**{k: v for k, v in m.items()
                                   if k in ModelReport.__dataclass_fields__})
                    for m in data.get("models") or []])


def capabilities(value: object) -> dict | None:
    """A capability report as it is kept, or None (not known): an older agent sends none,
    and one of another version may mean something else by the same names. A name this service
    does not know, or one that is neither true nor false, is left out."""
    if not isinstance(value, dict) or type(value.get("version")) is not int \
            or value["version"] != CAPABILITIES_VERSION or not isinstance(value.get("can"), dict):
        return None
    return {"version": CAPABILITIES_VERSION, "can": {
        name: value["can"][name] for name in CAPABILITIES
        if isinstance(value["can"].get(name), bool)}}


def web_url(value: object) -> str | None:
    """A web UI link the page may show: an http(s) URL with a host that fits its column.
    Anything else (another scheme, a URL too long to keep whole) is no link at all: a link
    cut short would lead somewhere else."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        url = urlparse(value)
        host = url.hostname
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not host:
        return None
    return value if len(value) <= limits.size(EngineStatus.ui_url) else None


def problem(index: int, report: EngineReport) -> limits.TooLong | None:
    """Why this engine's report cannot be stored, or None."""
    return (limits.problem(f"engines[{index}].name", report.name, *ENGINE_COLUMNS)
            or limits.problem(f"engines[{index}].profile", report.profile, *PROFILE_COLUMNS))


def check(reports: list[EngineReport]) -> None:
    """Raise TooLong for the first engine or profile name longer than its columns."""
    for i, report in enumerate(reports):
        err = problem(i, report)
        if err is not None:
            raise err


def matching_copies(session: Session, tier_name: str | None, folder: str | None,
                    file: str | None = None) -> list[Artifact]:
    """Artifacts with a copy on `tier_name` in `folder`. Variants of one repository
    share a folder; the file names the variant when there is more than one, and so does a
    folder inside the library folder, for the variant whose files are in it."""
    from modelharbor.tiers.dispatch import folder_of

    if not tier_name or folder is None:
        return []
    tier = session.scalar(select(Tier).where(Tier.name == tier_name))
    if tier is None:
        return []
    folder = folder.strip("/").lower()
    copies = [(c, (folder_of(c) or "").lower())
              for c in session.scalars(select(Copy).where(Copy.tier_id == tier.id))]
    hits = [c.artifact for c, where in copies if where == folder]
    if not hits:
        # A build folder inside a library folder (hf/<owner>/<repo>/mlx-8bit, issue 249):
        # the artifacts of that library folder with a file in it.
        hits = [c.artifact for c, where in copies
                if where and folder.startswith(where + "/") and any(
                    f.path.lower().startswith(folder[len(where) + 1:] + "/")
                    for f in c.artifact.files)]
    if file and len(hits) > 1:
        named = [a for a in hits if any(f.path.lower() == file.lower() for f in a.files)]
        hits = named or hits
    # One marked missing is what the engine has only when no other copy fits. The file it names
    # goes first: an engine can still have a model loaded whose copy is missing.
    gone = {c.artifact_id for c, _ in copies if c.state == CopyState.missing}
    hits = [a for a in hits if a.id not in gone] or hits
    # While an update is copied its files are in staging: the folder still holds the older
    # revision, so that one is what an engine has loaded from it (issue 267).
    coming = {c.artifact_id for c, _ in copies if c.state == CopyState.transferring}
    here = {a.alias for a in hits if a.id not in coming}
    return [a for a in hits if a.id not in coming or a.alias not in here]


def _alias(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limits.size(Artifact.alias)


def by_alias(session: Session, alias: object) -> Artifact | None:
    """The current artifact of an alias an engine started through `ready`, removed or not
    (fail safe: copies may remain while it is removed). Anything else, or an alias the
    service does not know, is None: the model stays unknown."""
    if not _alias(alias):
        return None
    return session.scalars(select(Artifact).where(
        Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).first()


def older_revisions(session: Session, artifact: Artifact) -> list[Artifact]:
    """The superseded revisions of `artifact`'s alias that still have a copy. An engine
    reported by alias may have loaded any of them: it started before the alias moved, and
    every revision shares one folder per tier, so a newer copy replaces the files it reads
    in place."""
    return list(session.scalars(select(Artifact).where(
        Artifact.alias == artifact.alias, Artifact.id != artifact.id,
        Artifact.superseded_by_id.is_not(None),
        Artifact.id.in_(select(Copy.artifact_id)))).unique())


def resolve_model(session: Session, model: ModelReport) -> tuple[Artifact | None, bool]:
    """Prefer the exact revision the engine named, then an unambiguous copy. The flag
    indicates an alias-only match, where the engine could still be using files from an
    older revision (also when it named a revision this catalog does not know)."""
    if model.revision and isinstance(model.alias, str):
        for a in session.scalars(select(Artifact).where(Artifact.alias == model.alias)):
            if a.exact_revision == model.revision:
                return a, False
    hits = matching_copies(session, model.tier, model.dir, model.file)
    if len(hits) > 1 and model.view:
        # Two aliases can have one build's files; each has a view of its own (issue 268).
        hits = [a for a in hits if model.view in views.names(a).values()] or hits
    if len(hits) == 1:
        return hits[0], False
    # Multiple owners of a shared folder or file need a matching alias. Otherwise
    # the unknown-load guard must cover every possible owner.
    if hits and not any(a.alias == model.alias for a in hits):
        return None, False
    artifact = by_alias(session, model.alias)
    return artifact, artifact is not None


def ran_exactly(report: EngineReport, model: ModelReport,
                artifact: Artifact | None, alias_only: bool) -> list[str]:
    """The engine types this report shows to have loaded this exact artifact: a finished load,
    from the path of the artifact's own model in its verified copy. What is good enough for
    the in-use guard (an alias, a shared folder) is not enough here. A front door names the
    exact revision in place of a path, and the types of the engines that answer and finished
    a load of it (`ran_on`); it has them from the serving tier."""
    if artifact is None or alias_only or model.loaded is not True:
        return []
    if report.type == FRONT_DOOR:
        here = any(c.tier.role == TierRole.serving and c.state == CopyState.verified
                   for c in artifact.copies)
        return list(model.ran_on or ()) if here else []
    if model.dir is None or model.loading or report.type not in engine_support.ENGINE_TYPES:
        return []
    from modelharbor.tiers.dispatch import folder_of

    copy = next((c for c in artifact.copies if c.tier.name == model.tier
                 and c.state == CopyState.verified), None)
    folder = folder_of(copy) if copy is not None else None
    path = f"{model.dir}/{model.file}" if model.file else model.dir
    exact = folder is not None and engine_support.is_model_path(artifact, folder, path)
    return [report.type] if exact else []


def fresh_guard(session: Session, job: TransferJob, reports: list[dict], *,
                unload: bool = False, released: bool = False) -> str | None:
    """Read-only check before `job` changes serving files. An engine may have loaded a model
    since the claim. Only the service knows which folders and aliases match its catalog.

    A front door must have answered this read: it alone knows its workloads, and one may
    have changed since its last report (ADR 0007). It names exact revisions, so it guards
    only the copies the job deletes or replaces; any other engine guards the whole alias.
    Another engine that does not answer holds the job too, unless it is known to be down or
    the front door it is behind answered (issue 295).

    What an engine has in memory that the front door behind which it is did not load is
    guarded as if the engine itself had reported it: the whole alias, with everything linked
    to it, and no release ends it. When the front door does not know, the job is held.

    `unload`: the job's alias is about to be released for an action the user started, so
    what a front door has loaded does not hold it back yet; everything else does. `released`:
    it was, so this read replaces the front doors' last reports of what they have loaded."""
    from modelharbor.tiers import dispatch
    from modelharbor.tiers.state import InUse, front_door_use, unknown_load, with_dependencies

    if reason := unknown_load(session):
        return reason
    alias = job.artifact.alias
    changed = [job.artifact] if job.op in ("remove", "trim") else [
        c.artifact for c in dispatch.changed_copies(session, job)]
    # Other models that list a file this job replaces: held while loaded or loading only. A
    # workload would hold back each one's update for as long as it points to the other.
    shared = {a.id for a in changed if a.alias != alias}
    # A different agent can report a load after this job was claimed.
    twice, doors = reported_twice(session), set(front_doors(session))
    for row in session.scalars(select(EngineState).join(Artifact).where(
            EngineState.loaded.is_(True), counted(EngineState.agent_id),
            EngineState.scoped.is_not(True),
            or_(Artifact.alias == alias, Artifact.id.in_(shared)))):
        if (row.agent_id, row.engine, row.artifact_id) not in twice:
            return f"{holder(row, doors)} has {row.artifact.alias} loaded"
    parsed = [EngineReport.from_dict(data) for data in reports]
    answered = {r.name for r in parsed if r.type == FRONT_DOOR and r.reachable}
    for agent_id, name in sorted(doors, key=lambda k: (k[0] or 0, k[1])):
        if agent_id != job.agent_id or name not in answered:
            return f"{name} did not answer, so what it uses is not known"
    # Every front door has answered this read, so none of these is missed when `released`.
    use = [u for u in front_door_use(session) if not (released and u[1].kind == "loaded")]
    held: dict[str, set[int]] = {}   # what each front door has loaded, by this read
    past: dict[int, list[InUse]] = {}   # what was loaded past them, or beside them
    # Front doors first: what one has loaded decides what an engine behind it adds.
    for report in sorted(parsed, key=lambda r: r.type != FRONT_DOOR):
        if not report.reachable:
            if report.type == FRONT_DOOR:
                return f"{report.name} did not answer, so what it uses is not known"
            if report.front_door not in answered and not known_down(
                    session, job.agent_id, report.name):
                return f"{report.name} did not answer, so what it has loaded is not known"
            continue
        for m in report.models:
            if not m.loaded:
                continue
            art, alias_only = resolve_model(session, m)
            if art is None:
                return f"{report.name} has an unknown loaded model ({m.model})"
            if report.type == FRONT_DOOR:
                for a in (art, *(older_revisions(session, art) if alias_only else ())):
                    use.append((a, InUse("loaded", report.name, drafts=False)))
                    held.setdefault(report.name, set()).add(a.id)
            elif (art.alias == alias or art.id in shared) and (
                    art.id not in held.get(report.front_door or "", ())):
                return f"{report.name} has {art.alias} loaded"
            elif art.id not in held.get(report.front_door or "", ()):
                past.setdefault(art.id, []).append(InUse("loaded", report.name))
        for w in report.workloads:
            use.extend(workload_use(session, w["name"], w["alias"], w["draft"]))
        for engine in report.behind or ():
            where = f"{engine.name} behind {report.name}"
            if engine.told and engine.others is None:
                return _not_said(where)
            for m in engine.others or ():
                art, _ = resolve_model(session, m)
                if art is None:
                    return f"{where} has an unknown loaded model ({m.model})"
                past.setdefault(art.id, []).append(InUse("loaded", where))
    if past:
        # By alias: every revision shares one folder, and an update moves the links.
        names = {a.alias: whys[0] for i, whys in with_dependencies(session, past).items()
                 if (a := session.get(Artifact, i)) is not None}
        for artifact in changed:
            if why := names.get(artifact.alias):
                return (f"{why.name} has {artifact.alias} loaded" if why.kind == "loaded" else
                        f"{artifact.alias} is a dependency of {why.name}, which is in use")
    direct: dict[int, list[InUse]] = {}
    for artifact, why in use:
        direct.setdefault(artifact.id, []).append(why)
    busy = with_dependencies(session, direct)
    # Without what a front door has loaded: only its workloads (and what those need).
    pointed = with_dependencies(session, {
        i: kept for i, whys in direct.items()
        if (kept := [w for w in whys if w.kind != "loaded"])}) if unload else busy
    for artifact in changed:
        for why in (busy if artifact.id in shared else pointed).get(artifact.id, ()):
            if artifact.id in shared and why.kind != "loaded":
                continue
            return {"loaded": f"{why.name} has {artifact.label} loaded",
                    "workload": f"workload {why.name} points to {artifact.label}",
                    }.get(why.kind, f"{artifact.label} is a dependency of {why.name}, "
                                    "which is in use")
    return None


def to_release(session: Session, job: TransferJob, reports: list[dict], *,
               unload: bool = False) -> tuple[str | None, list[str]]:
    """The aliases a front door must release before `job` changes serving files, or why it
    must not be asked: the alias of every copy the job changes. After that the front door
    does not fall back to the paths it kept for them (issue 276). Nothing without a front
    door. A release unloads every revision of an alias. Unless `unload` (an action the user
    started) allows it for the job's own alias, this one is not to unload anything, so any
    loaded one stops the job. Call it after `fresh_guard` found nothing."""
    from modelharbor.tiers import dispatch

    doors = [r for r in map(EngineReport.from_dict, reports) if r.type == FRONT_DOOR]
    if not doors and not front_doors(session):
        return None, []
    aliases = {c.artifact.alias for c in dispatch.changed_copies(session, job)}
    if job.op == "remove":
        aliases.add(job.artifact.alias)
    for report in doors:
        for m in report.models:
            if m.loaded and m.alias in aliases and not (
                    unload and m.alias == job.artifact.alias):
                return f"{report.name} has {m.alias} loaded", []
    return None, sorted(aliases)


def workload_use(session: Session, name: str, alias: object,
                 draft: object) -> list[tuple[Artifact, InUse]]:
    """What a front door's workload keeps in use: its alias's current artifact and the draft
    it would be served with. An older revision is in use only while loaded."""
    from modelharbor.tiers.state import InUse

    artifact = by_alias(session, alias)
    out = [] if artifact is None else [(artifact, InUse("workload", name, drafts=False))]
    with_draft = by_alias(session, draft) if draft != alias else None
    if with_draft is not None:
        out.append((with_draft, InUse("dependency", str(alias), drafts=False)))
    return out


def reported_twice(session: Session) -> set[tuple[int | None, str, int]]:
    """(agent, engine, artifact) of each loaded model that the engine's own report and its
    front door's both have. It is one load, and the front door's report says more of it: the
    exact revision and the drafts it uses. What only the engine reports is not here, so it
    keeps the full guard (loaded past the front door, or the front door has not said)."""
    door = aliased(EngineState)
    return {(a, e, i) for a, e, i in session.execute(
        select(EngineState.agent_id, EngineState.engine, EngineState.artifact_id)
        .join(door, and_(door.engine == EngineState.front_door,
                         door.agent_id.is_not_distinct_from(EngineState.agent_id),
                         door.artifact_id == EngineState.artifact_id,
                         door.scoped.is_(True), door.loaded.is_(True)))
        .where(EngineState.loaded.is_(True), EngineState.scoped.is_not(True)))}


def past_front_door(row: EngineState, doors: set[tuple[int | None, str]]) -> bool:
    """Whether a front door reported this model as one that it did not load: it is in the
    memory of the engine `backend`, where a release does not reach it."""
    return row.scoped is not True and bool(row.backend) and (row.agent_id, row.engine) in doors


def holder(row: EngineState, doors: set[tuple[int | None, str]]) -> str:
    """The engine that has a reported model loaded, as the user is told."""
    if past_front_door(row, doors):
        return f"{row.backend} behind {row.engine}"
    return row.engine


def _not_said(where: str) -> str:
    return f"{where} did not say which models it has loaded"


def others_unknown(session: Session) -> str | None:
    """The engine whose loaded models a front door did not know at its last answer, as a
    reason to change nothing on the serving tier. The next report that knows them ends it."""
    for row in session.scalars(select(EngineStatus).where(
            EngineStatus.type == FRONT_DOOR, counted(EngineStatus.agent_id))
            .order_by(EngineStatus.id)):
        for engine in row.behind or ():
            if engine.get("others") == "unknown":
                return _not_said(f"{engine['name']} behind {row.engine}")
    return None


def front_doors(session: Session) -> list[tuple[int | None, str]]:
    """(agent, name) of every front door an agent lists or has reported. One stays here
    until the user takes it out of the agent's configuration or deletes the agent."""
    out = {(r.agent_id, r.engine) for r in session.scalars(
        select(EngineStatus).where(EngineStatus.type == FRONT_DOOR))}
    for agent in session.scalars(select(Agent)):
        out |= {(agent.id, str(e["name"])) for e in agent.engines or ()
                if isinstance(e, dict) and e.get("name") and e.get("type") == FRONT_DOOR}
    return sorted(out, key=lambda k: (k[0] or 0, k[1]))


def known_down(session: Session, agent_id: int | None, engine: str) -> bool:
    """Whether the agent's last regular report says this engine did not answer. Without a
    report it is not known. Only `record` writes that, never a fresh read, or the retry of a
    job this engine holds would pass at once."""
    return session.scalar(select(EngineStatus.reachable).where(
        EngineStatus.agent_id.is_not_distinct_from(agent_id),
        EngineStatus.engine == engine)) is False


def front_door_silent(session: Session, interval_s: float | None = None,
                      now: dt.datetime | None = None) -> str | None:
    """Why no front door's workloads can be relied on now, or None when each one's last
    report is an answer and, given the engine interval, is not stale."""
    for agent_id, name in front_doors(session):
        row = session.scalars(select(EngineStatus).where(
            EngineStatus.agent_id.is_(None) if agent_id is None else
            EngineStatus.agent_id == agent_id, EngineStatus.engine == name)).first()
        agent = session.get(Agent, agent_id) if agent_id is not None else None
        if agent is not None and agent.refused:
            how = "its agent needs an upgrade"
        else:
            how = status(row.seen if row else None, row.reachable if row else False,
                         now or utcnow(), interval_s if interval_s is not None else math.inf)
            if how == "reachable":
                continue
        return (f"{name} cannot be read ({how}), so the workloads it has are not known. "
                "Start it, or take it out of its agent's configuration if it is gone")
    return None


def known_aliases(session: Session, aliases: list[str]) -> set[str]:
    """Which of `aliases` name a current artifact that is not removed: those a `ready`
    command can make ready."""
    wanted = {a for a in aliases if a and len(a) <= limits.size(Artifact.alias)}
    if not wanted:
        return set()
    return {a.alias for a in session.scalars(select(Artifact).where(
        Artifact.alias.in_(wanted), Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None)))}


def _hour(now: dt.datetime) -> dt.datetime:
    return now.replace(minute=0, second=0, microsecond=0)


def add_usage(session: Session, artifact: Artifact, engine: str, agent: str,
              now: dt.datetime, requests: int = 0, tokens_in: int = 0, tokens_out: int = 0,
              seconds_loaded: int = 0, estimated: bool = False) -> None:
    """Add counts to the artifact's row for this hour, and mark it used when it served."""
    hour = _hour(now)
    row = session.scalar(select(UsageHour).where(
        UsageHour.artifact_id == artifact.id, UsageHour.engine == engine,
        UsageHour.agent == agent, UsageHour.hour == hour))
    if row is None:
        row = UsageHour(artifact_id=artifact.id, engine=engine, agent=agent, hour=hour,
                        requests=0, tests=0, tokens_in=0, tokens_out=0, seconds_loaded=0,
                        estimated=False)
        session.add(row)
    row.requests += max(requests, 0)
    row.tokens_in += max(tokens_in, 0)
    row.tokens_out += max(tokens_out, 0)
    row.seconds_loaded += max(seconds_loaded, 0)
    row.estimated = row.estimated or estimated
    if requests > 0 and (artifact.last_used is None or artifact.last_used < now):
        artifact.last_used = now


Resolved = list[tuple[EngineReport, list[tuple[ModelReport, Artifact | None, bool]]]]


def _counting_doors(session: Session, agent_id: int | None) -> set[str]:
    """This agent's front doors that send request counts, by their last answer: the only
    source of those for every engine behind them, also while the front door is silent (issue
    321). Two counters read at different moments would count some requests twice."""
    return {row.engine for row in session.scalars(select(EngineStatus).where(
        EngineStatus.agent_id.is_not_distinct_from(agent_id), EngineStatus.type == FRONT_DOOR))
        if ((row.capabilities or {}).get("can") or {}).get("requests") is True}


def _count_once(resolved: Resolved,
                counting: set[str]) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
    """For models an engine and its front door both report loaded or used, and a front door
    that sends no counts (an older one): the (engine, artifact) pairs whose use is not
    counted, and the front door's pairs that are busy by the engine's word. The engine's own
    counters win; without any, the front door's estimate does."""
    def has(m: ModelReport) -> bool:     # loaded, or out of memory again after being used
        return m.loaded or bool(m.requests or m.tokens_in or m.tokens_out)

    held = {(r.name, a.id) for r, models in resolved
            if r.type == FRONT_DOOR and r.name not in counting
            for m, a, _ in models if a is not None and has(m)}
    both: dict[tuple[str, int], list[tuple[str, ModelReport]]] = {}
    for report, models in resolved:
        for m, a, _ in models:
            if a is not None and has(m) and (key := (report.front_door or "", a.id)) in held:
                both.setdefault(key, []).append((report.name, m))
    skip: set[tuple[str, int]] = set()
    busy: set[tuple[str, int]] = set()
    for key, seen in both.items():
        if any(m.requests is not None or m.tokens_in or m.tokens_out for _, m in seen):
            skip.add(key)
        else:
            skip |= {(engine, key[1]) for engine, _ in seen}
            if any(m.busy for _, m in seen):
                busy.add(key)
    return skip, busy


def record(session: Session, agent: Agent | None, host: str, reports: list[EngineReport],
           interval_s: float, now: dt.datetime | None = None) -> None:
    """Keep each engine's report. An engine that did not answer keeps its last report:
    a loaded model stays in use until an agent says otherwise (fail safe)."""
    now = now or utcnow()
    agent_id = agent.id if agent else None
    agent_name = agent.name if agent else "local"
    resolved: Resolved = []
    for i, report in enumerate(reports):
        err = problem(i, report)
        if err is not None:   # the local agent's engines (harbor.yml); agents get a 422
            log.warning("engine report not kept: %s", err)
            continue
        _status(session, agent_id, report, now)
        if report.reachable:
            resolved.append((report, [(m, *resolve_model(session, m)) for m in report.models]))
    counting = _counting_doors(session, agent_id)
    skip, busy = _count_once(resolved, counting)
    # What an engine behind a counting front door has loaded: its loaded time is the engine's.
    timed = {(r.front_door, a.id) for r, models in resolved if r.front_door in counting
             for m, a, _ in models if a is not None and m.loaded}
    engine_support.record(session, [
        (a, kind) for report, models in resolved for m, a, alias_only in models
        for kind in ran_exactly(report, m, a, alias_only)], now)
    for report, models in resolved:
        old = session.scalars(select(EngineState).where(
            EngineState.agent_id.is_(None) if agent_id is None else
            EngineState.agent_id == agent_id, EngineState.engine == report.name)).all()
        # Not known is not none: what an engine behind a front door had loaded last stays.
        silent = {e.name for e in report.behind or () if e.told and e.others is None}
        for row in old:
            if row.scoped is True or row.backend not in silent or report.type != FRONT_DOOR:
                session.delete(row)
        for engine in report.behind or ():
            for m in engine.others or ():     # no use is counted for them
                session.add(EngineState(
                    agent_id=agent_id, engine=report.name, backend=engine.name,
                    model=limits.cut(m.model, EngineState.model), loaded=True, busy=False,
                    artifact=resolve_model(session, m)[0], scoped=False, seen=now))
        for row in session.scalars(select(FrontDoorWorkload).where(
                FrontDoorWorkload.agent_id.is_(None) if agent_id is None else
                FrontDoorWorkload.agent_id == agent_id,
                FrontDoorWorkload.engine == report.name)):
            session.delete(row)
        for w in report.workloads:
            draft = w["draft"]
            if not _alias(w["alias"]):   # no artifact has such an alias
                continue
            session.add(FrontDoorWorkload(
                agent_id=agent_id, engine=report.name, alias=w["alias"],
                name=limits.cut(w["name"], FrontDoorWorkload.name),
                draft=draft if _alias(draft) else None))
        served: Artifact | None = None
        behind = limits.cut(report.front_door, EngineState.front_door)
        for m, artifact, alias_only in models:
            runs_on = limits.cut(m.backend, EngineState.backend)
            if alias_only and artifact is not None:
                # An alias says nothing of the revision: the older ones that still have a
                # copy stay guarded too (no usage is counted for them).
                for older in older_revisions(session, artifact):
                    session.add(EngineState(
                        agent_id=agent_id, engine=report.name,
                        model=limits.cut(m.model, EngineState.model), artifact=older,
                        loaded=m.loaded, busy=m.busy, scoped=report.type == FRONT_DOOR,
                        resident=m.resident is True, front_door=behind, backend=runs_on, seen=now))
            # The model's name as the engine gave it is display text: cut to its column.
            session.add(EngineState(agent_id=agent_id, engine=report.name,
                                    model=limits.cut(m.model, EngineState.model),
                                    artifact=artifact, loaded=m.loaded, busy=m.busy,
                                    scoped=report.type == FRONT_DOOR, front_door=behind,
                                    resident=m.resident is True, backend=runs_on, seen=now))
            if artifact is None:
                continue
            if m.loaded:
                served = served or artifact
            if (report.name, artifact.id) in skip:
                continue   # one load, counted from the other report
            seconds = int(interval_s) if m.loaded and (
                report.name, artifact.id) not in timed else 0
            if report.front_door in counting:
                # The front door counts the requests, and knows neither tokens nor those that
                # were sent past it, which count toward no use (decided 2027-01-01).
                add_usage(session, artifact, report.name, agent_name, now,
                          tokens_in=m.tokens_in, tokens_out=m.tokens_out,
                          seconds_loaded=seconds)
            elif m.requests is None:
                # No request counter (issue 105): token counters that grew since the last
                # report, or a poll that finds the model busy, count as one use for this
                # report (an estimate: at least one request); the tokens are kept.
                used = (m.busy or m.tokens_in > 0 or m.tokens_out > 0
                        or (report.name, artifact.id) in busy)
                add_usage(session, artifact, report.name, agent_name, now,
                          requests=1 if used else 0,
                          tokens_in=m.tokens_in, tokens_out=m.tokens_out,
                          seconds_loaded=seconds,
                          estimated=used)
            else:
                add_usage(session, artifact, report.name, agent_name, now,
                          requests=m.requests, tokens_in=m.tokens_in, tokens_out=m.tokens_out,
                          seconds_loaded=seconds)
        _profile(session, agent_id, host, report, served)
    session.commit()


def listed(engines: object) -> set[str]:
    """The names of the engines an agent's config lists (`engines` in its hello, or in
    harbor.yml for the local agent)."""
    return {str(e["name"]) for e in engines or () if isinstance(e, dict) and e.get("name")}


def forget(session: Session, agent: Agent | None, keep: set[str]) -> list[str]:
    """Drop what an agent's engines reported for every engine its config no longer lists
    (issue 178): their loaded models, their status and the engine profiles their reports
    made. Such an engine is not watched any more, so no report would ever replace its last
    one. An engine still listed keeps its last report whether it answers or not (fail safe);
    hand-written profiles (no agent) are left as they are. Returns the engines dropped;
    the caller commits."""
    agent_id = agent.id if agent else None

    def mine(column):
        return column.is_(None) if agent_id is None else column == agent_id

    dropped: set[str] = set()
    for model in (EngineState, EngineStatus, FrontDoorWorkload,
                  *((EngineProfile,) if agent_id else ())):
        for row in session.scalars(select(model).where(mine(model.agent_id))):
            if row.engine not in keep:
                dropped.add(row.engine)
                session.delete(row)
    if dropped:
        log.info("%s no longer lists %s: its last engine report is dropped",
                 agent.name if agent else "the local agent", ", ".join(sorted(dropped)))
    return sorted(dropped)


def _status(session: Session, agent_id: int | None, report: EngineReport,
            now: dt.datetime) -> None:
    """Keep how the engine is reached and whether it answered, reachable or not: the
    Engines page shows it. Its loaded models stay in EngineState, which this never touches."""
    row = session.scalars(select(EngineStatus).where(
        EngineStatus.agent_id.is_(None) if agent_id is None else
        EngineStatus.agent_id == agent_id, EngineStatus.engine == report.name)).first()
    if row is None:
        row = EngineStatus(agent_id=agent_id, engine=report.name)
        session.add(row)
    loads = report.loads if isinstance(report.loads, str) else None
    activity = report.activity if report.activity in ACTIVITY else None
    # Display text, cut to the columns; the web UI link is kept whole or not at all.
    if row.url != report.url or row.type != report.type:
        row.discovered = None
        row.discovery_polls = 0  # a previously refreshed URL may return
        row.capabilities = row.behind = None
    if row.type != report.type and report.type == FRONT_DOOR:
        row.answered = None   # what answered was another engine, which has no workloads
    row.type = limits.cut(report.type, EngineStatus.type) or "unknown"
    row.url = limits.cut(report.url, EngineStatus.url)
    row.ui_url = web_url(report.ui_url)
    row.activity = activity
    row.loads = limits.cut(loads, EngineStatus.loads)
    row.reachable = report.reachable
    row.error = None if report.reachable else limits.cut(report.error, EngineStatus.error)
    row.seen = now
    if report.reachable:
        row.answered = now
        row.capabilities = report.capabilities
        row.behind = None if report.behind is None else [
            {"name": e.name, "type": e.type, "reachable": e.reachable,
             "others": None if not e.told else "unknown" if e.others is None else "known"}
            for e in report.behind]
    refresh.note_front_door(session, row, report.front_door)
    if row.type == "omlx" and (row.refreshed_change or row.front_door):
        seen = {(m.tier, m.dir) for m in report.models
                if report.reachable and m.discovered is True and m.tier and m.dir}
        refresh.check_inventory(session, row, seen)


def _profile(session: Session, agent_id: int | None, host: str, report: EngineReport,
             served: Artifact | None) -> None:
    """Engine profiles come from the agent's reports: the one an engine serves now is
    active. A profile written by hand (no agent) is left as it is."""
    if agent_id is None:
        return
    rows = session.scalars(select(EngineProfile).where(
        EngineProfile.agent_id == agent_id, EngineProfile.engine == report.name)).all()
    if report.type == FRONT_DOOR:
        # Berth reports the files actually in use across its engines; an inferred
        # always-active profile would pull the entire legacy dependency graph back in.
        for row in rows:
            row.active = False
        return
    name = report.profile or "reported"
    current = next((r for r in rows if r.name == name), None)
    if current is None and served is not None:
        current = EngineProfile(host=host, engine=report.name, name=name, agent_id=agent_id)
        session.add(current)
    for r in rows:
        r.active = False
    if current is not None:
        current.artifact_id = served.id if served else None
        current.active = served is not None
        current.settings = {"loads": report.loads, "type": report.type}


STALE_INTERVALS = 3   # reports missed before an engine's last report is called stale


def status(seen: dt.datetime | None, reachable: bool, now: dt.datetime,
           interval_s: float) -> str:
    """What the Engines page says of one engine: `not reported` (its agent lists it and has
    sent no report), `stale` (no report for STALE_INTERVALS engine intervals: its agent
    stopped reporting; the last report still guards, fail safe), `not reachable` (the
    last report says it did not answer) or `reachable`."""
    if seen is None:
        return "not reported"
    if (now - seen).total_seconds() > STALE_INTERVALS * interval_s:
        return "stale"
    return "reachable" if reachable else "not reachable"


def needs_user(session: Session, job: TransferJob, interval_s: float,
               now: dt.datetime) -> bool:
    """Whether something no coming report ends keeps a copy that `job` replaces in use, so that
    somebody has to act: a load that a front door keeps resident, a load by the last report of
    an engine that has gone quiet (`stale` above), or an engine profile written by hand."""
    from modelharbor.tiers import dispatch
    from modelharbor.tiers.state import InUse, with_dependencies

    twice = reported_twice(session)
    direct: dict[int, list[InUse]] = {}
    for row in session.scalars(select(EngineState).where(
            EngineState.loaded.is_(True), EngineState.artifact_id.is_not(None),
            counted(EngineState.agent_id))):
        # Its rows are written anew by each report in which the engine answered.
        if (row.agent_id, row.engine, row.artifact_id) not in twice and (
                row.resident or status(row.seen, True, now, interval_s) == "stale"):
            direct.setdefault(row.artifact_id, []).append(
                InUse("loaded", row.engine, drafts=not row.scoped))
    for p in session.scalars(select(EngineProfile).where(
            EngineProfile.active.is_(True), EngineProfile.agent_id.is_(None),
            EngineProfile.artifact_id.is_not(None))):
        direct.setdefault(p.artifact_id, []).append(InUse("profile", f"{p.engine}/{p.name}"))
    if not direct:
        return False
    kept = with_dependencies(session, direct)
    return any(c.artifact_id in kept for c in dispatch.changed_copies(session, job))


def counted(agent_id: ColumnElement) -> ColumnElement[bool]:
    """Rows (EngineState, EngineProfile) whose reports count: the local agent's, hand-written
    ones, and those of every agent whose last hello was not refused for its protocol. A
    refused agent's are kept but ignored (issue 153), so the in-use guard never rests on the
    word of an agent the service refuses; a quiet agent's still count (fail safe)."""
    return or_(agent_id.is_(None),
               agent_id.not_in(select(Agent.id).where(Agent.refused.is_(True))))


def loaded_ids(session: Session) -> set[int]:
    """Artifacts an engine reports loaded, by any agent not refused for its protocol,
    including reports from agents that have gone quiet (fail safe)."""
    return {i for i in session.scalars(select(EngineState.artifact_id).where(
        EngineState.loaded.is_(True), counted(EngineState.agent_id))) if i is not None}


def requests_since(session: Session, since: dt.datetime) -> dict[int, int]:
    """Requests per artifact since `since`: hourly counts plus usage events from clients,
    without ModelKnots' tests."""
    counts: dict[int, int] = {}
    for artifact_id, n in session.execute(
            select(UsageHour.artifact_id, func.sum(UsageHour.requests - UsageHour.tests))
            .where(UsageHour.hour >= _hour(since)).group_by(UsageHour.artifact_id)):
        counts[artifact_id] = counts.get(artifact_id, 0) + int(n or 0)
    for artifact_id, n in session.execute(
            select(UsageEvent.artifact_id, func.count()).where(UsageEvent.at >= since)
            .group_by(UsageEvent.artifact_id)):
        counts[artifact_id] = counts.get(artifact_id, 0) + int(n or 0)
    return counts

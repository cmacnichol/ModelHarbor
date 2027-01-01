"""Build policy-engine inputs from config and the catalog."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.models import (
    Agent,
    Artifact,
    Copy,
    CopyState,
    DependencyKind,
    EngineProfile,
    EngineState,
    FrontDoorWorkload,
    RevisionEvent,
    Tier,
    TierRole,
)
from modelharbor.config import GB
from modelharbor.tiers import access, release, reuse
from modelharbor.tiers.engines import (
    counted,
    front_doors,
    holder,
    older_revisions,
    reported_twice,
    workload_use,
)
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


def unknown_load(session: Session) -> str | None:
    """The single serving tier is the only place engines read models (issue 181).
    An unidentified load guards that tier without attributing use to any artifact."""
    row = session.scalars(select(EngineState).where(
        EngineState.loaded.is_(True), EngineState.artifact_id.is_(None),
        counted(EngineState.agent_id)).order_by(EngineState.id).limit(1)).first()
    if row:
        return (f"{holder(row, set(front_doors(session)))} has an unknown loaded model "
                f"({row.model}) on the serving tier")
    return None


def tier_spec(t: Tier, free: int | None = None, total: int | None = None,
              unknown: str | None = None) -> TierSpec:
    """The policy engine's view of one tier, with the free and total bytes of its disk when
    they are known (only the archive tier's policy reads them)."""
    return TierSpec(
        name=t.name,
        level=t.level,
        budget_bytes=int(t.budget_gb * GB) if t.budget_gb is not None else None,
        high_water=t.high_water,
        low_water=t.low_water,
        role=t.role,  # type: ignore[arg-type]
        unknown_load=unknown,
        free_bytes=free,
        total_bytes=total,
    )


def tier_specs(session: Session) -> list[TierSpec]:
    out = []
    for t in list_tiers(session):
        free, total = reported_space(session, t) if t.role == TierRole.archive else (None, None)
        unknown = unknown_load(session) if t.role == TierRole.serving else None
        out.append(tier_spec(t, free, total, unknown))
    return out


@dataclass(frozen=True)
class InUse:
    """One reason an artifact is in use (CONTEXT.md, "In use")."""

    kind: Literal["loaded", "profile", "workload", "dependency"]
    name: str  # the engine, "engine/profile", the workload, or the artifact that needs it
    # Whether every linked draft is in use too: legacy engine reports do not identify their
    # loaded drafts. Not part of the reason itself, so it never lists one twice.
    drafts: bool = field(default=True, compare=False)


def in_use_reasons(session: Session,
                   loaded_ids: set[int] | None = None) -> dict[int, list[InUse]]:
    """Why each artifact is in use, directly: reported loaded, or pointed to by a front
    door's workload or an active engine profile. A workload also keeps the draft it would be
    served with, loaded or not, so the front door can load it while this service is down.
    The in-use guard reads the same rows (in_use_ids);
    dependencies are added by dependency_reasons and, for the guard, the policy engine."""
    out: dict[int, list[InUse]] = {}

    def add(artifact_id: int | None, reason: InUse) -> None:
        if artifact_id is not None and reason not in out.setdefault(artifact_id, []):
            out[artifact_id].append(reason)

    for i in loaded_ids or ():
        add(i, InUse("loaded", "an engine"))
    # Engines' reports (docs/host-agent.md, step 10), by any agent, quiet ones included;
    # not those of an agent refused for its protocol (engines.counted), nor a load the
    # engine's front door reports too, with the drafts it uses. A model a front door did not
    # load is here as well: it does not say which drafts that one uses.
    twice, doors = reported_twice(session), set(front_doors(session))
    for row in session.scalars(select(EngineState).where(
            EngineState.loaded.is_(True), EngineState.scoped.is_not(True),
            counted(EngineState.agent_id))):
        if (row.agent_id, row.engine, row.artifact_id) not in twice:
            add(row.artifact_id, InUse("loaded", holder(row, doors)))
    for artifact, reason in front_door_use(session):
        add(artifact.id, reason)
    for p in session.scalars(select(EngineProfile).where(
            EngineProfile.active.is_(True), counted(EngineProfile.agent_id))):
        # A profile an agent's report made; one written by hand (no agent) always counts.
        if p.agent_id is None or (p.agent_id, p.engine, p.artifact_id) not in twice:
            add(p.artifact_id, InUse("profile", f"{p.engine}/{p.name}"))
    return out


def front_door_use(session: Session) -> list[tuple[Artifact, InUse]]:
    """What the front doors' last reports keep in use: the exact artifacts they have loaded
    or loading, and what their workloads point to (ADR 0007)."""
    out = [(row.artifact, InUse("loaded", row.engine, drafts=False))
           for row in session.scalars(select(EngineState).where(
               EngineState.loaded.is_(True), EngineState.scoped.is_(True),
               counted(EngineState.agent_id))) if row.artifact is not None]
    for w in session.scalars(select(FrontDoorWorkload).where(
            counted(FrontDoorWorkload.agent_id)).order_by(FrontDoorWorkload.name)):
        out += workload_use(session, w.name, w.alias, w.draft)
    return out


def in_use_ids(session: Session, loaded_ids: set[int] | None = None) -> set[int]:
    """Artifacts in use: reported loaded, or pointed to by a workload or an active engine
    profile, including the dependencies they use."""
    return set(with_dependencies(session, in_use_reasons(session, loaded_ids)))


def with_dependencies(session: Session,
                      direct: dict[int, list[InUse]]) -> dict[int, list[InUse]]:
    """`direct` plus, for everything an in-use artifact needs (transitively), a dependency
    reason naming the artifact that needs it: the closure the policy engine's in-use guard
    takes (Planner._in_use_closure).

    While an engine that names no dependencies has the model loaded, the older revisions of a
    dependency count too: an update moved the link, and the engine may still read the files
    it replaces in place. A front door names the exact revisions itself."""
    from modelharbor.catalog.models import Dependency

    needs: dict[int, list[tuple[int, DependencyKind]]] = {}
    for d in session.scalars(select(Dependency)):
        needs.setdefault(d.artifact_id, []).append((d.requires_id, d.kind))
    labels = {a.id: a.label for a in session.scalars(select(Artifact))}
    out = {k: list(v) for k, v in direct.items()}
    seen: set[tuple[int, bool, bool]] = set()
    stack = [(i, any(r.drafts for r in reasons),
              any(r.drafts and r.kind == "loaded" for r in reasons))
             for i, reasons in direct.items()]
    while stack:
        user, drafts, loaded = stack.pop()
        if (user, drafts, loaded) in seen:
            continue
        seen.add((user, drafts, loaded))
        for dep, kind in needs.get(user, []):
            if kind == DependencyKind.draft and not drafts:
                continue
            reason = InUse("dependency", labels.get(user, "?"), drafts=drafts)
            older = [a.id for a in older_revisions(session, session.get_one(Artifact, dep))
                     ] if loaded else []
            for i in (dep, *older):
                if reason not in out.setdefault(i, []):
                    out[i].append(reason)
            stack.append((dep, drafts, loaded))
    return out


def _pending_copies(session: Session) -> dict[int, set[str]]:
    """Destinations still waiting on a proposal or an approved copy."""
    from modelharbor.catalog.models import JobState, TransferJob

    pending: dict[int, set[str]] = {}
    for art_id, dest in session.execute(
        select(TransferJob.artifact_id, Tier.name).join(Tier, Tier.id == TransferJob.tier_id)
        .where(TransferJob.op == "copy", TransferJob.state.in_(
            (JobState.proposed, JobState.queued)))
    ):
        pending.setdefault(art_id, set()).add(dest)
    return pending


def _on(a: Artifact, state: CopyState) -> set[str]:
    """The tiers where the artifact's copy is in `state`."""
    return {c.tier.name for c in a.copies if c.state == state}


def artifact_views(session: Session, loaded_ids: set[int] | None = None) -> list[ArtifactView]:
    """`loaded_ids` are artifacts engines report as loaded (agents, phase 1)."""
    rows = session.scalars(
        select(Artifact).options(
            selectinload(Artifact.copies).selectinload(Copy.tier),
            selectinload(Artifact.dependencies),
            selectinload(Artifact.assigned_tier),
            selectinload(Artifact.files),
        # The worker keeps one session across jobs: read copies as they are now, not as
        # this session first loaded them.
        ).execution_options(populate_existing=True)
    ).all()
    labels = {a.id: a.label for a in rows}
    direct = in_use_reasons(session, loaded_ids)
    busy = with_dependencies(session, direct)
    releasable = release.front_door_only(session, direct)
    itself = {i for i, reasons in direct.items() if any(r.kind != "dependency" for r in reasons)}
    pending = _pending_copies(session)
    # Where an older revision of each alias has a verified copy: what a copy of the current
    # artifact there replaces in place (jobs.replaced_copies; rule 12). A copy that stopped
    # while it replaced the files left both revisions partial there (dispatch._spoil), and
    # that replacement is still to be finished.
    older: dict[tuple[str, str], set[str]] = {}
    spoiled: dict[tuple[str, str], set[str]] = {}
    replaced: dict[tuple[str, str], list[Copy]] = {}   # their copies, for `kept`
    current = {(a.alias, a.repo): a for a in rows if not a.superseded}
    # When each artifact last became the current revision.
    since: dict[int, dt.datetime] = dict(session.execute(
        select(RevisionEvent.artifact_id, func.max(RevisionEvent.became_current))
        .where(RevisionEvent.became_current.is_not(None))
        .group_by(RevisionEvent.artifact_id)).all())

    def displaced(a: Artifact) -> set[str]:
        new = current.get((a.alias, a.repo))
        became = since.get(new.id) if new is not None else None
        if not a.superseded or became is None:
            return set()
        return {c.tier.name for c in a.copies if c.verified_at and c.verified_at <= became}

    def kept(a: Artifact) -> dict[str, int]:
        have = _on(a, CopyState.verified)
        by_tier: dict[str, list[Copy]] = {}
        for c in replaced.get((a.alias, a.repo), ()) if not a.superseded else ():
            if c.tier.name not in have:
                by_tier.setdefault(c.tier.name, []).append(c)
        sizes = {t: reuse.unchanged_bytes(a, copies) for t, copies in by_tier.items()}
        return {t: n for t, n in sizes.items() if n}

    for a in rows:
        if a.superseded:
            replaced.setdefault((a.alias, a.repo), []).extend(a.copies)
            for state, held in ((CopyState.verified, older), (CopyState.partial, spoiled)):
                held.setdefault((a.alias, a.repo), set()).update(_on(a, state))
    return [
        ArtifactView(
            alias=a.label,
            bytes=a.total_bytes or 0,
            policy=a.storage_policy.value,  # type: ignore[arg-type]
            home=a.assigned_tier.name if a.assigned_tier else None,
            copies={c.tier.name: c.state.value for c in a.copies},  # type: ignore[misc]
            deps=[labels[d.requires_id] for d in a.dependencies if d.requires_id in labels],
            required_deps=[labels[d.requires_id] for d in a.dependencies
                           if d.requires_id in labels and d.kind != DependencyKind.draft],
            optional_deps={labels[d.requires_id] for d in a.dependencies
                           if d.requires_id in labels and d.kind == DependencyKind.voice},
            in_use=a.id in itself,
            dependency_in_use=a.id in busy and a.id not in itself,
            releasable=a.id in releasable and release.leaving(a),
            protected=a.protected,
            superseded=a.superseded,
            held=a.held,
            replaced_by=(current[a.alias, a.repo].label
                         if a.superseded and (a.alias, a.repo) in current else None),
            displaced=displaced(a),
            last_used=a.last_used,
            hot_since=next(
                (c.verified_at for c in a.copies if c.tier.role == TierRole.serving), None
            ),
            local=a.source == "local",
            archive_approved=bool(a.archive_approved),
            removed=a.removed,
            lock_complete=bool(a.revision) and bool(a.files)
            and all(f.sha256 for f in a.files),
            update_approved=bool(a.update_approved) and not a.superseded,
            pending_copies=pending.get(a.id, set()),
            older_on=[] if a.superseded else sorted(
                older.get((a.alias, a.repo), set())
                | spoiled.get((a.alias, a.repo), set()) & _on(a, CopyState.partial)),
            extras={c.tier.name: sum(f["size"] for f in c.extra_files)
                    for c in a.copies if c.extra_files},
            lacks={c.tier.name: c.lacking for c in a.copies if c.lacking},
            kept=kept(a),
        )
        for a in rows
    ]


def as_automatic(view: ArtifactView) -> ArtifactView:
    """The view of an artifact in the library once it is set to automatic. Only retired and
    removed ones are releasable (release.leaving), and it is then no longer retired."""
    return replace(view, policy="cached", home=None,
                   releasable=view.releasable and view.removed)


def _copier_lacks(agent: Agent, source: Tier, dest: Tier) -> str | None:
    """What keeps a host agent from copying `source` to `dest` by its configuration, or None
    when it may: its last report maps both tiers, and it may write `dest` by access.read_only
    (neither its agent.yml nor the Tiers page has `dest` read-only for it), the rule
    dispatch.runner routes by. An agent that has not said hello yet has reported no map: it
    is given the benefit of the doubt for the map, not for the Tiers page's setting."""
    tiers = agent.tiers or {}
    lacks = [] if agent.last_hello is None else [
        f"does not have {t.name} in its agent.yml" for t in (source, dest)
        if t.name not in tiers]
    if agent.last_hello is None or dest.name in tiers:
        why = access.read_only(dest, agent)
        if why is not None:
            lacks.append(f"has {dest.name} read-only"
                         + ("" if why == access.AGENT_YML else f" ({why})"))
    return " and ".join(lacks) or None


def _may_download(dest: Tier) -> bool:
    """A configured agent could write `dest`: the local agent ticked there, or its host agent
    (not revoked) mapping it, or not having reported its map yet; in each case one that does
    not have it read-only (access.configured_writer)."""
    return access.configured_writer(dest, None) or (
        dest.agent is not None and access.configured_writer(dest, dest.agent))


def no_copy_routes(session: Session) -> dict[tuple[str, str], str]:
    """`copy_routing`'s second half: the pairs no configured agent copies between."""
    return copy_routing(session)[1]


def copy_routing(session: Session) -> tuple[frozenset[tuple[str, str]],
                                            dict[tuple[str, str], str]]:
    """The pairs of tiers (source, destination) some configured agent copies between, and
    for the other pairs where a download could run (below), why none does. A pair in
    neither has no configured agent that writes its destination.

    The second: (source tier, destination tier) -> why no configured agent copies between them, for
    every ordered pair of tiers where none does (issue 33; docs/tiering.md, "Copy routing").

    The candidates are those `dispatch.runner` tries for a copy: the destination tier's
    agent, the source tier's agent, and the local agent when both tiers have Local agent
    ticked (as their agent or as the fallback), each only where it may write the destination
    by access.read_only (agent.yml, or the Tiers page's read-only setting), as in the routing.
    This reads configuration, not the moment: an agent that is not connected, or whose last
    read or write check failed, still counts, so a restart or a dropped share does not turn
    copies into downloads; the copy waits with the reason instead. A revoked agent does not
    count. A pair is listed only when a configured agent could write the destination, so that
    a download could run there."""
    tiers = list_tiers(session)
    out: dict[tuple[str, str], str] = {}
    routes: set[tuple[str, str]] = set()
    for dest in tiers:
        for source in tiers:
            if source.id == dest.id:
                continue
            notes: list[str] = []
            local_writes = access.configured_writer(dest, None)
            routed = source.local_agent and local_writes
            seen: set[int] = set()
            for agent in (dest.agent, source.agent):
                if routed or agent is None or agent.id in seen or agent.revoked:
                    continue
                seen.add(agent.id)
                lacks = _copier_lacks(agent, source, dest)
                if lacks is None:
                    routed = True
                else:
                    notes.append(f"{agent.name} {lacks}")
            if routed:
                routes.add((source.name, dest.name))
            if routed or not _may_download(dest):
                # A copy that can run, or a destination no configured agent writes, where a
                # download could not run either: the copy stays, and waits with its reason.
                continue
            if source.local_agent or dest.local_agent:
                if not source.local_agent or not dest.local_agent:
                    off = source if not source.local_agent else dest
                    notes.append(f"the local agent does not work {off.name}")
                else:  # it works both, and has dest read-only
                    notes.append(f"the local agent has {dest.name} read-only "
                                 f"({access.read_only(dest, None)})")
            mapped = dest.agent is not None and not dest.agent.revoked and \
                source.name not in (dest.agent.tiers or {})
            if mapped:
                what = (f"the serving tier {source.name}" if source.role == TierRole.serving
                        else source.name)
                notes.append(f"map {what} on {dest.agent.name}'s agent "
                             "(`read_only: true` is enough)")
            head = f"no agent reads {source.name} and writes {dest.name}"
            out[(source.name, dest.name)] = head + (": " + "; ".join(notes) if notes else "")
    return frozenset(routes), out

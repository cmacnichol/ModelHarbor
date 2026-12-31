"""The service half of views (issue 268; docs/host-agent.md, "Views for builds oMLX cannot
reach"): which builds on the serving tier need one, who makes them and which exist. The
service opens no tier folder: a view counts only while an agent's last report has it.

`Copy.views` holds what is known for one copy, by build folder (the drafter's
`<build>-mtp` is one of its own):

    {"names": {"mlx-8bit": "<view>"},   # those that may be on disk
     "ready": ["mlx-8bit"],             # those that are there, by the last report
     "problems": {"mlx-8bit": "why"},   # those the agent could not make
     "made": true}                      # this copy, or the one it replaced, had one before
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import secrets
from collections.abc import Collection, Iterable

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, object_session

from modelharbor.agent.spec import VIEWS
from modelharbor.agent.views import ViewFile, ViewSpec
from modelharbor.catalog.folders import folder_key
from modelharbor.catalog.models import (
    CLAIMED_JOB_STATES,
    Agent,
    Artifact,
    Copy,
    CopyState,
    Dependency,
    DependencyKind,
    Tier,
    TierRole,
    TransferJob,
    utcnow,
)
from modelharbor.config import Settings
from modelharbor.sources.variants import MTP_SUFFIX, build_folder

LEASE_S = 120.0                     # a pass only looks at files and makes links
TOKENIZER = "tokenizer-compat"      # its files stand in for the build's own of the same name
LABEL_MAX, PROBLEM_MAX = 80, 300


# ------------------------------------------------------------------ what a view is
def _builds(artifact: Artifact) -> list[str]:
    """The folders of its library folder that get a view each: the build and its drafter."""
    build = build_folder(f.path for f in artifact.files)
    if artifact.format == "gguf" or not build:
        return []
    # The only other folder there can be is its drafter's (`build_folder`).
    drafter = {top for f in artifact.files if (top := f.path.partition("/")[0]) != build
               and f.path.lower() == f"{top.lower()}/config.json"}
    return [build, *sorted(drafter)]


def names(artifact: Artifact) -> dict[str, str]:
    """The view of each such folder. oMLX names a model, and keeps its settings, by the folder
    name, so it is unique for the repository, the build and the alias, and an update of the
    alias keeps it."""
    builds = _builds(artifact)
    if not builds:
        return {}
    folder, build = artifact.library_folder, builds[0]
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{folder.rsplit('/', 1)[-1]}-{build}")
    unique = hashlib.sha256("\n".join((folder, build, artifact.alias)).encode()).hexdigest()[:10]
    name = f"{label.lstrip('.-')[:LABEL_MAX]}-{unique}"
    return {b: name if b == build else name + MTP_SUFFIX for b in builds}


def contents(artifact: Artifact, build: str,
             lacking: Collection[str] = ()) -> tuple[ViewFile, ...]:
    """The links of one build's view, but for the files the copy is `lacking`. The files in
    its `tokenizer-compat` folder are shown at the top, in place of those with the same name
    there."""
    own: dict[str, ViewFile] = {}
    instead: dict[str, ViewFile] = {}
    for f in sorted(artifact.files, key=lambda f: f.path):
        top, _, rel = f.path.partition("/")
        if top != build or not rel or f.path in lacking:
            continue
        inner, _, name = rel.partition("/")
        if inner == TOKENIZER and name:
            instead[folder_key(name)] = ViewFile(name, f.path, f.size or 0)
        else:
            own[folder_key(rel)] = ViewFile(rel, f.path, f.size or 0)
    return tuple((own | instead).values())


# ------------------------------------------------------------------ what is known
def _known(row: Copy | None) -> dict:
    kept = (row.views if row is not None else None) or {}
    return {"names": dict(kept.get("names") or {}), "ready": list(kept.get("ready") or []),
            "problems": dict(kept.get("problems") or {}), "made": bool(kept.get("made"))}


def shown(row: Copy | None, build: str) -> str | None:
    """The name of the build's view, when the last report has it."""
    kept = _known(row)
    return kept["names"].get(build) if build in kept["ready"] else None


def any_shown(row: Copy) -> bool:
    return bool(_known(row)["ready"])


def problem(row: Copy | None, build: str) -> str | None:
    return _known(row)["problems"].get(build)


def take_back(session: Session, job: TransferJob) -> None:
    """`job` may now change its files, and its agent takes away every view that leads to one
    first: none of those counts until it is reported again."""
    from modelharbor.tiers import dispatch
    from modelharbor.tiers.jobs import REPAIR

    tier = job.tier
    if tier.role != TierRole.serving:
        return
    changed = {c.id: c for c in dispatch.changed_copies(session, job)}

    def files(folder: str | None, paths: Iterable[str]) -> set[str]:
        return set() if folder is None else {folder_key(f"{folder}/{p}") for p in paths}

    def listed(artifact: Artifact) -> set[str]:
        return {f.path for f in artifact.files}

    # A repair writes the files its copy lacks, which that copy's own view does not lead to:
    # the model stays offered, and the pass after the job links them.
    touched = files(job.artifact.library_folder, dispatch.repairs(session, job)
                    if job.op == REPAIR else listed(job.artifact))
    for row in changed.values() if job.op != REPAIR else ():
        touched |= files(dispatch.folder_of(row), listed(row.artifact))
    for row in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
        kept = _known(row)
        if kept["ready"] and (row.id in changed or files(
                dispatch.folder_of(row), listed(row.artifact) - row.lacking.keys()) & touched):
            row.views = kept | {"ready": []}


def placed(row: Copy, replaced: Iterable[Copy]) -> None:
    """New files are in place, so the copy's views are still to be made."""
    if any(_known(c)["made"] for c in (row, *replaced)):
        row.views = {"names": _known(row)["names"], "ready": [], "problems": {}, "made": True}
    else:
        row.views = None


def in_the_way(session: Session, job: TransferJob, agent: Agent | None) -> str | None:
    """Why this agent must not run a job on the serving tier: a build in a folder the job works
    in may have a view, and the agent does not know to take it away first. A removal works in
    the folder its copy is recorded in, which an older record can have elsewhere."""
    from modelharbor.tiers import dispatch

    if agent is None or job.tier.role != TierRole.serving or dispatch.supports(agent, VIEWS):
        return None
    copies = session.scalars(select(Copy).where(Copy.tier_id == job.tier_id)).all()
    changed = {c.id for c in dispatch.changed_copies(session, job)} | {
        c.id for c in copies if c.artifact_id == job.artifact_id}
    library = job.artifact.library_folder
    folders = {folder_key(library)} | {
        folder_key(dispatch.folder_of(c) or library) for c in copies if c.id in changed}
    for row in copies:
        if _known(row)["names"] and folder_key(dispatch.folder_of(row) or library) in folders:
            return (f"does not know the view of {row.artifact.alias} on {job.tier.name}, which "
                    "must go before its files change: upgrade it")
    return None


# ------------------------------------------------------------------ one pass
def held(session: Session, now: dt.datetime | None = None) -> set[int]:
    """Tiers an agent is making views on: no job starts there meanwhile."""
    return set(session.scalars(select(Tier.id).where(Tier.views_until > (now or utcnow()))))


def _drafts(session: Session) -> set[int]:
    """The artifacts an MLX model has as its draft."""
    return set(session.scalars(select(Dependency.requires_id).join(
        Artifact, Artifact.id == Dependency.artifact_id).where(
        Dependency.kind == DependencyKind.draft, Artifact.format == "mlx")))


def possible(artifact: Artifact, build: str, tier: Tier, settings: Settings) -> bool:
    """Whether a view of the build comes by itself once the artifact has a verified copy on
    `tier`, or with the one it has: `_wanted` picks that copy, the build has a view's name,
    and an agent makes views there. The front door waits for it, so when in doubt: no."""
    from modelharbor.tiers import dispatch

    if build not in names(artifact) or not dispatch.may_run(tier, VIEWS, settings):
        return False
    if any(c.tier_id == tier.id and c.state == CopyState.verified
           and dispatch.folder_of(c) is None for c in artifact.copies):
        return False   # recorded outside the tier root: no pass looks at it
    session = object_session(artifact)
    return artifact.format == "mlx" or (
        session is not None and artifact.id in _drafts(session))


def _wanted(session: Session, tier: Tier) -> list[tuple[Copy, dict[str, str]]]:
    """The verified copies that need views, with their names by build. Only what the front
    door could be offered: a model oMLX serves or a draft of one, out of its reach."""
    from modelharbor.catalog import serving

    drafts = _drafts(session)
    out = []
    for row in session.scalars(select(Copy).where(
            Copy.tier_id == tier.id, Copy.state == CopyState.verified,
            Copy.path_mismatch.is_not(True)).order_by(Copy.id)):
        art = row.artifact
        if not serving.available(art, tier) or not (art.format == "mlx" or art.id in drafts):
            continue
        mine = {b: n for b, n in names(art).items()
                if serving.out_of_reach(art, tier, b) is not None}
        if mine:
            out.append((row, mine))
    return out


def claim(session: Session, settings: Settings, agent: Agent | None, force: bool = False,
          now: dt.datetime | None = None) -> dict | None:
    """One pass over the serving tier's views for the agent (None: the local agent) that
    writes there, or None: not its work, a job has the tier, or nothing to do. `force`: it
    just started or ran a job, so it looks even when nothing seems to be missing. The tier is
    held for LEASE_S or until the report."""
    from modelharbor.tiers import dispatch, roots

    now = now or utcnow()
    tier = session.scalar(select(Tier).where(Tier.role == TierRole.serving))
    if tier is None:
        return None
    who, _ = dispatch.tier_runner(tier, dispatch.WRITE, VIEWS, settings, now)
    if who is None or who.agent_id != (agent.id if agent else None):
        return None
    wanted = _wanted(session, tier)
    if not force and all(b in _known(row)["ready"] or problem(row, b)
                         for row, mine in wanted for b in mine):
        return None
    busy = select(TransferJob.id).where(
        TransferJob.state.in_(CLAIMED_JOB_STATES),
        or_(TransferJob.tier_id == tier.id, TransferJob.source_tier_id == tier.id))
    token = secrets.token_hex(16)
    got = session.execute(
        update(Tier).where(Tier.id == tier.id, ~busy.exists(),
                           or_(Tier.views_until.is_(None), Tier.views_until <= now))
        .values(views_claim=token, views_until=now + dt.timedelta(seconds=LEASE_S))
        .execution_options(synchronize_session=False))
    session.commit()
    if got.rowcount != 1:
        return None
    session.refresh(tier)
    if session.scalar(busy) is not None:   # claimed in the same moment
        _let_go(session, tier, token)
        return None
    for row, mine in wanted:   # from now on one may be there, whatever is reported
        kept = _known(row)
        row.views = kept | {"names": mine, "ready": [b for b in kept["ready"] if b in mine]}
    keep = {n for row in session.scalars(select(Copy).where(
        Copy.tier_id == tier.id, Copy.state != CopyState.missing))
        for n in names(row.artifact).values()}
    session.commit()
    return {"claim": token, "tier": tier.name, "folder": roots.folder(tier),
            "marker": tier.marker_id if tier.marker_written or agent else None,
            "lease_s": LEASE_S, "keep": sorted(keep),
            "views": [ViewSpec(name, dispatch.folder_of(row) or "",
                               contents(row.artifact, build, row.lacking)).to_dict()
                      for row, mine in wanted for build, name in mine.items()]}


def _let_go(session: Session, tier: Tier, token: str) -> bool:
    got = session.execute(
        update(Tier).where(Tier.id == tier.id, Tier.views_claim == token)
        .values(views_claim=None, views_until=None)
        .execution_options(synchronize_session=False))
    session.commit()
    session.refresh(tier)
    return got.rowcount == 1


def report(session: Session, token: str, made: Iterable[str], problems: dict[str, str],
           now: dt.datetime | None = None) -> bool:
    """What the pass left. False, and nothing is kept, when the tier is no longer held for it:
    a job may have started since, and the next pass looks again."""
    tier = session.scalar(select(Tier).where(Tier.views_claim == token)) if token else None
    if tier is None or tier.views_until is None or tier.views_until <= (now or utcnow()):
        return False
    there, new = set(made), False
    for row in session.scalars(select(Copy).where(Copy.tier_id == tier.id)):
        kept = _known(row)
        if not kept["names"] or row.state != CopyState.verified:
            continue
        ready = [b for b, n in kept["names"].items() if n in there]
        if set(ready) - set(kept["ready"]):
            new = True
            row.discovery_id = secrets.token_hex(16)   # oMLX has not listed this one yet
        row.views = kept | {
            "ready": ready, "made": kept["made"] or bool(ready),
            "problems": {b: str(problems.get(n) or "it was not made")[:PROBLEM_MAX]
                         for b, n in kept["names"].items() if b not in ready}}
    if new:
        tier.serving_change = secrets.token_hex(16)   # have oMLX look at its folders again
    return _let_go(session, tier, token)

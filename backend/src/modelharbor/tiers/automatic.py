"""Setting several artifacts to automatic at once: what it would do, and doing it
(docs/tiering.md, "Setting several to automatic").

The preview evaluates the policy engine twice on what was read once, as things are and as if
the artifacts were automatic, and shows what the next pass would do differently. It writes
nothing: no job, no assignment, no lock. It covers that one pass, and things may change before
the user confirms.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog.follow import becoming_automatic, dependents
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    CopyState,
    JobState,
    TierRole,
    TransferJob,
)
from modelharbor.tiers import automation as auto
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.policy import Action, Blocked, Proposal

# What becomes of an action the change causes: an agent may start it at once, it waits for the
# user's approval, or the pass makes no job for it (`Caused.note` says why).
Start = Literal["now", "approval", "later"]


@dataclass(frozen=True)
class Caused:
    action: Action
    start: Start
    note: str | None = None


@dataclass
class Preview:
    models: list[Artifact]
    refusals: list[str]
    settings: auto.Automation
    dependencies: list[str] = field(default_factory=list)   # they become automatic with them
    caused: list[Caused] = field(default_factory=list)
    blocked: list[Blocked] = field(default_factory=list)
    withdrawn: list[TransferJob] = field(default_factory=list)   # queued or proposed now
    warnings: list[str] = field(default_factory=list)


def assignment_refusal(art: Artifact, users: dict[int, list[Artifact]]) -> str | None:
    """Why the user may not change the artifact's assignment, or None."""
    if art.removed:
        return (f"{art.label} was removed from the library: download it again to restore it "
                "first")
    if art.superseded:
        return f"{art.label}: a superseded artifact cannot be assigned to a tier"
    if using := users.get(art.id):
        names = ", ".join(sorted(u.label for u in using))
        return (f"{art.alias} is a dependency and follows {names}: change the tier of the "
                "model that uses it")
    return None


def find(session: Session, ids: Sequence[int]) -> tuple[list[Artifact], list[str]]:
    """The artifacts to set to automatic, in the order given, and why any of them refuses."""
    found = {a.id: a for a in session.scalars(
        select(Artifact).where(Artifact.id.in_(set(ids)))
        .options(selectinload(Artifact.copies), selectinload(Artifact.assigned_tier)))}
    users = dependents(session)
    refusals = [f"no artifact {i}" for i in dict.fromkeys(ids) if i not in found]
    arts = [found[i] for i in dict.fromkeys(ids) if i in found]
    for art in arts:
        if why := assignment_refusal(art, users):
            refusals.append(why)
        elif art.assigned_tier_id is None:
            refusals.append(f"{art.label} is already automatic")
    return arts, refusals


def preview(session: Session, ids: Sequence[int], idle_days: int = 14,
            now: dt.datetime | None = None) -> Preview:
    """What setting these artifacts to automatic would do, or why it is refused."""
    with session.no_autoflush:
        arts, refusals = find(session, ids)
        settings = auto.load(session)
        out = Preview(arts, refusals, settings)
        if refusals:
            return out
        # Jobs before copies, as reconcile reads them.
        jobs = session.scalars(select(TransferJob).order_by(TransferJob.id).options(
            selectinload(TransferJob.artifact), selectinload(TransferJob.tier))).all()
        chosen = {a.id for a in arts}
        labels, tiers = jobq.ids(session)
        follow = becoming_automatic(session, chosen)
        out.dependencies = sorted(x for x, i in labels.items() if i in follow)
        propose = jobq.proposer(session, idle_days, now)
        if propose is None:
            out.warnings.append("no serving tier: nothing is moved")
            return out
        changed = {x for x, i in labels.items() if i in chosen | follow}
        old, new = propose(()), propose(changed)
        before = next_pass(jobs, old, settings, labels, tiers)
        after = next_pass(jobs, new, settings, labels, tiers)

        for key, c in after.caused.items():
            had = before.caused.get(key)
            if key not in after.standing and (had is None or had.start != c.start):
                out.caused.append(c)
        gone = {j.id for j in before.withdrawn}
        out.withdrawn = [j for j in after.withdrawn if j.id not in gone]
        # For another model only what was not blocked before: its reason may name others.
        was = {(b.op, b.alias, b.tier): b.reason for b in old.blocked}
        out.blocked = [b for b in new.blocked if (b.op, b.alias, b.tier) not in was or (
            b.alias in changed and was[b.op, b.alias, b.tier] != b.reason)]
        out.warnings = [w for w in new.warnings if w not in old.warnings]
    return out


@dataclass
class _Pass:
    caused: dict[jobq.Key, Caused] = field(default_factory=dict)
    standing: set[jobq.Key] = field(default_factory=set)   # its open job stays as it is
    withdrawn: list[TransferJob] = field(default_factory=list)


def next_pass(jobs: Sequence[TransferJob], proposal: Proposal, settings: auto.Automation,
              arts: dict[str, int], tiers: dict[str, int],
              ended: Collection[int] = ()) -> _Pass:
    """What `jobs.reconcile` would do with this proposal, by the same decisions, on a list of
    job states instead of the jobs. tests/test_automatic.py compares the two. The jobs `ended`
    count as withdrawn before the pass (tiers/storage.py)."""
    out = _Pass()
    actions = {jobq.key_of(a, arts, tiers): a for a in proposal.actions}
    last = {(j.op, j.artifact_id, j.tier_id): j for j in jobs}
    state = {key: JobState.cancelled if j.id in ended else j.state for key, j in last.items()}

    def decide(action: Action) -> jobq.Decision:
        return jobq.decide(action, state.get(jobq.parent_key(action, arts, tiers)), settings)

    for job in jobs:
        key = (job.op, job.artifact_id, job.tier_id)
        action = actions.get(key)
        if job.id in ended or not jobq.reviewed(job) or (
                job.op == "copy" and jobq.source_wait(job, action, proposal) is not None):
            continue
        decision = decide(action) if action is not None else None
        if jobq.unwanted(action, decision):
            state[key] = JobState.cancelled
            out.withdrawn.append(job)
        elif job.state == JobState.proposed and decision == "queue":
            state[key] = JobState.queued

    for key, action in sorted(actions.items(), key=lambda kv: kv[1].enables is not None):
        job, now = last.get(key), state.get(key)
        if now in (*OPEN_JOB_STATES, JobState.proposed):
            if job is not None and job.state == now:
                out.standing.add(key)
            out.caused[key] = Caused(action, "approval" if now == JobState.proposed else "now")
            continue
        decision = decide(action)
        note = None
        if now == JobState.failed:
            note = "its last job failed and waits for Retry in Transfers"
        elif decision == "hold":
            note = (f"it goes with the copy of {action.enables}" if action.enables else
                    "it starts once the housekeeping window opens")
        elif jobq.snoozed(job, settings, action.rule):
            note = f"dismissed or cancelled less than {settings.dismiss_days} days ago"
        if note is not None:
            out.caused[key] = Caused(action, "later", note)
            continue
        state[key] = JobState.queued if decision == "queue" else JobState.proposed
        out.caused[key] = Caused(action, "now" if decision == "queue" else "approval")
    return out


def archive_only(arts: Sequence[Artifact]) -> list[str]:
    """Those whose only verified copy is on the archive tier."""
    return [a.label for a in arts if {
        c.tier.role for c in a.copies if c.state == CopyState.verified} == {TierRole.archive}]


def updates_due(arts: Sequence[Artifact], settings: auto.Automation) -> list[str]:
    """Those the update rule left alone only because they are retired: the next update check
    makes their recorded update one the rule may apply."""
    return [] if settings.update == "off" else [
        a.label for a in arts if a.update_state == "retired" and not a.held]

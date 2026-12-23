"""When a job may have the front door unload a loaded model (issue 267; docs/host-agent.md,
"Front door hooks").

Only for an action the user started: an applied update, Remove model, or a retired model.
What says so is recorded when the user acts (`Artifact.updated_by_user`, `retired_by_user`,
`removed_at`), never guessed from a job's text; anything not recorded counts as not the
user's, and the model then stays loaded. Nothing here sends anything: the agent does, once
dispatch.go_ahead names the alias, and the engines are read again before a file is touched.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.models import (
    Artifact,
    EngineState,
    StoragePolicy,
    TransferJob,
)
from modelharbor.tiers.policy import REMOVE_MODEL, UPDATE, UPDATE_COPY

# The jobs that carry out an update: its download, and the copy that replaces the older
# revision (rule `pinned` when the model is assigned to the serving tier).
_UPDATE_JOBS = frozenset({("download", UPDATE), ("download", "download"),
                          ("copy", UPDATE_COPY), ("copy", "pinned")})
_RETIRE_RULES = frozenset({"retire", "policy"})   # both take a retired model's copies off


def leaving(artifact: Artifact) -> bool:
    """The user removed the model from the library, or retired it."""
    return artifact.removed or (
        bool(artifact.retired_by_user) and not artifact.superseded
        and artifact.storage_policy == StoragePolicy.archived)


def by_user(job: TransferJob) -> bool:
    """The job carries out an update, a removal or a retirement the user started."""
    artifact = job.artifact
    if job.op == "remove":
        return leaving(artifact) and (job.rule == REMOVE_MODEL if artifact.removed
                                      else job.rule in _RETIRE_RULES)
    return ((job.op, job.rule) in _UPDATE_JOBS and bool(artifact.updated_by_user)
            and not artifact.superseded and not artifact.removed)


def front_door_only(session: Session, direct: dict | None = None) -> set[int]:
    """The artifacts in use only because a front door has them loaded, by the last reports:
    a release may end that. One that a workload, an engine profile, or an engine by its own
    report also keeps in use is not here. `direct`: state.in_use_reasons, when known."""
    from modelharbor.tiers.state import in_use_reasons, with_dependencies

    direct = in_use_reasons(session) if direct is None else direct
    # `drafts` is unset only on what a front door reports (state.front_door_use).
    rest = {i: kept for i, reasons in direct.items()
            if (kept := [r for r in reasons if r.kind != "loaded" or r.drafts])}
    if rest == direct:
        return set()
    return set(with_dependencies(session, direct)) - set(with_dependencies(session, rest))


def refusal(session: Session, alias: str, busy: bool = True) -> str | None:
    """Why a front door would refuse to release `alias`, by its last report: a load is
    resident or (`busy`) answering requests. None when nothing says so. Read before a copy
    is made for an update, which would otherwise be made again after each refusal."""
    rows = session.scalars(select(EngineState).join(Artifact).where(
        Artifact.alias == alias, EngineState.loaded.is_(True),
        EngineState.scoped.is_(True))).all()
    for row in rows:
        if row.resident:
            return (f"{alias} is resident in {row.engine}: unload it there, or clear its "
                    "resident mark")
    row = next((r for r in rows if busy and r.busy), None)
    return f"{row.engine} is answering requests with {alias}" if row is not None else None

"""The user links a draft to its model, takes the link away, and corrects a role
(docs/model-browser.md, "Draft models"). A link makes the draft a dependency, so it follows
its model's tier (catalog/follow.py)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog import serving
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.models import Artifact, Dependency, DependencyKind
from modelharbor.tiers.state import in_use_reasons, with_dependencies

TARGET, DRAFT = "target", "draft"


class LinkError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def linked(model: Artifact) -> list[Artifact]:
    return [d.requires for d in model.dependencies if d.kind == DependencyKind.draft]


def _current(artifact: Artifact) -> None:
    if artifact.superseded or artifact.removed:
        raise LinkError(409, f"{artifact.label} is superseded or removed")


def refusal(model: Artifact, draft: Artifact) -> str | None:
    """Why this draft cannot be linked to this model, or None."""
    if model.id == draft.id:
        return "a model is not its own draft"
    if model.superseded or model.removed or draft.superseded or draft.removed:
        return "a superseded or removed model takes no link"
    if model.role == DRAFT:
        return f"{model.label} is a draft itself"
    if draft.role != DRAFT:
        return f"{draft.label} is not marked as a draft"
    if not serving.can_draft_for(draft, model):
        return f"{draft.label} cannot draft for {model.label}: their formats do not work together"
    return None


def candidates(session: Session, model: Artifact) -> list[Artifact]:
    has = {d.id for d in linked(model)}
    rows = session.scalars(select(Artifact).where(
        Artifact.role == DRAFT, Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None)).order_by(Artifact.alias))
    return [d for d in rows if d.id not in has and refusal(model, d) is None]


def link(session: Session, model: Artifact, draft: Artifact) -> None:
    if draft in linked(model):
        return
    if (why := refusal(model, draft)) is not None:
        raise LinkError(409, why)
    model.dependencies.append(Dependency(requires=draft, kind=DependencyKind.draft))


def unlink(session: Session, model: Artifact, draft_id: int) -> None:
    _current(model)
    found = next((d for d in model.dependencies
                  if d.kind == DependencyKind.draft and d.requires_id == draft_id), None)
    if found is None:
        raise LinkError(404, f"{model.label} has no draft {draft_id}")
    # The link is what guards a loaded model's draft.
    if draft_id in with_dependencies(session, in_use_reasons(session)):
        raise LinkError(409, f"{found.requires.label} is in use: unlink it once it is not")
    model.dependencies.remove(found)


def set_role(session: Session, artifact: Artifact, role: str) -> None:
    if role == artifact.role:
        return
    _current(artifact)
    if role == DRAFT and linked(artifact):
        raise LinkError(409, f"{artifact.label} has a draft of its own: unlink it first")
    if role == DRAFT:
        from modelharbor.catalog import speech_files  # it builds on this module

        if (why := speech_files.role_refusal(session, artifact)) is not None:
            raise LinkError(409, why)
    if role != DRAFT:
        using = [u for u in dependents(session).get(artifact.id, []) if artifact in linked(u)]
        if using:
            names = ", ".join(sorted(u.label for u in using))
            raise LinkError(409, f"{artifact.label} is the draft of {names}: unlink it first")
    artifact.role = role

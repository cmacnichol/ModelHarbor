"""The user links a codec or a voice file to a speech model, and takes the link away
(docs/model-browser.md, "Codecs and voice files"). Each is an artifact of its own, so several
models can share one: stored once, it follows the hottest of them (catalog/follow.py)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog import artifact_type
from modelharbor.catalog.draft_links import DRAFT, LinkError
from modelharbor.catalog.follow import dependents
from modelharbor.catalog.models import Artifact, Dependency, DependencyKind
from modelharbor.sources.gguf_roles import Role, assign, role_of
from modelharbor.tiers.state import in_use_reasons

KINDS = (DependencyKind.codec, DependencyKind.voice)
_ROLE = {DependencyKind.codec: Role.codec, DependencyKind.voice: Role.voice}


@dataclass(frozen=True)
class Candidate:
    artifact: Artifact
    named: bool   # its file is named as one of this kind


def linked(model: Artifact, kind: DependencyKind) -> Artifact | None:
    return next((d.requires for d in model.dependencies if d.kind == kind), None)


def needs(model: Artifact) -> Literal["codec", "more"] | None:
    """What the Library says a speech model still needs; nothing once one is linked."""
    if model.superseded or model.removed or not model.sound_needs:
        return None
    if model.sound_needs == artifact_type.MORE:
        return None if any(d.kind in KINDS for d in model.dependencies) else "more"
    return None if linked(model, DependencyKind.codec) else "codec"


def names_codec(path: str, repo: str) -> bool:
    return bool(assign([path], repo=repo).files.get(Role.codec))


def _paths(artifact: Artifact) -> list[str]:
    return [f.path for f in artifact.files]


def file_of(artifact: Artifact, kind: DependencyKind) -> str | None:
    """The one file `artifact` would be linked for, or None when its lock does not say. A file
    named as something else than `kind` or a model is not one."""
    found = assign(_paths(artifact), _ROLE[kind], dependency=True, repo=artifact.repo)
    return found.main if found.main and found.lacks() is None \
        and role_of(found.main) in (_ROLE[kind], Role.model) else None


def _model_refusal(model: Artifact, users: dict[int, list[Artifact]]) -> str | None:
    if model.superseded or model.removed:
        return "a superseded or removed model takes no link"
    if model.role == DRAFT:
        return f"{model.label} is a draft"
    if model.format != "gguf":
        return f"{model.label} is not GGUF: only a GGUF model takes a codec or voice file"
    if not assign(_paths(model), repo=model.repo).candidates:
        return f"{model.label} has no model file of its own"
    if _serves(model, users):
        return f"{model.label} is the codec or voice file of another model"
    return None


def _serves(artifact: Artifact, users: dict[int, list[Artifact]]) -> list[Artifact]:
    """The current models `artifact` is the codec or voice file of."""
    return [u for u in users.get(artifact.id, []) if any(
        d.requires_id == artifact.id and d.kind in KINDS for d in u.dependencies)]


def _file_refusal(model: Artifact, file: Artifact, kind: DependencyKind) -> str | None:
    if model.id == file.id:
        return f"a model is not its own {kind.value}"
    if file.superseded or file.removed:
        return "a superseded or removed model takes no link"
    if any(d.requires_id == file.id for d in model.dependencies):
        return f"{file.label} is linked to {model.label} already"
    if file.role == DRAFT:
        return f"{file.label} is a draft"
    if file.dependencies:
        return f"{file.label} needs other files itself"
    if file.format != "gguf" or file_of(file, kind) is None:
        return f"the lock of {file.label} does not have exactly one file that can be a {kind.value}"
    return None


def refusal(session: Session, model: Artifact, file: Artifact, kind: DependencyKind) -> str | None:
    """Why `file` cannot be linked to `model` as its `kind`, or None."""
    if (why := _model_refusal(model, dependents(session))) is not None:
        return why
    if (has := linked(model, kind)) is not None and has.id != file.id:
        return f"{model.label} has the {kind.value} {has.label}: unlink it first"
    return _file_refusal(model, file, kind)


def candidates(session: Session, model: Artifact, kind: DependencyKind) -> list[Candidate]:
    """What can be linked, the files named as one first. None while the model has one."""
    if linked(model, kind) is not None or _model_refusal(model, dependents(session)):
        return []
    rows = session.scalars(select(Artifact).where(
        Artifact.format == "gguf", Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None)).order_by(Artifact.alias).options(
            selectinload(Artifact.files), selectinload(Artifact.dependencies)))
    found = [Candidate(a, role_of(file_of(a, kind) or "") is _ROLE[kind])
             for a in rows if _file_refusal(model, a, kind) is None]
    return sorted(found, key=lambda c: not c.named)


def warning(model: Artifact, kind: DependencyKind, roles: frozenset[str] | None) -> str | None:
    """What the user is told before linking: a model with a codec is offered only to a front
    door that knows the role. `roles`: those it knew when it last asked; None without one."""
    if kind != DependencyKind.codec or roles is None or kind.value in roles:
        return None
    return (f"the front door has not said that it knows the role codec: with a codec linked, "
            f"{model.label} is no longer offered to it, also when it works there today with a "
            "codec copied by hand")


def link(session: Session, model: Artifact, file: Artifact, kind: DependencyKind) -> None:
    if linked(model, kind) is file:
        return
    if (why := refusal(session, model, file, kind)) is not None:
        raise LinkError(409, why)
    model.dependencies.append(Dependency(requires=file, kind=kind))


def unlink(session: Session, model: Artifact, file_id: int) -> None:
    if model.superseded or model.removed:
        raise LinkError(409, f"{model.label} is superseded or removed")
    found = next((d for d in model.dependencies
                  if d.kind in KINDS and d.requires_id == file_id), None)
    if found is None:
        raise LinkError(404, f"{model.label} has no codec or voice file {file_id}")
    # The link is what guards the file while the model is loaded. Another model that uses it
    # has a link of its own, and a workload loads nothing: a wrong link must be undone.
    if any(r.kind == "loaded" for r in in_use_reasons(session).get(model.id, [])):
        raise LinkError(409, f"{model.label} is loaded: unlink its {found.kind.value} once it "
                        "is not")
    model.dependencies.remove(found)


def role_refusal(session: Session, artifact: Artifact) -> str | None:
    """Why `artifact` cannot be marked as a draft, which neither has nor is one of these."""
    if any(d.kind in KINDS for d in artifact.dependencies):
        return f"{artifact.label} has a codec or voice file: unlink it first"
    if using := _serves(artifact, dependents(session)):
        names = ", ".join(sorted(u.label for u in using))
        return f"{artifact.label} is the codec or voice file of {names}: unlink it first"
    return None

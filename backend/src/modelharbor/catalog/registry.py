"""Registry entries: find or create the artifact for one exact variant and commit.

Download and Import both add to the registry through `resolve_entry`, so the rules (one
entry per variant, one current artifact per alias, superseding) live in one place.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.sources.base import VariantInfo

ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")


class EntryError(Exception):
    """The entry cannot be written as asked. `status` is the HTTP status that fits."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def suggest_alias(repo: str, quantization: str | None) -> str:
    name = re.sub(r"[^a-z0-9.-]+", "-", repo.split("/")[-1].lower()).strip("-.") or "model"
    quant = re.sub(r"[^a-z0-9.-]+", "-", (quantization or "").lower()).strip("-.")
    return f"{name}-{quant}"[:100] if quant and quant not in name else name[:100]


def check_alias(alias: str | None) -> None:
    if alias is not None and not ALIAS.match(alias):
        raise EntryError(422, "an alias is lowercase letters, digits, '.', '-' and '_'")


def current_entry(session: Session, repo: str, format_: str,
                  quantization: str | None) -> Artifact | None:
    """The current artifact for this repository, format and quantization, if any."""
    return session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.repo == repo, Artifact.format == format_,
        Artifact.quantization.is_(None) if quantization is None
        else Artifact.quantization == quantization,
    )).first()


def new_entry(session: Session, alias: str, format_: str) -> Artifact:
    current = select(Artifact).where(Artifact.superseded_by_id.is_(None))
    if session.scalars(current.where(Artifact.alias == alias)).first() is not None:
        raise EntryError(409, f"the alias {alias} is taken by another artifact")
    art = Artifact(alias=alias, role="target",
                   engines=["llama-cpp"] if format_ == "gguf" else ["omlx"])
    session.add(art)
    return art


def resolve_entry(session: Session, repo: str, v: VariantInfo, revision: str,
                  license_: str | None, alias: str | None = None, older: bool = False,
                  note: str = "Added from the model browser.") -> Artifact:
    """The registry entry for this exact variant and commit: the one that exists, a new
    revision of it, or a new entry. `older` says the commit is older than the entry's own:
    it is then recorded as a superseded artifact and the alias stays where it is."""
    check_alias(alias)
    same = current_entry(session, repo, v.format, v.quantization)
    if same is not None:
        if alias and alias != same.alias:
            raise EntryError(409, f"this variant is already in the registry as {same.alias}")
        if same.revision == revision:
            return same
        if older and same.revision:
            had = session.scalars(select(Artifact).where(
                Artifact.alias == same.alias, Artifact.revision == revision)).first()
            if had is not None:
                return had
            art = Artifact(alias=same.alias, role=same.role, engines=list(same.engines or []),
                           superseded_by_id=same.id, personal_use=same.personal_use)
            session.add(art)
        else:
            art = supersede(session, same) if same.revision else same
    else:
        art = new_entry(session, alias or suggest_alias(repo, v.quantization), v.format)

    art.repo, art.revision, art.format = repo, revision, v.format
    art.quantization, art.license, art.total_bytes = v.quantization, license_, v.total_bytes
    art.include = v.include or None
    art.notes = art.notes or note
    art.files.clear()
    session.flush()
    # A projector in the same repo is part of this artifact, not an artifact of its own.
    for f in [*v.files, *v.dependencies]:
        art.files.append(ArtifactFile(path=f.path, size=f.size or 0, sha256=f.sha256))
    return art

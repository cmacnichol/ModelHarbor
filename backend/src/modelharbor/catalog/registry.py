"""Registry entries: find or create the artifact for one exact variant and commit.

Download and Import both add to the registry through `resolve_entry`, so the rules (one
entry per variant, one current artifact per alias, superseding, holding) live in one place.

A variant normally has one current entry. A held entry (CONTEXT.md, "Held") refuses another
commit; the user can then add that commit as a new alias: a second current entry of the
same variant, whose files live in a folder of their own, hf/<owner>/<repo>@<short commit>.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from modelharbor.catalog import limits
from modelharbor.catalog.folders import folder_clash
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact, ArtifactFile, RevisionEvent, utcnow
from modelharbor.filenames import model_path_problem
from modelharbor.sources.base import VariantInfo
from modelharbor.tiers.paths import commit_folder, copy_folder

ALIAS_MAX = limits.size(Artifact.alias)
ALIAS = re.compile(rf"^[a-z0-9][a-z0-9._-]{{0,{ALIAS_MAX - 1}}}$")
SHORT = 8  # characters of a commit in a new alias's folder and name, as the UI shows one
LONGER = (12, 16, 24, 40)  # tried in turn while a shorter folder is another commit's


class EntryError(Exception):
    """The entry cannot be written as asked. `status` is the HTTP status that fits."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail

    def payload(self) -> Any:
        """The HTTP error detail: the message."""
        return self.detail


class HeldError(EntryError):
    """The entry this would move to another commit is held. The payload names it and the
    alias the other commit can be added under instead."""

    def __init__(self, held: Artifact, revision: str, suggested: str):
        short = (held.revision or "")[:SHORT]
        super().__init__(409, f"{held.alias} is held at {short}: untick Hold revision to "
                         f"update it, or add {revision[:SHORT]} as a new alias")
        self.held, self.revision, self.suggested = held, revision, suggested

    def payload(self) -> dict[str, Any]:
        return {"message": self.detail, "held": {
            "alias": self.held.alias, "revision": self.held.revision,
            "requested": self.revision, "suggested_alias": self.suggested}}


def suggest_alias(repo: str, quantization: str | None) -> str:
    name = re.sub(r"[^a-z0-9.-]+", "-", repo.split("/")[-1].lower()).strip("-.") or "model"
    quant = re.sub(r"[^a-z0-9.-]+", "-", (quantization or "").lower()).strip("-.")
    return f"{name}-{quant}"[:ALIAS_MAX] if quant and quant not in name else name[:ALIAS_MAX]


def check_alias(alias: str | None) -> None:
    if alias is not None and not ALIAS.match(alias):
        raise EntryError(422, "an alias is lowercase letters, digits, '.', '-' and '_'")


def variant_entries(session: Session, repo: str, format_: str,
                    quantization: str | None) -> list[Artifact]:
    """The current artifacts for this repository, format and quantization: one, or more
    when commits were added as new aliases beside a held one. The entry in the default
    folder first, then by age."""
    rows = session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.repo == repo, Artifact.format == format_,
        Artifact.quantization.is_(None) if quantization is None
        else Artifact.quantization == quantization,
    ).order_by(Artifact.id)).all()
    return sorted(rows, key=lambda a: a.folder is not None)


def current_entry(session: Session, repo: str, format_: str,
                  quantization: str | None) -> Artifact | None:
    """The current artifact a new commit of this variant updates, if any: the one in the
    default folder (one added as a new alias only when no other is left)."""
    return (variant_entries(session, repo, format_, quantization) or [None])[0]


def new_alias_for(session: Session, alias: str, revision: str) -> str:
    """The alias proposed for adding `revision` beside the held `alias`: <alias>-<first 8
    characters of the commit>, then -2, -3 ... while that is taken. Every artifact keeps
    its alias taken, superseded ones too. Each name is cut to fit the alias column and looked
    up exactly, as the duplicate check on create compares aliases."""
    short = revision[:SHORT].lower()
    base = f"{alias[:ALIAS_MAX - len(short) - 1]}-{short}"
    name, n = base, 1
    while session.scalars(select(Artifact.id).where(Artifact.alias == name)).first() is not None:
        n += 1
        name = f"{base[:ALIAS_MAX - len(str(n)) - 1]}-{n}"
    return name


def folder_for(session: Session, repo: str, revision: str) -> str:
    """The folder of an entry added as a new alias: hf/<owner>/<repo>@<first 8 characters
    of the commit>, or more of the commit (12, 16, 24, then all 40) while the shorter
    folder is already an artifact's at another commit. Two commits never share a folder;
    variants of one commit do, as variants of one repository share hf/<owner>/<repo>.
    Stored on the artifact and inherited by its newer revisions, never renamed
    (docs/tiering.md, "Held revisions")."""
    for n in (SHORT, *LONGER):
        folder = commit_folder(repo, revision[:n])
        clash = session.scalars(select(Artifact).where(
            func.lower(Artifact.folder) == folder.lower(),
            Artifact.revision != revision)).first()
        if clash is None:
            return folder
    raise EntryError(409, f"no free folder for {repo} at {revision}")


ADDED = "Added from the model browser."
FOUND = "Imported from files found on a tier."
ASKED = "Requested by "    # and by whom


def named_by_default(art: Artifact) -> bool:
    """Whether `art` names an engine only because its format's default was filled in
    (`new_entry`), or none because no engine was known for it when its type was recorded
    (issue 468): a download, a download request or an import made it, by its remark (a
    registry import writes its own), and the user set no engine type."""
    ours = art.notes in (ADDED, FOUND) or (art.notes or "").startswith(ASKED)
    default = ["llama-cpp"] if art.format == "gguf" else ["omlx"]
    return (ours and list(art.engines or []) in ([], default)
            and not art.compatible_engines and not art.incompatible_engines)


def new_entry(session: Session, alias: str, format_: str, folder: str,
              engines: list[str] | None = None) -> Artifact:
    """A new registry entry under `alias`, to live in the library folder `folder`. Refused
    when the alias is taken, or when the folder is another artifact's but for case
    (catalog/folders.py): download, import, Add as a new alias and import as a local
    artifact all come through here. `engines` is what the source says it is for; without
    any, the format's default."""
    current = select(Artifact).where(Artifact.superseded_by_id.is_(None))
    if session.scalars(current.where(Artifact.alias == alias)).first() is not None:
        raise EntryError(409, f"the alias {alias} is taken by another artifact")
    clash = folder_clash(session, folder)
    if clash is not None:
        raise EntryError(409, clash)
    art = Artifact(alias=alias, role="target",
                   engines=list(engines or (["llama-cpp"] if format_ == "gguf" else ["omlx"])))
    art._fresh = True   # its role is still to be read (catalog/drafts.mark_role)
    session.add(art)
    return art


def pick_entry(session: Session, repo: str, v: VariantInfo, revision: str,
               alias: str | None = None) -> Artifact | None:
    """The current entry a download or import of this variant and commit goes to: the one
    already at this commit, else the one `alias` names, else `current_entry`. Raises
    EntryError when `alias` names no entry of this variant but the variant has one."""
    entries = variant_entries(session, repo, v.format, v.quantization)
    at = next((e for e in entries if e.revision == revision), None)
    if alias:
        same = next((e for e in entries if e.alias == alias), None)
        if same is None and entries:
            raise EntryError(409, "this variant is already in the registry as "
                             f"{(at or entries[0]).alias}")
        if same is not None and at is not None and at is not same:
            raise EntryError(409, f"this commit is already in the registry as {at.alias}")
        return same
    return at or (entries or [None])[0]


def check_held(session: Session, same: Artifact | None, revision: str) -> None:
    """Raise HeldError when `same` is held at another commit than `revision`."""
    if same is not None and same.held and same.revision and same.revision != revision:
        raise HeldError(same, revision, new_alias_for(session, same.alias, revision))


def resolve_entry(session: Session, repo: str, v: VariantInfo, revision: str,
                  license_: str | None, alias: str | None = None, older: bool = False,
                  note: str = ADDED,
                  new_alias: bool = False) -> Artifact:
    """The registry entry for this exact variant and commit: the one that exists, a new
    revision of it, or a new entry. `older` says the commit is older than the entry's own:
    it is then recorded as a superseded artifact and the alias stays where it is, unless the
    entry is removed (it has no copies to protect: the alias moves, and the caller restores
    it). A commit the alias had before is that revision's row, current again. An entry
    held at another commit raises HeldError. `new_alias` adds the commit as a new entry
    beside the variant's others (Add as a new alias), in a folder of its own. What the
    source names is checked first (`check_source`), before anything is written."""
    check_alias(alias)
    check_source(repo, v, revision)
    if new_alias:
        art = _new_alias_entry(session, repo, v, revision, alias)
        return _fill(session, art, repo, v, revision, license_, note)
    same = pick_entry(session, repo, v, revision, alias)
    if same is not None:
        if same.revision == revision:
            return same
        check_held(session, same, revision)
        had = session.scalars(select(Artifact).where(
            Artifact.alias == same.alias, Artifact.revision == revision)).first()
        if older and same.revision and not same.removed:
            if had is not None:
                return had
            art = Artifact(alias=same.alias, role=same.role, engines=list(same.engines or []),
                           superseded_by_id=same.id, personal_use=same.personal_use,
                           folder=same.folder, model_type=same.model_type)
            session.add(art)
        elif had is not None and same.revision:
            # The alias moves to a commit it had before: that revision is current again,
            # with its own lock (as Download again of the same commit keeps it).
            return supersede(session, same, had)
        else:
            art = supersede(session, same) if same.revision else same
    else:
        art = new_entry(session, alias or suggest_alias(repo, v.quantization), v.format,
                        copy_folder(repo), v.engines)
    return _fill(session, art, repo, v, revision, license_, note)


def table_needed(repo: str, v: VariantInfo) -> str:
    """Why a split build is refused without a table, naming the ones to choose from."""
    names = ", ".join(t.path for t in v.tables)
    return (f"{v.quantization or v.key} of {repo} is a split build: it is served with one "
            f"companion table. Choose one of: {names}")


def check_source(repo: str, v: VariantInfo, revision: str) -> None:
    """Raise EntryError (422) for a split build with no table chosen, nonportable model
    paths or a name too long for its column. These name and find the artifact and its
    files, so they are refused, never cut (catalog/limits.py); the licence, display text,
    is cut instead (`_fill`)."""
    if v.tables:   # a split build with no table chosen: nothing locks it as it is
        raise EntryError(422, table_needed(repo, v))
    files = [*v.files, *v.dependencies]
    if problem := model_path_problem(copy_folder(repo), (f.path for f in files)):
        raise EntryError(422, problem)
    checks = [("the repository name", repo, Artifact.repo),
              ("the commit", revision, Artifact.revision),
              ("the format", v.format, Artifact.format),
              ("the quantization", v.quantization, Artifact.quantization)]
    for f in files:
        checks += [("a file name", f.path, ArtifactFile.path),
                   (f"the sha256 of {f.path}", f.sha256, ArtifactFile.sha256),
                   (f"the blob id of {f.path}", f.blob_id, ArtifactFile.blob_id)]
    for what, value, column in checks:
        err = limits.problem(what, value, column)
        if err is not None:
            raise EntryError(422, f"cannot add this variant: {err}")


def _new_alias_entry(session: Session, repo: str, v: VariantInfo, revision: str,
                     alias: str | None) -> Artifact:
    entries = variant_entries(session, repo, v.format, v.quantization)
    at = next((e for e in entries if e.revision == revision), None)
    if at is not None:
        raise EntryError(409, f"this commit is already in the registry as {at.alias}")
    if alias is None:
        alias = (new_alias_for(session, entries[0].alias, revision) if entries
                 else suggest_alias(repo, v.quantization))
    folder = folder_for(session, repo, revision)
    art = new_entry(session, alias, v.format, folder, v.engines)
    art.folder = folder
    if entries:   # the same model: its licence terms and engines, not the user's choices
        art.personal_use = entries[0].personal_use
        art.model_type = entries[0].model_type
        art.engines = list(entries[0].engines or art.engines)
        art.role, art._fresh = entries[0].role, False   # the user's correction too
    return art


def _fill(session: Session, art: Artifact, repo: str, v: VariantInfo, revision: str,
          license_: str | None, note: str) -> Artifact:
    art.repo, art.revision, art.format = repo, revision, v.format
    art.quantization, art.total_bytes = v.quantization, v.total_bytes
    art.license = limits.cut(license_, Artifact.license)   # as the source states it: shown
    art.include = v.include or None
    # Of the files it had before, if any: read again.
    art.context_length = art.context_bytes_per_token = None
    art.notes = art.notes or note
    art.files.clear()
    session.flush()
    if not art.superseded:
        session.add(RevisionEvent(artifact_id=art.id, became_current=utcnow()))
    # A projector in the same repo is part of this artifact, not an artifact of its own.
    for f in [*v.files, *v.dependencies]:
        art.files.append(ArtifactFile(path=f.path, size=f.size or 0, sha256=f.sha256,
                                      blob_id=f.blob_id))
    return art

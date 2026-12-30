"""Scans and found models. A request only writes records; the tier's agent (a host agent, or
the local agent) reads the tier and, for an import, hashes and moves the files."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.catalog import ArtifactOut
from modelharbor.api.catalog import out_one as artifact_out
from modelharbor.api.jobs import JobOut, wake
from modelharbor.api.jobs import _out as job_out
from modelharbor.api.sources import reading_source, source_http_error
from modelharbor.catalog import drafts, limits
from modelharbor.catalog import found as store
from modelharbor.catalog import match as matching
from modelharbor.catalog.artifact_type import SourceType
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    FoundModel,
    FoundState,
    Scan,
    ScanState,
    Tier,
    TierRole,
    TransferJob,
)
from modelharbor.catalog.registry import (
    FOUND,
    EntryError,
    check_alias,
    check_held,
    new_entry,
    pick_entry,
    resolve_entry,
    suggest_alias,
    table_needed,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.filenames import model_path_problem
from modelharbor.sources.base import Source, SourceError, VariantInfo
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import removal
from modelharbor.tiers.paths import copy_folder
from modelharbor.tiers.store import list_tiers

router = APIRouter(prefix="/api", tags=["found"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
SourceDep = Annotated[Source, Depends(deps.hf_source)]


class ScanIn(BaseModel):
    tier_id: int | None = None
    all: bool = False


class ScanOut(BaseModel):
    id: int
    tier: str
    tier_id: int
    state: str
    detail: str | None
    found: int


class FoundFileOut(BaseModel):
    path: str
    size: int


class CandidateOut(BaseModel):
    confidence: str         # likely | repository | none
    reason: str
    repo: str | None
    variant: str | None
    revision: str | None
    license: str | None = None  # as the source states it
    alias: str | None = None  # the registry entry an import would attach to
    by_hash: bool = False     # the hashes a failed import read agree with this commit


LOCAL = "local/"   # a local artifact's repository is local/<name>


class MatchIn(BaseModel):
    # Omitted: run matching again.
    repo: str | None = Field(default=None, max_length=limits.size(Artifact.repo))
    variant: str | None = None
    revision: str | None = Field(default=None, max_length=limits.size(Artifact.revision))


class HintOut(BaseModel):
    """What a GGUF header says: untrusted text from a file, shown as plain text."""

    name: str | None = None
    basename: str | None = None
    file_type: str | None = None      # the quantization the header names
    quantized_by: str | None = None
    repos: list[str] = []


class HashCheckOut(BaseModel):
    """After an import failed on a hash mismatch: the search for the commit the files came
    from (docs/tiering.md, "Importing models already on a tier")."""

    state: str               # searching | found | none | error
    repo: str | None = None
    failed: str | None = None    # the commit whose hashes disagreed
    revision: str | None = None  # the commit whose hashes agree, when found
    variant: str | None = None
    reason: str | None = None
    checked: int | None = None   # commits read, once the search has ended
    unchecked: int = 0           # of those, commits the source lists no sha256 for these files at


class FoundOut(BaseModel):
    id: int
    tier: str
    tier_id: int
    path: str          # relative to the tier root, always with `/`
    display_path: str  # the same (tiers have no system of their own: `/` separators)
    key: str
    layout: str
    format: str
    quantization: str | None
    repo: str | None       # hint from where the files are
    revision: str | None
    total_bytes: int
    files: list[FoundFileOut]
    hint: HintOut | None   # None for other formats, an unreadable header, or an older scan
    local_name: str                  # what an import as a local artifact is named by default
    local_quantization: str | None   # and its default quantization
    state: str
    artifact_id: int | None
    match: CandidateOut | None      # the best candidate; None until matching has run
    candidates: list[CandidateOut]
    hash_check: HashCheckOut | None = None  # None unless an import failed on a hash mismatch
    filename_problem: str | None = None
    import_error: str | None = None  # why the last import failed or was refused


def _alias(session: Session, row: FoundModel, c: CandidateOut) -> str | None:
    if c.repo is None:
        return None
    return session.scalars(select(Artifact.alias).where(
        Artifact.superseded_by_id.is_(None), Artifact.repo == c.repo,
        Artifact.format == row.format,
        Artifact.quantization.is_(None) if row.quantization is None
        else Artifact.quantization == row.quantization)).first()


def _scan_out(scan: Scan, cfg: Settings) -> ScanOut:
    """A scan not yet started says which agent it waits for and why, as it is now."""
    state, detail = scan.state, scan.detail
    if state in (ScanState.queued.value, ScanState.waiting.value):
        why = store.scan_wait(scan, cfg)
        if why is not None:
            state, detail = ScanState.waiting.value, why
        elif state == ScanState.waiting.value:
            state, detail = ScanState.queued.value, None  # an agent takes it up next
    return ScanOut(id=scan.id, tier=scan.tier.name, tier_id=scan.tier_id, state=state,
                   detail=detail, found=scan.found)


def _filename_problem(row: FoundModel) -> str | None:
    return model_path_problem(row.path, (f["path"] for f in (*row.files, *row.extras)))


def _found_out(session: Session, row: FoundModel) -> FoundOut:
    cands = [CandidateOut(**c) for c in row.candidates or []]
    for c in cands:
        c.alias = _alias(session, row, c)
    entry, problem = store.registry_match(session, row)
    if problem:
        cands = [CandidateOut(confidence=matching.REPOSITORY, reason=problem,
                              repo=cands[0].repo if cands else row.repo,
                              variant=row.key, revision=None), *cands[1:]]
    if entry is not None:
        # What an import attaches to, whatever the source's own newest commit looks like.
        cands = [CandidateOut(
            confidence=matching.LIKELY, repo=entry.repo, variant=row.key,
            revision=entry.revision, license=entry.license, alias=entry.alias,
            reason=f"file names and sizes agree with the registry entry {entry.alias} "
                   f"at {(entry.revision or '')[:8]}",
        ), *[c for c in cands if c.repo != entry.repo]]
    local_name, local_quant = store.local_defaults(row)
    return FoundOut(
        match=cands[0] if cands else None, candidates=cands,
        hint=HintOut(**row.hint) if row.hint else None,
        local_name=local_name, local_quantization=local_quant,
        id=row.id, tier=row.tier.name, tier_id=row.tier_id, path=row.path, key=row.key,
        display_path=row.path, filename_problem=_filename_problem(row),
        layout=row.layout, format=row.format, quantization=row.quantization, repo=row.repo,
        revision=row.revision, total_bytes=row.total_bytes,
        files=[FoundFileOut(**f) for f in row.files], state=row.state,
        artifact_id=row.artifact_id,
        hash_check=HashCheckOut(**row.hash_check) if row.hashes and row.hash_check else None,
        import_error=row.import_error if row.state == FoundState.new.value else None,
    )


@router.post("/scans", response_model=list[ScanOut], status_code=201)
def start_scan(body: ScanIn, request: Request, session: SessionDep,
               cfg: SettingsDep) -> list[ScanOut]:
    """Ask for one tier, or every tier, to be scanned. The request reads no file: the tier's
    agent runs the scan, and without one the scan waits and says for which agent."""
    if body.all:
        tiers = list_tiers(session)
    else:
        tier = session.get(Tier, body.tier_id) if body.tier_id is not None else None
        if tier is None:
            raise HTTPException(404, f"no tier {body.tier_id}")
        tiers = [tier]
    scans = [store.queue_scan(session, t) for t in tiers]
    session.commit()
    wake(request)
    return [_scan_out(s, cfg) for s in scans]


@router.post("/scans/{scan_id}/cancel", response_model=ScanOut)
def cancel_scan(scan_id: int, session: SessionDep, cfg: SettingsDep) -> ScanOut:
    """Cancel a scan that has not finished. A running one stops and records nothing."""
    scan = session.get(Scan, scan_id)
    if scan is None:
        raise HTTPException(404, f"no scan {scan_id}")
    try:
        store.cancel_scan(scan)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    session.commit()
    return _scan_out(scan, cfg)


@router.get("/scans", response_model=list[ScanOut])
def scans(session: SessionDep, cfg: SettingsDep, limit: int = 20) -> list[ScanOut]:
    rows = session.scalars(select(Scan).order_by(Scan.id.desc()).limit(limit))
    return [_scan_out(s, cfg) for s in rows]


@router.get("/found", response_model=list[FoundOut])
def found(session: SessionDep, tier_id: int | None = None,
          state: str | None = None) -> list[FoundOut]:
    query = select(FoundModel).order_by(FoundModel.tier_id, FoundModel.path, FoundModel.key)
    if tier_id is not None:
        query = query.where(FoundModel.tier_id == tier_id)
    if state is not None:
        query = query.where(FoundModel.state == state)
    return [_found_out(session, r) for r in session.scalars(query)]


def _get(session: Session, found_id: int) -> FoundModel:
    row = session.get(FoundModel, found_id)
    if row is None:
        raise HTTPException(404, f"no found model {found_id}")
    return row


@router.post("/found/{found_id}/match", response_model=FoundOut)
def rematch(found_id: int, body: MatchIn, session: SessionDep, src: SourceDep) -> FoundOut:
    """Run matching again, or name the repository (and variant, commit) by hand."""
    row = _get(session, found_id)
    with reading_source():   # the named repository is missing (404), gated (403), unreachable
        store.rematch(session, row, src, body.repo, body.variant, body.revision)
    return _found_out(session, row)


@router.post("/found/{found_id}/hash-check", response_model=FoundOut)
def hash_check(found_id: int, request: Request, session: SessionDep) -> FoundOut:
    """Search again for the commit whose files have the hashes a failed import kept (after
    the source could not be read, say). The worker makes the metadata calls, not this
    request."""
    row = _get(session, found_id)
    if not row.hashes or not row.hash_check:
        raise HTTPException(409, "no import of this found model failed on a hash mismatch")
    row.hash_check = {**row.hash_check, "state": store.SEARCHING, "reason": None}
    session.commit()
    wake(request)
    return _found_out(session, row)


class ImportIn(BaseModel):
    # For a new registry entry; suggested when omitted.
    alias: str | None = Field(default=None, max_length=limits.size(Artifact.alias))
    local: bool = False           # import as a local artifact: no source, hashes as found
    # A local artifact's name (its repository is local/<name>).
    name: str | None = Field(default=None,
                             max_length=limits.size(Artifact.repo) - len(LOCAL))
    format: str | None = Field(default=None, max_length=limits.size(Artifact.format))
    quantization: str | None = Field(default=None,
                                     max_length=limits.size(Artifact.quantization))
    # A tier id assigns the artifact to that tier, "automatic" clears the assignment, and
    # None leaves an existing artifact's assignment alone (a new one starts automatic, or
    # on the archive tier when that is where it was found).
    assignment: int | Literal["automatic"] | None = None
    protected: bool | None = None
    personal_use: bool | None = None
    # Add as a new alias: the match's commit becomes a new registry entry beside the held
    # one, and the files move into its own folder (hf/<owner>/<repo>@<short commit>).
    new_alias: bool = False
    # A split build only: the companion table it is imported with, one of the matched
    # variant's tables. Needed when the found files hold none or several of them.
    table: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))


class ImportOut(BaseModel):
    artifact: ArtifactOut
    job: JobOut
    warning: str | None = None


class BulkIn(BaseModel):
    ids: list[int]
    # Choices for the artifacts this import adds. One already in the registry keeps its own.
    assignment: int | Literal["automatic"] | None = None
    protected: bool | None = None
    personal_use: bool | None = None


class BulkItem(BaseModel):
    id: int
    ok: bool
    error: str | None = None
    artifact: str | None = None
    job_id: int | None = None


def _local_entry(session: Session, row: FoundModel, body: ImportIn) -> Artifact:
    files = [*row.files, *row.extras]
    default_name, default_quant = store.local_defaults(row)
    name = (body.name or default_name).strip().strip("/")
    if not name or "/" in name or name in (".", ".."):
        raise EntryError(422, "a local artifact needs a name without '/'")
    repo = f"{LOCAL}{name}"
    quant = body.quantization if body.quantization is not None else default_quant
    # The defaults come from the folder's name and the GGUF header: refused, never cut, when
    # one does not fit (catalog/limits.py); the user can give a shorter one.
    for what, value, column in (("the name", repo, Artifact.repo),
                                ("the format", body.format or row.format, Artifact.format),
                                ("the quantization", quant, Artifact.quantization)):
        err = limits.problem(what, value, column)
        if err is not None:
            raise EntryError(422, f"cannot import this as a local artifact: {err}; "
                             "give a shorter one")
    had = session.scalars(select(Artifact).where(Artifact.repo == repo)).first()
    if had is not None and had.removed and not had.superseded:
        # A removed local artifact of this name: its files come back under its alias and
        # lock, so the import passes only when every hash agrees with what was removed.
        return had
    if had is not None and not had.superseded and not had.copies and row.artifact_id == had.id:
        # An earlier import of these files brought it back from removed and failed: it is
        # still these files' entry, so trying again is not a second artifact of the name.
        return had
    if had is not None:
        raise EntryError(409, f"a local artifact named {name} is already in the registry")
    check_alias(body.alias)
    art = new_entry(session, body.alias or suggest_alias(repo, quant), body.format or row.format,
                    copy_folder(repo))
    art.source, art.repo, art.revision = "local", repo, None
    art.format, art.quantization = body.format or row.format, quant
    art.total_bytes = sum(f["size"] for f in files)
    art.notes = "Imported from files found on a tier; it has no source to download from."
    kept = row.hashes or {}   # read by a failed import: the import hashes again and must agree
    for f in files:
        art.files.append(ArtifactFile(path=f["path"], size=f["size"],
                                      sha256=kept.get(f["path"])))
    drafts.mark_role(None, art)   # no source: GGUF names alone can say it is a draft
    return art


def _entry_error(e: SourceError) -> EntryError:
    """A source error as the answer `reading_source` gives, kept an EntryError so a bulk
    import reports it for that one found model and goes on."""
    http = source_http_error(e)
    return EntryError(http.status_code, http.detail)


def _check_older_copy(current: Artifact, row: FoundModel) -> None:
    if any(c.tier_id == row.tier_id and c.state == CopyState.verified for c in current.copies):
        raise EntryError(409, f"{current.alias} already has a copy of a newer commit on "
                         f"{row.tier.name}; the two would share one folder")


def _found_table(row: FoundModel, repo: str, v: VariantInfo, table: str | None) -> VariantInfo:
    """A matched split build with its table: the one the import names, else the one table
    of the variant found beside the main file. None found, or several, is refused: an
    import never chooses a table."""
    if not v.tables:
        if table:
            raise EntryError(422, f"{v.quantization or v.key} of {repo} is not a split "
                             "build: it takes no companion table")
        return v
    there = matching.tables_found(row, v)
    pick = table or (there[0] if len(there) == 1 else None)
    if pick is None:
        what = "holds several of its companion tables" if there else \
            "holds none of its companion tables"
        raise EntryError(422, f"{table_needed(repo, v)}. The found folder {what}")
    try:
        return v.with_table(pick)
    except KeyError:
        raise EntryError(422, f"{pick} is not a companion table of {repo}. "
                         f"{table_needed(repo, v)}") from None


def _matched_entry(session: Session, row: FoundModel, body: ImportIn, src: Source) -> Artifact:
    entry, problem = store.registry_match(session, row)
    if problem:
        raise EntryError(422, problem)
    best = (row.candidates or [None])[0]
    if entry is not None and entry.superseded:
        current = session.scalar(select(Artifact).where(
            Artifact.alias == entry.alias, Artifact.superseded_by_id.is_(None)))
        if body.new_alias or current is None or current.removed:
            # The saved source candidate may still name the incomplete revision.
            best = {"confidence": matching.LIKELY, "repo": entry.repo,
                    "revision": entry.revision, "variant": row.key}
            entry = None
        else:
            check_held(session, current, entry.revision)
            _check_older_copy(current, row)
    if entry is not None:
        if (body.alias and body.alias != entry.alias) or body.new_alias:
            raise EntryError(409, f"these files are the registry entry {entry.alias}")
        return entry
    if best is None or best["confidence"] != matching.LIKELY:
        if best and best["confidence"] == matching.REPOSITORY:
            raise EntryError(422, best["reason"])
        raise EntryError(422, "this found model has no match at the source: choose a "
                         "repository and commit, or import it as a local artifact")
    repo, revision = best["repo"], best["revision"]
    try:
        detail = src.detail(repo, revision, 0)
    except SourceError as e:
        raise _entry_error(e) from e
    v = next((x for x in detail.variants
              if x.key == best["variant"] and x.repo in ("", repo)), None)
    if v is None:
        raise EntryError(404, f"variant {best['variant']} is not in {repo}")
    v = _found_table(row, repo, matching.with_found_projector(row, v), body.table)
    same = None if body.new_alias else pick_entry(session, repo, v, revision, body.alias)
    check_held(session, same, revision)   # before the folder check: say it is held
    older = False
    # A removed entry has no copy to protect (one still being removed is refused when the
    # import restores it): the import restores the alias at this commit, older or not.
    if same is not None and same.revision and same.revision != revision and not same.removed:
        try:
            commits = src.revisions(repo)   # newest first
        except SourceError as e:
            raise _entry_error(e) from e
        older = (revision in commits and same.revision in commits
                 and commits.index(revision) > commits.index(same.revision))
        if older and row.hashes and row.artifact_id == same.id and not same.copies:
            # The entry was written for this found model's import, which failed on a hash
            # mismatch, and has no copy anywhere: the alias moves to the commit the files are.
            older = False
        if older:
            _check_older_copy(same, row)
    kind = SourceType(src, detail)
    kind.ask(same)
    art = resolve_entry(session, repo, v, revision, detail.license, body.alias, older=older,
                        note=FOUND, new_alias=body.new_alias)
    kind.record(art)
    drafts.mark_role(src, art)
    return art


def _import(session: Session, row: FoundModel, body: ImportIn, src: Source) -> TransferJob:
    """Write the registry entry and queue the import job. Raises EntryError; the caller
    rolls back."""
    if row.state != FoundState.new.value:
        raise EntryError(409, f"this found model is {row.state}")
    if problem := _filename_problem(row):
        raise EntryError(422, problem)
    assign: Tier | None = None
    if isinstance(body.assignment, int):
        assign = session.get(Tier, body.assignment)
        if assign is None:
            raise EntryError(404, f"no tier {body.assignment}")
    known = {a.id for a in session.scalars(select(Artifact))}
    art = _local_entry(session, row, body) if body.local else \
        _matched_entry(session, row, body, src)
    if problem := model_path_problem(art.library_folder, (f.path for f in art.files)):
        raise EntryError(422, problem)
    session.flush()
    try:
        # Importing the files of a removed model restores it under its alias, as Download
        # again does; the import still hashes every file against its lock.
        removal.check_restorable(session, art.alias)
        removal.restore(session, art)
    except removal.RemovalError as e:
        raise EntryError(e.status, e.detail) from e
    try:
        store.file_map(row, [(f.path, f.size) for f in art.files])
    except LookupError as e:
        raise EntryError(422, f"{e.args[0]} is not among the files found; download this "
                         "variant instead, or import the files as a local artifact") from e
    busy = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op.in_(jobq.USER_OPS),
        TransferJob.tier_id == row.tier_id, TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if busy is not None:
        raise EntryError(409, f"{art.alias} already has a {busy.op} under way on "
                         f"{row.tier.name}")
    copy = session.scalars(select(Copy).where(Copy.artifact_id == art.id,
                                              Copy.tier_id == row.tier_id)).first()
    if copy is not None and copy.state == CopyState.verified:
        raise EntryError(409, f"{art.alias} already has a verified copy on {row.tier.name}")

    new = art.id not in known
    if body.assignment is not None:
        art.assign(assign, by_user=True)
    elif new and not art.superseded and row.tier.role == TierRole.archive:
        art.assign(row.tier, by_user=True)
    if body.protected is not None:
        art.protected = body.protected
    if body.personal_use is not None:
        art.personal_use = body.personal_use
    job = jobq.queue_import(session, art, row.tier, row, copy)
    job.wrote_entry = new   # an import that ends with no copy takes this entry with it
    return job


def _warning(session: Session, tier: Tier) -> str | None:
    free = jobq.free_bytes(session, tier)
    if free is None or free >= 0:
        return None
    return f"{tier.name} is now {-free / 1e9:.1f} GB over the room its budget leaves"


@router.post("/found/import", response_model=list[BulkItem])
def import_many(body: BulkIn, request: Request, session: SessionDep,
                src: SourceDep) -> list[BulkItem]:
    """Import several found models, each with its current match. The choices apply to the
    artifacts this adds; one already in the registry keeps its assignment and flags. One
    that cannot be imported does not stop the rest."""
    choices = ImportIn(assignment=body.assignment, protected=body.protected,
                       personal_use=body.personal_use)
    out: list[BulkItem] = []
    for found_id in body.ids:
        row = session.get(FoundModel, found_id)
        if row is None:
            out.append(BulkItem(id=found_id, ok=False, error=f"no found model {found_id}"))
            continue
        try:
            best = (row.candidates or [None])[0]
            had = store.registry_entry(session, row) is not None or (
                best is not None and _alias(session, row, CandidateOut(**best)) is not None)
            job = _import(session, row, ImportIn() if had else choices, src)
            session.commit()
            out.append(BulkItem(id=found_id, ok=True, artifact=job.artifact.label,
                                job_id=job.id))
        except EntryError as e:
            session.rollback()
            out.append(BulkItem(id=found_id, ok=False, error=e.detail))
    wake(request)
    return out


@router.post("/found/{found_id}/import", response_model=ImportOut, status_code=201)
def import_one(found_id: int, body: ImportIn, request: Request, session: SessionDep,
               cfg: SettingsDep, src: SourceDep) -> ImportOut:
    """Add a found model to the registry and queue its import: an agent hashes the files
    where they are and then moves them into the library layout. The click approves that."""
    row = _get(session, found_id)
    try:
        job = _import(session, row, body, src)
    except EntryError as e:   # a held entry answers with what Add as a new alias needs
        session.rollback()
        raise HTTPException(e.status, e.payload()) from e
    session.commit()
    wake(request)
    return ImportOut(artifact=artifact_out(job.artifact, cfg), job=job_out(job, cfg),
                     warning=_warning(session, row.tier))


@router.post("/found/{found_id}/ignore", response_model=FoundOut)
def ignore(found_id: int, session: SessionDep) -> FoundOut:
    row = _get(session, found_id)
    if row.state != FoundState.new.value:
        raise HTTPException(409, f"this found model is {row.state}")
    row.state = FoundState.ignored.value
    session.commit()
    return _found_out(session, row)


@router.post("/found/{found_id}/restore", response_model=FoundOut)
def restore(found_id: int, session: SessionDep) -> FoundOut:
    row = _get(session, found_id)
    if row.state != FoundState.ignored.value:
        raise HTTPException(409, f"this found model is {row.state}")
    row.state = FoundState.new.value
    session.commit()
    return _found_out(session, row)

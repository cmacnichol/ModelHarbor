"""Download from the model page: write the registry entry, resolve its lock and queue a
download job. The request makes metadata calls only; an agent fetches the files."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.catalog import ArtifactOut
from modelharbor.api.catalog import out_one as artifact_out
from modelharbor.api.jobs import JobOut, wake
from modelharbor.api.jobs import _out as job_out
from modelharbor.api.sources import reading_source
from modelharbor.catalog import codecs, drafts, limits, updates
from modelharbor.catalog.artifact_type import SourceType
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    ArtifactFile,
    Copy,
    CopyState,
    JobState,
    Tier,
    TierRole,
    TransferJob,
)
from modelharbor.catalog.registry import (
    ASKED,
    EntryError,
    pick_entry,
    resolve_entry,
    suggest_alias,
    table_needed,
)
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.sources.base import ModelDetail, Source, VariantInfo
from modelharbor.sources.speech_parts import codec_for
from modelharbor.sources.variants import companion_tables, is_projector
from modelharbor.tiers import dispatch, missing_files, removal
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers.store import default_tier, list_tiers

router = APIRouter(prefix="/api/downloads", tags=["downloads"])
SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
SourceDep = Annotated[Source, Depends(deps.hf_source)]

class DownloadIn(BaseModel):
    repo: str = Field(max_length=limits.size(Artifact.repo))
    variant: str = "default"
    # The commit to lock; the source's newest when omitted.
    revision: str | None = Field(default=None, max_length=limits.size(Artifact.revision))
    # Suggested from the repo and quantization when omitted.
    alias: str | None = Field(default=None, max_length=limits.size(Artifact.alias))
    # A split build only: the path of the companion table to download it with, one of the
    # variant's `tables`. Required for a split build; refused for any other variant.
    table: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))
    # A GGUF variant with a vision projector only: the path of the one to download it with,
    # one of the variant's `projectors`. When omitted: the one an entry of this variant is
    # locked with, else the default (docs/model-browser.md, "Variant parsing").
    projector: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))
    # A speech model whose codec is in another repository only: the codec file to download with
    # it, one of `GET /codec`. When omitted: the library's, else the one CrispASR names.
    codec: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))
    tier_id: int | None = None    # destination; the default tier when omitted
    # A tier id assigns the artifact to that tier, "automatic" clears the assignment, and
    # None leaves an existing artifact's assignment alone (a new one starts automatic).
    assignment: int | Literal["automatic"] | None = None
    personal_use: bool | None = None
    # Add as a new alias: the commit becomes a new registry entry beside the variant's
    # held one, in its own folder, under `alias` (proposed when omitted).
    new_alias: bool = False


class DraftOut(BaseModel):
    """The Splash draft (catalog/drafts.py) or the codec (catalog/codecs.py) that goes with a
    model. All empty: there is none for it."""

    alias: str | None = None
    job: JobOut | None = None   # None: the library has it or is getting it
    note: str | None = None     # why it was not added


class DownloadOut(BaseModel):
    artifact: ArtifactOut
    job: JobOut
    draft: DraftOut | None = None
    codec: DraftOut | None = None


class CodecChoice(BaseModel):
    path: str
    bytes: int
    default: bool   # the one CrispASR's own model list names


class CodecOut(BaseModel):
    """The codec the speech models of one architecture are served with."""

    repo: str
    library: str | None   # the library's, which a download without a choice uses
    choices: list[CodecChoice]   # empty when the library has one


class DraftIn(BaseModel):
    artifact_id: int
    tier_id: int | None = None   # destination; the default tier when omitted


def draft_out(added: drafts.Added | None, cfg: Settings) -> DraftOut | None:
    if added is None:
        return None
    return DraftOut(alias=added.alias, note=added.note,
                    job=job_out(added.job, cfg) if added.job else None)


class TierChoice(BaseModel):
    id: int
    name: str
    level: int
    role: str
    host: str
    free_bytes: int | None  # room left under the tier's high-water mark; None: no budget
    has_agent: bool         # an agent that can download to this tier exists


class OptionsOut(BaseModel):
    default_tier_id: int | None
    alias: str  # suggested for a new registry entry of the repo and quantization asked about
    tiers: list[TierChoice]


@router.get("/codec", response_model=CodecOut)
def codec(architecture: str, session: SessionDep, src: SourceDep) -> CodecOut:
    """The codec a download of a speech model with this architecture brings, for a variant
    whose `needs` is "codec"."""
    row = codec_for(architecture)
    if row is None:
        raise HTTPException(404, f"no codec is known for {architecture}")
    here = codecs.in_library(session, row)
    if here is not None and not here.removed:
        return CodecOut(repo=row.repo, library=here.alias, choices=[])
    with reading_source():
        found = codecs.choices(drafts.repo_detail(src, row.repo, None))
    return CodecOut(repo=row.repo, library=None, choices=[
        CodecChoice(path=v.files[0].path, bytes=v.total_bytes,
                    default=v.files[0].path == row.file)
        for v in sorted(found, key=lambda v: v.files[0].path != row.file)])


def destinations(session: Session) -> list[Tier]:
    """Tiers a download may land on: every tier, the archive tier included, hottest first."""
    return list_tiers(session)


@router.get("/options", response_model=OptionsOut)
def options(session: SessionDep, cfg: SettingsDep, repo: str = "",
            quantization: str | None = None) -> OptionsOut:
    tiers = destinations(session)
    default = default_tier(tiers)
    return OptionsOut(
        default_tier_id=default.id if default else None,
        alias=suggest_alias(repo, quantization) if repo else "",
        tiers=[TierChoice(id=t.id, name=t.name, level=t.level, role=t.role, host=t.host,
                          free_bytes=jobq.free_bytes(session, t),
                          has_agent=dispatch.tier_has_agent(t, cfg))
               for t in tiers],
    )


def _variant(
    session: Session, src: Source, body: DownloadIn,
) -> tuple[VariantInfo, str, str | None, SourceType, ModelDetail]:
    """The variant asked for, its commit, its licence and its model type. One the library
    has under another format label comes under that label, so the download goes to that
    entry, as an update of it does, and not to a second one for the same files."""
    with reading_source():
        detail = src.detail(body.repo, body.revision, 0)
    # The source may correct the spelling. Only its own variants qualify, even
    # when the model page includes a sibling with the same variant key.
    repo = detail.summary.repo
    if repo.casefold() != body.repo.casefold():
        raise HTTPException(409, f"the source identifies this repository as {repo}")
    v = next((x for x in detail.variants if x.key == body.variant and x.repo == repo), None)
    if v is None:
        raise HTTPException(404, f"variant {body.variant} not in {repo}")
    recorded = updates.library_format(session, v, detail.variants)
    if recorded is not None:
        v = v.model_copy(update={"format": recorded})
    v = _with_table(repo, v, body.table)
    revision = v.revision or detail.revision
    if not revision:
        raise HTTPException(502, f"the source gave no commit for {repo}")
    return v, revision, detail.license, SourceType(src, detail), detail


def _with_table(repo: str, v: VariantInfo, table: str | None) -> VariantInfo:
    """The variant as the request asks for it: a split build with the table it names. The
    request chooses the table, never the service."""
    label = v.quantization or v.key
    if not v.tables:
        if table:
            raise HTTPException(422, f"{label} of {repo} is not a split build: it takes no "
                                     "companion table")
        return v
    if not table:
        raise HTTPException(422, table_needed(repo, v))
    try:
        return v.with_table(table)
    except KeyError:
        raise HTTPException(422, f"{table} is not a companion table of {repo}. "
                                 f"{table_needed(repo, v)}") from None


def _with_projector(v: VariantInfo, before: Artifact | None, revision: str,
                    projector: str | None) -> VariantInfo:
    """The variant with the one projector it is locked with: the one the request names, else
    the one the entry it moves to another commit has, else the default. Refused when that
    commit offers none at all: the update would take image support from every copy."""
    label = f"{v.quantization or v.key} of {v.repo}"
    offered = [p.path for p in v.projectors]
    if projector:
        if projector not in offered:
            why = (f"{projector} is not a projector of {v.repo}. Choose one of: "
                   f"{', '.join(offered)}" if offered else
                   f"{label} has no vision projector: it takes none")
            raise HTTPException(422, why)
        return v.with_projector(projector)
    has = updates.locked_projectors(before) if before is not None else []
    if before is None or not has or before.revision == revision or before.held:
        return v   # a held entry is refused as such (_entry), which offers a new alias
    if not offered:
        if before.removed or any(is_projector(d.path) for d in v.dependencies):
            return v   # no copy is left to lose one, or the variant brings its own
        raise HTTPException(409, f"{before.alias} has the projector {', '.join(has)}, and "
                                 f"{v.repo} has no projector at {revision[:8]}: the model could "
                                 "no longer read images. Keep the revision you have, or hold it "
                                 "in the Library and add this commit as a new alias")
    if len(has) != 1:
        return v
    if has[0] not in offered:
        raise HTTPException(409, f"{before.alias} has the projector {has[0]}, which {v.repo} "
                                 f"no longer has at {revision[:8]}. Name the one to download "
                                 f"instead: {', '.join(offered)}")
    return v.with_projector(has[0])


def _check_same_projector(entry: Artifact | None, revision: str,
                          projector: str | None) -> None:
    """Refuse a projector other than the one the entry is locked with at this same commit,
    as `_check_same_table` does for a table."""
    if entry is None or not projector or entry.revision != revision or not entry.files:
        return
    has = updates.locked_projectors(entry)
    if has == [projector]:
        return
    if len(has) > 1:
        raise HTTPException(409, f"{entry.alias} is locked at this commit with several "
                                 f"projectors ({', '.join(has)}): choose one in the Library")
    raise HTTPException(409, f"{entry.alias} is locked at this commit with "
                             f"{f'the projector {has[0]}' if has else 'no projector'}: it is "
                             "not downloaded with another one at the same commit")


def _check_same_table(before: Artifact | None, v: VariantInfo, revision: str,
                      table: str | None) -> None:
    """Refuse a table other than the one the entry is locked with at this same commit: the
    entry keeps its lock, so the download would bring the table it has, not the one asked
    for. A removed entry included, and so is an earlier revision of the alias that the
    download makes current again: each is restored with its lock."""
    if before is None or not table or before.revision != revision:
        return
    locked = {f.path for f in before.files}
    if locked and table not in locked:
        has = next(iter(sorted(companion_tables(locked, before.repo))), "another table")
        raise HTTPException(409, f"{before.alias} is locked at this commit with the table "
                                 f"{has}: it is not downloaded with another table at the "
                                 "same commit")


def _add_model_files(session: Session, art: Artifact, v: VariantInfo,
                     detail: ModelDetail) -> TransferJob | None:
    """Download takes every model file of the variant (issue 473). An entry at this commit
    keeps its lock, so those it lacks are added to it here, and to its verified copies by the
    jobs this queues. The first of them; None when there is nothing to add to a copy."""
    if not updates.added_by_download(art, v, detail):
        return None
    try:
        files = updates.files_to_add(art, updates.own_projectors(art, v))
        return missing_files.add(session, art, files)
    except (updates.ProjectorGone, updates.LockDiffers, ValueError) as e:
        session.rollback()
        raise HTTPException(409, str(e)) from e


def _tier(session: Session, tier_id: int | None) -> Tier:
    allowed = destinations(session)
    if tier_id is None:
        tier = default_tier(allowed)
        if tier is None:
            raise HTTPException(422, "there is no tier to download to")
        return tier
    tier = session.get(Tier, tier_id)
    if tier is None:
        raise HTTPException(404, f"no tier {tier_id}")
    return tier


def _entry(session: Session, body: DownloadIn, v: VariantInfo, revision: str,
           license_: str | None) -> Artifact:
    try:
        return resolve_entry(session, v.repo, v, revision, license_, body.alias,
                             new_alias=body.new_alias)
    except EntryError as e:   # a held entry answers with what Add as a new alias needs
        raise HTTPException(e.status, e.payload()) from e


@router.post("", response_model=DownloadOut, status_code=201)
def start(body: DownloadIn, request: Request, session: SessionDep, cfg: SettingsDep,
          src: SourceDep) -> DownloadOut:
    """Download: every file of the variant at this commit, to the tier. When the library's
    entry of it is at this commit with fewer separate model files, the others join the entry
    and each of its verified copies; `job` is then the first `repair` of a copy if the tier
    asked for has one."""
    tier = _tier(session, body.tier_id)
    assign: Tier | None = None
    if isinstance(body.assignment, int):
        assign = session.get(Tier, body.assignment)
        if assign is None:
            raise HTTPException(404, f"no tier {body.assignment}")
    v, revision, license_, kind, detail = _variant(session, src, body)

    # The current entry this download moves to another commit, if any: then it is an update,
    # and the click approves replacing the older revision on every tier (rule 12).
    try:
        before = None if body.new_alias else pick_entry(session, v.repo, v, revision,
                                                        body.alias)
    except EntryError:
        before = None   # _entry answers with the same error
    v = _with_projector(v, before, revision, body.projector)
    updating = (before is not None and before.revision not in (None, revision)
                and not before.removed)
    kind.ask(before)
    art = _entry(session, body, v, revision, license_)
    kind.record(art)
    drafts.mark_role(src, art)
    try:   # the entry as resolved: the alias may have gone back to an earlier revision
        _check_same_table(art, v, revision, body.table)
        _check_same_projector(art, revision, body.projector)
    except HTTPException:
        session.rollback()
        raise
    if updating and before is not None and before.superseded_by_id == art.id:
        art.update_approved = art.updated_by_user = True
    try:
        # Download again: a removed model comes back under its alias, with its lock and note
        # (another commit follows the usual revision rules in resolve_entry).
        removal.check_restorable(session, art.alias)
        removal.restore(session, art)
    except removal.RemovalError as e:
        session.rollback()
        raise HTTPException(e.status, e.detail) from e
    if not art.files:
        raise HTTPException(422, "the source lists no files for this variant")
    session.flush()
    # Every revision of an alias shares one folder per tier, so one download at a time.
    busy = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op == jobq.DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if busy is not None:
        session.rollback()
        raise HTTPException(409, f"{art.alias} is already downloading to {busy.tier.name}")
    added_to = _add_model_files(session, art, v, detail)
    row = session.scalars(select(Copy).where(Copy.artifact_id == art.id,
                                             Copy.tier_id == tier.id)).first()
    there = row is not None and row.state == CopyState.verified
    if there and added_to is None:
        session.rollback()
        raise HTTPException(409, f"{art.alias} already has a verified copy on {tier.name}")

    if body.assignment is not None:
        art.assign(assign, by_user=True)
    elif tier.role == TierRole.archive and not any(
            c.state == CopyState.verified for c in art.copies):
        art.assign(tier, by_user=True)  # a download straight to the archive starts it retired
    archive = next((t for t in list_tiers(session) if t.role == TierRole.archive), None)
    if archive is not None and tier.id != archive.id:
        # The same click approves the copy to the archive tier once this download
        # verifies (docs/tiering.md, rule 9).
        art.archive_approved = True
    if body.personal_use is not None:
        art.personal_use = body.personal_use
    job = added_to if there else jobq.queue_download(session, art, tier, row)
    session.commit()
    added = drafts.add(session, src, art, tier, detail)
    with_codec = codecs.add(session, src, art, tier, detail, body.codec)
    wake(request)
    return DownloadOut(artifact=artifact_out(art, cfg), job=job_out(job, cfg),
                       draft=draft_out(added, cfg), codec=draft_out(with_codec, cfg))


@router.post("/drafts", response_model=DraftOut)
def get_draft(body: DraftIn, request: Request, session: SessionDep, cfg: SettingsDep,
              src: SourceDep) -> DraftOut:
    """Get the Splash draft of a model the library already has. The click approves the
    draft's download."""
    art = session.get(Artifact, body.artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {body.artifact_id}")
    if art.removed or art.superseded:
        raise HTTPException(409, f"{art.label} is not a current model of the library")
    added = drafts.add(session, src, art, _tier(session, body.tier_id))
    wake(request)
    return draft_out(added, cfg) or DraftOut(note="Splash has no draft for this model")


@router.post("/codecs", response_model=DraftOut)
def get_codec(body: DraftIn, request: Request, session: SessionDep, cfg: SettingsDep,
              src: SourceDep) -> DraftOut:
    """Get the codec of a speech model the library already has: linked, and downloaded unless
    the library has it. The click approves that download."""
    art = session.get(Artifact, body.artifact_id)
    if art is None:
        raise HTTPException(404, f"no artifact {body.artifact_id}")
    if art.removed or art.superseded:
        raise HTTPException(409, f"{art.label} is not a current model of the library")
    added = codecs.add(session, src, art, _tier(session, body.tier_id))
    wake(request)
    return draft_out(added, cfg) or DraftOut(note="No codec is known for this model")


class DownloadRequestIn(BaseModel):
    """A request for a download, from an MCP client or an API client: it waits for the
    user. It names no assignment, licence flag or new alias; the user decides those."""

    repo: str = Field(max_length=limits.size(Artifact.repo))
    variant: str = "default"
    revision: str | None = Field(default=None, max_length=limits.size(Artifact.revision))
    alias: str | None = Field(default=None, max_length=limits.size(Artifact.alias))
    # A split build only: the companion table asked for (as DownloadIn.table).
    table: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))
    # The vision projector asked for (as DownloadIn.projector).
    projector: str | None = Field(default=None, max_length=limits.size(ArtifactFile.path))
    tier: str | None = Field(default=None, max_length=limits.size(Tier.name))  # name
    source: Literal["api", "mcp"] = "api"
    note: str | None = Field(default=None, max_length=300)  # why, for the user to read


_ASKED_BY = {"api": "an API client", "mcp": "an MCP client"}


@router.post("/requests", response_model=DownloadOut, status_code=201)
def request_download(body: DownloadRequestIn, session: SessionDep, cfg: SettingsDep,
                     src: SourceDep) -> DownloadOut:
    """Ask for a download (docs/tiering.md, "Move requests"). It writes the registry entry
    and its lock, as a Download click does (metadata calls only), and leaves a *proposed*
    download job that waits for the user's approval; nothing is fetched and no copy is
    marked until the user approves it. Refused when the variant is in the registry at
    another commit (an update is the user's to apply) or was removed from the library
    (only the user downloads it again)."""
    tier = _tier_named(session, body.tier)
    want = DownloadIn(repo=body.repo, variant=body.variant, revision=body.revision,
                      alias=body.alias, table=body.table, projector=body.projector)
    v, revision, license_, kind, detail = _variant(session, src, want)
    try:
        before = pick_entry(session, v.repo, v, revision, body.alias)
    except EntryError as e:
        raise HTTPException(e.status, e.payload()) from e
    v = _with_projector(v, before, revision, body.projector)
    _check_same_table(before, v, revision, body.table)
    _check_same_projector(before, revision, body.projector)
    if before is not None and before.removed:
        raise HTTPException(409, f"{before.alias} was removed from the library: only the user "
                                 "downloads it again")
    if before is not None and before.revision != revision:
        raise HTTPException(409, f"this variant is in the registry as {before.alias} at "
                                 "another commit, or without one: only the user changes its "
                                 "lock")
    asked_by = _ASKED_BY[body.source]
    kind.ask(before)
    try:
        art = resolve_entry(session, v.repo, v, revision, license_, body.alias,
                            note=f"{ASKED}{asked_by}.")
    except EntryError as e:
        session.rollback()
        raise HTTPException(e.status, e.payload()) from e
    kind.record(art)
    drafts.mark_role(src, art)
    if not art.files:
        session.rollback()
        raise HTTPException(422, "the source lists no files for this variant")
    session.flush()
    asked = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == art.alias, TransferJob.op == jobq.DOWNLOAD,
        TransferJob.state.in_((*OPEN_JOB_STATES, JobState.proposed)))).first()
    if asked is not None:
        session.rollback()
        raise HTTPException(409, f"a download of {art.alias} to {asked.tier.name} is already "
                                 f"{asked.state.value}")
    row = session.scalars(select(Copy).where(Copy.artifact_id == art.id,
                                             Copy.tier_id == tier.id)).first()
    if row is not None and row.state == CopyState.verified:
        session.rollback()
        raise HTTPException(409, f"{art.alias} already has a verified copy on {tier.name}")
    reason = f"Download asked for by {asked_by}"
    if left := updates.added_by_download(art, v, detail):
        # Nothing joins an entry before the user has said so; only Download adds these.
        reason += (f" (the model's own files; {len(left)} other model "
                   f"file{'' if len(left) == 1 else 's'} of the variant "
                   f"{'is' if len(left) == 1 else 'are'} not included)")
    if body.note:
        reason += f": {body.note}"
    job = jobq.propose_download(session, art, tier, reason, wrote_entry=before is None,
                                requester=body.source)
    session.commit()
    return DownloadOut(artifact=artifact_out(art, cfg), job=job_out(job, cfg))


@router.post("/requests/{job_id}/withdraw", response_model=JobOut)
def withdraw_request(job_id: int, request: Request, session: SessionDep,
                     cfg: SettingsDep) -> JobOut:
    """An MCP client takes back a download it asked for (docs/tiering.md, "Move requests").
    Only a job that still waits for the user and was asked for over MCP; it then ends as one
    the user dismissed, the registry entry the request wrote included."""
    job = session.get(TransferJob, job_id)
    if job is None:
        raise HTTPException(404, f"no job {job_id}")
    if job.rule != jobq.DOWNLOAD_REQUEST or job.requester != "mcp":
        raise HTTPException(403, f"job {job_id} is not a download asked for over MCP: only "
                                 "the user cancels it")
    # Held until the commit, so that an approval in the same moment is not undone.
    if job.state != JobState.proposed or not jobq.change_open(session, job, state=job.state):
        raise HTTPException(409, f"a {job.state.value} job cannot be withdrawn: only one that "
                                 "still waits for the user's approval")
    before = job_out(job, cfg)
    jobq.cancel(session, job)
    wake(request)
    withdrawn = "withdrawn by the MCP client that asked for it"
    if inspect(job).was_deleted:   # it took the registry entry the request wrote with it
        return before.model_copy(update={"state": JobState.cancelled.value,
                                         "detail": withdrawn})
    job.detail = (job.detail or "").replace("dismissed by the user", withdrawn)
    session.commit()
    return job_out(job, cfg)


def _tier_named(session: Session, name: str | None) -> Tier:
    if name is None:
        return _tier(session, None)
    tier = next((t for t in destinations(session) if t.name == name), None)
    if tier is None:
        raise HTTPException(404, f"no tier {name}")
    return tier


"""A model's Splash draft follows it: a click that approves downloading a supported model
links its draft and approves the draft's download too (docs/model-browser.md, "Splash
drafts"; which models have one is `sources/splash.py`)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from modelharbor.catalog.artifact_type import SourceType
from modelharbor.catalog.models import (
    OPEN_JOB_STATES,
    Artifact,
    CopyState,
    Dependency,
    DependencyKind,
    JobState,
    Tier,
    TierRole,
    TransferJob,
)
from modelharbor.catalog.registry import EntryError, resolve_entry, suggest_alias
from modelharbor.sources import draft_detect
from modelharbor.sources.base import ModelDetail, Source, SourceError
from modelharbor.sources.splash import (
    ENGINE,
    FORMATS,
    Family,
    find_family,
    is_splash_draft,
)
from modelharbor.sources.variants import build_folder
from modelharbor.tiers import jobs as jobq
from modelharbor.tiers import removal
from modelharbor.tiers.store import list_tiers

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Added:
    """What `add` did: the draft (or the codec) the model is linked to and the download queued
    for it, or why there is none."""

    alias: str | None = None
    job: TransferJob | None = None
    note: str | None = None


def linked(artifact: Artifact) -> Artifact | None:
    """The draft for Splash the artifact already depends on."""
    return next((d.requires for d in artifact.dependencies
                 if d.kind == DependencyKind.draft and (
                     is_splash_draft(d.requires) or ENGINE in (d.requires.engines or []))), None)


def mark_role(source: Source | None, artifact: Artifact) -> None:
    """Give a new entry the role draft when it is one; an entry the library had keeps its
    role, which the user may have set. A DFlash2 draft Splash can load names Splash."""
    if not getattr(artifact, "_fresh", False):
        return
    artifact._fresh = False
    found = draft_detect.detect(source, artifact.repo, artifact.revision, artifact.format,
                                [f.path for f in artifact.files])
    if found is None:
        return
    artifact.role = "draft"
    if found.splash:
        artifact.engines = [ENGINE]


def add(session: Session, source: Source, artifact: Artifact, tier: Tier,
        detail: ModelDetail | None = None) -> Added | None:
    """Link `artifact` to its family's draft and queue the draft's download to `tier` when
    the library has no copy of it. None: Splash has no draft for this model.

    Call it with the session clean, after the model's own download is committed: it commits,
    and a failure here never takes that download back. It returns a note, not an error."""
    if (artifact.format not in FORMATS or artifact.removed or artifact.superseded
            or artifact.role == "draft"):
        return None
    try:
        draft = linked(artifact)
        if draft is None:
            if not artifact.revision or artifact.source != "huggingface":
                return None   # a local artifact: there is no card to read
            detail = detail or repo_detail(source, artifact.repo, artifact.revision)
            family = find_family(source, artifact.repo, artifact.revision, artifact.format,
                                 detail, build_folder(f.path for f in artifact.files))
            if family is None:
                return None
            draft = _entry(session, source, family, artifact)
            artifact.dependencies.append(Dependency(requires=draft, kind=DependencyKind.draft))
        out = fetch(session, draft, tier, f"Splash draft of {artifact.alias}")
        session.commit()
        return out
    except (SourceError, EntryError, removal.RemovalError, IntegrityError) as e:
        # IntegrityError: another request added the same draft at this moment.
        session.rollback()
        log.warning("no draft was added for %s: %s", artifact.alias, e)
        why = getattr(e, "detail", None) or str(e)
        return Added(note=f"Its Splash draft was not added: {why}")


def repo_detail(source: Source, repo: str, revision: str | None) -> ModelDetail:
    read = getattr(source, "repo_detail", None) or source.detail
    return read(repo, revision, 0)


def _entry(session: Session, source: Source, family: Family, model: Artifact) -> Artifact:
    """The draft's registry entry: the one the library has, at the commit it is locked to (a
    newer one is an update of its own), else a new one at the source's newest."""
    repo = family.draft_repo
    draft = session.scalars(select(Artifact).where(
        func.lower(Artifact.repo) == repo.lower(), Artifact.superseded_by_id.is_(None),
        Artifact.format != "gguf").order_by(Artifact.folder.is_not(None), Artifact.id)).first()
    if draft is None:
        detail = repo_detail(source, repo, None)
        variant = next((v for v in detail.variants if v.format != "gguf"), None)
        if variant is None or not detail.revision:
            raise EntryError(502, f"the source lists no draft files in {repo}")
        kind = SourceType(source, detail)
        kind.ask(None)
        alias = suggest_alias(repo, variant.quantization)
        if session.scalars(select(Artifact.id).where(Artifact.alias == alias)).first():
            alias = f"{alias[:90]}-{ENGINE}"
        draft = resolve_entry(session, repo, variant, detail.revision, detail.license, alias,
                              note=f"Splash draft, added with {model.alias}.")
        kind.record(draft)
        draft.role = "draft"
        if not draft.files:
            raise EntryError(502, f"the source lists no draft files in {repo}")
    draft.engines = [ENGINE]
    return draft


def fetch(session: Session, draft: Artifact, tier: Tier, reason: str) -> Added:
    """Queue the download of a model's draft, or of its codec (catalog/codecs.py), unless the
    library has it or is getting it."""
    if draft.removed:
        removal.check_restorable(session, draft.alias)
        removal.restore(session, draft)
    session.flush()
    archive = next((t for t in list_tiers(session) if t.role == TierRole.archive), None)
    if archive is not None and tier.id != archive.id:
        draft.archive_approved = True   # the same click (docs/tiering.md, rule 9)
    if any(c.state == CopyState.verified for c in draft.copies):
        return Added(draft.alias)
    open_ = session.scalars(select(TransferJob).join(
        Artifact, TransferJob.artifact_id == Artifact.id).where(
        Artifact.alias == draft.alias, TransferJob.op == jobq.DOWNLOAD,
        TransferJob.state.in_(OPEN_JOB_STATES))).first()
    if open_ is not None:
        return Added(draft.alias)
    # A download still waiting for the user is one this click approves. One that can no
    # longer be approved, or is for another tier, is left for them.
    waiting = session.scalars(select(TransferJob).where(
        TransferJob.artifact_id == draft.id, TransferJob.tier_id == tier.id,
        TransferJob.op == jobq.DOWNLOAD, TransferJob.state == JobState.proposed,
        TransferJob.rule.in_((jobq.DOWNLOAD_REQUEST, jobq.REDOWNLOAD)))).first()
    if waiting is not None:
        try:
            jobq.approve(session, waiting)
            return Added(draft.alias, waiting)
        except ValueError as e:
            log.info("job %s was not approved: %s", waiting.id, e)
    row = next((c for c in draft.copies if c.tier_id == tier.id), None)
    job = jobq.queue_download(session, draft, tier, row, reason=reason)
    return Added(draft.alias, job)

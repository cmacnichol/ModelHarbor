"""A speech model's codec follows it: a click that approves downloading a model whose codec is
in another repository links that codec and approves its download too (docs/model-browser.md,
"The codec comes with the model"; which models have one is `sources/speech_parts.py`)."""

from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from modelharbor.catalog import artifact_type, drafts, speech_files, updates
from modelharbor.catalog.draft_links import LinkError
from modelharbor.catalog.models import Artifact, DependencyKind, Tier
from modelharbor.catalog.registry import EntryError, resolve_entry, suggest_alias
from modelharbor.sources.base import ModelDetail, Source, SourceError, VariantInfo
from modelharbor.sources.engine_hint import CRISPASR
from modelharbor.sources.speech_parts import Codec, codec_for
from modelharbor.tiers import removal

log = logging.getLogger(__name__)

CODEC = DependencyKind.codec


def choices(detail: ModelDetail) -> list[VariantInfo]:
    """The codecs a repository of the table offers: its variants of one codec file."""
    return [v for v in detail.variants if v.format == "gguf" and v.repo == detail.summary.repo
            and len(v.files) == 1 and speech_files.names_codec(v.files[0].path, v.repo)]


def in_library(session: Session, row: Codec, path: str | None = None) -> Artifact | None:
    """The library's entry of this codec: the one with the file `path`, or without one any in
    the library, the file CrispASR names first. A removed one only for its own file."""
    rows = session.scalars(select(Artifact).where(
        func.lower(Artifact.repo) == row.repo.lower(), Artifact.superseded_by_id.is_(None),
        Artifact.format == "gguf").order_by(Artifact.folder.is_not(None), Artifact.id)).all()
    of = [(speech_files.file_of(a, CODEC), a) for a in rows]
    for file, art in of:
        if file == (path or row.file) and not (art.removed and path is None):
            return art
    if path is None:
        here = next((a for file, a in of if file and not a.removed), None)
        return here or next((a for file, a in of if file == row.file), None)
    return None


def _row(source: Source, model: Artifact, detail: ModelDetail | None) -> Codec | None:
    """The table's codec for `model`, by the variant the source has of it."""
    if model.source != "huggingface" or not model.revision or (
            detail is None and model.model_type != "speech"):
        return None
    detail = detail or drafts.repo_detail(source, model.repo, model.revision)
    v = updates.variant_for(model, detail.variants)
    if v is None or artifact_type.needs_of(detail, v, model.model_type) != "codec":
        return None
    return codec_for(v.architecture)


def add(session: Session, source: Source, model: Artifact, tier: Tier,
        detail: ModelDetail | None = None, path: str | None = None) -> drafts.Added | None:
    """Link `model` to its codec and queue the codec's download to `tier` when the library has
    no copy of it. `path`: the codec file chosen; the library's, or the one CrispASR names,
    when omitted. A codec the user linked stays. None: no codec is known for this model.

    As `drafts.add`: call it with the session clean; it commits, and a failure never takes the
    model's own download back. A new model is then not offered (catalog/serving.py)."""
    if model.format != "gguf" or model.removed or model.superseded or model.role == "draft":
        return None
    try:
        codec = speech_files.linked(model, CODEC)
        if codec is None:
            row = _row(source, model, detail)
            if row is None:
                return None
            codec = in_library(session, row, path) or _entry(session, source, row, model, path)
            if codec.removed:
                removal.check_restorable(session, codec.alias)
                removal.restore(session, codec)
            session.flush()
            speech_files.link(session, model, codec, CODEC)
        out = drafts.fetch(session, codec, tier, f"Codec of {model.alias}")
        session.commit()
        return out
    except (SourceError, EntryError, LinkError, removal.RemovalError, IntegrityError) as e:
        # IntegrityError: another request added the same codec at this moment.
        session.rollback()
        log.warning("no codec was added for %s: %s", model.alias, e)
        why = getattr(e, "detail", None) or str(e)
        return drafts.Added(note=f"Its codec was not added: {why}. Get codec in the Library "
                                 "tries again")


def _entry(session: Session, source: Source, row: Codec, model: Artifact,
           path: str | None) -> Artifact:
    """A new registry entry of the codec, at the source's newest commit."""
    detail = drafts.repo_detail(source, row.repo, None)
    want = path or row.file
    v = next((v for v in choices(detail) if v.files[0].path == want), None)
    if v is None or not detail.revision:
        raise EntryError(502, f"the source lists no codec {want} in {row.repo}")
    alias = suggest_alias(row.repo, None if v.quantization == "unknown" else v.quantization)
    if session.scalars(select(Artifact.id).where(Artifact.alias == alias)).first():
        alias = f"{alias[:90]}-codec"
    kind = artifact_type.SourceType(source, detail)
    kind.ask(None)
    codec = resolve_entry(session, detail.summary.repo, v, detail.revision, detail.license,
                          alias, note=f"Codec, added with {model.alias}.")
    kind.record(codec)
    codec._fresh = False   # a codec is no draft: nothing is left to read
    codec.engines = [CRISPASR]
    return codec

"""The part of a model's size that llama.cpp reads from its file as needed (`gguf_header.py`),
where it counts: the fit on a model page (`with_memory`) and the front door's inventory
(`of_part`, from what `fill` reads on the worker's passes)."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from modelharbor.catalog import context_length, gguf_header, updates
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.sources.base import (
    FileInfo,
    ModelDetail,
    Source,
    SourceError,
    SourceGated,
    SourceRateLimited,
    SourceUnavailable,
    VariantInfo,
    fit_candidates,
    no_waiting,
)
from modelharbor.sources.variants import best_fit, fit, numbered_set

log = logging.getLogger("modelharbor.on_demand")

PAGE_S = 20.0       # a model page waits no longer for headers; the next opening goes on
READERS = 6         # at once, for one page
PER_PASS = 5        # artifacts read on one worker pass


# ---------------------------------------------------------------- the library
def _parts(art: Artifact, path: str) -> list[ArtifactFile]:
    paths = set(numbered_set(path, [f.path for f in art.files]))
    return sorted((f for f in art.files if f.path in paths), key=lambda f: f.path)


def of_part(session: Session, art: Artifact, path: str) -> int | None:
    """The bytes read as needed of the model, draft or companion table at `path` in the
    artifact, its numbered set included. None when there are none or it is not known."""
    if not path.lower().endswith(".gguf") or gguf_header.is_strata(f.path for f in art.files):
        return None
    files = _parts(art, path)
    # A companion table need not name an architecture: its model does.
    tables = gguf_header.tables_of(art.files, art.repo)
    main = context_length._file(art) if files and files[0] in tables else next(iter(files), None)
    if main is None or not files:
        return None
    return gguf_header.on_demand(main, files, gguf_header.load(session, [main, *files])) or None


def _wanted(art: Artifact) -> tuple[ArtifactFile, list[ArtifactFile]] | None:
    """The model's first part, and the files that can hold its table."""
    main = context_length._file(art)
    if main is None or not main.path.lower().endswith(".gguf") or gguf_header.is_strata(
            f.path for f in art.files):
        return None
    return main, gguf_header.tables_of(art.files, art.repo) or _parts(art, main.path)


def fill(session: Session, source: Source, later: dict[int, float],
         limit: int = PER_PASS) -> int:
    """Read the headers that `of_part` lacks, of at most `limit` current artifacts with a
    source and a file large enough. Those whose context length is not read yet wait: that read
    gives the architecture too, which settles it for most. `later`, commits and errors: as
    `context_length.fill`. Returns how many were read."""
    if getattr(source, "file_start", None) is None or getattr(source, "file_rest", None) is None:
        return 0
    now = time.monotonic()
    rows = session.scalars(select(Artifact).where(
        Artifact.format == "gguf", Artifact.superseded_by_id.is_(None),
        Artifact.removed_at.is_(None), Artifact.revision.is_not(None),
        Artifact.source != "local", Artifact.context_length.is_not(None),
        Artifact.context_bytes_per_token.is_not(None),
        Artifact.files.any(ArtifactFile.size > gguf_header.MIN_BYTES))
        .order_by(Artifact.id).options(selectinload(Artifact.files),
                                       selectinload(Artifact.copies))).all()
    headers = gguf_header.load(session, [f for art in rows for f in art.files])
    session.commit()   # ends the read; the objects stay loaded
    done = asked = 0
    for art in rows:
        wanted = _wanted(art)
        if (wanted is None or later.get(art.id, now) > now or not updates.checkable(art)
                or not gguf_header.unread(*wanted, headers)):
            continue
        if asked >= limit:
            break
        asked += 1
        session.commit()   # ends the reads of `checkable`
        try:
            with no_waiting():
                _read(source, art, *wanted, headers)
            done += 1
            later.pop(art.id, None)
        except SourceRateLimited:
            raise
        except SourceError as e:
            log.info("the header of %s was not read: %s", art.label, e)
            later[art.id] = now + context_length.RETRY_S
            if not isinstance(e, SourceGated | gguf_header.NoFile):
                break
        finally:
            gguf_header.keep(session, _of(headers, [wanted[0], *wanted[1]]))
            session.commit()
    return done


def _read(source: Source, art: Artifact, main: ArtifactFile, files: list[ArtifactFile],
          headers: dict[str, gguf_header.Header]) -> None:
    """At the lock's commit, or the latest one when that is gone and every file is the same
    there."""
    try:
        gguf_header.read(source, art.repo, art.revision, main, files, headers)
    except gguf_header.NoFile:
        if art.update_revision in (None, art.revision) or not all(
                context_length._same(f, b"", art) for f in (main, *files)):
            raise
        gguf_header.read(source, art.repo, art.update_revision, main, files, headers)


def _of(headers: dict[str, gguf_header.Header], files: list) -> dict[str, gguf_header.Header]:
    keys = {f.sha256.lower() for f in files if f.sha256}
    return {k: h for k, h in headers.items() if k in keys}


# ---------------------------------------------------------------- a model page
class _Build(NamedTuple):
    """A GGUF variant to look at: its first part, and the files that can hold its table."""

    variant: VariantInfo
    main: FileInfo
    files: list[FileInfo]


def _builds(detail: ModelDetail) -> list[_Build]:
    """The variants such a table is possible for. The architecture the source names spares an
    ordinary model every read; a projector's says nothing of the model."""
    out = []
    for v in detail.variants:
        if (v.format != "gguf" or not v.files or v.separate_files or not v.revision
                or v.architecture not in {None, "clip", *gguf_header.ARCHITECTURES}
                or gguf_header.is_strata(f.path for f in v.files)):
            continue
        files = sorted((f for f in v.files if f.path.lower().endswith(".gguf")),
                       key=lambda f: f.path)
        if files:
            out.append(_Build(v, files[0], list(v.tables) or files))
    return out


def with_memory(session: Session, source: Source, detail: ModelDetail,
                memory_budget_gb: float) -> ModelDetail:
    """`detail` with each variant's `on_demand_bytes`, and the fits and the best fit by what
    is left. Reads the headers that are not kept yet, for at most about `PAGE_S`. Where one
    was not read the full size counts, and nothing here keeps the page from opening."""
    builds = _builds(detail)
    if not builds:
        return detail
    try:
        headers = gguf_header.load(session, [f for b in builds for f in (b.main, *b.files)])
        session.commit()   # no transaction is open during the reads
        before = dict(headers)
        _read_page(source, builds, headers)
        if new := {k: h for k, h in headers.items() if before.get(k) != h}:
            gguf_header.keep(session, new)
            session.commit()
    except SQLAlchemyError:
        session.rollback()
        log.exception("the headers of %s were not kept", detail.summary.repo)
        return detail
    changed = {b.variant.id: new for b in builds
               if (new := _by_memory(b, headers, memory_budget_gb)) is not None}
    if not changed:
        return detail
    variants = [changed.get(v.id, v) for v in detail.variants]
    return detail.model_copy(update={"variants": variants, "best_fit": best_fit(
        [(v.id, v.memory_bytes, v.fit or "") for v in fit_candidates(variants)])})


def _read_page(source: Source, builds: list[_Build],
               headers: dict[str, gguf_header.Header]) -> None:
    if getattr(source, "file_start", None) is None or getattr(source, "file_rest", None) is None:
        return
    in_time = gguf_header.until(PAGE_S)
    limited = False

    def check() -> None:
        in_time()
        if limited:
            raise SourceUnavailable("the source is rate limiting reads")

    def look(job: tuple[VariantInfo, FileInfo, list[FileInfo]]) -> None:
        """Without files: only the first part's architecture."""
        nonlocal limited
        v, main, files = job
        at = (source, v.repo, v.revision or "", main)
        try:
            if not files:
                gguf_header.read_main(*at, headers, check)
            elif gguf_header.unread(main, files, headers):
                gguf_header.read(*at, files, headers, check)
        except Exception as e:   # the page opens with the full size
            limited = limited or isinstance(e, SourceRateLimited)
            log.info("the header of %s %s was not read: %s", v.repo, v.key, e)

    # The ones whose verdict it can change go first. A table that several builds share is read
    # once, after the builds themselves.
    order = sorted(builds, key=lambda b: b.variant.fit == "fits")
    whole = [(b.variant, b.main, b.files) for b in order if not b.variant.tables]
    split = [b for b in order if b.variant.tables]
    tables = {(b.variant.repo, t.path): (b.variant, b.main, [t]) for b in split for t in b.files}
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        list(pool.map(look, whole))
        list(pool.map(look, [(b.variant, b.main, []) for b in split]))
        list(pool.map(look, tables.values()))


def _by_memory(build: _Build, headers: dict[str, gguf_header.Header],
               budget: float) -> VariantInfo | None:
    """The variant by its size in memory, or None when that is the size it has."""
    v = build.variant

    def verdict(total: int, known: str | None) -> str | None:
        return known if known is None else fit(total, budget)

    tables = []
    for t in v.tables:
        less = gguf_header.on_demand(build.main, [t], headers) or 0
        tables.append(t.model_copy(update={
            "on_demand_bytes": less, "fit": verdict(t.total_bytes - less, t.fit)}))
    less = (next((t.on_demand_bytes for t in tables if t.path == v.suggested_table), 0)
            if tables else gguf_header.on_demand(build.main, build.files, headers) or 0)
    if not less and not any(t.on_demand_bytes for t in tables):
        return None
    return v.model_copy(update={
        "on_demand_bytes": less, "tables": tables,
        "fit": verdict(v.total_bytes - less, v.fit),
        "projectors": [p.model_copy(update={"fit": verdict(p.total_bytes - less, p.fit)})
                       for p in v.projectors]})

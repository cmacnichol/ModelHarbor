"""Model browser endpoints (read-only toward the source)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.settings import HardwareDep
from modelharbor.catalog import on_demand, updates
from modelharbor.catalog.registry import pick_entry
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.sources.base import (
    FormatFilter,
    ModelDetail,
    ModelSummary,
    OtherFile,
    SortKey,
    Source,
    SourceError,
    SourceGated,
    SourceNotFound,
    TypeFilter,
    VariantInfo,
    read_model,
)

router = APIRouter(prefix="/api/sources/hf", tags=["sources"])

SourceDep = Annotated[Source, Depends(deps.hf_source)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
SessionDep = Annotated[Session, Depends(get_session)]


def source_http_error(e: SourceError) -> HTTPException:
    """The answer for a source that could not answer a read: not found 404 (the message
    names the revision when that is what is missing), gated 403, anything else 502."""
    if isinstance(e, SourceGated):
        return HTTPException(403, str(e))
    if isinstance(e, SourceNotFound):
        return HTTPException(404, str(e))
    return HTTPException(502, str(e))


@contextmanager
def reading_source() -> Iterator[None]:
    """Turn a source error raised inside the block into its HTTP answer."""
    try:
        yield
    except SourceError as e:
        raise source_http_error(e) from e


@router.get("/models", response_model=list[ModelSummary])
def search(
    src: SourceDep,
    q: str = "",
    # Repeat to select several formats (any of them); none, or "any", means every format.
    format: Annotated[list[FormatFilter] | None, Query()] = None,  # noqa: A002
    sort: SortKey = "best",
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    # Keep only repositories with a variant of at most this many GB.
    max_gb: Annotated[float | None, Query(gt=0)] = None,
    # Keep only repositories of this model type; one without a task on the source has none.
    type: TypeFilter = "any",  # noqa: A002
) -> list[ModelSummary]:
    typed = {} if type == "any" else {"kind": type}
    with reading_source():
        return src.search(q, format or ["any"], sort, limit, max_gb, **typed)


@router.get("/models/{repo:path}", response_model=ModelDetail)
def detail(repo: str, src: SourceDep, hw: HardwareDep, session: SessionDep,
           revision: str | None = None) -> ModelDetail:
    with reading_source():
        found = read_model(src, repo, revision, hw.memory_budget_gb)
    found = on_demand.with_memory(session, src, found, hw.memory_budget_gb)
    variants = [v.model_copy(update={
        "library_format": updates.library_format(session, v, found.variants),
        "library_lacks": _library_lacks(session, v, found)})
        for v in found.variants]
    return found.model_copy(update={"variants": variants})


def _library_lacks(session: Session, v: VariantInfo, found: ModelDetail) -> list[OtherFile]:
    """What a Download of `v` brings beyond the files of the entry it goes to."""
    if v.format != "gguf" or not v.revision:
        return []
    entry = pick_entry(session, v.repo, v, v.revision)
    if entry is None:
        return []
    return [OtherFile(**o) for o in updates.added_by_download(entry, v, found)]


@router.get("/card/{repo:path}", response_class=PlainTextResponse)
def card(repo: str, src: SourceDep, revision: str | None = None) -> str:
    with reading_source():
        return src.card(repo, revision)

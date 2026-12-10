"""Model browser endpoints (read-only toward the source)."""

from __future__ import annotations

from typing import Annotated

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from huggingface_hub.errors import GatedRepoError, RepositoryNotFoundError

from modelharbor.api import deps
from modelharbor.api.settings import HardwareDep
from modelharbor.config import Settings
from modelharbor.sources.base import FormatFilter, ModelDetail, ModelSummary, SortKey, Source

router = APIRouter(prefix="/api/sources/hf", tags=["sources"])

SourceDep = Annotated[Source, Depends(deps.hf_source)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


def _not_found(e: Exception, repo: str) -> HTTPException:
    if isinstance(e, GatedRepoError):
        return HTTPException(403, f"{repo} is gated; set HF_TOKEN with access")
    return HTTPException(404, f"{repo} not found")


@router.get("/models", response_model=list[ModelSummary])
def search(
    src: SourceDep,
    q: str = "",
    format: FormatFilter = "any",  # noqa: A002
    sort: SortKey = "best",
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> list[ModelSummary]:
    return src.search(q, format, sort, limit)


@router.get("/models/{repo:path}", response_model=ModelDetail)
def detail(repo: str, src: SourceDep, hw: HardwareDep, revision: str | None = None) -> ModelDetail:
    try:
        return src.detail(repo, revision, hw.memory_budget_gb)
    except (RepositoryNotFoundError, GatedRepoError) as e:
        raise _not_found(e, repo) from e


@router.get("/card/{repo:path}", response_class=PlainTextResponse)
def card(repo: str, src: SourceDep, revision: str | None = None) -> str:
    return src.card(repo, revision)


@router.get("/registry-entry/{repo:path}", response_class=PlainTextResponse)
def registry_entry(
    repo: str, src: SourceDep, hw: HardwareDep, variant: str = "default",
    alias: str | None = None, revision: str | None = None,
) -> str:
    """YAML to paste into the registry (storage/models.yml) (phase-0 stand-in for "add")."""
    d = src.detail(repo, revision, hw.memory_budget_gb)
    v = next((x for x in d.variants if x.key == variant and x.repo in ("", repo)), None)
    if v is None:
        raise HTTPException(404, f"variant {variant} not in {repo}")
    name = alias or repo.split("/")[-1].lower().replace("_", "-")
    entry: dict = {
        "repo": repo,
        "group": 5,
        "format": v.format,
        "role": "target",
    }
    if v.format == "gguf":
        entry["include"] = v.include
    entry |= {
        "expected_gb": round(v.total_bytes / 1e9, 1),
        "license": d.license or "unknown",
        "engines": ["llama-cpp"] if v.format == "gguf" else ["omlx"],
        "purpose": [],
        "storage_policy": "nas-only",
        "notes": f"Added from ModelHarbor; Hub commit {d.revision} at browse time.",
    }
    return yaml.safe_dump({name: entry}, sort_keys=False, allow_unicode=True)

"""Assistant endpoints: LLM suggestions only."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from modelharbor.api import deps
from modelharbor.api.settings import HardwareDep
from modelharbor.config import Settings
from modelharbor.llm import tasks
from modelharbor.llm.client import LLMClient, LLMUnavailable
from modelharbor.sources.base import Source

router = APIRouter(prefix="/api/assistant", tags=["assistant"])
LLMDep = Annotated[LLMClient, Depends(deps.llm)]
SourceDep = Annotated[Source, Depends(deps.hf_source)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]


class RepoIn(BaseModel):
    repo: str
    revision: str | None = None


class SearchIn(BaseModel):
    text: str


class ExplainIn(BaseModel):
    proposal: dict[str, Any]


def _call(fn, *args):
    try:
        return fn(*args)
    except LLMUnavailable as e:
        raise HTTPException(503, str(e)) from e
    except ValueError as e:
        raise HTTPException(502, f"unusable model reply: {e}") from e


@router.post("/summarize")
def summarize(body: RepoIn, llm: LLMDep, src: SourceDep) -> dict:
    card = src.card(body.repo, body.revision)
    if not card:
        raise HTTPException(404, "no model card")
    return _call(tasks.summarize_card, llm, body.repo, card)


@router.post("/recommend")
def recommend(body: RepoIn, llm: LLMDep, src: SourceDep, hw: HardwareDep) -> dict:
    detail = src.detail(body.repo, body.revision, hw.memory_budget_gb)
    return _call(tasks.recommend_variant, llm, detail, hw.memory_gb, hw.memory_budget_gb)


@router.post("/search")
def search(body: SearchIn, llm: LLMDep) -> dict:
    return _call(tasks.parse_search, llm, body.text)


@router.post("/explain")
def explain(body: ExplainIn, llm: LLMDep) -> dict:
    return _call(tasks.explain_proposal, llm, body.proposal)

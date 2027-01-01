"""Assistant endpoints: LLM suggestions only.

They read the catalog (a Library model's note and tags among it) and write nothing: no reply
can create, change or clear a note or a tag, approve or start anything.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from modelharbor.api import deps
from modelharbor.api.settings import HardwareDep, mcp_assistant
from modelharbor.api.sources import reading_source
from modelharbor.catalog import on_demand
from modelharbor.catalog.models import Artifact
from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.llm import tasks
from modelharbor.llm.client import LLMClient, LLMUnavailable
from modelharbor.sources.base import Source, read_model

router = APIRouter(prefix="/api/assistant", tags=["assistant"])
LLMDep = Annotated[LLMClient, Depends(deps.llm)]
SourceDep = Annotated[Source, Depends(deps.hf_source)]
SettingsDep = Annotated[Settings, Depends(deps.settings)]
SessionDep = Annotated[Session, Depends(get_session)]


def _notes(session: Session, *where: Any) -> list[dict[str, Any]]:
    """The notes and tags of the current Library models matching `where`, each left out
    when the user turned it off for the assistant. Read only."""
    allowed = mcp_assistant(session)
    if not (allowed.assistant_notes or allowed.assistant_tags):
        return []
    arts = session.scalars(select(Artifact).where(
        Artifact.superseded_by_id.is_(None), Artifact.removed_at.is_(None),
        *where,
    ).order_by(Artifact.alias))
    out = []
    for a in arts:
        said: dict[str, Any] = {}
        if allowed.assistant_notes and a.user_note:
            said["note"] = a.user_note
        if allowed.assistant_tags and a.tags:
            said["tags"] = list(a.tags)
        if said:
            # Alias, repository and quantization tie each entry to the variant it is about.
            out.append({"alias": a.alias, "repo": a.repo, "quantization": a.quantization}
                       | said)
    return out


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
    with reading_source():
        card = src.card(body.repo, body.revision)
    if not card:
        raise HTTPException(404, "no model card")
    return _call(tasks.summarize_card, llm, body.repo, card)


@router.post("/recommend")
def recommend(body: RepoIn, llm: LLMDep, src: SourceDep, hw: HardwareDep,
              session: SessionDep) -> dict:
    with reading_source():
        detail = read_model(src, body.repo, body.revision, hw.memory_budget_gb)
    detail = on_demand.with_memory(session, src, detail, hw.memory_budget_gb)
    # A model page may combine a family's sibling repositories: every one is a candidate.
    notes = _notes(session, Artifact.repo.in_({body.repo, detail.summary.repo, *detail.repos}))
    return _call(tasks.recommend_variant, llm, detail, hw.memory_gb, hw.memory_budget_gb,
                 notes)


@router.post("/search")
def search(body: SearchIn, llm: LLMDep) -> dict:
    return _call(tasks.parse_search, llm, body.text)


@router.post("/explain")
def explain(body: ExplainIn, llm: LLMDep, session: SessionDep) -> dict:
    named = {str(item["alias"])
             for key in ("actions", "blocked")
             for item in body.proposal.get(key) or []
             if isinstance(item, dict) and item.get("alias")}
    notes = _notes(session, Artifact.alias.in_(named)) if named else []
    return _call(tasks.explain_proposal, llm, body.proposal, notes)

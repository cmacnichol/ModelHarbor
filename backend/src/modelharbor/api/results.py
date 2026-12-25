"""The latest results of ModelKnots for a model's page (docs/plan.md, "Benchmark records").
ModelKnots keeps them; nothing of them is stored here."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from modelharbor import modelknots
from modelharbor.api import deps
from modelharbor.config import Settings

router = APIRouter(prefix="/api/results", tags=["results"])


class ResultsOut(BaseModel):
    url: str | None              # where a browser opens ModelKnots; unset: there is none
    problem: str | None = None   # why it could not be read
    results: list[modelknots.Result] = []


@router.get("", response_model=ResultsOut)
def latest(repo: Annotated[list[str], Query(min_length=1)],
           cfg: Annotated[Settings, Depends(deps.settings)]) -> ResultsOut:
    """The latest result of each measured model from these repositories, with links into
    ModelKnots. Without a ModelKnots, or when it cannot be read, there are none."""
    where = cfg.modelknots
    if where.url is None:
        return ResultsOut(url=None)
    pages = where.ui_url or where.url
    try:
        return ResultsOut(url=pages, results=modelknots.results(cfg, repo))
    except modelknots.ModelKnotsError as e:
        return ResultsOut(url=pages, problem=str(e))

"""Shared FastAPI dependencies. Overridden in tests."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from modelharbor.config import Settings
from modelharbor.db import get_session
from modelharbor.llm import provider
from modelharbor.llm.client import LLMClient
from modelharbor.sources.base import Source


def settings(request: Request) -> Settings:
    return request.app.state.settings


def hf_source(request: Request) -> Source:
    return request.app.state.hf


def llm(request: Request, session: Annotated[Session, Depends(get_session)]) -> LLMClient:
    """The assistant's client for the provider in force: the values saved in Settings over
    harbor.yml's (`app.state.llm` is built from the file). The client for saved values is
    kept until they change."""
    base: LLMClient = request.app.state.llm
    cfg = provider.effective(session, base.cfg)
    if cfg == base.cfg:
        return base
    kept = getattr(request.app.state, "llm_saved", None)
    if kept is None or kept[0] is not base or kept[1].cfg != cfg:
        kept = (base, base.with_config(cfg))
        request.app.state.llm_saved = kept
    return kept[1]

"""Shared FastAPI dependencies. Overridden in tests."""

from __future__ import annotations

from fastapi import Request

from modelharbor.config import Settings
from modelharbor.llm.client import LLMClient
from modelharbor.sources.base import Source


def settings(request: Request) -> Settings:
    return request.app.state.settings


def hf_source(request: Request) -> Source:
    return request.app.state.hf


def llm(request: Request) -> LLMClient:
    return request.app.state.llm

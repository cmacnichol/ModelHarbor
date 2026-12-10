"""Source protocol and the shapes the model browser consumes."""

from __future__ import annotations

import datetime as dt
from typing import Literal, Protocol

from pydantic import BaseModel

SortKey = Literal["best", "downloads", "likes", "updated", "trending"]
FormatFilter = Literal["any", "gguf", "mlx", "safetensors"]


class ModelSummary(BaseModel):
    repo: str
    author: str | None = None
    downloads: int | None = None
    likes: int | None = None
    last_modified: dt.datetime | None = None
    pipeline_tag: str | None = None
    library: str | None = None
    formats: list[str] = []
    gated: bool | str | None = None
    tags: list[str] = []


class FileInfo(BaseModel):
    path: str
    size: int | None = None
    sha256: str | None = None


class VariantInfo(BaseModel):
    key: str
    format: str
    quantization: str | None
    total_bytes: int
    fit: str
    files: list[FileInfo]
    dependencies: list[FileInfo]
    include: list[str]


class ModelDetail(BaseModel):
    summary: ModelSummary
    revision: str | None
    license: str | None
    base_model: list[str] = []
    variants: list[VariantInfo]


class Source(Protocol):
    name: str

    def search(
        self, query: str, fmt: FormatFilter, sort: SortKey, limit: int
    ) -> list[ModelSummary]: ...

    def detail(self, repo: str, revision: str | None, memory_budget_gb: float) -> ModelDetail: ...

    def card(self, repo: str, revision: str | None) -> str: ...

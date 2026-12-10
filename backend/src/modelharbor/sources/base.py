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
    # Facts for the model detail page; each is None or empty when the source does not say.
    created_at: dt.datetime | None = None
    parameters: int | None = None       # parameter count
    architecture: str | None = None     # for example qwen3, gemma3, llama
    context_length: int | None = None   # tokens the model was trained for
    capabilities: list[str] = []        # vision, tools, reasoning, embedding
    languages: list[str] = []
    best_fit: str | None = None         # key of the largest variant that fits the memory budget


class Source(Protocol):
    name: str

    def search(
        self, query: str, fmt: FormatFilter, sort: SortKey, limit: int
    ) -> list[ModelSummary]: ...

    def detail(self, repo: str, revision: str | None, memory_budget_gb: float) -> ModelDetail: ...

    def card(self, repo: str, revision: str | None) -> str: ...

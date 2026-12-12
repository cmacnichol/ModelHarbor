"""Source protocol and the shapes the model browser consumes."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Literal, Protocol

from pydantic import BaseModel, model_validator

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
    # Sibling repos that differ only in quantization are shown as one model. `repo` is the
    # best-ranked member; `members` lists every member found, itself included.
    family: str = ""
    members: list[str] = []
    quantizations: list[str] = []
    # The smallest variant across the members, in bytes; read only for a search with a
    # size limit, None otherwise.
    smallest_bytes: int | None = None


class FileInfo(BaseModel):
    path: str
    size: int | None = None
    sha256: str | None = None


class VariantInfo(BaseModel):
    id: str = ""        # unique on a model page: "<repo>#<key>"
    repo: str = ""      # the repository this variant downloads from
    revision: str | None = None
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
    best_fit: str | None = None         # id of the largest variant that fits the memory budget
    repos: list[str] = []               # every repository whose variants are listed

    @model_validator(mode="after")
    def _fill_variant_ids(self) -> ModelDetail:
        for v in self.variants:
            v.repo = v.repo or self.summary.repo
            v.revision = v.revision or self.revision
            v.id = v.id or f"{v.repo}#{v.key}"
        if not self.repos:
            self.repos = [self.summary.repo]
        return self


class Source(Protocol):
    name: str

    def search(
        self, query: str, fmts: Sequence[FormatFilter], sort: SortKey, limit: int,
        max_gb: float | None = None,
    ) -> list[ModelSummary]:
        """Models with any of `fmts` (none, or "any": every format). With `max_gb`, only
        repositories with a variant of at most that many GB."""
        ...

    def detail(self, repo: str, revision: str | None, memory_budget_gb: float) -> ModelDetail: ...

    def revisions(self, repo: str, limit: int | None = None) -> list[str]:
        """The repository's commits, newest first; with `limit`, at most that many, read
        without listing the rest."""
        ...

    def card(self, repo: str, revision: str | None) -> str: ...

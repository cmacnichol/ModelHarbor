"""Hugging Face source: search, repo detail with variants, model card. Read-only."""

from __future__ import annotations

from typing import Any

import httpx
from huggingface_hub import HfApi

from modelharbor.sources.base import (
    FileInfo,
    FormatFilter,
    ModelDetail,
    ModelSummary,
    SortKey,
    VariantInfo,
)
from modelharbor.sources.variants import (
    RepoFile,
    best_fit,
    capabilities,
    fit,
    group_variants,
    is_projector,
)

_SORT = {
    "best": None,
    "downloads": "downloads",
    "likes": "likes",
    "updated": "last_modified",
    "trending": "trending_score",
}
_FORMAT_TAGS = ("gguf", "mlx", "safetensors", "onnx")
_EXPAND = ["author", "downloads", "likes", "lastModified", "pipeline_tag", "library_name",
           "tags", "gated"]


def _formats(tags: list[str], library: str | None) -> list[str]:
    found = {t for t in tags if t in _FORMAT_TAGS}
    if library in _FORMAT_TAGS:
        found.add(library)
    return sorted(found)


def _summary(m: Any) -> ModelSummary:
    tags = list(getattr(m, "tags", None) or [])
    library = getattr(m, "library_name", None)
    repo = m.id
    return ModelSummary(
        repo=repo,
        author=getattr(m, "author", None) or repo.split("/")[0],
        downloads=getattr(m, "downloads", None),
        likes=getattr(m, "likes", None),
        last_modified=getattr(m, "last_modified", None),
        pipeline_tag=getattr(m, "pipeline_tag", None),
        library=library,
        formats=_formats(tags, library),
        gated=getattr(m, "gated", None),
        tags=tags,
    )


def _chat_template(gguf: dict, config: dict) -> str:
    """The chat template as text, wherever the Hub put it (a string or a list of named ones)."""
    template = gguf.get("chat_template") or (config.get("tokenizer_config") or {}).get(
        "chat_template"
    ) or config.get("chat_template_jinja") or ""
    if isinstance(template, list):
        return " ".join(str(t.get("template", "")) for t in template if isinstance(t, dict))
    return str(template)


class HuggingFaceSource:
    name = "huggingface"

    def __init__(self, endpoint: str = "https://huggingface.co", token: str | None = None):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.api = HfApi(endpoint=self.endpoint, token=token)

    def search(
        self, query: str, fmt: FormatFilter = "any", sort: SortKey = "best", limit: int = 30
    ) -> list[ModelSummary]:
        kwargs: dict[str, Any] = {
            "search": query or None,
            "limit": max(1, min(limit, 100)),
            "expand": _EXPAND,
        }
        if fmt != "any":
            kwargs["filter"] = fmt
        if _SORT[sort]:
            kwargs["sort"] = _SORT[sort]
        return [_summary(m) for m in self.api.list_models(**kwargs)]

    def detail(
        self, repo: str, revision: str | None = None, memory_budget_gb: float = 96
    ) -> ModelDetail:
        info = self.api.model_info(repo, revision=revision, files_metadata=True)
        files = [
            RepoFile(
                path=s.rfilename,
                size=s.size,
                sha256=(s.lfs.sha256 if getattr(s, "lfs", None) else None),
            )
            for s in (info.siblings or [])
        ]
        tags = list(info.tags or [])
        variants = [
            VariantInfo(
                key=v.key,
                format=v.format,
                quantization=v.quantization,
                total_bytes=v.total_bytes,
                fit=fit(v.total_bytes, memory_budget_gb),
                files=[FileInfo(**f.__dict__) for f in v.files],
                dependencies=[FileInfo(**f.__dict__) for f in v.dependencies],
                include=v.include,
            )
            for v in group_variants(repo, files, tags)
        ]
        card = info.card_data.to_dict() if getattr(info, "card_data", None) else {}
        base = card.get("base_model") or []
        gguf = getattr(info, "gguf", None) or {}
        config = getattr(info, "config", None) or {}
        safetensors = getattr(info, "safetensors", None)
        languages = card.get("language") or []
        return ModelDetail(
            created_at=getattr(info, "created_at", None),
            parameters=getattr(safetensors, "total", None) or gguf.get("total") or None,
            architecture=gguf.get("architecture") or config.get("model_type"),
            context_length=gguf.get("context_length"),
            capabilities=capabilities(
                getattr(info, "pipeline_tag", None), tags, _chat_template(gguf, config),
                any(is_projector(f.path) for f in files),
            ),
            languages=[languages] if isinstance(languages, str) else [str(x) for x in languages],
            best_fit=best_fit([(v.key, v.total_bytes, v.fit) for v in variants]),
            summary=_summary(info),
            revision=info.sha,
            license=card.get("license") or next(
                (t.split(":", 1)[1] for t in tags if t.startswith("license:")), None
            ),
            base_model=[base] if isinstance(base, str) else list(base),
            variants=variants,
        )

    def card(self, repo: str, revision: str | None = None) -> str:
        url = f"{self.endpoint}/{repo}/resolve/{revision or 'main'}/README.md"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = httpx.get(url, headers=headers, follow_redirects=True, timeout=30)
        if r.status_code == 404:
            return ""
        r.raise_for_status()
        return r.text

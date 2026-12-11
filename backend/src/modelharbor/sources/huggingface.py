"""Hugging Face source: search, repo detail with variants, model card. Read-only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
    family,
    fit,
    group_variants,
    is_projector,
    mlx_quant,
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


MAX_SIBLINGS = 11


def group_families(results: list[ModelSummary]) -> list[ModelSummary]:
    """Fold search results that differ only in quantization into one entry, keeping the
    best-ranked member as the entry and the order of first appearance."""
    groups: dict[str, ModelSummary] = {}
    for m in results:
        key = family(m.repo)
        head = groups.get(key)
        if head is None:
            m.family, m.members = key, [m.repo]
            m.quantizations = [q] if (q := mlx_quant(m.repo)) else []
            groups[key] = m
            continue
        head.members.append(m.repo)
        if (q := mlx_quant(m.repo)) and q not in head.quantizations:
            head.quantizations.append(q)
        head.downloads = (head.downloads or 0) + (m.downloads or 0)
        head.likes = max(head.likes or 0, m.likes or 0)
        if m.last_modified and (not head.last_modified or m.last_modified > head.last_modified):
            head.last_modified = m.last_modified
        head.formats = sorted(set(head.formats) | set(m.formats))
    return list(groups.values())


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
        return group_families([_summary(m) for m in self.api.list_models(**kwargs)])

    def siblings(self, repo: str) -> list[str]:
        """Other repos by the same author that differ from `repo` only in quantization."""
        author, _, _ = repo.partition("/")
        fam = family(repo)
        if fam == repo:
            return []  # no quantization in the name, so nothing to group with
        found = self.api.list_models(author=author, search=fam.split("/", 1)[1], limit=100)
        return sorted(m.id for m in found if m.id != repo and family(m.id) == fam)[:MAX_SIBLINGS]

    def detail(
        self, repo: str, revision: str | None = None, memory_budget_gb: float = 96
    ) -> ModelDetail:
        """One model page: the repo's own detail, plus the variants of its sibling repos."""
        own = self._single(repo, revision, memory_budget_gb)
        others = self.siblings(repo) if revision is None else []
        if not others:
            return own

        def load(other: str) -> ModelDetail | None:
            try:
                return self._single(other, None, memory_budget_gb)
            except Exception:  # a gated or broken sibling must not hide the page
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            loaded = [d for d in pool.map(load, others) if d is not None]
        variants = sorted((v for d in [own, *loaded] for v in d.variants),
                          key=lambda v: v.total_bytes)
        own.variants = variants
        own.repos = [own.summary.repo, *(d.summary.repo for d in loaded)]
        own.summary.family, own.summary.members = family(repo), list(own.repos)
        own.best_fit = best_fit([(v.id, v.total_bytes, v.fit) for v in variants])
        return own

    def _single(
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
            best_fit=best_fit([(f"{repo}#{v.key}", v.total_bytes, v.fit) for v in variants]),
            summary=_summary(info),
            revision=info.sha,
            license=card.get("license") or next(
                (t.split(":", 1)[1] for t in tags if t.startswith("license:")), None
            ),
            base_model=[base] if isinstance(base, str) else list(base),
            variants=variants,
        )

    def revisions(self, repo: str) -> list[str]:
        """The repository's commits on its main branch, newest first."""
        return [c.commit_id for c in self.api.list_repo_commits(repo)]

    def card(self, repo: str, revision: str | None = None) -> str:
        url = f"{self.endpoint}/{repo}/resolve/{revision or 'main'}/README.md"
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = httpx.get(url, headers=headers, follow_redirects=True, timeout=30)
        if r.status_code == 404:
            return ""
        r.raise_for_status()
        return r.text

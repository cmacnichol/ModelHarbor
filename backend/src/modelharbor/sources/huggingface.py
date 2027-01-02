"""Hugging Face source: search, repo detail with variants, model card. Read-only."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import islice, zip_longest
from threading import Event
from typing import Any
from urllib.parse import quote

import httpx
from huggingface_hub import HfApi
from huggingface_hub.errors import (
    GatedRepoError,
    HfHubHTTPError,
    HFValidationError,
    RepositoryNotFoundError,
    RevisionNotFoundError,
)
from huggingface_hub.utils import validate_repo_id

from modelharbor.agent import gguf as gguf_header
from modelharbor.sources.base import (
    FileInfo,
    FormatFilter,
    ModelDetail,
    ModelSummary,
    ProjectorInfo,
    SortKey,
    SourceError,
    SourceGated,
    SourceNotFound,
    SourceRateLimited,
    SourceUnavailable,
    TableInfo,
    TypeFilter,
    VariantInfo,
    fit_candidates,
    waits_on_rate_limit,
)
from modelharbor.sources.engine_hint import engines_for
from modelharbor.sources.model_type import (
    SOUND,
    ModelType,
    config_architectures,
    config_type,
    find_task,
    model_type,
    search_tasks,
    type_by_config,
    type_by_library,
)
from modelharbor.sources.speech_parts import needs, part_of
from modelharbor.sources.variants import (
    RepoFile,
    Variant,
    best_fit,
    capabilities,
    family,
    fit,
    group_variants,
    is_projector,
    least_bytes,
    mlx_quant,
    undecided_tables,
)

try:  # huggingface_hub's own HTTP client; its transport errors are not httpx's
    from httpx2 import HTTPError as _Httpx2Error

    _TRANSPORT: tuple[type[Exception], ...] = (httpx.HTTPError, _Httpx2Error, OSError)
except ImportError:  # pragma: no cover - an older huggingface_hub uses httpx itself
    _TRANSPORT = (httpx.HTTPError, OSError)

try:
    from modelharbor.agent import hubnet
except ImportError:  # pragma: no cover - needs huggingface_hub's own HTTP client
    hubnet = None


def _carried[T](fn: Callable[[str], T]) -> Callable[[str], T]:
    """`fn`, run in a copy of the calling thread's context: a pool thread starts with its
    own, so a read inside `no_waiting` would otherwise wait out a rate limit there."""
    ctx = contextvars.copy_context()
    return lambda arg: ctx.copy().run(fn, arg)


def _reason(e: Exception) -> str:
    first = next((line for line in str(e).splitlines() if line.strip()), "")
    return f"{type(e).__name__}: {first[:160]}" if first else type(e).__name__


def source_error(e: Exception, repo: str | None, revision: str | None) -> SourceError | None:
    """The source-neutral error for a Hub client error, or None for any other exception
    (a bug here, which should stay one)."""
    if isinstance(e, SourceError):
        return e
    if isinstance(e, GatedRepoError):  # a subclass of RepositoryNotFoundError: test first
        return SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo, revision)
    if isinstance(e, RevisionNotFoundError):
        return SourceNotFound(f"{repo} has no revision {revision or 'main'}", repo,
                              revision or "main")
    if isinstance(e, RepositoryNotFoundError | HFValidationError):
        return SourceNotFound(f"{repo} not found", repo)
    if isinstance(e, (HfHubHTTPError, *_TRANSPORT)):
        what = repo or "the search"
        return SourceUnavailable(f"the source did not answer for {what} ({_reason(e)})",
                                 repo, revision)
    return None


@contextmanager
def _reading(repo: str | None = None, revision: str | None = None) -> Iterator[None]:
    try:
        yield
    except Exception as e:
        mapped = source_error(e, repo, revision)
        if mapped is None or mapped is e:
            raise
        raise mapped from e


_SORT = {
    "best": None,
    "downloads": "downloads",
    "likes": "likes",
    "updated": "last_modified",
    "trending": "trending_score",
}
log = logging.getLogger(__name__)

_FORMAT_TAGS = ("gguf", "mlx", "safetensors", "onnx")
_EXPAND = ["author", "downloads", "likes", "lastModified", "pipeline_tag", "library_name",
           "tags", "gated"]
# What a search also reads of each repository for the labels of a model for sound
# (`_sound_facts`): with the same request, and not for a type that has none.
_EXPAND_SOUND = ["gguf", "siblings"]
# A search for a model type (docs/model-browser.md, "Filtering by model type").
TYPE_ROWS = 100         # read per task and format: some are of another type and are dropped
MAX_SIZE_READS = 120    # with a size limit: what three formats' searches of 40 come to


def _formats(tags: list[str], library: str | None) -> list[str]:
    found = {t for t in tags if t in _FORMAT_TAGS}
    if library in _FORMAT_TAGS:
        found.add(library)
    return sorted(found)


def _summary(m: Any) -> ModelSummary:
    tags = list(getattr(m, "tags", None) or [])
    library = getattr(m, "library_name", None)
    repo = m.id
    task = getattr(m, "pipeline_tag", None)
    kind = model_type(find_task(task, tags), repo)
    return ModelSummary(
        repo=repo,
        author=getattr(m, "author", None) or repo.split("/")[0],
        downloads=getattr(m, "downloads", None),
        likes=getattr(m, "likes", None),
        last_modified=getattr(m, "last_modified", None),
        pipeline_tag=task,
        model_type=type_by_library(library, tags) if kind == "unknown" else kind,
        library=library,
        formats=_formats(tags, library),
        gated=getattr(m, "gated", None),
        tags=tags,
    )


def _sound_facts(m: Any, s: ModelSummary) -> ModelSummary:
    """`s` with what its GGUF files are and need (sources/speech_parts.py), from what the
    search itself read: no request. Nothing for other formats, whose config it does not read."""
    paths = [f.rfilename for f in (getattr(m, "siblings", None) or [])
             if f.rfilename.lower().endswith(".gguf")]
    if not paths:
        return s
    if part := part_of(paths, s.repo):
        s.part = part
        return s
    if s.model_type not in SOUND:
        return s
    architecture = (getattr(m, "gguf", None) or {}).get("architecture")
    s.engines = engines_for(s.repo, "gguf", s.tags, s.model_type, architecture, paths,
                            any(is_projector(p) for p in paths))
    s.needs = needs(s.model_type, s.engines, architecture, paths, s.repo, variant=False)
    return s


def _chat_template(gguf: dict, config: dict) -> str:
    """The chat template as text, wherever the Hub put it (a string or a list of named ones)."""
    template = gguf.get("chat_template") or (config.get("tokenizer_config") or {}).get(
        "chat_template"
    ) or config.get("chat_template_jinja") or ""
    if isinstance(template, list):
        return " ".join(str(t.get("template", "")) for t in template if isinstance(t, dict))
    return str(template)


MAX_SIBLINGS = 11
MAX_HEADER_READS = 32   # of one repository; past it, names decide
BASE_TIMEOUT_S = 10.0   # a base model is read only for its type: a slow one is given up


_QUANTIZED = "base_model:quantized:"


def declared_base(repo: str, tags: Sequence[str]) -> str | None:
    """The repository of the same author that `repo` says it is a quantization of (the
    Hub's ``base_model:quantized:<repo>`` tag, which GGUF, MLX and other conversions carry),
    or None. A base by another author, and a fine-tune, adapter or merge relation, never
    count: those are other models."""
    author = repo.partition("/")[0]
    for tag in tags:
        if tag.startswith(_QUANTIZED):
            base = tag[len(_QUANTIZED):]
            if base != repo and "/" in base and base.partition("/")[0] == author:
                return base
    return None


def family_of(repo: str, tags: Sequence[str]) -> str:
    """The family key of a repository: its declared base of the same author, else itself,
    with a quantization suffix removed (docs/model-browser.md, "Model families"). The
    declaration is followed one step."""
    return family(declared_base(repo, tags) or repo)


def group_families(results: list[ModelSummary]) -> list[ModelSummary]:
    """Fold search results of one family (the same model in another quantization, format or
    packaging) into one entry, keeping the best-ranked member as the entry and the order of
    first appearance. Reads the tags the results carry: no request."""
    groups: dict[str, ModelSummary] = {}
    for m in results:
        key = family_of(m.repo, m.tags)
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
        if head.model_type == "unknown":  # the best-ranked member that has a type
            head.model_type = m.model_type
        head.engines = list(dict.fromkeys([*head.engines, *m.engines]))
        head.needs = head.needs or m.needs
        head.part = head.part if head.part == m.part else None
        if m.smallest_bytes is not None:
            head.smallest_bytes = min(head.smallest_bytes or m.smallest_bytes, m.smallest_bytes)
    return list(groups.values())


_SORT_FIELD = {"downloads": "downloads", "likes": "likes", "updated": "last_modified"}


def merge_results(lists: list[list[ModelSummary]], sort: SortKey) -> list[ModelSummary]:
    """Merge one result list per format, each repository once. Sorts with a field to compare
    are re-sorted by it; best match and trending, which the Hub ranks, are interleaved."""
    if len(lists) == 1:
        return lists[0]
    if field := _SORT_FIELD.get(sort):
        merged = sorted((m for rows in lists for m in rows),
                        key=lambda m: (getattr(m, field) is not None, getattr(m, field) or 0),
                        reverse=True)
    else:
        merged = [m for rank in zip_longest(*lists) for m in rank if m is not None]
    seen: set[str] = set()
    return [m for m in merged if not (m.repo in seen or seen.add(m.repo))]


def _variant_info(v: Variant, memory_budget_gb: float) -> VariantInfo:
    """The variant as the model browser reads it. A split build's size and fit count the
    table suggested for it; each of its tables carries the size and fit with that table."""
    suggested = v.suggested_table
    total = v.total_bytes + ((suggested.size or 0) if suggested else 0)
    return VariantInfo(
        key=v.key,
        format=v.format,
        quantization=v.quantization,
        total_bytes=total,
        fit=fit(total, memory_budget_gb),
        files=[FileInfo(**f.__dict__) for f in v.files],
        dependencies=[FileInfo(**f.__dict__) for f in v.dependencies],
        include=v.include,
        tables=[TableInfo(**t.__dict__, total_bytes=v.total_bytes + (t.size or 0),
                          fit=fit(v.total_bytes + (t.size or 0), memory_budget_gb))
                for t in v.tables],
        suggested_table=suggested.path if suggested else None,
        projectors=[ProjectorInfo(**p.__dict__, total_bytes=with_p,
                                  fit=fit(with_p, memory_budget_gb))
                    for p in v.projectors
                    for with_p in [total - (v.projectors[0].size or 0) + (p.size or 0)]],
        projector=v.projectors[0].path if v.projectors else None,
        separate_files=v.separate_files,
    )


class HuggingFaceSource:
    name = "huggingface"

    def __init__(self, endpoint: str = "https://huggingface.co", token: str | None = None):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        if hubnet:
            hubnet.install()  # IPv4 when the source's IPv6 addresses do not connect (issue 96)
        self.api = HfApi(endpoint=self.endpoint, token=token)

    def search(
        self, query: str, fmts: Sequence[FormatFilter] = ("any",), sort: SortKey = "best",
        limit: int = 30, max_gb: float | None = None, kind: TypeFilter = "any",
    ) -> list[ModelSummary]:
        """One Hub search per format (the Hub's tag filter means "all of"), merged; for a
        model type, one per format and task of that type."""
        limit = max(1, min(limit, 100))
        if isinstance(fmts, str):  # one format given on its own
            fmts = [fmts]
        wanted: list[str | None] = (
            [None] if not fmts or "any" in fmts else list(dict.fromkeys(fmts))
        )
        with _reading():
            if kind != "any":
                rows = self._typed(query, wanted, sort, kind)
            else:
                rows = merge_results(self._search_lists(query, wanted, sort, limit), sort)
        # The size filter goes before the cut, so a result from another format's search
        # that meets the limit is not lost to one ranked above it that does not.
        rows = self._under(rows, max_gb, limit) if max_gb is not None else rows[:limit]
        return group_families(rows)

    def _search_lists(
        self, query: str, wanted: list[str | None], sort: SortKey, limit: int,
    ) -> list[list[ModelSummary]]:
        lists = []
        for fmt in wanted:
            kwargs: dict[str, Any] = {"search": query or None, "limit": limit,
                                      "expand": [*_EXPAND, *_EXPAND_SOUND]}
            if fmt:
                kwargs["filter"] = fmt
            if _SORT[sort]:
                kwargs["sort"] = _SORT[sort]
            lists.append([_sound_facts(m, _summary(m))
                          for m in self.api.list_models(**kwargs)])
        return lists

    def _typed(
        self, query: str, wanted: list[str | None], sort: SortKey, kind: ModelType,
    ) -> list[ModelSummary]:
        """The models of one type, each once, in the order the Hub ranks them: the lists are
        merged by the field it sorts by, which for best match is the trending score too (its
        default order). What a list holds of another type is dropped by the same mapping as
        the badge. At most `MAX_SIZE_READS` rows."""
        field = _SORT[sort] or "trending_score"
        expand = [*_EXPAND, *(_EXPAND_SOUND if kind in SOUND else ()), "trendingScore"]
        asks: list[dict[str, Any]] = [
            {"search": f"{query} {word}".strip() or None, "filter": [t for t in (fmt, task) if t],
             "limit": TYPE_ROWS, "expand": expand, "sort": field}
            for task, word in search_tasks(kind) for fmt in wanted]
        with ThreadPoolExecutor(max_workers=8) as pool:
            lists = list(pool.map(
                _carried(lambda kw: list(self.api.list_models(**kw))), asks))
        found = {m.id: m for rank in zip_longest(*lists) for m in rank if m is not None}
        ranked = sorted(found.values(), reverse=True, key=lambda m: (
            getattr(m, field, None) is not None, getattr(m, field, None) or 0))
        rows = (_sound_facts(m, s) for m in ranked if (s := _summary(m)).model_type == kind)
        return list(islice(rows, MAX_SIZE_READS))

    def smallest_variant(self, repo: str) -> int | None:
        """Bytes of the repository's smallest variant whose every file has a known size, or
        None when no variant has one."""
        info = self.api.model_info(repo, files_metadata=True)
        files = [RepoFile(path=s.rfilename, size=s.size) for s in (info.siblings or [])]
        sizes = [least_bytes(v) for v in group_variants(repo, files, list(info.tags or []))
                 if v.files]
        return min((s for s in sizes if s is not None), default=None)

    def _under(self, rows: list[ModelSummary], max_gb: float, limit: int) -> list[ModelSummary]:
        """The first `limit` rows, in order, with a variant of at most `max_gb`. A row whose
        size cannot be read is left out, since it cannot be shown to meet the limit. Rows are
        looked up a batch at a time, never more than are still needed, and looking stops once
        `limit` rows qualify."""

        def size(m: ModelSummary) -> int | None:
            try:
                return self.smallest_variant(m.repo)
            except Exception:  # gated, removed or unreachable: size unknown
                return None

        kept: list[ModelSummary] = []
        start = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            while start < len(rows) and len(kept) < limit:
                batch = rows[start:start + min(8, limit - len(kept))]
                start += len(batch)
                for m, s in zip(batch, pool.map(size, batch), strict=True):
                    if s is not None and s <= max_gb * 1e9:
                        m.smallest_bytes = s
                        kept.append(m)
        return kept

    def siblings(self, repo: str, tags: Sequence[str] = ()) -> list[str]:
        """The other repositories of `repo`'s family, `tags` being its own: at most
        `MAX_SIBLINGS`. Two list requests, whatever the family's size: the author's
        repositories that declare the family's base, and those named like the family (the
        list carries each one's tags, so none is read to decide). Past the cap the family is
        its first `MAX_SIBLINGS` + 1 repositories by name, the last giving way to `repo`
        when it is not one of them, so every member's page shows the same ones."""
        author = repo.partition("/")[0]
        base = declared_base(repo, tags)
        head = family(base or repo)
        asks: list[dict[str, Any]] = [
            {"author": author, "filter": _QUANTIZED + (base or repo), "limit": 100},
            {"author": author, "search": head.split("/", 1)[1], "limit": 100},
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            found = [m for rows in pool.map(
                _carried(lambda kw: list(self.api.list_models(**kw))), asks) for m in rows]
        members = {m.id for m in found
                   if m.id.partition("/")[0] == author
                   and family_of(m.id, list(getattr(m, "tags", None) or [])) == head}
        members |= {repo, base or repo}
        kept = sorted(members, key=lambda r: (r.lower(), r))[:MAX_SIBLINGS + 1]
        if repo not in kept:
            kept[-1] = repo
        return [r for r in kept if r != repo]

    def detail(
        self, repo: str, revision: str | None = None, memory_budget_gb: float = 96
    ) -> ModelDetail:
        """One model page: the repo's own detail, plus the variants of its sibling repos."""
        with _reading(repo, revision):
            own = self._single(repo, revision, memory_budget_gb)
            # A pinned revision is that repository alone, and so is one with no variant
            # (an adapter, issue 176): it is not part of a family.
            alone = revision is not None or not own.variants
            others = [] if alone else self.siblings(repo, own.summary.tags)
        if not others:
            return own

        def load(other: str) -> ModelDetail | None:
            try:
                return self._single(other, None, memory_budget_gb)
            except SourceRateLimited:  # the rest would be refused too: the caller decides
                raise
            except Exception:  # a gated or broken sibling must not hide the page
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            loaded = [d for d in pool.map(_carried(load), others) if d is not None]
        variants = sorted((v for d in [own, *loaded] for v in d.variants),
                          key=lambda v: v.total_bytes)
        own.variants = variants
        # A sibling with no variant (an adapter, issue 176) is not part of the family.
        own.repos = [own.summary.repo, *(d.summary.repo for d in loaded if d.variants)]
        own.summary.family = family_of(repo, own.summary.tags)
        own.summary.members = list(own.repos)
        own.best_fit = best_fit([(v.id, v.total_bytes, v.fit) for v in fit_candidates(variants)])
        return own

    def repo_detail(
        self, repo: str, revision: str | None = None, memory_budget_gb: float = 96
    ) -> ModelDetail:
        """One repository on its own, without its family's other repositories: one request
        (the update check, docs/tiering.md, "Updates"), and mostly no more (`_tensors`)."""
        with _reading(repo, revision):
            return self._single(repo, revision, memory_budget_gb)

    def base_type(self, detail: ModelDetail) -> ModelType:
        """The type by the task of the base model the card names (the first, when several),
        whoever published it: one request, or none without a base. Followed one step."""
        repo = detail.summary.repo
        base = next((b for b in detail.base_model if b and b != repo), None)
        if base is None:
            return "unknown"
        with _reading(base):
            info = self.api.model_info(base, expand=["pipeline_tag", "tags"],
                                       timeout=BASE_TIMEOUT_S)
        return model_type(find_task(info.pipeline_tag, info.tags or []), repo, base)

    def _single(
        self, repo: str, revision: str | None = None, memory_budget_gb: float = 96
    ) -> ModelDetail:
        info = self.api.model_info(repo, revision=revision, files_metadata=True)
        files = [
            RepoFile(
                path=s.rfilename,
                size=s.size,
                sha256=(s.lfs.sha256 if getattr(s, "lfs", None) else None),
                blob_id=getattr(s, "blob_id", None),
            )
            for s in (info.siblings or [])
        ]
        tags = list(info.tags or [])
        summary = _summary(info)
        config = getattr(info, "config", None) or {}
        named, architectures = config_type(config), config_architectures(config)
        gguf = getattr(info, "gguf", None) or {}
        if summary.model_type == "unknown":
            summary.model_type = type_by_config(named or gguf.get("architecture"))
        elif summary.model_type == "audio" and not find_task(summary.pipeline_tag, tags):
            # Only the library said so: the config may say which kind of sound.
            kind = type_by_config(named)
            summary.model_type = kind if kind in SOUND else "audio"
        variants = [_variant_info(v, memory_budget_gb).model_copy(update={
                        "architecture": (gguf.get("architecture") if v.format == "gguf"
                                         else None),
                        "kind": summary.model_type,
                        "engines": engines_for(
                            repo, v.format, tags, summary.model_type,
                            (v.format == "gguf" and gguf.get("architecture")) or named,
                            [f.path for f in v.files], bool(v.projectors),
                            architectures)})
                    for v in group_variants(repo, files, tags,
                                            self._tensors(repo, info.sha, files))]
        if len({v.format for v in variants}) > 1:
            summary.formats = sorted(set(summary.formats) | {v.format for v in variants})
        card = info.card_data.to_dict() if getattr(info, "card_data", None) else {}
        base = card.get("base_model") or []
        safetensors = getattr(info, "safetensors", None)
        languages = card.get("language") or []
        return ModelDetail(
            created_at=getattr(info, "created_at", None),
            parameters=getattr(safetensors, "total", None) or gguf.get("total") or None,
            architecture=gguf.get("architecture") or config.get("model_type"),
            architectures=architectures,
            context_length=gguf.get("context_length"),
            capabilities=capabilities(
                getattr(info, "pipeline_tag", None), tags, _chat_template(gguf, config),
                any(is_projector(f.path) for f in files), summary.model_type in SOUND,
            ),
            languages=[languages] if isinstance(languages, str) else [str(x) for x in languages],
            best_fit=best_fit([(f"{repo}#{v.key}", v.total_bytes, v.fit)
                               for v in fit_candidates(variants)]),
            summary=summary,
            revision=info.sha,
            license=card.get("license") or next(
                (t.split(":", 1)[1] for t in tags if t.startswith("license:")), None
            ),
            base_model=[base] if isinstance(base, str) else list(base),
            variants=variants,
        )

    def _tensors(self, repo: str, revision: str | None, files: list[RepoFile]) -> dict[str, int]:
        """How many tensors the files list whose names do not say whether they are companion
        tables: one small read each, none for most repositories (issue 469). A file that
        cannot be read is left out, and its name decides. A rate limit ends the reads; inside
        `no_waiting` it is raised, since a listing without them is not an answer."""
        paths = undecided_tables((f.path for f in files), repo)[:MAX_HEADER_READS]
        if not paths or not revision:
            return {}

        limited = Event()

        def count(path: str) -> int | None:
            if limited.is_set():    # the rest would be refused too
                return None
            try:
                data = self.file_start(repo, revision, path, gguf_header.HEADER_BYTES)
            except Exception as e:
                if isinstance(e, SourceRateLimited):
                    limited.set()
                    if not waits_on_rate_limit():
                        raise
                log.info("the header of %s in %s was not read: %s", path, repo, e)
                return None
            return gguf_header.tensor_count(data or b"")

        with ThreadPoolExecutor(max_workers=6) as pool:
            counts = pool.map(_carried(count), paths)
            return {p: n for p, n in zip(paths, counts, strict=True) if n is not None}

    def revisions(self, repo: str, limit: int | None = None) -> list[str]:
        """The repository's commits on its main branch, newest first. With `limit`, only the
        pages that hold the first `limit` commits are requested (the Hub pages this list;
        `list_repo_commits` would read every page)."""
        with _reading(repo):
            return self._revisions(repo, limit)

    def _revisions(self, repo: str, limit: int | None) -> list[str]:
        if limit is None:
            return [c.commit_id for c in self.api.list_repo_commits(repo)]
        from huggingface_hub.utils import build_hf_headers, paginate

        validate_repo_id(repo)
        pages = paginate(f"{self.endpoint}/api/models/{repo}/commits/main", params={},
                         headers=build_hf_headers(token=self.token))
        return [str(item["id"]) for item in islice(pages, max(limit, 0))]

    def _file_url(self, repo: str, revision: str | None, path: str) -> str:
        """The address of a repository's file. The request carries the user's token, and both
        names can come from the caller, so neither may lead to another address of the source:
        HFValidationError for a name that is none, and a revision is one escaped segment."""
        validate_repo_id(repo)
        revision = revision or "main"
        if revision in (".", ".."):
            raise SourceNotFound(f"{repo} has no revision {revision}", repo, revision)
        return f"{self.endpoint}/{repo}/resolve/{quote(revision, safe='')}/{quote(path)}"

    def repo_config(self, repo: str, revision: str | None = None,
                    path: str = "config.json") -> dict | None:
        """The repository's `config.json` at `path`, or None when it has none."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        with _reading(repo, revision):
            url = self._file_url(repo, revision, path)
            r = httpx.get(url, headers=headers, follow_redirects=True, timeout=BASE_TIMEOUT_S)
            if r.status_code == 404:
                return None
            if r.status_code in (401, 403):
                raise SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo, revision)
            if r.status_code >= 400:
                raise SourceUnavailable(
                    f"the source did not answer for {repo} (HTTP {r.status_code})",
                    repo, revision)
            try:
                config = r.json()
            except ValueError:
                return None
            return config if isinstance(config, dict) else None

    @contextmanager
    def _ranged(self, repo: str, revision: str, path: str, start: int,
                limit: int) -> Iterator[httpx.Response | None]:
        """The answer to a request for bytes `start` to `limit` of a file at a commit, its body
        not read yet; None when there is no such file or commit."""
        with _reading(repo, revision):
            url = self._file_url(repo, revision, path)
        headers = {"Range": f"bytes={start}-{limit - 1}", "Accept-Encoding": "identity"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        with _reading(repo, revision), httpx.stream(
                "GET", url, headers=headers, follow_redirects=True, timeout=BASE_TIMEOUT_S) as r:
            if r.status_code == 404:
                yield None
                return
            if r.status_code in (401, 403):
                raise SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo, revision)
            if r.status_code == 429:
                raise SourceRateLimited(
                    f"the source answered 429 Too Many Requests for {repo}",
                    hubnet.retry_after(r.headers) if hubnet else None, repo, revision)
            if r.status_code >= 400:
                raise SourceUnavailable(
                    f"the source did not answer for {repo} (HTTP {r.status_code})",
                    repo, revision)
            yield r

    def file_start(self, repo: str, revision: str, path: str, limit: int) -> bytes | None:
        """The first `limit` bytes of a file at a commit, or None when there is no such file
        or commit. Never reads on, also when the source ignores the range."""
        with self._ranged(repo, revision, path, 0, limit) as r:
            if r is None:
                return None
            data = bytearray()
            for chunk in r.iter_bytes(64 * 2**10):
                data += chunk
                if len(data) >= limit:
                    break
            return bytes(data[:limit])

    def file_rest(self, repo: str, revision: str, path: str, start: int,
                  limit: int) -> Iterator[bytes]:
        """Bytes `start` to `limit` of a file at a commit, in pieces as they come. Close it to
        end the request. A source that ignores the range is refused: it would send the file
        from its first byte."""
        with self._ranged(repo, revision, path, start, limit) as r:
            if r is None or r.status_code != 206:
                raise SourceUnavailable(f"the source did not send a part of {path} in {repo}",
                                        repo, revision)
            yield from r.iter_bytes(64 * 2**10)

    def base_models(self, repo: str) -> list[str]:
        """The base models the repository's card names."""
        with _reading(repo):
            info = self.api.model_info(repo, expand=["cardData"], timeout=BASE_TIMEOUT_S)
        card = info.card_data.to_dict() if getattr(info, "card_data", None) else {}
        base = card.get("base_model") or []
        return [base] if isinstance(base, str) else list(base)

    def card(self, repo: str, revision: str | None = None) -> str:
        """The README at `revision` (default: main), or "" when the repository has none."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        with _reading(repo, revision):
            url = self._file_url(repo, revision, "README.md")
            r = httpx.get(url, headers=headers, follow_redirects=True, timeout=30)
            if r.status_code < 400:
                return r.text
            code = r.headers.get("X-Error-Code")
            if code == "GatedRepo":
                raise SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo, revision)
            if r.status_code in (401, 403, 404):
                # The file endpoint answers a missing README and an unknown revision alike
                # (404, EntryNotFound), and a missing repository with a bare 401: the
                # repository's metadata says which it is, raising when it is not there.
                self.api.model_info(repo, revision=revision)
                if r.status_code == 404:
                    return ""
                raise SourceGated(f"{repo} is gated; set HF_TOKEN with access", repo, revision)
            raise SourceUnavailable(
                f"the source did not answer for {repo} (HTTP {r.status_code})", repo, revision)

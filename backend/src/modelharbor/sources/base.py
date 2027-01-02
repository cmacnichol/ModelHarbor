"""Source protocol and the shapes the model browser consumes."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, Protocol

from pydantic import BaseModel, Field, computed_field, model_validator

from modelharbor.agent import gguf
from modelharbor.sources.engine_hint import engines_for
from modelharbor.sources.model_type import SOUND, ModelType
from modelharbor.sources.speech_parts import Needs, Part, needs, part_of
from modelharbor.sources.variants import best_fit, projector_precision, says_vision

log = logging.getLogger(__name__)

SortKey = Literal["best", "downloads", "likes", "updated", "trending"]
FormatFilter = Literal["any", "gguf", "mlx", "safetensors"]
# "any", or a model type a search can ask for: every one but Other and Unknown.
TypeFilter = Literal["any", "text", "embedding", "reranker", "image", "video", "speech",
                     "transcription", "audio"]


class ModelSummary(BaseModel):
    repo: str
    author: str | None = None
    downloads: int | None = None
    likes: int | None = None
    last_modified: dt.datetime | None = None
    pipeline_tag: str | None = None
    # What the model produces (sources/model_type.py), from the repository's own task or
    # source tags; `fill_model_type` also asks its base model. A hint from the source.
    model_type: ModelType = "unknown"
    library: str | None = None
    formats: list[str] = []
    gated: bool | str | None = None
    tags: list[str] = []
    # The repos of one model family (model-browser.md) are shown as one model. `repo` is the
    # best-ranked member; `members` lists every member found, itself included.
    family: str = ""
    members: list[str] = []
    quantizations: list[str] = []
    # The smallest variant across the members, in bytes; read only for a search with a
    # size limit, None otherwise.
    smallest_bytes: int | None = None
    # What a search says of the GGUF files of a model for sound, as `VariantInfo` does of a
    # variant; empty on a model page, where each variant says it.
    engines: list[str] = []
    part: Part | None = None
    needs: Needs | None = None


class FileInfo(BaseModel):
    path: str
    size: int | None = None
    sha256: str | None = None
    # The source's git blob id: content for the small files it does not hash (configuration,
    # tokenizer, chat template), compared by the update check (docs/tiering.md, "Updates").
    blob_id: str | None = None


class TableInfo(FileInfo):
    """A companion table a split build may be downloaded with."""

    total_bytes: int = 0   # the variant with this table
    fit: str | None = ""   # the fit badge of the variant with this table
    on_demand_bytes: int = 0   # as the variant's

    @computed_field
    def memory_bytes(self) -> int:
        """`total_bytes` without `on_demand_bytes`."""
        return self.total_bytes - self.on_demand_bytes


Reads = Literal["images", "sound"]


class ProjectorInfo(FileInfo):
    """A vision projector a GGUF variant may be downloaded with."""

    # What its own header says it reads; empty: neither. None: not read, which is every
    # projector outside a model page (`check_projectors`).
    reads: list[Reads] | None = None

    total_bytes: int = 0   # the variant with this projector (and a split build's suggested table)
    fit: str | None = ""   # the fit badge of the variant with this projector


_FITS = ("fits", "tight", "too-large")


def _worse(*fits: str | None) -> str | None:
    """The least favourable of these fit badges; an empty one says nothing. None, no verdict,
    when one of them has none."""
    if None in fits:
        return None
    return max(fits, key=lambda f: _FITS.index(f) if f in _FITS else -1)


class OtherFile(BaseModel):
    """A separate model file of a variant that the library's entry does not have."""

    path: str        # of the first part, for a numbered set
    size: int = 0    # of all its parts
    parts: int = 1


class VariantInfo(BaseModel):
    id: str = ""        # unique on a model page: "<repo>#<key>"
    repo: str = ""      # the repository this variant downloads from
    revision: str | None = None
    key: str
    format: str
    quantization: str | None
    total_bytes: int
    # Of `total_bytes`, a per-layer embedding table that llama.cpp reads from the file as it is
    # needed and does not keep in memory (catalog/on_demand.py); 0 when none is known.
    on_demand_bytes: int = 0
    # By `memory_bytes`. None: the size does not tell the memory it needs (a video model).
    fit: str | None
    files: list[FileInfo]
    dependencies: list[FileInfo]
    include: list[str]
    # A split build (docs/model-browser.md, "Variant parsing"): the repository's companion
    # tables, of which it needs exactly one, and the one a page selects first. `files`,
    # `dependencies` and `include` leave the table out until one is chosen (`with_table`);
    # `total_bytes` and `fit` count the suggested one. Empty for every other variant.
    tables: list[TableInfo] = []
    suggested_table: str | None = None
    # A GGUF variant (issue 280): the repository's vision projectors, the default first, and
    # the chosen one, which is among `dependencies` and `include` and counted in
    # `total_bytes`. Empty and None for a repository without a projector.
    projectors: list[ProjectorInfo] = []
    projector: str | None = None
    # Model files that are not parts of one numbered set, when there are several (issue 457);
    # else 0. Parts of one model or different models: the page says so before a download.
    separate_files: int = 0
    # The architecture the source names for the repository's GGUF files: of one of them, so a
    # hint. None for other formats and when it names none.
    architecture: str | None = None
    # The engines the repository says it is for (sources/engine_hint.py), by the registry's
    # names; empty: it names none, and a new entry starts with the format's default.
    engines: list[str] = []
    # What a page says of it before a download (sources/speech_parts.py), set by `read_model`:
    # its GGUF files are a codec or a voice file and no model; it needs a codec from another
    # repository, or may need more files.
    part: Part | None = None
    needs: Needs | None = None
    # The model type of its own repository, which on a family's page may be another one.
    kind: ModelType = Field(default="unknown", exclude=True)
    # The format this variant's entry in the library is recorded with, when that is not
    # `format` (catalog/updates.library_format). Set by the API, never by a source.
    library_format: str | None = None
    # The separate model files a Download of this variant brings beyond those its entry in the
    # library has (catalog/updates.added_by_download); empty without an entry. Set by the API.
    library_lacks: list[OtherFile] = []

    @computed_field
    def memory_bytes(self) -> int:
        """`total_bytes` without `on_demand_bytes`: what `fit` and the best fit go by."""
        return self.total_bytes - self.on_demand_bytes

    def with_projector(self, path: str) -> VariantInfo:
        """This variant with the projector at `path` in place of the chosen one. KeyError
        when the repository offers no such projector."""
        return self.with_projectors([path])

    def with_projectors(self, paths: Sequence[str]) -> VariantInfo:
        """This variant with exactly these of its projectors: one, or for an artifact locked
        before one was chosen (the update check, updates.own_projectors) none or several.
        KeyError for the first the repository does not offer."""
        offered = {p.path: p for p in self.projectors}
        new = [offered[p] for p in paths]
        old = {d.path for d in self.dependencies} & set(offered)
        if old == set(paths):
            return self
        rest = [d for d in self.dependencies if d.path not in old]
        more = sum(p.size or 0 for p in new) - sum(offered[p].size or 0 for p in old)
        fit = new[0].fit if len(new) == 1 else self.fit
        return self.model_copy(update={
            "dependencies": [*rest, *(FileInfo(path=p.path, size=p.size, sha256=p.sha256,
                                               blob_id=p.blob_id) for p in new)],
            "projector": paths[0] if paths else None,
            "include": sorted({*self.include, *paths} - (old - set(paths))),
            "total_bytes": self.total_bytes + more, "fit": fit,
            # The fit of a table together with a projector is not known here: the worse one.
            "tables": [t.model_copy(update={"total_bytes": t.total_bytes + more,
                                            "fit": _worse(t.fit, fit)}) for t in self.tables]})

    def with_table(self, path: str) -> VariantInfo:
        """This split build with the table at `path` chosen: one of its dependencies, as a
        projector is, so the lock, the size, the download and the update check carry it.
        KeyError when the variant offers no such table."""
        table = next((t for t in self.tables if t.path == path), None)
        if table is None:
            raise KeyError(path)
        chosen = FileInfo(path=table.path, size=table.size, sha256=table.sha256,
                          blob_id=table.blob_id)
        return self.model_copy(update={
            "dependencies": [*self.dependencies, chosen], "tables": [],
            "suggested_table": None, "include": sorted({*self.include, path}),
            "total_bytes": table.total_bytes, "on_demand_bytes": table.on_demand_bytes,
            "fit": table.fit})


def fit_candidates(variants: list[VariantInfo]) -> list[VariantInfo]:
    """The variants that may be the best fit: not the unquantized model a GGUF repository
    keeps beside its quantizations, which is there to be picked, not to be suggested."""
    gguf_repos = {v.repo for v in variants if v.format == "gguf"}
    return [v for v in variants if v.format != "safetensors" or v.repo not in gguf_repos]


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
    # What its `config.json` lists, for the engine hint (`sound_engines`); not in the API.
    architectures: list[str] = Field(default=[], exclude=True)
    context_length: int | None = None   # tokens the model was trained for
    capabilities: list[str] = []        # vision, tools, reasoning, embedding
    languages: list[str] = []
    # The id of the largest variant that fits the memory budget; always None for a video model.
    best_fit: str | None = None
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


class SourceError(Exception):
    """A source could not answer a read. Sources raise these subclasses, never their
    client library's own error types, so the API maps them without knowing the source."""

    def __init__(self, message: str, repo: str | None = None, revision: str | None = None):
        super().__init__(message)
        self.repo = repo
        self.revision = revision


class SourceNotFound(SourceError):
    """The repository does not exist, or (with `revision` set) it has no such revision."""


class SourceGated(SourceError):
    """The repository exists but needs access the configured token does not have."""


class SourceUnavailable(SourceError):
    """The source could not be reached, or failed for a reason other than the above."""


class SourceRateLimited(SourceUnavailable):
    """The source refused a read for too many requests (HTTP 429), inside `no_waiting`.
    `retry_after`: the seconds it asked the caller to wait, or None when it said nothing."""

    def __init__(self, message: str, retry_after: float | None = None,
                 repo: str | None = None, revision: str | None = None):
        super().__init__(message, repo, revision)
        self.retry_after = retry_after


_NO_WAITING: ContextVar[bool] = ContextVar("modelharbor_source_no_waiting", default=False)


@contextmanager
def no_waiting() -> Iterator[None]:
    """Reads in this block do not wait out a rate limit: a source raises
    `SourceRateLimited` at the first 429 in place of sleeping and retrying. The worker pass
    reads this way so that one rate limit cannot hold it (issue 155), and so does Check now,
    which stops there and says what it did not reach (issue 314); Discover does not."""
    token = _NO_WAITING.set(True)
    try:
        yield
    finally:
        _NO_WAITING.reset(token)


def waits_on_rate_limit() -> bool:
    """False inside `no_waiting`."""
    return not _NO_WAITING.get()


class Source(Protocol):
    """Every method raises a `SourceError` subclass when the source cannot answer."""

    name: str

    def search(
        self, query: str, fmts: Sequence[FormatFilter], sort: SortKey, limit: int,
        max_gb: float | None = None, kind: TypeFilter = "any",
    ) -> list[ModelSummary]:
        """Models with any of `fmts` (none, or "any": every format). With `max_gb`, only
        repositories with a variant of at most that many GB. With `kind`, only those whose
        `model_type` is that one."""
        ...

    def detail(self, repo: str, revision: str | None, memory_budget_gb: float) -> ModelDetail: ...

    def repo_detail(self, repo: str, revision: str | None,
                    memory_budget_gb: float) -> ModelDetail:
        """One repository at `revision` (default: its latest commit), without the family's
        other repositories: one source request. Optional; `catalog/updates.py` falls back
        to `detail` and keeps the repository's own variants."""
        ...

    def base_type(self, detail: ModelDetail) -> ModelType:
        """The model type by the task of the base model `detail` names: at most one source
        request, and none when it names no base. Optional; call it through
        `fill_model_type`."""
        ...

    def repo_config(self, repo: str, revision: str | None,
                    path: str = "config.json") -> dict | None:
        """The repository's `config.json`, or a build folder's at `path`; None when there is
        none. Optional, with
        `base_models`: `catalog/drafts.py` finds no family by them without."""
        ...

    def file_start(self, repo: str, revision: str, path: str, limit: int) -> bytes | None:
        """The first `limit` bytes of a file at a commit, and no more; None when the source
        has no such file or commit. Optional: without it no context length is read
        (`catalog/context_length.py`)."""
        ...

    def file_rest(self, repo: str, revision: str, path: str, start: int,
                  limit: int) -> Iterator[bytes]:
        """What follows the first `start` bytes of a file at a commit, up to byte `limit`, in
        pieces as they come: it ends when the caller stops. Optional: without it the headers
        of large GGUF files are not read (`catalog/gguf_header.py`)."""
        ...

    def base_models(self, repo: str) -> list[str]:
        """The base models the repository's card names."""
        ...

    def revisions(self, repo: str, limit: int | None = None) -> list[str]:
        """The repository's commits, newest first; with `limit`, at most that many, read
        without listing the rest."""
        ...

    def card(self, repo: str, revision: str | None) -> str: ...


def read_base_type(source: Source, detail: ModelDetail) -> ModelType | None:
    """The type by the base model `detail` names: at most one request. "unknown" when no
    base or no task is named; None when the base could not be read. The type is only a hint,
    so that never raises, and a rate limit is not waited out."""
    read = getattr(source, "base_type", None)
    if read is None:
        return "unknown"
    try:
        with no_waiting():
            return read(detail)
    except Exception as e:
        log.info("the base model of %s was not read for its type: %s",
                 detail.summary.repo, e)
        return None


def sound_engines(detail: ModelDetail, v: VariantInfo, kind: str | None) -> list[str]:
    """The engines of a variant of `detail`'s own repository. They were worked out for the
    type the repository names; a model for sound known only by its base model's task names
    those that know its family."""
    if kind not in SOUND or detail.summary.model_type in SOUND:
        return list(v.engines)
    return engines_for(detail.summary.repo, v.format, detail.summary.tags, kind,
                       detail.architecture, [f.path for f in v.files], bool(v.projectors),
                       detail.architectures)


def fill_model_type(source: Source, detail: ModelDetail) -> ModelDetail:
    """`detail`, its unknown model type read from the base model (`read_base_type`); no
    request when the repository names a task itself."""
    if detail.summary.model_type == "unknown":
        kind = read_base_type(source, detail) or "unknown"
        if kind in SOUND:   # both were read before the type was known
            detail.variants = [
                v.model_copy(update={"engines": sound_engines(detail, v, kind)})
                if v.repo in ("", detail.summary.repo) else v for v in detail.variants]
            if not says_vision(detail.summary.pipeline_tag, detail.summary.tags):
                detail.capabilities = [c for c in detail.capabilities if c != "vision"]
        detail.summary.model_type = kind
    return detail


PROJECTOR_BYTES = 64 * 2**10   # its metadata: a few KB, unless it holds voices or a dictionary
PROJECTOR_READS = 4            # files read for one model page, all its repositories together


def check_projectors(source: Source, detail: ModelDetail) -> ModelDetail:
    """`detail` after its projectors' own headers said what they read (issues 455 and 467):
    "vision" added or removed (`_check_vision`), and of several different projectors the one
    that reads most first (`_order_projectors`). One read per projector, whatever number of
    precisions it has, of the start of the file, and at most `PROJECTOR_READS` in all. None for
    a single projector when the repository says itself that the model sees or is for sound. It
    is a hint: what cannot be read changes nothing and never raises, a rate limit is not waited
    out, and the first error ends the reading."""
    s = detail.summary
    read = getattr(source, "file_start", None)
    if read is None:
        return detail
    # Each repository's projectors, by what they are called without their precision; the page's
    # own repository first.
    offered: dict[tuple[str, str], dict[str, str]] = {}
    for v in sorted(detail.variants, key=lambda v: v.repo not in ("", s.repo)):
        if v.revision:
            files = offered.setdefault((v.repo or s.repo, v.revision), {})
            for p in v.projectors:
                files.setdefault(_unprecise(p.path), p.path)
    unsettled = s.model_type not in SOUND and not says_vision(s.pipeline_tag, s.tags)
    wanted = [(repo, revision, name, path) for (repo, revision), files in offered.items()
              if len(files) > 1 or (unsettled and repo == s.repo)
              for name, path in files.items()]
    reads: dict[tuple[str, str], list[Reads]] = {}
    for repo, revision, name, path in wanted[:PROJECTOR_READS]:
        try:
            with no_waiting():
                data = read(repo, revision, path, PROJECTOR_BYTES)
        except Exception as e:
            log.info("the projector %s of %s was not read for what it is for: %s", path, repo, e)
            break
        if data and (has := gguf.encoders(data)) is not None:
            reads[repo, name] = [*(["images"] if has[0] else []), *(["sound"] if has[1] else [])]
    if not reads:
        return detail
    if unsettled:
        _check_vision(detail, [reads.get((s.repo, name)) for (repo, _), files in offered.items()
                               if repo == s.repo for name in files])
    return _order_projectors(detail, reads)


def _check_vision(detail: ModelDetail, reads: list[list[Reads] | None]) -> None:
    """Set "vision" by what the repository's projectors read: there when one reads images, gone
    when every one was read and is for sound only, else as it was."""
    rest = [c for c in detail.capabilities if c != "vision"]
    if any("images" in (r or []) for r in reads):
        detail.capabilities = ["vision", *rest]
    elif reads and all(r == ["sound"] for r in reads):
        detail.capabilities = rest


def _order_projectors(detail: ModelDetail,
                      reads: dict[tuple[str, str], list[Reads]]) -> ModelDetail:
    """`detail` with what each projector reads. The one that reads most comes first, and is the
    one its variant has: images before sound, then the order they had. They stay as they were
    when the first of them could not be read."""
    def rank(p: ProjectorInfo) -> tuple[int, bool]:
        return -len(p.reads or []), "images" not in (p.reads or [])

    variants = []
    for v in detail.variants:
        known = [p.model_copy(update={"reads": reads.get((v.repo or detail.summary.repo,
                                                          _unprecise(p.path)))})
                 for p in v.projectors]
        if known and known[0].reads is not None:
            known.sort(key=rank)
        v = v.model_copy(update={"projectors": known})
        variants.append(v.with_projector(known[0].path) if known else v)
    update: dict[str, object] = {"variants": variants}
    if [v.total_bytes for v in variants] != [v.total_bytes for v in detail.variants]:
        variants.sort(key=lambda v: v.total_bytes)
        update["best_fit"] = best_fit([(v.id, v.total_bytes, v.fit)
                                       for v in fit_candidates(variants)])
    return detail.model_copy(update=update)


def _unprecise(path: str) -> str:
    return path.lower().replace((projector_precision(path) or "").lower(), "")


def _labelled(detail: ModelDetail, v: VariantInfo) -> VariantInfo:
    """`v` with what the page says of it as a model for sound (sources/speech_parts.py)."""
    kind = detail.summary.model_type if v.repo == detail.summary.repo else v.kind
    paths = [f.path for f in v.files]
    part = part_of(paths, v.repo) if v.format == "gguf" else None
    return v.model_copy(update={
        "part": part,
        "needs": None if part else needs(kind, v.engines, v.architecture, paths, v.repo)})


def read_model(source: Source, repo: str, revision: str | None,
               memory_budget_gb: float) -> ModelDetail:
    """A model as it is shown or recommended: its type settled first (`fill_model_type`), then
    whether it sees and which projector comes first (`check_projectors`), what a model for
    sound needs (`_labelled`), and its verdicts. A video model has none, on any variant
    (docs/model-browser.md, "Fit badge")."""
    detail = check_projectors(source, fill_model_type(
        source, source.detail(repo, revision, memory_budget_gb)))
    detail.variants = [_labelled(detail, v) for v in detail.variants]
    if detail.summary.model_type != "video":
        return detail
    no_verdict = {"fit": None}
    return detail.model_copy(update={"best_fit": None, "variants": [
        v.model_copy(update=no_verdict | {
            "tables": [t.model_copy(update=no_verdict) for t in v.tables],
            "projectors": [p.model_copy(update=no_verdict) for p in v.projectors]})
        for v in detail.variants]})

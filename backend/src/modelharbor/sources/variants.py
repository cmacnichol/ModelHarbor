"""Group a repository's files into downloadable variants and parse quantization.

Pure functions; no network. See docs/model-browser.md, "Variant parsing".
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

# Longest tokens first so IQ3_XXS wins over IQ3, Q4_K_M over Q4_K and the ARM repacks
# Q4_0_4_4, Q4_0_4_8 and Q4_0_8_8 (whole quantizations of their own, never shards) over Q4_0.
_GGUF_QUANT = re.compile(
    r"(?<![A-Za-z0-9])("
    r"IQ[1-4]_(?:XXS|XS|S|M|NL)|IQ[1-4]|"
    r"Q4_0_(?:4_4|4_8|8_8)|"
    r"Q[2-8]_K_(?:XL|L|M|S)|Q[2-8]_K|Q[2-8]_[01]|Q[2-8]|"
    r"TQ[12]_0|MXFP4|BF16|F16|F32|FP16|FP8|"
    r"\d{1,2}(?:\.\d{1,2})?BPW"   # bits per weight in place of a token: 4.5bpw, 2.75bpw
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_MLX_QUANT = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,2}bit|bf16|fp16|mxfp4|mxfp8|nvfp4|dwq|\d{1,2}-bit)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SHARD = re.compile(r"-\d{5}-of-\d{5}\.gguf$", re.IGNORECASE)
_DOC_SUFFIXES = (".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".webp")
_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".gguf", ".npz", ".pt", ".pth", ".onnx")


@dataclass
class RepoFile:
    path: str
    size: int | None = None
    sha256: str | None = None
    blob_id: str | None = None  # the source's git blob id


@dataclass
class Variant:
    # GGUF: the quantization token. Other formats: "default" for the whole repository (or
    # its root, beside build folders), else the build folder's name.
    key: str
    format: str                   # gguf | mlx | safetensors | pytorch
    quantization: str | None
    files: list[RepoFile] = field(default_factory=list)
    # Files the variant brings with it: mmproj projectors, a build folder's `-mtp` drafter.
    dependencies: list[RepoFile] = field(default_factory=list)
    # A split build only: the repository's companion tables, of which it needs exactly one.
    # The user chooses; the choice becomes a dependency (`VariantInfo.with_table`).
    tables: list[RepoFile] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(f.size or 0 for f in self.files + self.dependencies)

    @property
    def include(self) -> list[str]:
        """Registry include filter (storage/models.yml convention)."""
        return sorted({f.path for f in self.files + self.dependencies})

    @property
    def suggested_table(self) -> RepoFile | None:
        """The table a page selects first: the smallest of the build's own quantization,
        else the smallest. A suggestion only; nothing downloads a table the user or the
        request did not name."""
        if not self.tables:
            return None
        own = {gguf_quant(f.path) for f in self.files}
        same = [t for t in self.tables if gguf_quant(t.path) in own]
        return min(same or self.tables, key=lambda t: (t.size or 0, t.path))


def gguf_quant(path: str) -> str | None:
    """Quantization token from a GGUF path; folder names count (``Q2_0/model.gguf``). A
    bits-per-weight marker is a quantization too, kept in lower case (``4.5bpw``)."""
    name = _SHARD.sub(".gguf", path)
    matches = _GGUF_QUANT.findall(name)
    if not matches:
        return None
    token = matches[-1].upper()
    return token.lower() if token.endswith("BPW") else token


def mlx_quant(repo: str) -> str | None:
    """Quantization label from a repo name: the last run of adjacent markers, joined, so a bit
    width and a method stay together (``Model-4bit-DWQ`` → ``4bit-dwq``)."""
    name = repo.split("/")[-1]
    run: list[str] = []
    end = -2
    for m in _MLX_QUANT.finditer(name):
        if m.start() != end + 1 or name[end] not in "-_.":
            run = []  # not adjacent to the previous marker: a new run starts
        token = m.group(1).lower().replace("-", "")
        if token not in run:
            run.append(token)
        end = m.end()
    return "-".join(run) if run else None


KEY_MAX = 40          # a variant key and a quantization label are stored in 40 characters
MTP_SUFFIX = "-mtp"   # `<build folder>-mtp`: that build's multi-token-prediction drafter


def folder_quant(name: str) -> str | None:
    """Quantization label from a folder name (``mlx-8bit`` → ``8bit``, ``fp8`` → ``fp8``), or
    None for a folder whose name carries no quantization (``assets``, ``onnx``, ``unet``).
    Such a name is what makes a folder of a non-GGUF repository a build folder."""
    return mlx_quant(name) or (gguf_quant(name) or "").lower() or None


_FAMILY_QUANT = re.compile(
    r"[-_.](?:\d{1,2}-?bit|bf16|fp16|mxfp4|mxfp8|nvfp4)(?:[-_.]dwq)?(?=$|[-_.])", re.IGNORECASE
)


def family(repo: str) -> str:
    """The repo id with a quantization suffix removed, so sibling repos that differ only in
    quantization share one key: ``org/Model-MLX-4bit`` and ``org/Model-MLX-8bit`` are both
    ``org/Model-MLX``. Repos of different authors never share a family."""
    author, _, name = repo.partition("/")
    return f"{author}/{_FAMILY_QUANT.sub('', name) or name}"


def build_folder(paths: Iterable[str]) -> str | None:
    """The one top-level folder these exact paths sit in, a ``<folder>-mtp`` drafter folder
    beside it aside: the build folder an artifact's files came from, whatever the build is
    labelled. None for files at the root, in several folders, or for no paths."""
    tops = {p.partition("/")[0] if "/" in p else "" for p in paths}
    builds = {t for t in tops
              if not (t.lower().endswith(MTP_SUFFIX) and t[:-len(MTP_SUFFIX)] in tops)}
    return builds.pop() if len(builds) == 1 and "" not in builds else None


def is_projector(path: str) -> bool:
    return "mmproj" in path.rsplit("/", 1)[-1].lower()


_TABLE = re.compile(r"(?<![A-Za-z0-9])e?ngram(?![A-Za-z0-9])", re.IGNORECASE)
_MAIN = re.compile(r"[-_.]main\.gguf$", re.IGNORECASE)
MAIN_SUFFIX = "-main"


def is_table(path: str) -> bool:
    """A companion table: a GGUF file whose name carries a delimited ``ngram`` or ``engram``
    marker. A source listing has no GGUF header to ask, so the name decides. Never a
    variant (issue 257)."""
    name = path.rsplit("/", 1)[-1]
    return name.lower().endswith(".gguf") and _TABLE.search(name) is not None


def is_split_main(path: str) -> bool:
    """The main file of a split build (``Model-Q8_0-main.gguf``, shards included): a model
    that is served together with one companion table."""
    return _MAIN.search(_SHARD.sub(".gguf", path.rsplit("/", 1)[-1])) is not None


def _split_key(path: str, quant: str) -> str:
    """The key a file's variant is collected under: a split build's main never shares one
    with a complete build or a table of the same quantization."""
    return quant + MAIN_SUFFIX if is_split_main(path) else quant


def _offer_tables(by_key: dict[str, Variant], tables: list[RepoFile]) -> list[Variant]:
    """The collected variants, split builds finished: each is keyed and labelled by its
    quantization alone unless a complete build of the same repository has it (then it
    keeps ``<quantization>-main``), and is offered every table of the repository. A
    complete build is offered none, so a repository without a split build lists no table."""
    out = []
    for key, v in by_key.items():
        if v.files and is_split_main(v.files[0].path):
            plain = key[:-len(MAIN_SUFFIX)]
            if plain not in by_key:
                v.key = v.quantization = plain
            v.tables = sorted(tables, key=lambda t: (t.size or 0, t.path))
        out.append(v)
    return out


def least_bytes(v: Variant) -> int | None:
    """Bytes of the variant at its smallest: with its smallest table when it needs one.
    None when a size is unknown."""
    sizes = [f.size for f in v.files + v.dependencies]
    if v.tables:
        sizes.append(min((t.size for t in v.tables if t.size is not None), default=None)
                     if all(t.size is not None for t in v.tables) else None)
    return None if any(s is None for s in sizes) else sum(s or 0 for s in sizes)


def detect_format(repo: str, files: list[RepoFile], tags: list[str] | None = None) -> str:
    tags = [t.lower() for t in (tags or [])]
    paths = [f.path.lower() for f in files]
    if any(p.endswith(".gguf") for p in paths) or "gguf" in tags:
        return "gguf"
    if "mlx" in tags or repo.lower().startswith("mlx-community/") or "mlx" in repo.lower():
        return "mlx"
    if any(p.endswith(".safetensors") for p in paths):
        return "safetensors"
    return "pytorch"


def group_variants(
    repo: str, files: list[RepoFile], tags: list[str] | None = None
) -> list[Variant]:
    """Split a repo into variants. GGUF → one per quantization; a companion table is never
    one, and a split build's main file is one of its own, offered the repository's tables
    (`_offer_tables`). Others → one whole-repo variant, or one per place when weights sit
    in more than one (`_by_place`)."""
    fmt = detect_format(repo, files, tags)
    visible = [f for f in files if not f.path.startswith(".") and "/." not in f.path]

    if fmt != "gguf":
        payload = [f for f in visible if not f.path.lower().endswith(_DOC_SUFFIXES)]
        if not has_weights(payload):  # an adapter, or no weights at all: nothing to serve
            return []
        return _by_place(repo, fmt, payload) or [
            Variant(key="default", format=fmt, quantization=mlx_quant(repo), files=payload)]

    projectors = [f for f in visible if f.path.lower().endswith(".gguf") and is_projector(f.path)]
    tables = [f for f in visible if is_table(f.path) and not is_projector(f.path)]
    by_quant: dict[str, Variant] = {}
    for f in visible:
        if not f.path.lower().endswith(".gguf") or is_projector(f.path) or is_table(f.path):
            continue
        q = _split_key(f.path, gguf_quant(f.path) or "unknown")
        v = by_quant.setdefault(q, Variant(key=q, format="gguf", quantization=q))
        v.files.append(f)
    variants = sorted(_offer_tables(by_quant, tables), key=lambda v: v.total_bytes)
    for v in variants:
        v.dependencies = list(projectors)
    return variants


def _by_place(repo: str, fmt: str, payload: list[RepoFile]) -> list[Variant]:
    """One variant per place a non-GGUF repository keeps weights in, smallest first, or []
    when it keeps them in one place only (the caller's whole-repo variant, issue 249).

    A place is a build folder, or the root: everything outside the build folders and their
    drafters. A build folder is a top-level folder that holds a model's own weights and
    whose name carries a quantization (`folder_quant`), so the parts of one model
    (``unet/``, ``2_Dense/``, ``onnx/``) never count. A folder named ``<build folder>-mtp``
    is that build's dependency, never a build."""
    folders: dict[str, list[RepoFile]] = {}
    for f in payload:
        top, sep, _ = f.path.partition("/")
        if sep:
            folders.setdefault(top, []).append(f)
    builds = {name: files for name, files in folders.items()
              if len(name) <= KEY_MAX and folder_quant(name) and has_weights(files)}
    for name in [n for n in builds if n.lower().endswith(MTP_SUFFIX)]:
        if any(name.lower() == other.lower() + MTP_SUFFIX for other in builds):
            del builds[name]
    by_lower = {name.lower(): files for name, files in folders.items()}
    drafters = {name: by_lower.get(name.lower() + MTP_SUFFIX, []) for name in builds}
    taken = {f.path for files in (*builds.values(), *drafters.values()) for f in files}
    root = [f for f in payload if f.path not in taken]
    if len(builds) + has_weights(root) < 2:
        return []
    variants = []
    labels = Counter(folder_quant(name) for name in builds)
    if has_weights(root):
        variants.append(Variant(key="default", format=fmt, quantization=mlx_quant(repo),
                                files=root))
        labels[variants[0].quantization] += 1
    for name in sorted(builds):
        label = folder_quant(name)
        if labels[label] > 1:  # places sharing a label: each folder's own name tells them
            label = name       # apart, whichever others exist (a root keeps the repo's)
        variants.append(Variant(key=name, format=fmt, quantization=label, files=builds[name],
                                dependencies=drafters[name]))
    return sorted(variants, key=lambda v: v.total_bytes)


FIT_OVERHEAD = 1.1  # runtime overhead on top of the weights
FITS_BELOW = 0.85   # share of the budget that still leaves room for the KV cache


def fit(total_bytes: int, memory_budget_gb: float, overhead: float = FIT_OVERHEAD) -> str:
    """Fit badge for the browser: fits | tight | too-large (docs/model-browser.md)."""
    need = total_bytes * overhead
    budget = memory_budget_gb * 1e9
    if need <= FITS_BELOW * budget:
        return "fits"
    if need <= budget:
        return "tight"
    return "too-large"


def best_fit(variants: list[tuple[str, int, str]]) -> str | None:
    """Key of the largest variant marked ``fits``, from (key, bytes, fit) rows: the highest
    quality that still leaves room for context. None when nothing fits."""
    fitting = [(size, key) for key, size, verdict in variants if verdict == "fits"]
    return max(fitting)[1] if fitting else None


def capabilities(pipeline_tag: str | None, tags: list[str], chat_template: str,
                 has_projector: bool) -> list[str]:
    """What the model can do, read from repo metadata. A hint: templates vary."""
    tags = [t.lower() for t in tags]
    found = []
    if has_projector or pipeline_tag in ("image-text-to-text", "visual-question-answering") \
            or "vision" in tags or "multimodal" in tags:
        found.append("vision")
    if "tools" in chat_template or "tool_call" in chat_template or "function-calling" in tags:
        found.append("tools")
    if "<think>" in chat_template or "enable_thinking" in chat_template \
            or "reasoning_content" in chat_template or "reasoning" in tags:
        found.append("reasoning")
    if pipeline_tag in ("feature-extraction", "sentence-similarity", "text-ranking"):
        found.append("embedding")
    return found


def is_adapter(path: str) -> bool:
    """An adapter's weights or config (``adapters.safetensors``, ``adapter_model.bin``): a
    dependency of a model, never the model."""
    return "adapter" in path.rsplit("/", 1)[-1].lower()


def has_weights(files: list[RepoFile]) -> bool:
    """Whether the files hold a model's own weights, not only an adapter's."""
    return any(f.path.lower().endswith(_WEIGHT_SUFFIXES) and not is_adapter(f.path)
               for f in files)

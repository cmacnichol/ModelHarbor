"""Group a repository's files into downloadable variants and parse quantization.

Pure functions; no network. See docs/model-browser.md, "Variant parsing".
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from os.path import commonprefix
from typing import Any

# Longest tokens first so IQ3_XXS wins over IQ3, Q4_K_M over Q4_K and the ARM repacks
# Q4_0_4_4, Q4_0_4_8 and Q4_0_8_8 (whole quantizations of their own, never shards) over Q4_0.
_GGUF_QUANT = re.compile(
    r"(?<![A-Za-z0-9])("
    r"IQ[1-4]_(?:XXS|XS|S|M|NL)|IQ[1-4]|"
    r"Q4_0_(?:4_4|4_8|8_8)|"
    r"Q[2-8]_K_(?:XXS|XXL|XS|XL|L|M|S|P)|Q[2-8]_K|Q[2-8]_[01]|Q[2-8]|"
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
_PART = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)
# A part's own number in any format's numbered set (``model-00001-of-00002.safetensors``).
_NUMBERED = re.compile(r"\d{5}(-of-\d{5})(?!\d)", re.IGNORECASE)
# The file that makes a folder of weights one model: Transformers and MLX, or Diffusers.
_ONE_MODEL = ("config.json", "model_index.json")
_DOC_SUFFIXES = (".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".webp")
_SOUND_SUFFIXES = (".wav", ".mp3", ".flac", ".ogg", ".opus", ".m4a")
# The text files a tokenizer is read from.
_TOKENIZER_TEXT = ("merges.txt", "vocab.txt", "tokens.txt")
_WEIGHT_SUFFIXES = (".safetensors", ".bin", ".gguf", ".npz", ".pt", ".pth", ".onnx",
                    ".nemo")


@dataclass
class RepoFile:
    path: str
    size: int | None = None
    sha256: str | None = None
    blob_id: str | None = None  # the source's git blob id


@dataclass
class Variant:
    # GGUF: the quantization token, or a Strata build's label. Other formats: "default" for
    # the whole repository (or its root, beside build folders), else the build folder's name.
    key: str
    format: str                   # gguf | mlx | safetensors | pytorch
    quantization: str | None
    files: list[RepoFile] = field(default_factory=list)
    # Files the variant brings with it: one mmproj projector, a build folder's `-mtp` drafter,
    # a Strata build's table and expert profile.
    dependencies: list[RepoFile] = field(default_factory=list)
    # A split build only: the repository's companion tables, of which it needs exactly one.
    # The user chooses; the choice becomes a dependency (`VariantInfo.with_table`).
    tables: list[RepoFile] = field(default_factory=list)
    # GGUF only: every vision projector the repository offers, the default first
    # (`projector_order`). The default is among `dependencies`; the others are not.
    projectors: list[RepoFile] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(f.size or 0 for f in self.files + self.dependencies)

    @property
    def include(self) -> list[str]:
        """Registry include filter (storage/models.yml convention)."""
        return sorted({f.path for f in self.files + self.dependencies})

    @property
    def separate_files(self) -> int:
        """How many model files the variant holds that are not parts of one numbered set (such
        a set counts as one); 0 when there is only one, or when the layout says the files are
        one model: a Strata build, or another format's `config.json` or `model_index.json` at
        its top (issue 457). They can be parts of one model or different models; file names do
        not tell, so this is for the page to say, never a reason to split or refuse."""
        paths = [f.path for f in self.files]
        if any(is_trunk(p) for p in paths):
            return 0
        if self.format != "gguf":
            top = commonprefix([p.split("/")[:-1] for p in paths])   # the folder they share
            if any("/".join([*top, name]) in paths for name in _ONE_MODEL):
                return 0
        sets = {_NUMBERED.sub(r"\1", p) for p in paths
                if p.lower().endswith(_WEIGHT_SUFFIXES) and not is_adapter(p)}
        return len(sets) if len(sets) > 1 else 0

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


def is_sample(path: str) -> bool:
    """A recording in a repository's `samples` folder: what a voice sounds like, which nothing
    loads (issue 455). Only there: elsewhere a recording can be a voice the model speaks with."""
    top, sep, _ = path.lower().partition("/")
    return bool(sep) and top == "samples" and path.lower().endswith(_SOUND_SUFFIXES)


def is_test_dump(path: str) -> bool:
    """A file in a `diff-harness-ref` folder: what a converter's own test compares a model's
    output with (issue 466). No variant has it, whatever it is called."""
    return "diff-harness-ref" in path.lower().split("/")[:-1]


def is_doc(path: str) -> bool:
    """A file of a repository that no variant needs: a page, a picture or a text file, but
    not the text files of a tokenizer, in whatever folder. Many models have no other form of
    their tokenizer (issue 455). A sample recording is one too."""
    path = path.lower()
    return is_sample(path) or (path.endswith(_DOC_SUFFIXES)
                               and path.rsplit("/", 1)[-1] not in _TOKENIZER_TEXT)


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


_FULL = {"F16": 0, "FP16": 0, "BF16": 1, "F32": 2, "FP32": 2}
_FP32 = re.compile(r"(?<![A-Za-z0-9])FP32(?![A-Za-z0-9])", re.IGNORECASE)


def projector_precision(path: str) -> str | None:
    """A projector's precision, from its file name wherever the name carries it
    (``mmproj-F16.gguf``, ``mmproj-Model-f16.gguf``, ``Model.mmproj-Q8_0.gguf``), else from
    its folder. None when neither says."""
    name = path.rsplit("/", 1)[-1]
    if _FP32.search(name):   # no model file carries it, so `gguf_quant` does not know it
        return "FP32"
    return gguf_quant(name) or gguf_quant(path)


def projector_order(files: Iterable[Any]) -> list[Any]:
    """Projectors in the order one is chosen by default: F16, BF16, F32, then the others,
    the largest first (issue 280). Each file is anything with `path` and `size`."""
    def rank(f: Any) -> tuple[int, int, str]:
        full = _FULL.get(projector_precision(f.path) or "")
        return (3, -(f.size or 0), f.path) if full is None else (full, 0, f.path)
    return sorted(files, key=rank)


_TABLE = re.compile(r"(?<![A-Za-z0-9])e?ngram(?![A-Za-z0-9])", re.IGNORECASE)
_MAIN = re.compile(r"[-_.]main\.gguf$", re.IGNORECASE)
# How llama.cpp's converter output is named: `ple-<model>` is the table alone, `no-ple-<model>`
# the model without it (issue 469).
_PLE_TABLE = re.compile(r"^ple[-_.]", re.IGNORECASE)
_NO_PLE = re.compile(r"(?<![A-Za-z0-9])no[-_]?ple(?![A-Za-z0-9])", re.IGNORECASE)
MAIN_SUFFIX = "-main"


def is_table(path: str) -> bool:
    """Whether a GGUF file is named as a llama.cpp companion table: a delimited ``ngram`` or
    ``engram`` marker, or ``ple-`` in front. A model can carry such a word too:
    `companion_tables` says what the file is, from the files beside it."""
    name = path.rsplit("/", 1)[-1]
    return name.lower().endswith(".gguf") and (
        _TABLE.search(name) is not None
        or (_is_ple_table(path) and not is_trunk(path) and not is_split_main(path)))


def _is_ple_table(path: str) -> bool:
    return _PLE_TABLE.match(path.rsplit("/", 1)[-1]) is not None


def says_no_table(path: str) -> bool:
    """A model named as one without its companion table (`no-ple-Model-Q8_0.gguf`)."""
    name = path.rsplit("/", 1)[-1]
    return name.lower().endswith(".gguf") and _NO_PLE.search(name) is not None


def is_split_main(path: str) -> bool:
    """The main file of a split build (``Model-Q8_0-main.gguf`` or ``no-ple-Model-Q8_0.gguf``,
    shards included): a model that is served together with one companion table."""
    name = _SHARD.sub(".gguf", path.rsplit("/", 1)[-1])
    return _MAIN.search(name) is not None or says_no_table(name)


def lacking_last_part(paths: Iterable[str]) -> set[str]:
    """The files of every numbered set (``Model-Q4_K_S-00001-of-00002.gguf``) that lacks its
    last part and no other: where the companion table goes that a repository keeps once for
    all its builds (issue 376). A set that lacks another part is only incomplete."""
    sets: dict[tuple[str, int], dict[int, str]] = {}
    for path in paths:
        if m := _PART.match(path):
            sets.setdefault((m[1], int(m[3])), {})[int(m[2])] = path
    return {path for (_, count), parts in sets.items()
            if count > 1 and set(parts) == set(range(1, count)) for path in parts.values()}


def numbered_part(path: str) -> tuple[str, int, int] | None:
    """A GGUF part's path without its number, the number, and how many parts its set says it
    has; None for a file that is no part of a numbered set."""
    m = _PART.match(path)
    return (m[1], int(m[2]), int(m[3])) if m else None


def numbered_set(path: str, paths: Iterable[str]) -> list[str]:
    """The GGUF files of `paths` that are parts of one numbered set with `path`, in order; a
    file outside any set is alone."""
    if not (own := _PART.match(path)):
        return [path]
    return sorted(p for p in paths if (m := _PART.match(p)) and (m[1], m[3]) == (own[1], own[3]))


def split_files(paths: Iterable[str]) -> set[str]:
    """Of one build's files, those that make it a split build: its ``-main`` file, or its
    numbered set without the last part. Empty for a complete build."""
    paths = list(paths)
    return {p for p in paths if is_split_main(p)} or lacking_last_part(paths)


_DRAFT = re.compile(r"^(?:mtp|dflash\d*)[-_.]", re.IGNORECASE)


def is_draft(path: str) -> bool:
    """A speculative-decoding draft beside a model: a GGUF whose name starts with ``mtp-`` or
    ``dflash-`` (issue 376). A model that has its draft built in (``Model-MTP-Q4_K_M.gguf``)
    is none."""
    name = path.rsplit("/", 1)[-1]
    return name.lower().endswith(".gguf") and _DRAFT.match(name) is not None


def _offer_tables(by_key: dict[str, Variant], tables: list[RepoFile]) -> list[Variant]:
    """The collected variants, split builds finished: each is keyed and labelled by its
    quantization alone unless a complete build of the same repository has it (then it
    keeps ``<quantization>-main``), and is offered every table of the repository. A
    complete build is offered none, so a repository without a split build lists no table."""
    out = []
    for key, v in by_key.items():
        if key.endswith(MAIN_SUFFIX):
            plain = key[:-len(MAIN_SUFFIX)]
            if plain not in by_key:
                v.key = v.quantization = plain
            # llama.cpp takes a table without split keys, as `ple-*` is, for any build but a
            # `-main` one (read in its loader 2027-01-01, not run).
            keyed = any(_MAIN.search(_SHARD.sub(".gguf", f.path)) for f in v.files)
            v.tables = sorted((t for t in tables if not (keyed and _is_ple_table(t.path))),
                              key=lambda t: (t.size or 0, t.path))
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
    repo: str, files: list[RepoFile], tags: list[str] | None = None,
    tensors: Mapping[str, int] | None = None,
) -> list[Variant]:
    """Split a repo into variants. GGUF → one per quantization, and one per Strata build
    (`strata_builds`); a companion table is never one, and a split build's main file is one
    of its own, offered the repository's tables (`_offer_tables`). In a repository that has
    tables, a numbered set without its last part is a split build too. A draft is no variant
    in a repository that also holds a model (`is_draft`). Others → one whole-repo
    variant, or one per place when weights sit in more than one (`_by_place`). A test dump is
    in none (`is_test_dump`). `tensors`: what was read for `companion_tables`."""
    files = [f for f in files if not is_test_dump(f.path)]
    fmt = detect_format(repo, files, tags)
    visible = [f for f in files if not f.path.startswith(".") and "/." not in f.path]

    if fmt != "gguf":
        payload = [f for f in visible if not is_doc(f.path)]
        if not has_weights(payload):  # an adapter, or no weights at all: nothing to serve
            return []
        return _by_place(repo, fmt, payload) or [
            Variant(key="default", format=fmt, quantization=mlx_quant(repo), files=payload)]

    projectors = projector_order(
        f for f in visible if f.path.lower().endswith(".gguf") and is_projector(f.path))
    named = companion_tables((f.path for f in visible), repo, tensors)
    tables = [f for f in visible if f.path in named and is_table(f.path)]
    models = [f for f in visible if f.path.lower().endswith(".gguf")
              and not is_projector(f.path) and f.path not in named]
    models = [f for f in models if not is_draft(f.path)] or models
    split = {f.path for f in models if is_split_main(f.path)}
    if tables:
        split |= lacking_last_part(f.path for f in models)
    by_quant: dict[str, Variant] = {}
    for f in models:
        if is_trunk(f.path):   # only ever part of a Strata build
            continue
        # A split build never shares a key with a complete one of the same quantization.
        q = (_model_quant(f.path) or "unknown") + (MAIN_SUFFIX if f.path in split else "")
        v = by_quant.setdefault(q, Variant(key=q, format="gguf", quantization=q))
        v.files.append(f)
    mlx = _mixed_mlx(repo, visible, tags)
    if not any(v.key == "default" for v in mlx):
        mlx += _original(repo, visible)
    offered = _offer_tables(by_quant, tables)
    builds = strata_builds(visible, {v.key for v in [*offered, *mlx]})
    for v in [*offered, *builds]:   # a projector goes with the GGUF variants only
        v.dependencies = [*v.dependencies, *projectors[:1]]   # one: a model is served with one
        v.projectors = projectors
    return sorted([*offered, *builds, *mlx], key=lambda v: v.total_bytes)


def _mixed_mlx(repo: str, files: list[RepoFile], tags: list[str] | None) -> list[Variant]:
    """In a GGUF repository, only offer independently identifiable MLX builds."""
    def marked(name: str) -> bool:
        return bool(re.search(r"(?<![a-z0-9])mlx(?![a-z0-9])", name, re.I))

    # The repository signal applies to its root and quantization folders only.
    # Never merge a nested model or another format's weights into an MLX build.
    declared = marked(repo) or any(t.lower() == "mlx" for t in tags or [])
    places: dict[str, list[RepoFile]] = {}
    for f in files:
        path = f.path.lower()
        if is_doc(path):
            continue
        if path.endswith(_WEIGHT_SUFFIXES) and not path.endswith((".safetensors", ".npz")):
            continue
        top, sep, rest = f.path.partition("/")
        if "/" not in rest and not is_projector(path):
            places.setdefault(top if sep else "", []).append(f)

    builds = {name: payload for name, payload in places.items()
              if len(name) <= KEY_MAX and not name.lower().endswith(MTP_SUFFIX)
              and (marked(name) or (declared and (not name or folder_quant(name))))
              and has_weights(payload)}
    labels = {name: (folder_quant(name) or name) if name else mlx_quant(repo)
              for name in builds}
    counts = Counter(labels.values())
    result = []
    for name, payload in sorted(builds.items()):
        label = labels[name]
        if name and counts[label] > 1:
            label = name
        # Reserve GGUF tokens even before that quantization appears in the repository.
        key = name or "default"
        if gguf_quant(name) == name:
            key = "mlx:" + name
        drafter = places.get(name + MTP_SUFFIX, []) if name else []
        result.append(Variant(key, "mlx", label, payload, drafter))
    return result


_ORIGINAL = re.compile(r"model(?:-\d{5}-of-(\d{5}))?\.safetensors", re.IGNORECASE)


def _original(repo: str, files: list[RepoFile]) -> list[Variant]:
    """The safetensors model a GGUF repository keeps in its root beside the GGUF files (issue
    455), when it is plainly one whole model: `config.json` and one complete set of weights
    named `model` in the root, and no weights but GGUF files anywhere else. It has the files of
    the root and of the folders without GGUF files, and no weights of another format."""
    weights = [f.path for f in files if f.path.lower().endswith(_WEIGHT_SUFFIXES)
               and not f.path.lower().endswith(".gguf")]
    sets = Counter(m.group(1) for p in weights if (m := _ORIGINAL.fullmatch(p)))
    if (len(sets) != 1 or any("/" in p for p in weights)
            or not any(f.path == "config.json" for f in files)):
        return []
    [(shards, n)] = sets.items()
    if n != int(shards or 1):
        return []
    gguf_folders = {f.path.partition("/")[0] for f in files
                    if "/" in f.path and f.path.lower().endswith(".gguf")}
    payload = [f for f in files if not is_doc(f.path)
               and f.path.partition("/")[0] not in gguf_folders
               and (f.path.lower().endswith(".safetensors")
                    or not f.path.lower().endswith(_WEIGHT_SUFFIXES))]
    return [Variant("default", "safetensors", mlx_quant(repo), payload)]


# ------------------------------------------------------------------ Strata builds
# A Strata build (issue 257) is a trunk GGUF, its pack folder, a table every build of the
# repository shares and an expert profile. A source listing carries no GGUF header, so each
# part is recognised by a marker in its name, delimited so `struck40` or `apple` never is.
_TRUNK = re.compile(r"(?<![A-Za-z0-9])trunk\d+(?![A-Za-z0-9])", re.IGNORECASE)
_STRATA_TABLE = re.compile(r"(?<![A-Za-z0-9])PLE(?![A-Za-z0-9])", re.IGNORECASE)
# Names of the other companion tables and of split builds: not Strata parts, whatever else
# they carry, so this parser leaves them as they are.
_NOT_STRATA = re.compile(r"ngram|-main(?![A-Za-z0-9])", re.IGNORECASE)
PACK_PREFIX = "pack-"                 # `pack-<label>/`: the pack of the build so labelled
EXPERT_PROFILE = "expert-profile.bin"


def _gguf_name(path: str) -> str | None:
    """The file name of a GGUF that may be a Strata part, shard suffix and extension
    removed; None for any other file."""
    name = path.rsplit("/", 1)[-1]
    if not name.lower().endswith(".gguf") or is_projector(path) or _NOT_STRATA.search(name):
        return None
    return _SHARD.sub(".gguf", name)[:-len(".gguf")]


def is_trunk(path: str) -> bool:
    """A Strata build's trunk: a GGUF whose name carries a delimited ``trunk<digits>``."""
    name = _gguf_name(path)
    return name is not None and _TRUNK.search(name) is not None


def is_strata_table(path: str) -> bool:
    """The table the Strata builds of a repository share: a GGUF whose name carries a
    delimited ``PLE`` and no trunk marker, and not as llama.cpp's files do (``ple-*``,
    ``no-ple-*``). By name alone, as `is_table`."""
    name = _gguf_name(path)
    return name is not None and _STRATA_TABLE.search(name) is not None \
        and _TRUNK.search(name) is None and _NO_PLE.search(name) is None \
        and not _is_ple_table(path)


# ------------------------------------------------------------------ table or model (issue 469)
_TABLE_FOLDER = re.compile(r"e?ngram|ple", re.IGNORECASE)
_WORD = re.compile(r"e?ngram|ple")


def _own_word(path: str, repo: str) -> bool:
    """Whether every table word in the file's name is part of the model's own name: it follows
    the same word as in the repository's name, or starts both."""
    def pairs(name: str) -> set[tuple[str, str]]:
        words = [w for w in re.split(r"[^a-z0-9]+", name.lower()) if w]
        return {(a, b) for a, b in zip(["", *words], words, strict=False)
                if _WORD.fullmatch(b)}
    return pairs(path.rsplit("/", 1)[-1]) <= pairs(repo.rsplit("/", 1)[-1])


def _table_inside(path: str) -> re.Match[str] | None:
    """The table word with a quantization on both sides of it (``m-IQ4_XS-engram_Q8.gguf``):
    a whole model, named with that of the table inside it."""
    name = _SHARD.sub(".gguf", path.rsplit("/", 1)[-1])
    word = _TABLE.search(name) or _STRATA_TABLE.search(name)
    return word if word and _GGUF_QUANT.search(name[:word.start()]) \
        and _GGUF_QUANT.search(name[word.end():]) else None


def _model_quant(path: str) -> str | None:
    """A model file's quantization: never that of the table inside it."""
    inside = _table_inside(path)
    return gguf_quant(path.rsplit("/", 1)[-1][:inside.start()] if inside else path)


def _by_name(paths: Iterable[str], repo: str) -> tuple[set[str], dict[str, bool]]:
    """Of one listing, the files that are tables whatever a header says, and the other files
    with a table's word in their name, each with whether it counts as a table by name."""
    ggufs = [p for p in paths if p.lower().endswith(".gguf")
             and not is_projector(p) and not is_test_dump(p)]
    marked = {p for p in ggufs if is_table(p) or is_strata_table(p)}
    others = [p for p in ggufs if p not in marked]
    # A build whose own name lacks the word shows what the word means in this repository.
    if any(is_trunk(p) for p in others) or split_files(others):
        return marked, {}
    sure = {p for p in marked if _is_ple_table(p)
            or _TABLE_FOLDER.fullmatch(_dir(p).rpartition("/")[2])}
    return sure, {p: not (_own_word(p, repo) or _table_inside(p))
                  for p in marked if p not in sure}


def _first_part(path: str) -> str:
    part = _PART.match(path)
    return f"{path[:part.start(2)]}00001{path[part.end(2):]}" if part else path


def undecided_tables(paths: Iterable[str], repo: str) -> list[str]:
    """The files whose header would settle what their names do not: whether they, or the
    numbered sets they begin, are companion tables. Mostly none."""
    _, open_ = _by_name(paths, repo)
    # The last part of a complete set can hold the table alone, so a set is known by its first.
    return sorted({_first_part(p) for p, table in open_.items() if table or not _PART.match(p)})


def companion_tables(paths: Iterable[str], repo: str = "",
                     tensors: Mapping[str, int] | None = None) -> set[str]:
    """Which files of one repository, folder or artifact are companion tables, of either kind:
    never the model itself. `tensors` holds how many tensors the header of an undecided file
    (`undecided_tables`) lists: a table's lists one. Without it the names decide
    (docs/model-browser.md, "Variant parsing")."""
    sure, open_ = _by_name(paths, repo)
    for path, table in open_.items():
        count = (tensors or {}).get(_first_part(path))
        if count:   # a set's first part may list none
            table = count == 1 and (table or not _PART.match(path))
        if table:
            sure.add(path)
    return sure


def _dir(path: str) -> str:
    return path.rpartition("/")[0]


def strata_builds(files: list[RepoFile], taken: set[str]) -> list[Variant]:
    """One variant per trunk that is complete: its pack folder is there and the repository
    holds exactly one table. `taken` holds the keys of the repository's other variants.

    The build's label is the pack folder's label as the trunk's name spells it, a known
    quantization token in upper case (``Q4_K_M``), anything else as written (``RCO4.5``).
    The pack is the folder ``pack-<label>`` beside the trunk whose label the trunk's name
    carries, delimited; the longest such label when several fit. Files: the trunk (all its
    shards) and every file of the pack. Dependencies: the table and, when the trunk's
    folder holds one, ``expert-profile.bin``.

    A trunk with no such pack is no variant, and neither is any trunk of a repository with
    no table or with more than one (which table a build reads is not guessed): a trunk
    alone cannot be served, so it is never offered as if it were a model. The key is the
    label; a build whose label another variant of the repository has is keyed and labelled
    ``<label>-trunk<digits>``, and one whose key is still not unique, or longer than
    KEY_MAX, is no variant."""
    trunks: dict[tuple[str, str], list[RepoFile]] = {}
    for f in files:
        if is_trunk(f.path):
            trunks.setdefault((_dir(f.path), _gguf_name(f.path) or ""), []).append(f)
    tables = [f for f in files if is_strata_table(f.path)]
    if not tables and not any(_NO_PLE.search(f.path) for f in files):
        tables = [f for f in files if is_table(f.path) and _is_ple_table(f.path)]
    if not trunks or len({(_dir(f.path), _gguf_name(f.path)) for f in tables}) != 1:
        return []
    packs: dict[tuple[str, str], list[RepoFile]] = {}   # (folder it is in, label) → files
    for f in files:
        parent, _, rest = f.path.rpartition("/")
        while parent:   # a file belongs to the nearest `pack-` folder above it
            above, _, folder = parent.rpartition("/")
            if folder.lower().startswith(PACK_PREFIX) and len(folder) > len(PACK_PREFIX):
                packs.setdefault((above, folder[len(PACK_PREFIX):].lower()), []).append(f)
                break
            parent = above

    found: list[tuple[str, str, Variant]] = []   # (label, trunk marker, variant)
    for (folder, name), shards in sorted(trunks.items()):
        spelled = [m.group(0) for where, label in packs if where == folder
                   for m in [re.search(rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])",
                                       name, re.IGNORECASE)] if m]
        if not spelled:
            continue
        label = max(spelled, key=len)
        pack = packs[(folder, label.lower())]
        if (gguf_quant(label) or "").upper() == label.upper():
            label = gguf_quant(label) or label
        profile = [f for f in files if _dir(f.path) == folder
                   and f.path.rsplit("/", 1)[-1].lower() == EXPERT_PROFILE]
        marker = _TRUNK.search(name)
        found.append((label, marker.group(0).lower() if marker else "trunk", Variant(
            key=label, format="gguf", quantization=label, files=[*shards, *pack],
            dependencies=[*tables, *profile])))

    labels = Counter(label.lower() for label, _, _ in found)
    others = {k.lower() for k in taken}
    for label, marker, v in found:
        if labels[label.lower()] > 1 or label.lower() in others:
            v.key = v.quantization = f"{label}-{marker}"
    keys = Counter(v.key.lower() for _, _, v in found)
    return [v for _, _, v in found
            if keys[v.key.lower()] == 1 and v.key.lower() not in others
            and len(v.key) <= KEY_MAX]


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


def says_vision(pipeline_tag: str | None, tags: Iterable[str]) -> bool:
    """Whether a repository says itself, by its task or a source tag, that its model reads
    images."""
    return pipeline_tag in ("image-text-to-text", "visual-question-answering") \
        or not {"vision", "multimodal"}.isdisjoint(t.lower() for t in tags)


def capabilities(pipeline_tag: str | None, tags: list[str], chat_template: str,
                 has_projector: bool, sound: bool = False) -> list[str]:
    """What the model can do, read from repo metadata. A hint: templates vary. A projector
    means vision, but not for a model for `sound` or one whose task is to hear: llama.cpp keeps
    their sound encoder or decoder in an ``mmproj`` file too (issue 455)."""
    found = []
    sound = sound or pipeline_tag == "audio-text-to-text"
    if says_vision(pipeline_tag, tags) or (has_projector and not sound):
        found.append("vision")
    tags = [t.lower() for t in tags]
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

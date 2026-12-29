"""Splash's model families and their DFlash2 drafts (docs/model-browser.md, "Splash drafts").

Splash runs a fixed list of model families, each with a draft of its own (its
`install/families.py`, read at 1.9.3 on 2026-12-28), and tells a model's family from its
`config.json`, so fine-tunes of a family count. A repository is matched the same way: by the
shape of its text model, its own or that of the base model its card names. Names and source
tags are not trusted. Linking and downloading a draft is `catalog/drafts.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from modelharbor.sources.base import ModelDetail, Source, SourceGated, SourceNotFound

ENGINE = "splash"
FORMATS = ("gguf", "mlx")   # what Splash serves
BASE_STEPS = 3              # how far the base models of a repository are followed


@dataclass(frozen=True)
class Family:
    name: str
    draft_repo: str
    bases: tuple[str, ...]        # the official repositories of the family's models
    model_type: str               # of the text model, without "_text"
    layers: int
    hidden: int
    vocab: int
    gguf: tuple[str, ...]         # `general.architecture` of its GGUF files


# The shapes are those of the official repositories' config.json. NemoChonk's repository was
# not readable: its shape is what its draft says of the target.
FAMILIES = (
    Family("Qwen3.8-27B", "incoai/Qwen3.8-27B-DFlash2", ("Qwen/Qwen3.8-27B",),
           "qwen3_5", 64, 5120, 248320, ("qwen35",)),
    Family("Qwen3.6-35B-A3B", "incoai/Qwen3.6-35B-A3B-DFlash2", ("Qwen/Qwen3.6-35B-A3B",),
           "qwen3_5_moe", 40, 2048, 248320, ("qwen35moe",)),
    Family("Qwen3.5-122B-A10B", "incoai/Ornith-1.5-122B-DFlash2",
           ("Qwen/Qwen3.5-122B-A10B", "ornith-ai/Ornith-1.5-122B"),
           "qwen3_5_moe", 48, 3072, 248320, ("qwen35moe",)),
    Family("Qwen3.8-Flash-Next", "incoai/Qwen3.8-Flash-Next-DFlash2",
           ("Qwen/Qwen3.8-Flash-Next",), "qwen4_exp", 48, 2560, 248320, ("qwen4exp",)),
    # Its GGUF files say Flash-Next's architecture (seen 2026-12-28 on unsloth's); the base
    # model's shape tells the two apart.
    Family("Qwen4-35B-A3B", "incoai/Qwen4-35B-A3B-DFlash2", ("Qwen/Qwen4-35B-A3B",),
           "qwen4_moe", 40, 2048, 248320, ("qwen4exp",)),
    Family("Flint", "incoai/Flint-DFlash2", ("RecursiveSI/flint",),
           "flint", 49, 2048, 150144, ("flint",)),
    Family("Inkling-2-Mini", "incoai/Inkling-2-Mini-DFlash2", ("thinkingmachines/Inkling-2-Mini",),
           "inkling2_loop", 24, 2304, 201024, ("inkling2_loop", "inkling2")),
    Family("Muse-Glimmer-1.5-30B", "meta-models/Muse-Glimmer-1.5-30B-assistant",
           ("meta-models/Muse-Glimmer-1.5-30B",), "muse_glimmer", 52, 6656, 202048,
           ("muse-glimmer",)),
    Family("NemoChonk-Nano-95B-A7B", "tlwu/NemoChonk-Nano-95B-A7B-DFlash2",
           ("mistralai/NemoChonk-Nano-95B-A7B-Preview",), "mistral_large5", 72, 3072, 262144,
           ("nemochonk",)),
)

# Official models with a family's exact shape that Splash does not list (checked 2026-12-28).
# Their config cannot tell them apart, so the base model the card names does: no draft is
# downloaded for a model Splash does not say it runs.
NOT_LISTED = {"qwen/qwen3.5-27b", "qwen/qwen3.6-27b", "qwen/qwen3.5-35b-a3b"}

_DRAFTS = {f.draft_repo.lower() for f in FAMILIES}
_BY_BASE = {b.lower(): f for f in FAMILIES for b in f.bases}


def is_splash_draft(artifact: Any) -> bool:
    """One of the drafts in the table: Splash's alone, for a GGUF model as for an MLX one."""
    return artifact.format != "gguf" and (artifact.repo or "").lower() in _DRAFTS


def family_of_config(config: dict) -> Family | None:
    """The family whose text model has this `config.json`'s type and shape."""
    text = config.get("text_config")
    text = text if isinstance(text, dict) else config
    kind = str(text.get("model_type") or config.get("model_type") or "").removesuffix("_text")
    shape = tuple(text.get(k) for k in ("num_hidden_layers", "hidden_size", "vocab_size"))
    return next((f for f in FAMILIES
                 if f.model_type == kind and (f.layers, f.hidden, f.vocab) == shape), None)


def find_family(source: Source, repo: str, revision: str, format_: str,
                detail: ModelDetail, folder: str | None = None) -> Family | None:
    """The family of a variant of `repo`, or None: Splash has no draft for it. `folder` is
    the build folder the variant's files sit in, if any. Source reads only, and none for a
    model whose architecture, as the repository states it, is no family's. Raises
    SourceError when the source cannot answer."""
    if format_ not in FORMATS or any(b.lower() in NOT_LISTED for b in detail.base_model[:1]):
        return None
    arch = (detail.architecture or "").lower()
    if format_ == "gguf":
        if arch and not any(arch in f.gguf for f in FAMILIES):
            return None
    else:
        # The repository states the architecture of its root, not of a build folder.
        if not folder and arch and not any(
                f.model_type == arch.removesuffix("_text") for f in FAMILIES):
            return None
        # An MLX build's own config says what Splash will read.
        path = f"{folder}/config.json" if folder else "config.json"
        if (config := _config(source, repo, revision, path)) is not None:
            return family_of_config(config)
    found = _by_base(source, repo, detail.base_model)
    if found is not None and format_ == "gguf" and arch and arch not in found.gguf:
        return None
    return found


def _config(source: Source, repo: str, revision: str | None,
            path: str = "config.json") -> dict | None:
    read = getattr(source, "repo_config", None)
    if read is None:
        return None
    try:
        return read(repo, revision, path)
    except (SourceNotFound, SourceGated):
        return None


def _by_base(source: Source, repo: str, bases: list[str]) -> Family | None:
    """The family of the base model the card names, followed through repositories that hold
    no config (a GGUF of a GGUF). The first base only: several are a merge, which the
    merged model's own shape would have to settle."""
    seen = {repo.lower()}
    for _ in range(BASE_STEPS):
        base = next((b for b in bases if b and b.lower() not in seen), None)
        if base is None:
            return None
        seen.add(base.lower())
        if base.lower() in NOT_LISTED:
            return None
        if (config := _config(source, base, None)) is not None:
            return family_of_config(config)
        if base.lower() in _BY_BASE:   # its config is not readable
            return _BY_BASE[base.lower()]
        read = getattr(source, "base_models", None)
        if read is None:
            return None
        try:
            bases = read(base)
        except (SourceNotFound, SourceGated):
            return None
    return None

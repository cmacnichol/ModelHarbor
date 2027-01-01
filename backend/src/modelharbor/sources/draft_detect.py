"""Whether a repository's variant is a speculative-decoding draft (docs/model-browser.md,
"Draft models"). Names say it for GGUF, the repository's `config.json` for the rest."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from modelharbor.sources.base import Source, SourceError
from modelharbor.sources.variants import build_folder, companion_tables, is_draft, is_projector

# As read 2026-12-29: DFlash, DFlash2 and Eagle3 declare a draft model or speculator, DSpark
# its own class, Gemma's drafts an "assistant"; MLX MTP drafters name only a model type.
_ARCHITECTURE = re.compile(r"(DraftModel|DSparkModel|Speculator|AssistantForCausalLM)$|Eagle3")
_MODEL_TYPE = re.compile(r"_(mtp|dspark|assistant)$")


@dataclass(frozen=True)
class Found:
    splash: bool = False   # a DFlash2 draft Splash can load


def from_config(config: dict) -> Found | None:
    """The draft this `config.json` describes, or None for a model."""
    named = [a for a in config.get("architectures") or [] if isinstance(a, str)]
    kind = str(config.get("model_type") or "")
    if not (any(_ARCHITECTURE.search(a) for a in named) or _MODEL_TYPE.search(kind)):
        return None
    quant = config.get("quantization_config") or config.get("quantization")
    # Splash loads no quantized draft but Muse Glimmer's (Splash 1.9.3).
    loads = not quant or (isinstance(quant, dict) and quant.get("quant_method") == "fractional_q4")
    return Found(splash=named == ["DFlash2DraftModel"] and loads)


def from_names(paths: Iterable[str], repo: str = "") -> Found | None:
    """A GGUF draft: every weight file is named as one. A model with its draft built in, or
    beside its draft, is not."""
    paths = list(paths)
    tables = companion_tables(paths, repo)
    weights = [p for p in paths if p.lower().endswith(".gguf")
               and not is_projector(p) and p not in tables]
    return Found() if weights and all(is_draft(p) for p in weights) else None


def detect(source: Source | None, repo: str, revision: str | None, format_: str,
           paths: list[str]) -> Found | None:
    """One config read at most. A source that cannot answer leaves the variant a model: the
    user can set the role."""
    if format_ == "gguf":
        return from_names(paths, repo)
    read = getattr(source, "repo_config", None)
    if read is None:
        return None
    folder = build_folder(paths)
    try:
        config = read(repo, revision, f"{folder}/config.json" if folder else "config.json")
    except SourceError:
        return None
    return from_config(config) if isinstance(config, dict) else None

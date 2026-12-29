"""Which engine types a source repository says its files are for (docs/host-agent.md,
"Engine support"). Pure functions; no network.

Basalt, the Swift and MLX engine for Apple silicon (goodmai/basalt): the source tag `basalt`
alone does not name it, since an unrelated CUDA engine has the same name and tag, so a second
tag has to say MLX or Apple silicon. And mlx-serve (ddalcu/mlx-serve) for MLX models that make
images, which the format's default, oMLX, does not run (issue 372), and for the video models in
the layouts it reads (issue 436): not for every MLX video model.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from modelharbor.sources.model_type import ModelType
from modelharbor.sources.variants import build_folder

BASALT = "basalt"
MLX_SERVE = "mlx-serve"
_APPLE = {"mlx", "mlx-lm", "apple-silicon"}
# Basalt's own quantizations and packings. The weights are rotated or packed, and what undoes
# that is described only in Basalt's part of `config.json`, so another MLX engine cannot
# read them or reads them wrong. PV-tuned weights without one of these are plain MLX.
_OWN = re.compile(r"(?<![a-z0-9])(?:macaq|qtip|gsq-rco|photon|flatquant|lirquant|diff4diff"
                  r"|hadamard)(?![a-z0-9])", re.IGNORECASE)


# What oMLX, the default of every format but GGUF, does not run.
_MEDIA = ("image", "video")


def has_default(format_: str, kind: str | None) -> bool:
    """Whether the format's default engine may stand in for a model of this type that names
    none. oMLX makes no pictures and no videos, so such a model's engines are then unknown."""
    return format_ == "gguf" or kind not in _MEDIA


def _mlx_serve_video(config: str | None, files: Iterable[str]) -> bool:
    """Whether mlx-serve reads this video model, by the rules it goes by itself (v26.12.6):
    MiniMax-H3 by its `model_type`, LTX-Video by its own and `connector.safetensors` beside
    the config. That the layout fits, not that the model runs: LTX 2.3 also needs a text
    encoder from another repository."""
    named = (config or "").lower()
    if named != "audiovideo":
        return named == "minimax_h3"
    paths = list(files)
    build = build_folder(paths)
    return (f"{build}/" if build else "") + "connector.safetensors" in paths


def engines_for(repo: str, format_: str, tags: Iterable[str],
                kind: ModelType = "unknown", config: str | None = None,
                files: Iterable[str] = ()) -> list[str]:
    """The registry's engine names for a variant of this format in a repository with these
    source tags, for a model of this type. `config` is the `model_type` in its
    `config.json`, `files` the variant's paths. Empty: nothing names an engine, so the
    format's default applies where there is one (`has_default`)."""
    said = {t.lower() for t in tags}
    if BASALT not in said or not said & _APPLE:
        runs = format_ == "mlx" and (kind == "image" or _mlx_serve_video(config, files))
        return [MLX_SERVE] if runs else []
    if format_ == "gguf":   # an ordinary GGUF file, whatever made it
        return ["llama-cpp", BASALT]
    own = any(_OWN.search(text) for text in (repo.rsplit("/", 1)[-1], *said))
    return ["omlx", BASALT] if format_ == "mlx" and not own else [BASALT]

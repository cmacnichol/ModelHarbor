"""Which engine types a source repository says its files are for (docs/host-agent.md,
"Engine support"). Pure functions; no network.

Basalt, the Swift and MLX engine for Apple silicon (goodmai/basalt): the source tag `basalt`
alone does not name it, since an unrelated CUDA engine has the same name and tag, so a second
tag has to say MLX or Apple silicon. And mlx-serve (ddalcu/mlx-serve) for MLX models that make
images, which the format's default, oMLX, does not run (issue 372).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from modelharbor.sources.model_type import ModelType

BASALT = "basalt"
MLX_SERVE = "mlx-serve"
_APPLE = {"mlx", "mlx-lm", "apple-silicon"}
# Basalt's own quantizations and packings. The weights are rotated or packed, and what undoes
# that is described only in Basalt's part of `config.json`, so another MLX engine cannot
# read them or reads them wrong. PV-tuned weights without one of these are plain MLX.
_OWN = re.compile(r"(?<![a-z0-9])(?:macaq|qtip|gsq-rco|photon|flatquant|lirquant|diff4diff"
                  r"|hadamard)(?![a-z0-9])", re.IGNORECASE)


def engines_for(repo: str, format_: str, tags: Iterable[str],
                kind: ModelType = "unknown") -> list[str]:
    """The registry's engine names for a variant of this format in a repository with these
    source tags, for a model of this type. Empty: the repository names no engine, so the
    format's default applies."""
    said = {t.lower() for t in tags}
    if BASALT not in said or not said & _APPLE:
        return [MLX_SERVE] if format_ == "mlx" and kind == "image" else []
    if format_ == "gguf":   # an ordinary GGUF file, whatever made it
        return ["llama-cpp", BASALT]
    own = any(_OWN.search(text) for text in (repo.rsplit("/", 1)[-1], *said))
    return ["omlx", BASALT] if format_ == "mlx" and not own else [BASALT]

"""Which engines a source repository says its files are for (sources/engine_hint.py). The
names and tags are those of real repositories, read on 2026-12-23."""

from __future__ import annotations

import pytest

from modelharbor.catalog.registry import resolve_entry
from modelharbor.db import new_session
from modelharbor.sources.base import FileInfo, VariantInfo
from modelharbor.sources.engine_hint import engines_for

APPLE = ("basalt", "apple-silicon")


@pytest.mark.parametrize("repo,fmt,tags,engines", [
    # Plain MLX, PV-tuned weights included: oMLX reads them too.
    ("goodmai/gemma-4-26B-A4B-it-qat-4bit", "mlx", ("mlx", *APPLE), ["omlx", "basalt"]),
    ("goodmai/Qwen3.8-27B-3bit-PVTuned-MLX", "mlx", ("mlx", *APPLE, "pv-tuning"),
     ["omlx", "basalt"]),
    # Basalt's own quantizations, by a source tag or by the name alone.
    ("goodmai/gemma-4-26B-A4B-it-QTIP-2.5bpw-MLX", "mlx", ("mlx", *APPLE, "qtip"), ["basalt"]),
    ("goodmai/Lumine2-PV-MACaQ-4bit-Affine-MLX", "mlx", ("mlx", *APPLE, "pv-macaq"),
     ["basalt"]),
    ("goodmai/Qwen3.8-27B-GSQ-RCO-MLX", "mlx", ("mlx", *APPLE), ["basalt"]),
    ("goodmai/gemma-4-12b-it-PHOTON-16x-MLX", "mlx", ("mlx", "basalt"), ["basalt"]),
    ("goodmai/basalt-ts-v3-solver", "safetensors", APPLE, ["basalt"]),
    # The same quantization as a GGUF file is an ordinary one.
    ("goodmai/Qwen3.8-27B-GSQ-RCO-IQ3_S-GGUF", "gguf", (*APPLE, "gguf", "gsq-rco"),
     ["llama-cpp", "basalt"]),
    # The CUDA engine of the same name, and repositories that name no engine.
    ("jesdga/Qwen4-35B-A3B-Basalt", "pytorch", ("basalt", "moe"), []),
    ("someone/Model-Basalt-GGUF", "gguf", ("basalt", "gguf"), []),
    ("mlx-community/gemma-4-26B-A4B-it-qat-4bit", "mlx", ("mlx", "apple-silicon"), []),
    ("org/Model-MACaQ-MLX", "mlx", ("mlx", "macaq"), []),
])
def test_what_a_repository_says_it_is_for(repo, fmt, tags, engines):
    assert engines_for(repo, fmt, tags) == engines


@pytest.mark.parametrize("fmt,kind,tags,engines", [
    ("mlx", "image", ("mlx",), ["mlx-serve"]),       # oMLX, the format's default, makes none
    ("mlx", "text", ("mlx",), []),
    ("mlx", "vision", ("mlx",), []),
    ("mlx", "video", ("mlx",), []),
    ("mlx", "unknown", ("mlx", "mlx-serve"), []),
    ("gguf", "image", ("gguf",), []),
    ("safetensors", "image", ("diffusers",), []),
    ("mlx", "image", ("mlx", *APPLE), ["omlx", "basalt"]),   # it names its engine itself
])
def test_an_mlx_model_that_makes_images_is_for_mlx_serve(fmt, kind, tags, engines):
    assert engines_for("someone/Model-4bit", fmt, tags, kind) == engines


@pytest.mark.parametrize("said,stored", [(["basalt"], ["basalt"]), ([], ["omlx"])])
def test_a_new_entry_starts_with_what_the_source_says(client, said, stored):
    v = VariantInfo(key="default", format="mlx", quantization="4bit", total_bytes=1, fit="fits",
                    files=[FileInfo(path="model.safetensors", size=1, sha256="a" * 64)],
                    dependencies=[], include=[], engines=said)
    with new_session() as session:
        assert resolve_entry(session, "org/m", v, "b" * 40, None).engines == stored

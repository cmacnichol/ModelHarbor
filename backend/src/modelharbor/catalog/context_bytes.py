"""The memory that each token of context takes in a model's KV cache, worked out from what its
own files state (docs/host-agent.md, "Memory per token of context"). Pure: no I/O.

For ordinary attention it is the sum over the layers of `KV heads x (key length + value
length)`, in 16-bit values. The front door reserves memory by it, so it may be too high but
never too low. That is why only the architectures and model types listed here get a number:
each was compared with the source of the engine that loads it (llama.cpp 2836c22f, mlx-lm
bd0c171d; issue 464). Everything else, and everything in doubt, gets None.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any

from modelharbor.agent.gguf import Metadata

VALUE_BYTES = 2        # a 16-bit value
MAX = 2**31 - 1        # no model comes near it, and a larger number fits no column
LAYERS_MAX = 1024      # more is no model

# `general.architecture` of a GGUF file.
_GGUF = frozenset({
    "llama", "mistral3", "deci", "qwen2", "qwen2moe", "qwen2vl", "qwen3", "qwen3moe",
    "qwen3vl", "qwen3vlmoe", "glm4", "glm4moe", "granite", "granitemoe", "smollm3",
    "starcoder2", "gemma", "seed_oss", "minicpm5_moe",
    # Some layers keep only a sliding window. All are counted in full: an upper limit.
    "phi3", "gemma2", "gemma3", "gpt-oss", "muse-glimmer", "laguna", "flint",
})
# `model_type` in a config.json. True: a missing `head_dim` is `hidden_size / heads`, as the
# engine has it. False: the engine has a default of its own, so `head_dim` must be stated.
_CONFIG = {
    "llama": True, "mistral": True, "mixtral": True, "qwen2": True, "qwen2_moe": True,
    "qwen2_5_vl": True, "granite": True, "smollm3": True, "starcoder2": True,
    "qwen3": False, "qwen3_moe": False, "qwen3_vl_text": False, "ministral3": False,
    "glm4": False, "glm4_moe": False, "seed_oss": False, "gemma": False,
    # Sliding windows, as above.
    "phi3": True, "gemma2": False, "gemma3_text": False, "gpt_oss": False,
}

# Keys of a cache the formula does not describe: compressed or shared, recurrent layers, or a
# second head size. One of them refuses a listed name too.
_GGUF_REFUSED = (
    "attention.key_length_mla", "attention.value_length_mla", "attention.kv_lora_rank",
    "attention.shared_kv_layers", "attention.kv_source*", "attention.recurrent_layers",
    "attention.compress_ratios", "attention.indexer.*", "attention.key_length_swa",
    "attention.value_length_swa", "ssm.*", "kda.*", "wkv.*", "shortconv.*", "loop.*",
    "full_attention_interval",
)
_CONFIG_REFUSED = (     # unless null or 0, which say that the model has no such thing
    "kv_lora_rank", "num_kv_shared_layers", "full_attention_interval", "compress_ratios",
    "index*_head_dim", "loop_config", "block_configs", "global_head_dim",
    "num_global_key_value_heads", "swa_*", "v_head_dim", "linear_*", "mamba_*",
)
_LAYER_TYPES = {"full_attention", "sliding_attention"}
# An MLX cache takes the type of the weights.
_DTYPES = {"bfloat16", "float16"}
_DTYPE_KEYS = ("dtype", "torch_dtype")


def of_gguf(meta: Metadata) -> int | None:
    """The bytes per token that a GGUF file's metadata gives, or None when it gives none."""
    own = meta.own()
    if (not meta.settled or meta.architecture not in _GGUF
            or any(_matches(key, _GGUF_REFUSED) for key in own)):
        return None
    layers = own.get("block_count")
    heads = _per_layer(own.get("attention.head_count"), layers)
    kv = _per_layer(own.get("attention.head_count_kv", own.get("attention.head_count")), layers)
    if heads is None or kv is None:
        return None
    width = _share(own.get("embedding_length"), heads[0])
    return _total(sum(kv), own.get("attention.key_length", width),
                  own.get("attention.value_length", width))


def of_config(config: Any) -> int | None:
    """The bytes per token that a `config.json` gives for its text model, or None."""
    if not isinstance(config, dict):
        return None
    nested = config.get("text_config")
    text = nested if isinstance(nested, dict) else config
    kind = text.get("model_type")
    if (not isinstance(kind, str) or kind not in _CONFIG or not _typed(config, text)
            or any(_refused(part) for part in (config, text))):
        return None
    layers, heads = text.get("num_hidden_layers"), text.get("num_attention_heads")
    kv, head = text.get("num_key_value_heads"), text.get("head_dim")
    if kv is None:
        kv = heads
    if head is None and _CONFIG[kind]:
        head = _share(text.get("hidden_size"), heads)
    # Its layers for multi-token prediction have a cache each, beside the others.
    counts = [layers, *(text.get(key) or 0 for key in (
        "num_nextn_predict_layers", "mtp_num_hidden_layers"))]
    if not _whole(layers) or not _whole(kv) or any(type(n) is not int or n < 0 for n in counts):
        return None
    return _total(sum(counts) * kv, head, head)


def _refused(part: dict) -> bool:
    """Whether this part of a config says that the formula does not hold for its model."""
    types = part.get("layer_types")
    return (
        # A DFlash draft has the model type of an ordinary model (`qwen3`).
        "draft" in str(part.get("architectures")).lower()
        or any(_matches(key, _CONFIG_REFUSED) and value not in (None, 0)
               for key, value in part.items())
        or types is not None and (not isinstance(types, list)
                                  or any(str(t) not in _LAYER_TYPES for t in types))
        or any(part.get(key) is not None
               and str(part[key]).removeprefix("torch.") not in _DTYPES
               for key in _DTYPE_KEYS))


def _typed(*parts: dict) -> bool:
    """Whether a type of the weights is stated; `_refused` looks at which. Without one they may
    be 32-bit, and the cache twice as large."""
    return any(part.get(key) for part in parts for key in _DTYPE_KEYS)


def _matches(key: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(key, p) for p in patterns)


def _whole(value: Any) -> bool:
    """A whole number above 0. True is none."""
    return type(value) is int and value > 0


def _per_layer(value: Any, layers: Any) -> list[int] | None:
    """A number for each layer, from one for all of them or a list. A layer may have 0."""
    if not _whole(layers) or layers > LAYERS_MAX:
        return None
    if _whole(value):
        return [value] * layers
    if isinstance(value, list) and len(value) == layers and all(
            type(n) is int and n >= 0 for n in value):
        return value
    return None


def _share(size: Any, heads: Any) -> int | None:
    """One head's part of the model's width, when it divides evenly."""
    return size // heads if _whole(size) and _whole(heads) and size % heads == 0 else None


def _total(heads: int, key: Any, value: Any) -> int | None:
    if not _whole(key) or not _whole(value):
        return None
    total: int = heads * (key + value) * VALUE_BYTES
    return total if 0 < total <= MAX else None

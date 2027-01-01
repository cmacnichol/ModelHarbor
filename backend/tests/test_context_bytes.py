"""The memory that each token of a model's context takes (issue 464; docs/host-agent.md,
"Memory per token of context"): the formula on what real files state, what gets no number,
when it is recorded, and the front door's inventory. No test calls Hugging Face."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from test_context_length import REV, REV2, Files, _entry, _fill
from test_gguf import ARR, BOOL, F32, STR, U32, U64, header
from test_ready import _add as _served
from test_ready import _inventory, draft_pair, env  # noqa: F401  (fixtures)

from modelharbor.agent import gguf
from modelharbor.catalog import context_bytes as cb
from modelharbor.catalog import context_length as cl
from modelharbor.catalog.importer import supersede
from modelharbor.catalog.models import Artifact, ArtifactFile
from modelharbor.db import new_session
from modelharbor.tiers import missing_files

VOCAB = ("tokenizer.ggml.tokens", ARR, (STR, [f"tok{i}" for i in range(500)]))


def _kvs(arch: str, layers=32, width=4096, heads=32, kv=8, head=None, **extra) -> list:
    """The keys of a GGUF file. `extra` has the architecture's own, `__` for a dot."""
    own = {"block_count": layers, "embedding_length": width, "attention.head_count": heads,
           "attention.head_count_kv": kv, "attention.key_length": head,
           "attention.value_length": head, "context_length": 8192}
    own |= {name.replace("__", "."): value for name, value in extra.items()}
    kvs = [("general.architecture", STR, arch), (f"{arch}.rope.freq_base", F32, 1e6)]
    for name, value in own.items():
        if isinstance(value, list):
            kvs.append((f"{arch}.{name}", ARR, (U32, value)))
        elif value is not None:
            kvs.append((f"{arch}.{name}", STR if isinstance(value, str) else U32, value))
    return kvs


def _gguf(*args, **kw) -> bytes:
    return header([*_kvs(*args, **kw), VOCAB])


def _of(data: bytes) -> int | None:
    return cb.of_gguf(gguf.metadata(data))


def _config(model_type: str | None = "qwen2", **keys) -> dict:
    return {"model_type": model_type, "num_hidden_layers": 28, "hidden_size": 3584,
            "num_attention_heads": 28, "num_key_value_heads": 4,
            "torch_dtype": "bfloat16"} | keys


# The layers of Llama-3_1-Nemotron-51B: 80, with 371 KV heads in all and some without any.
DECI = [8] * 42 + [4] * 8 + [1] * 3 + [0] * 27


# ------------------------------------------------------------------ GGUF
@pytest.mark.parametrize(("data", "expected"), [
    # bartowski/Meta-Llama-3.1-8B-Instruct-GGUF
    (_gguf("llama"), 131_072),
    # bartowski/Mistral-Nemo-Instruct-2407-GGUF: a head is not width / heads
    (_gguf("llama", 40, 5120, head=128), 163_840),
    # unsloth/Qwen3-0.6B-GGUF
    (_gguf("qwen3", 28, 1024, 16, 8, head=128), 114_688),
    # bartowski/Llama-3_1-Nemotron-51B-Instruct-GGUF: heads for each layer
    (_gguf("deci", 80, 8192, [64] * 80, DECI, head=128), 189_952),
    # unsloth/GLM-4.5-Air-GGUF: block_count has the MTP layer
    (_gguf("glm4moe", 47, 4096, 96, 8, head=128, nextn_predict_layers=1), 192_512),
    # ggml-org/gpt-oss-20b-GGUF and gemma-3-12b-it-GGUF: sliding windows, all layers counted
    (_gguf("gpt-oss", 24, 2880, 64, 8, head=64, attention__sliding_window=128), 49_152),
    (_gguf("gemma3", 48, 3840, 16, 8, head=256, attention__sliding_window=1024), 393_216),
    # lmstudio-community/Laguna-S-2.1-GGUF: only the query heads differ
    (_gguf("laguna", 2, 3072, [48, 72], 8, head=128), 8192),
    # No KV heads stated: as many as heads, as the engine has it.
    (_gguf("llama", kv=None), 524_288),
])
def test_a_gguf_file_of_a_listed_architecture(data, expected):
    assert _of(data) == expected


@pytest.mark.parametrize("data", [
    # unsloth/Qwen3.5-9B-GGUF and gemma-4-E2B-it-GGUF
    _gguf("qwen35", 32, 4096, 16, 4, head=256, full_attention_interval=4),
    _gguf("gemma4", 35, 1536, 8, 1, head=512, attention__shared_kv_layers=20),
    _gguf("never-heard-of"), _gguf("clip"), _gguf("bert"),
    # a listed name with a cache of another kind
    *(_gguf("llama", **{key: 1}) for key in (
        "attention__key_length_mla", "attention__kv_lora_rank", "attention__shared_kv_layers",
        "attention__kv_source_layers", "attention__recurrent_layers",
        "attention__compress_ratios", "attention__indexer__top_k",
        "attention__key_length_swa", "ssm__state_size", "kda__head_dim", "wkv__head_size",
        "shortconv__l_cache", "loop__count", "full_attention_interval")),
    # a value that is missing or makes no sense
    _gguf("llama", layers=None), _gguf("llama", heads=None), _gguf("llama", width=None),
    _gguf("llama", heads=0), _gguf("llama", kv=0), _gguf("llama", layers=2**31),
    _gguf("llama", width=4097), _gguf("llama", kv="8"), _gguf("llama", head="128"),
    _gguf("llama", kv=[8] * 31), _gguf("llama", kv=[0] * 32), _gguf("llama", head=2**31),
    # no GGUF
    b"", b"GGUF", b"<html>" * 20,
])
def test_a_gguf_file_without_a_number(data):
    assert _of(data) is None


def test_a_value_that_is_there_and_not_a_number_is_no_missing_one():
    """A fallback would give a number the engine does not use."""
    data = header([*_kvs("llama"), ("llama.attention.key_length", F32, 256.0), VOCAB])
    assert _of(data) is None


def test_metadata_cut_off_before_the_tokenizer_gives_the_length_and_no_bytes():
    """What follows could refuse the number."""
    whole = _gguf("llama", context_length=4096, attention__kv_lora_rank=1)
    cut = whole[:whole.index(b"llama.attention.kv_lora_rank") + 4]
    meta = gguf.metadata(cut)
    assert not meta.settled and meta.own()["context_length"] == 4096
    assert _of(cut) is None


def test_metadata_keeps_what_a_reader_of_the_model_needs():
    meta = gguf.metadata(header([
        ("general.architecture", STR, "llama"), ("llama.a", U64, 2**40),
        ("llama.b", BOOL, True), ("llama.c", ARR, (BOOL, [True, False])),
        ("llama.d", F32, 1.5), ("llama.e", ARR, (U32, [0] * (gguf.KEEP_ITEMS + 1))),
        ("other.f", U32, 1), VOCAB, ("llama.late", U32, 7)]))
    assert meta.settled and meta.architecture == "llama"
    assert meta.own() == {"a": 2**40, "b": True, "c": [True, False], "d": None, "e": None,
                          "late": 7}


# ------------------------------------------------------------------ config.json
@pytest.mark.parametrize(("config", "expected"), [
    # mlx-community/Qwen2.5-7B-Instruct-4bit
    (_config(), 57_344),
    # mlx-community/GLM-4.5-Air-4bit: the MTP layer has a cache too
    (_config("glm4_moe", num_hidden_layers=46, hidden_size=4096, num_attention_heads=96,
             num_key_value_heads=8, head_dim=128, num_nextn_predict_layers=1), 192_512),
    # mlx-community/Devstral-Small-2-24B-Instruct-2512-4bit: nested
    ({"model_type": "mistral3", "architectures": ["Mistral3ForConditionalGeneration"],
      "dtype": "bfloat16",
      "vision_config": {"model_type": "pixtral", "num_hidden_layers": 24},
      "text_config": {"model_type": "ministral3", "num_hidden_layers": 40, "head_dim": 128,
                      "hidden_size": 5120, "num_attention_heads": 32,
                      "num_key_value_heads": 8}}, 163_840),
    (_config(num_key_value_heads=None), 401_408),
    (_config(head_dim=None, kv_lora_rank=None, mamba_d_ssm=0,
             layer_types=["full_attention", "sliding_attention"]), 57_344),
])
def test_a_config_of_a_listed_model_type(config, expected):
    assert cb.of_config(config) == expected


@pytest.mark.parametrize("config", [
    # mlx-community/gemma-3-12b-it-4bit: no head_dim, and the engine's own default is another
    {"model_type": "gemma3", "text_config": {
        "model_type": "gemma3_text", "hidden_size": 3840, "num_attention_heads": 16,
        "num_hidden_layers": 48, "num_key_value_heads": 8}},
    # z-lab/Qwen3.8-27B-DFlash2: a draft that says it is a qwen3
    _config("qwen3", architectures=["DFlash2DraftModel"], head_dim=128),
    _config("qwen3"), _config("qwen3_5_text", head_dim=128), _config(None), _config("bert"),
    {"model_type": "qwen2", "text_config": {"hidden_size": 8}},
    *(_config(**{key: value}) for key, value in (
        ("kv_lora_rank", 512), ("num_kv_shared_layers", 2), ("full_attention_interval", 4),
        ("compress_ratios", [0, 4]), ("index_head_dim", 128), ("indexer_head_dim", 128),
        ("loop_config", {"n": 2}), ("block_configs", [{}]), ("global_head_dim", 512),
        ("num_global_key_value_heads", 2), ("swa_head_dim", 128), ("v_head_dim", 128),
        ("linear_num_key_heads", 16), ("mamba_d_ssm", 3072),
        ("layer_types", ["full_attention", "linear_attention"]), ("layer_types", "full"),
        # No type stated: the weights may be 32-bit.
        ("torch_dtype", None),
        ("torch_dtype", "float32"), ("dtype", "float64"), ("dtype", "torch.float32"),
        ("num_hidden_layers", None), ("num_hidden_layers", "28"), ("num_hidden_layers", True),
        ("num_attention_heads", None), ("num_attention_heads", 0), ("hidden_size", None),
        ("num_key_value_heads", 0), ("head_dim", 0), ("head_dim", 2**31),
        ("num_nextn_predict_layers", -1))),
    {}, [], None,
])
def test_a_config_without_a_number(config):
    assert cb.of_config(config) is None


# ------------------------------------------------------------------ what is recorded
def _recorded(id_: int) -> tuple[int | None, int | None]:
    with new_session() as session:
        art = session.get(Artifact, id_)
        return art.context_length, art.context_bytes_per_token


def test_one_read_gives_both_numbers(env):  # noqa: F811
    gguf_id, mlx = _entry("g", "m.gguf", format="gguf"), _entry("c")
    unknown = _entry("u", "u.gguf", format="gguf")
    source = Files({(REV, "m.gguf"): _gguf("llama"), (REV, "u.gguf"): _gguf("gemma4"),
                    (REV, "config.json"): json.dumps(
                        _config(max_position_embeddings=32768)).encode()})
    assert _fill(source) == 3 and len(source.asked) == 3
    assert _recorded(gguf_id) == (8192, 131_072)
    assert _recorded(mlx) == (32768, 57_344)
    assert _recorded(unknown) == (8192, cl.NONE)
    assert _fill(source) == 0 and len(source.asked) == 3     # 0 is an answer


def test_a_model_whose_length_is_recorded_already_is_read_once_more(env):  # noqa: F811
    known = _entry("known", "m.gguf", format="gguf", context_length=8192)
    source = Files({(REV, "m.gguf"): _gguf("llama")})
    assert _fill(source) == 1
    assert _recorded(known) == (8192, 131_072)
    assert _fill(source) == 0


def test_a_new_revision_gets_its_own_number(env):  # noqa: F811
    old_id = _entry("m", "m.gguf", format="gguf")
    source = Files({(REV, "m.gguf"): _gguf("llama"), (REV2, "m.gguf"): _gguf("llama", 16)})
    _fill(source)
    with new_session() as session:
        new = supersede(session, session.get(Artifact, old_id))
        new.revision = REV2
        new.files.append(ArtifactFile(path="m.gguf", size=1))
        session.commit()
        new_id = new.id
    assert _recorded(new_id) == (None, None)
    _fill(source)
    assert (_recorded(old_id)[1], _recorded(new_id)[1]) == (131_072, 65_536)


def test_files_added_to_an_entry_may_give_the_number(env):  # noqa: F811
    _served("m")
    with new_session() as session:
        art = session.scalars(select(Artifact).where(Artifact.alias == "m")).one()
        art.context_length, art.context_bytes_per_token = 8192, cl.NONE
        missing_files.complete(session, art, [ArtifactFile(path="config.json", size=1)])
        assert (art.context_length, art.context_bytes_per_token) == (8192, None)


# ------------------------------------------------------------------ the inventory
def _set(id_: int, value: int | None, **fields) -> None:
    with new_session() as session:
        art = session.get(Artifact, id_)
        art.context_bytes_per_token = value
        for name, v in fields.items():
            setattr(art, name, v)
        session.commit()


def test_inventory_has_the_number_of_a_model_and_of_its_draft(env, draft_pair):  # noqa: F811
    _, _, _, sc = env
    model, draft = draft_pair
    before = _inventory(sc)["target"]
    assert "context_bytes_per_token" not in before
    assert "context_bytes_per_token" not in before["drafts"][0]
    _set(model, 131_072)
    _set(draft, 4096)
    found = _inventory(sc)["target"]
    assert found["context_bytes_per_token"] == 131_072
    assert found["drafts"][0]["context_bytes_per_token"] == 4096
    _set(model, cl.NONE)
    _set(draft, cl.NONE)
    assert _inventory(sc)["target"] == before        # listed as before


def test_a_draft_in_the_models_own_files_has_no_number(env):  # noqa: F811
    """It would be the model's own, counted twice."""
    _, _, _, sc = env
    model = _served("bundled", on=("ssd",))
    with new_session() as session:
        art = session.get(Artifact, model)
        art.repo = "bundled"     # a build folder two levels below the model folder
        art.copies[0].path = art.library_folder
        art.files.clear()
        session.flush()
        art.files.extend(ArtifactFile(path=f"mlx-8bit{drafter}/{name}", size=10, sha256="a" * 64)
                         for drafter in ("", "-mtp") for name in (
                             "config.json", "model.safetensors"))
        session.commit()
    _set(model, 131_072)
    found = _inventory(sc)["bundled"]
    assert found["context_bytes_per_token"] == 131_072
    assert [d["alias"] for d in found["drafts"]] == ["bundled"]
    assert "context_bytes_per_token" not in found["drafts"][0]

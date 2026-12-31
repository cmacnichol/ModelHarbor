"""Audio models (issue 455): the text files a model reads, its type when the repository names no
task, and a projector that is for sound. The listings are cut from real repositories, read on
2026-12-31."""

from types import SimpleNamespace

import pytest

from modelharbor.sources.base import fill_model_type
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.model_type import type_by_config, type_by_library
from modelharbor.sources.variants import RepoFile, capabilities, group_variants, is_doc


def _paths(repo, names, tags):
    return [{f.path for f in v.files} for v in group_variants(
        repo, [RepoFile(n, 10) for n in names], tags)]


# ------------------------------------------------------------------ the files
QWEN_TTS = ["config.json", "merges.txt", "model.safetensors", "speech_tokenizer/config.json",
            "speech_tokenizer/model.safetensors", "tokenizer_config.json", "vocab.json"]


def test_a_tokenizers_text_files_are_part_of_the_variant():
    [files] = _paths("mlx-community/Qwen3-TTS-12Hz-1.7B-Base-8bit", ["README.md", *QWEN_TTS],
                     ["mlx"])
    assert files == set(QWEN_TTS)
    parakeet = ["config.json", "model.safetensors", "tokenizer.model", "vocab.txt"]
    assert _paths("mlx-community/parakeet-tdt-0.6b-v3", parakeet, ["mlx"]) == [set(parakeet)]


def test_in_folders_too():
    sdxl = ["model_index.json", "tokenizer/merges.txt", "tokenizer_2/merges.txt",
            "unet/diffusion_pytorch_model.safetensors"]
    assert _paths("org/sdxl", sdxl, ["safetensors"]) == [set(sdxl)]
    builds = [f"{b}/{n}" for b in ("mlx-4bit", "mlx-8bit")
              for n in ("merges.txt", "model.safetensors")]
    assert _paths("org/m", builds, ["mlx"]) == [set(builds[:2]), set(builds[2:])]
    mixed = group_variants("org/m-GGUF", [RepoFile(n, 10) for n in [
        "m-Q4_K_M.gguf", *builds[:2], "mlx-4bit/tokens.txt", "mlx-4bit/LICENSE.txt"]], [])
    assert {f.path for v in mixed if v.format == "mlx" for f in v.files} == {
        *builds[:2], "mlx-4bit/tokens.txt"}


@pytest.mark.parametrize("name", ["merges.txt", "Vocab.txt", "tokenizer_2/tokens.txt",
                                  "config.json", "voices/af.pt"])
def test_what_a_model_reads_is_no_documentation(name):
    assert not is_doc(name)


@pytest.mark.parametrize("name", ["README.md", "LICENSE.txt", "x/NOTICE.txt", "crc32.txt",
                                  "examples/prompt.txt", "my-merges.txt", "a/plot.PNG"])
def test_documentation(name):
    assert is_doc(name)


# ------------------------------------------------------------------ the type
def test_known_audio_configs_however_they_are_written():
    for name in ("qwen3_tts", "qwen3-tts", "qwen3tts", "Whisper", "qwen3_asr", "kokoro",
                 "silero_vad", "cohere_asr_v2"):
        assert type_by_config(name) == "audio"
    for shared in ("qwen3", "qwen3vl", "llama", "dense", "mimo", "", None):
        assert type_by_config(shared) == "unknown"
    assert type_by_config("AudioVideo") == "video"
    assert type_by_library("mlx-audio") == type_by_library(None, ["mlx-audio"]) == "audio"
    assert type_by_library("mlx", ["mlx"]) == "unknown"


def _source(repo, files, tags=(), task=None, library=None, config=None, gguf=None, base=None,
            base_task=None):
    def info(name, **_):
        if name != repo:
            return SimpleNamespace(id=name, pipeline_tag=base_task, tags=[])
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=list(tags), pipeline_tag=task, library_name=library,
            config=config, gguf=gguf,
            card_data=SimpleNamespace(to_dict=lambda: {"base_model": base} if base else {}),
            siblings=[SimpleNamespace(rfilename=f, size=10, lfs=None) for f in files])
    src = HuggingFaceSource()
    src.api = SimpleNamespace(model_info=info)
    return src


def _read(repo, files, **kw):
    src = _source(repo, files, **kw)
    d = fill_model_type(src, src.repo_detail(repo))
    return d.summary.model_type, d.capabilities, d.variants


PAIR = ["m-Q8_0.gguf", "mmproj-m-BF16.gguf"]


def test_a_model_page_knows_an_audio_model_that_names_no_task():
    safe = ["config.json", "model.safetensors"]
    assert _read("c/whisper-asr-fp16", safe, tags=["mlx"], config={"model_type": "whisper"})[0] \
        == "audio"
    assert _read("c/asr-8bit", safe, tags=["mlx"], library="mlx-audio")[0] == "audio"
    assert _read("g/Qwen3-TTS-GGUF", PAIR, gguf={"architecture": "qwen3tts"})[0] == "audio"
    # The repository's own task comes first.
    assert _read("c/m", safe, task="text-generation", library="mlx-audio",
                 config={"model_type": "whisper"})[0] == "text"


# ------------------------------------------------------------------ the projector
def test_an_audio_models_projector_is_not_vision_and_still_comes_with_it():
    for kw in ({"task": "text-to-speech"}, {"gguf": {"architecture": "qwen3tts"}},
               {"task": "automatic-speech-recognition", "gguf": {"architecture": "qwen3vl"}},
               {"base": "up/tts", "base_task": "text-to-speech"}):
        kind, can, [v] = _read("g/m-GGUF", PAIR, **kw)
        assert kind == "audio" and "vision" not in can
        assert v.projector == "mmproj-m-BF16.gguf"
        assert [d.path for d in v.dependencies] == ["mmproj-m-BF16.gguf"]


def test_vision_stays_where_the_model_sees():
    assert _read("g/omni-GGUF", PAIR, task="any-to-any")[1] == ["vision"]
    assert _read("g/chat-GGUF", PAIR)[1] == ["vision"]
    assert _read("g/m-GGUF", PAIR, base="up/tts", base_task="text-to-speech",
                 tags=["multimodal"])[1] == ["vision"]
    assert capabilities("audio-text-to-text", [], "", True) == []
    assert capabilities("audio-text-to-text", ["Vision"], "", True) == ["vision"]

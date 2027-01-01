"""Models for video and sound and the engines they are for (issues 436 and 455): the type by
`config.json`, the engine hint by what the engine reads, and entries recorded for oMLX by
default. The names, tasks and file names are those of real repositories, read on 2026-12-29."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_ready import _add, _files, _inventory, _shown, env  # noqa: F401

from modelharbor.catalog import registry
from modelharbor.catalog.models import Artifact
from modelharbor.db import new_session
from modelharbor.sources.base import read_model
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.model_type import config_type, type_by_config

LTX = ("config.json", "connector.safetensors", "transformer-dev.safetensors",
       "gemma4-12b-ltx-v1/config.json", "gemma4-12b-ltx-v1/model.safetensors")
PLAIN = ("config.json", "model.safetensors")
# repository: (task, source tags, model_type in config.json, files)
REPOS = {
    "ddalcu/LTX-2.5-MLX-Serve-8bit": ("text-to-video", ["mlx"], "AudioVideo", LTX),
    "dgrauet/ltx-2.3-mlx-q4": (None, ["mlx"], "AudioVideo", LTX[:3]),
    "notapalindrome/ltx23-mlx-av-q4": (None, [], "AudioVideo", LTX[:3]),
    "ddalcu/MiniMax-H3-FL2VA-MLX-Serve-8bit": ("text-to-video", ["mlx"], "minimax_h3", PLAIN),
    "Anes1032/Wan2.2-TI2V-5B-mlx-q8": ("image-to-video", ["mlx"], "ti2v", PLAIN),
    "dgrauet/CogVideoX-Fun-V1.5-5b-InP-mlx-q4": (
        None, ["mlx"], "cogvideox-fun-inpaint", PLAIN),
    "ddalcu/MiniMax-H3-Image-MLX-Serve-8bit": (
        "text-to-image", ["mlx"], "minimax_h3_image", PLAIN),
    "org/ltx-without-its-connector-mlx": ("text-to-video", ["mlx"], "AudioVideo", PLAIN),
    "org/ltx-builds-mlx": ("text-to-video", ["mlx"], "AudioVideo",
                           ("mlx-4bit/config.json", "mlx-4bit/connector.safetensors",
                            "mlx-4bit/transformer.safetensors")),
    # For sound (issue 455): only an engine that knows the family.
    "mlx-community/Qwen3-TTS-8bit": ("text-to-speech", ["mlx"], "qwen3_tts", PLAIN),
    "mlx-community/Kokoro-82M-bf16": ("text-to-speech", ["mlx"], None, PLAIN),
    "mlx-community/parakeet-tdt-0.6b-v3": (
        "automatic-speech-recognition", ["mlx", "Parakeet"], None, PLAIN),
    "org/unnamed-tts-mlx": ("text-to-speech", ["mlx"], None, PLAIN),
    "mlx-community/chatterbox-mlx": ("text-to-speech", ["mlx"], "chatterbox", PLAIN),
    "org/orpheus-mlx": ("text-to-speech", ["mlx"], "llama", PLAIN),
    "mlx-community/silero-vad": ("voice-activity-detection", ["mlx"], "silero_vad", PLAIN),
    "ddalcu/YuE2-3B-MLX-Serve-8bit": (
        "text-to-audio", ["mlx"], "yue2", (*PLAIN, "vae.safetensors")),
    "org/yue2-without-its-vae-mlx": ("text-to-audio", ["mlx"], "yue2", PLAIN),
    "gradium/phonon": ("text-to-speech", [], "gradium_phonon_tts", PLAIN),
    "Qwen/Qwen3-TTS": ("text-to-speech", [], "qwen3_tts", PLAIN),
    "ggml-org/Kokoro-GGUF": ("text-to-speech", ["gguf"], None, ("k-Q8_0.gguf", "mmproj-k.gguf")),
    "org/whisper-GGUF": ("automatic-speech-recognition", ["gguf"], None, ("w-Q8_0.gguf",)),
    "org/chat-mlx": ("text-generation", ["mlx"], "qwen3", PLAIN),
    # A task the repository names comes before its config.
    "org/tagged-text-mlx": ("text-generation", ["mlx"], "ti2v", PLAIN),
}
# Ming-3.0-tts and Nemotron 3 Diarization (issue 468, read on 2027-01-01). Chat models share
# Ming's `model_type`, `dense`: only the architecture beside it tells them apart.
MING = {"model_type": "dense", "architectures": ["BailingMMNativeForConditionalGeneration"]}
DENSE = {"model_type": "dense", "architectures": ["DenseForCausalLM"]}
REPOS |= {
    "mlx-community/Ming-3.0-tts-0.5B-8bit": ("text-to-speech", ["mlx", "dense"], MING, PLAIN),
    "inclusionAI/Ming-3.0-tts-0.5B": ("text-to-speech", ["dense"], MING, PLAIN),
    "org/ming-of-no-task-mlx": (None, ["mlx"], MING, PLAIN),
    "org/ming-in-parts-mlx": (
        "text-to-speech", ["mlx"], MING, ("config.json", "model-00001-of-00002.safetensors",
                                          "model-00002-of-00002.safetensors")),
    "mlx-community/Nemotron-3-Diarization-8bit": (
        "voice-activity-detection", ["mlx"], "nemotron_diarization", PLAIN),
    "org/realtime1-mini-thinker-mlx": (
        "automatic-speech-recognition", ["mlx"], "realtime1-mini-thinker", PLAIN),
    "org/dense-chat-mlx": ("text-generation", ["mlx"], DENSE, PLAIN),
    "org/dense-speech-mlx": ("text-to-speech", ["mlx"], DENSE, PLAIN),
    "org/dense-alone-mlx": ("text-to-speech", ["mlx"], "dense", PLAIN),
    "org/ming-with-odd-config-mlx": (
        "text-to-speech", ["mlx"], {"model_type": "dense", "architectures": "x"}, PLAIN),
}
# GGUF speech models (issue 470, read on 2027-01-01), with the architecture the source gives
# for the files. llama.cpp, qwentts.cpp and CrispASR use the same names for other files.
TTS, ASR = "text-to-speech", "automatic-speech-recognition"
GGUF = {
    "cstr/qwen3-tts-1.7b-customvoice-GGUF": (
        "qwen3tts", TTS, ["gguf", "qwen3-tts", "crispasr"],
        ("qwen3-tts-12hz-1.7b-customvoice-q8_0.gguf",)),
    "ggml-org/Qwen3-TTS-12Hz-1.7B-Base-GGUF": (
        "qwen3tts", None, ["gguf"], ("Qwen3-TTS-12Hz-1.7B-Base-Q8_0.gguf",
                                     "mmproj-Qwen3-TTS-12Hz-1.7B-Base-Q8_0.gguf")),
    "Serveurperso/Qwen3-TTS-GGUF": (
        "qwen3-tts", TTS, ["gguf", "qwen3-tts", "cpp"], ("qwen-talker-1.7b-base-Q8_0.gguf",)),
    "Flexan/Qwen-Qwen3-TTS-12Hz-0.6B-Base-GGUF-llama.cpp": (
        "qwen3tts", TTS, ["gguf"], ("Qwen3-TTS-Q8_0.gguf",)),
    # By CrispASR's publisher, without the tag.
    "cstr/parakeet-tdt-0.6b-v3-GGUF": (
        "parakeet", ASR, ["gguf", "parakeet"], ("parakeet-tdt-0.6b-v3-q8_0.gguf",)),
    # By somebody else, with it.
    "dseditor/TEA-ASR-1.1-CrispASR-GGUF": (
        "qwen3asr", ASR, ["gguf", "CrispASR"], ("tea-asr-1.1-q8_0.gguf",)),
    "handy-computer/parakeet-tdt-0.6b-v3-gguf": (
        "parakeet", ASR, ["gguf"], ("parakeet-tdt-0.6b-v3-Q8_0.gguf",)),
    # The codec alone, a family CrispASR 0.8.61 does not load, and files that name none.
    "cstr/qwen3-tts-tokenizer-12hz-GGUF": (
        "qwen3tts_tokenizer", "audio-to-audio", ["gguf", "crispasr"],
        ("qwen3-tts-tokenizer-12hz-q8_0.gguf",)),
    "cstr/pokka-GGUF": ("pokka", TTS, ["gguf", "crispasr"], ("pokka-q8_0.gguf",)),
    "org/unread-GGUF": (None, TTS, ["gguf", "crispasr"], ("m-q8_0.gguf",)),
    # Typed by its base model only.
    "org/crispasr-of-no-task-GGUF": (
        "canary_qwen", None, ["gguf", "crispasr"], ("canary-qwen-q8_0.gguf",)),
    "org/projector-and-tag-GGUF": (
        "qwen3tts", TTS, ["gguf", "crispasr"], ("m-Q8_0.gguf", "mmproj-m.gguf")),
}
REPOS |= {repo: (task, tags, None, files) for repo, (_, task, tags, files) in GGUF.items()}
SERVE = ["mlx-serve"]
CRISP = ["crispasr"]
BOTH = ["omlx", "mlx-serve"]


BASES = {"org/ming-of-no-task-mlx": "inclusionAI/Ming-3.0-tts-0.5B",
         "org/crispasr-of-no-task-GGUF": "org/whisper-GGUF"}


class Api:
    """Stands in for HfApi, one commit per repository. Counts the reads, and those of a base
    model."""

    def __init__(self):
        self.reads = self.bases = 0

    def list_models(self, **kw):
        return []

    def model_info(self, repo, revision=None, files_metadata=False, expand=None, timeout=None):
        self.reads += 1
        self.bases += bool(expand)
        task, tags, config, files = REPOS[repo]
        return SimpleNamespace(
            id=repo, sha="b" * 40, tags=tags, pipeline_tag=task,
            config=config if isinstance(config, dict) else {"model_type": config},
            gguf={"architecture": GGUF[repo][0]} if repo in GGUF else None,
            card_data=SimpleNamespace(to_dict=lambda: {
                "base_model": BASES.get(repo, "org/chat-mlx")}),
            siblings=[SimpleNamespace(rfilename=f, size=10, blob_id=None,
                                      lfs=SimpleNamespace(sha256="a" * 64)) for f in files])


def _source() -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = Api()
    return src


@pytest.mark.parametrize(("repo", "kind", "engines"), [
    ("mlx-community/Qwen3-TTS-8bit", "speech", ["omlx", "mlx-serve"]),
    ("mlx-community/Kokoro-82M-bf16", "speech", ["omlx"]),
    ("mlx-community/parakeet-tdt-0.6b-v3", "transcription", ["omlx"]),
    ("org/unnamed-tts-mlx", "speech", []),
    ("mlx-community/chatterbox-mlx", "speech", ["omlx"]),
    ("org/orpheus-mlx", "speech", []),
    ("mlx-community/silero-vad", "audio", []),
    ("ddalcu/YuE2-3B-MLX-Serve-8bit", "audio", SERVE),
    ("org/yue2-without-its-vae-mlx", "audio", []),
    ("gradium/phonon", "speech", SERVE),
    ("Qwen/Qwen3-TTS", "speech", []),
    ("ggml-org/Kokoro-GGUF", "speech", ["llama-cpp"]),
    ("org/whisper-GGUF", "transcription", []),
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", "video", SERVE),
    ("dgrauet/ltx-2.3-mlx-q4", "video", SERVE),
    ("notapalindrome/ltx23-mlx-av-q4", "video", SERVE),
    ("ddalcu/MiniMax-H3-FL2VA-MLX-Serve-8bit", "video", SERVE),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", "video", []),
    ("dgrauet/CogVideoX-Fun-V1.5-5b-InP-mlx-q4", "video", []),
    ("ddalcu/MiniMax-H3-Image-MLX-Serve-8bit", "image", SERVE),
    ("org/ltx-without-its-connector-mlx", "video", []),
    ("org/ltx-builds-mlx", "video", SERVE),
    ("org/chat-mlx", "text", []),
    ("org/tagged-text-mlx", "text", []),
    ("mlx-community/Ming-3.0-tts-0.5B-8bit", "speech", BOTH),
    ("inclusionAI/Ming-3.0-tts-0.5B", "speech", SERVE),
    ("org/ming-in-parts-mlx", "speech", ["omlx"]),     # mlx-serve waits for model.safetensors
    ("mlx-community/Nemotron-3-Diarization-8bit", "audio", SERVE),
    ("org/realtime1-mini-thinker-mlx", "transcription", ["omlx"]),
    ("org/dense-chat-mlx", "text", []),
    ("org/dense-speech-mlx", "speech", []),
    ("org/dense-alone-mlx", "speech", []),
    ("org/ming-with-odd-config-mlx", "speech", []),
    ("cstr/qwen3-tts-1.7b-customvoice-GGUF", "speech", CRISP),
    ("ggml-org/Qwen3-TTS-12Hz-1.7B-Base-GGUF", "speech", ["llama-cpp"]),
    ("Serveurperso/Qwen3-TTS-GGUF", "speech", []),
    ("Flexan/Qwen-Qwen3-TTS-12Hz-0.6B-Base-GGUF-llama.cpp", "speech", []),
    ("cstr/parakeet-tdt-0.6b-v3-GGUF", "transcription", CRISP),
    ("dseditor/TEA-ASR-1.1-CrispASR-GGUF", "transcription", CRISP),
    ("handy-computer/parakeet-tdt-0.6b-v3-gguf", "transcription", []),
    ("cstr/qwen3-tts-tokenizer-12hz-GGUF", "audio", []),
    ("cstr/pokka-GGUF", "speech", []),
    ("org/unread-GGUF", "speech", []),
    ("org/projector-and-tag-GGUF", "speech", ["llama-cpp"]),
])
def test_a_repository_gives_the_type_and_the_engine(repo, kind, engines):
    source = _source()
    detail = source.repo_detail(repo)
    assert source.api.reads == 1      # the config comes with the files, in one request
    assert detail.summary.model_type == kind
    assert [v.engines for v in detail.variants] == [engines]


def test_a_type_by_the_base_model_still_knows_the_architecture():
    source = _source()
    detail = read_model(source, "org/ming-of-no-task-mlx", None, 96)
    assert detail.summary.model_type == "speech"
    assert [v.engines for v in detail.variants] == [BOTH]
    assert (source.api.reads, source.api.bases) == (2, 1)     # the base's task, nothing else


def test_a_gguf_type_by_the_base_model_still_knows_crispasr():
    detail = read_model(_source(), "org/crispasr-of-no-task-GGUF", None, 96)
    assert detail.summary.model_type == "transcription"
    assert [v.engines for v in detail.variants] == [CRISP]


@pytest.mark.parametrize("config", [None, {}, [], {"model_type": None}, {"model_type": 7},
                                    {"model_type": "qwen3"}])
def test_any_other_config_gives_no_type(config):
    assert type_by_config(config_type(config)) == "unknown"


# ------------------------------------------------------------------ the registry entry
def _entry(alias: str = "m") -> tuple[str | None, list[str]]:
    with new_session() as session:
        art = session.scalars(select(Artifact).where(
            Artifact.alias == alias, Artifact.superseded_by_id.is_(None))).one()
        return art.model_type, list(art.engines)


def _states(client, alias: str = "m") -> dict[str, str]:
    row = next(a for a in client.get("/api/catalog/artifacts").json() if a["alias"] == alias)
    return {s["type"]: s["state"] for s in row["engine_support"] if s["state"] != "unknown"}


@pytest.mark.parametrize(("repo", "stored", "states"), [
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", ("video", SERVE), {"mlx-serve": "compatible"}),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", ("video", []), {}),
    ("org/chat-mlx", ("text", ["omlx"]), {"omlx": "compatible"}),
])
def test_a_download_names_the_engine_and_never_omlx_for_a_video_model(env, repo, stored, states):  # noqa: F811
    client, _, _, _ = env
    client.app.state.hf = _source()
    r = client.post("/api/downloads", json={"repo": repo, "variant": "default", "alias": "m"})
    assert r.status_code == 201, r.text
    assert _entry() == stored and _states(client) == states
    assert client.app.state.hf.api.bases == 0     # the config or the task settled the type


def _old(repo: str, engines=("omlx",), notes=registry.ADDED, **fields) -> None:
    """An entry with a copy on the serving tier, as one from before the hint."""
    made = _add("m", on=("ssd",))
    _files(made, *REPOS[repo][3])
    with new_session() as session:
        art = session.get(Artifact, made)
        art.repo, art.engines, art.notes = repo, list(engines), notes
        [variant] = _source().repo_detail(repo).variants
        art.quantization = variant.quantization
        for name, value in fields.items():
            setattr(art, name, value)
        session.commit()


def _check(client) -> None:
    client.app.state.hf = _source()
    r = client.post("/api/catalog/updates/check")
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("notes", [registry.ADDED, registry.FOUND, f"{registry.ASKED}an agent."])
@pytest.mark.parametrize(("repo", "kind", "engines"), [
    ("ddalcu/LTX-2.5-MLX-Serve-8bit", "video", SERVE),
    ("ddalcu/MiniMax-H3-Image-MLX-Serve-8bit", "image", SERVE),
    ("Anes1032/Wan2.2-TI2V-5B-mlx-q8", "video", []),
    ("org/chat-mlx", "text", ["omlx"]),
    ("mlx-community/chatterbox-mlx", "speech", ["omlx"]),
    ("mlx-community/silero-vad", "audio", []),
    ("mlx-community/Ming-3.0-tts-0.5B-8bit", "speech", BOTH),
    ("org/ming-of-no-task-mlx", "speech", BOTH),
    ("mlx-community/Nemotron-3-Diarization-8bit", "audio", SERVE),
    ("org/dense-speech-mlx", "speech", []),
])
def test_the_update_check_corrects_an_entry_that_has_the_old_default(
        env, notes, repo, kind, engines):  # noqa: F811
    client, _, _, sc = env
    _old(repo, notes=notes)
    assert _inventory(sc)["m"]["engines"] == ["omlx"]
    _check(client)
    assert _entry() == (kind, engines)
    assert _inventory(sc)["m"]["engines"] == engines
    _check(client)      # and stays so
    assert _entry() == (kind, engines)


@pytest.mark.parametrize(("repo", "fields", "engines"), [
    ("mlx-community/Ming-3.0-tts-0.5B-8bit", {}, BOTH),
    ("inclusionAI/Ming-3.0-tts-0.5B", {"format": "safetensors"}, SERVE),
    ("mlx-community/Nemotron-3-Diarization-8bit", {}, SERVE),
    ("mlx-community/silero-vad", {}, []),
    # A registry import's, and the user's word.
    ("mlx-community/Ming-3.0-tts-0.5B-8bit", {"notes": None}, []),
    ("mlx-community/Ming-3.0-tts-0.5B-8bit", {"compatible_engines": ["omlx"]}, []),
])
def test_the_update_check_names_an_engine_that_was_not_known_before(
        env, repo, fields, engines):  # noqa: F811
    """1.0.0rc7 had cleared the default of these entries, as no engine was known for them."""
    client, _, _, _ = env
    _old(repo, engines=(), **fields)
    _check(client)
    assert _entry()[1] == engines


@pytest.mark.parametrize(("repo", "engines"), [
    ("ggml-org/Kokoro-GGUF", ["llama-cpp"]), ("org/whisper-GGUF", [])])
def test_a_gguf_model_for_sound_keeps_llama_server_only_with_a_projector(
        env, repo, engines):  # noqa: F811
    client, _, _, _ = env
    _old(repo, engines=("llama-cpp",), format="gguf")
    _check(client)
    assert _entry()[1] == engines
    assert _states(client) == ({"llama-server": "compatible"} if engines else {})
    with new_session() as session:   # the user's word stands
        art = session.scalars(select(Artifact)).one()
        art.engines, art.compatible_engines = ["llama-cpp"], ["llama-server"]
        session.commit()
    _check(client)
    assert _entry()[1] == ["llama-cpp"]


@pytest.mark.parametrize("before", [("llama-cpp",), ()])     # the old default, or cleared
@pytest.mark.parametrize(("repo", "fields", "engines"), [
    ("cstr/qwen3-tts-1.7b-customvoice-GGUF", {}, CRISP),
    ("ggml-org/Qwen3-TTS-12Hz-1.7B-Base-GGUF", {}, ["llama-cpp"]),
    ("Serveurperso/Qwen3-TTS-GGUF", {}, []),
    # A registry import's, and the user's word.
    ("cstr/qwen3-tts-1.7b-customvoice-GGUF", {"notes": None}, None),
    ("cstr/qwen3-tts-1.7b-customvoice-GGUF", {"compatible_engines": ["llama-server"]}, None),
    ("cstr/qwen3-tts-1.7b-customvoice-GGUF", {"incompatible_engines": ["crispasr"]}, None),
])
def test_the_update_check_names_crispasr(env, before, repo, fields, engines):  # noqa: F811
    client, _, _, _ = env
    _old(repo, engines=before, format="gguf", **fields)
    _check(client)
    assert _entry()[1] == (list(before) if engines is None else engines)
    if engines == CRISP:
        assert _states(client) == {"crispasr": "compatible"}


@pytest.mark.parametrize("kept", [
    {"notes": "from the provisioning repo"}, {"notes": None},     # a registry import's
    {"engines": ("omlx", "basalt")}, {"engines": ("splash",)},
    {"compatible_engines": ["omlx"]}, {"incompatible_engines": ["splash"]},
])
def test_the_check_keeps_engines_that_someone_chose(env, kept):  # noqa: F811
    client, _, _, _ = env
    _old("ddalcu/LTX-2.5-MLX-Serve-8bit", **kept)
    _check(client)
    assert _entry() == ("video", list(kept.get("engines", ("omlx",))))


@pytest.mark.parametrize(("format_", "kind", "states"), [
    ("mlx", "video", {}), ("mlx", "image", {}), ("mlx", "text", {"omlx": "compatible"}),
    ("mlx", None, {"omlx": "compatible"}), ("gguf", "video", {"llama-server": "compatible"}),
    ("mlx", "speech", {}), ("mlx", "audio", {}), ("gguf", "transcription", {}),
])
def test_an_entry_that_names_no_engine_has_a_default_only_where_it_runs(
        env, format_, kind, states):  # noqa: F811
    client, _, _, _ = env
    _files(_add("m"), "m.gguf" if format_ == "gguf" else "model.safetensors", format=format_)
    with new_session() as session:
        session.scalars(select(Artifact)).one().model_type = kind
        session.commit()
    assert _states(client) == states


# ------------------------------------------------------------------ folders
PARTS = ("transformer/config.json", "transformer/model.safetensors", "vae/config.json",
         "vae/model.safetensors")


@pytest.mark.parametrize(("fields", "offered"), [
    ({"engines": ["mlx-serve"]}, True),
    ({"engines": ["omlx"]}, False),
    ({"engines": ["omlx", "mlx-serve"]}, False),     # it may go to oMLX
    ({"engines": ["omlx"], "incompatible_engines": ["omlx"],
      "compatible_engines": ["mlx-serve"]}, True),   # the user's word
    ({"engines": []}, False),
])
def test_a_model_for_mlx_serve_is_offered_where_omlx_would_not_find_it(
        env, fields, offered):  # noqa: F811
    client, _, _, sc = env
    made = _add("m", on=("ssd",))
    _files(made, *PARTS)
    with new_session() as session:
        art = session.get(Artifact, made)
        for name, value in fields.items():
            setattr(art, name, value)
        session.commit()
    found = _inventory(sc)
    assert ("m" in found) is offered
    if offered:
        assert found["m"]["files"]["model"].endswith("hf/org/m")
        assert _shown(client)["m"] is None

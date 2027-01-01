"""Which engine types a source repository says its files are for (docs/host-agent.md,
"Engine support"). Pure functions; no network.

Basalt, the Swift and MLX engine for Apple silicon (goodmai/basalt): the source tag `basalt`
alone does not name it, since an unrelated CUDA engine has the same name and tag, so a second
tag has to say MLX or Apple silicon. And mlx-serve (ddalcu/mlx-serve) for MLX models that make
images, which the format's default, oMLX, does not run (issue 372), and for the video models in
the layouts it reads (issue 436): not for every MLX video model. A model for sound names only
the engines that document or detect its family (issue 455).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from modelharbor.sources.model_type import SOUND, ModelType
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
    none. oMLX makes no pictures and no videos, so such a model's engines are then unknown. A
    model for sound has none in any format: an engine runs the families it knows, and those are
    named (`_sound`)."""
    return kind not in SOUND and (format_ == "gguf" or kind not in _MEDIA)


# Ming-3.0-tts: chat models have its `model_type` too, so the architecture beside it in the
# `config.json` is part of the name it has in the tables below (issue 468). oMLX goes by the
# same two; mlx-serve by two parts of the config the source's metadata leaves out.
_MING = "dense:bailingmmnativeforconditionalgeneration"

# The MLX models for sound oMLX detects, by the `model_type` in their `config.json`: the
# speech-to-text, text-to-speech and sound-to-sound models of the mlx-audio commit it is built
# with (a6fd88e, read 2027-01-01), without the names it leaves out because chat models have
# them (`qwen3`, `llama`, `dense`, `mimo`).
_OMLX_SOUND = frozenset((
    _MING,
    "arktts", "audiodit", "bailingmm", "bark", "breeze", "breeze_tts", "canary", "chatterbox",
    "chatterbox_turbo", "cohere_asr", "cohere_asr_v2", "confucius4", "csm", "deepfilternet",
    "dia", "dialogue_sidon", "dramabox", "dramabox_tts", "echo_tts", "fast_dialogue_sidon",
    "fireredasr2", "fish_drama3", "fish_omni", "fish_qwen3_omni", "fluid_speech",
    "fun_asr_nano", "glm", "glmasr", "gradium_phonon_tts", "granite_speech",
    "granite_speech5_ctc", "granite_speech_nar", "granite_speech_plus", "haru", "higgs_audio",
    "higgs_audio_3", "higgs_audio_v3", "higgs_multimodal_qwen3", "indextts", "irodori_tts",
    "kitten", "kitten_tts", "kokoro", "kugelaudio", "lasr_ctc", "lfm3_audio", "lfm_audio",
    "lingv3_tts", "longcat", "longcat_audiodit", "marvis", "maya2", "maya3", "mega_asr",
    "mel_roformer", "melotts", "mimo_audio", "mimo_v2_asr", "ming_v3_asr", "ming_v3_audio",
    "mms", "moonshine", "moshi", "moss_music", "moss_transcribe_diarize", "moss_tts",
    "moss_tts_delay", "moss_tts_local", "moss_tts_nano", "mossformer2_se", "mt_sidon", "nemo",
    "nemo_speechlm", "nemotron_asr", "nemotron_reuse", "nemotron_transcribe",
    "nemotron_voicechat", "omnivoice", "outetts", "parakeet", "parakeet_tdt",
    "parakeet_tdt_five_value", "phonon", "phonon2", "pocket_tts", "qwen2_audio", "qwen3_asr",
    "qwen3_forced_aligner", "qwen3_tts", "realtime1_mini_thinker", "reverb", "rumik_oss",
    "sam_audio", "sensevoice", "sesame", "soprano", "sovereignai_transcribe", "spark",
    "tada", "vibevoice", "vibevoice_asr", "vibevoice_streaming", "voxcpm", "voxcpm1.5", "voxcpm2",
    "voxtral", "voxtral_realtime", "voxtral_tts", "wav2vec", "whisper", "zonos2", "zonos3",
    "zonos3_mini"))
# Those of them it also detects without a `model_type`, by what else is in the config.
_NO_MODEL_TYPE = ("kokoro", "parakeet")
# The models for sound mlx-serve claims (3344931, v27.1.1, read 2027-01-01): the `model_type`,
# and the file beside the config it waits for ("" for none).
_MLX_SERVE_SOUND = {
    "qwen3_tts": "", "kokoro": "", "gradium_phonon_tts": "model.safetensors",
    "supertonic": "model.safetensors", "qwen3_asr": "", "nemo_speechlm": "",
    "nemotron_transcribe": "", "nemotron_diarization": "", _MING: "model.safetensors",
    "acestep": "text_encoder/model.safetensors",
    "yue2": "vae.safetensors", "heartmula": "codec.safetensors",
    "minimax_music3": "vocoder.safetensors",
    "stable_audio3": "t5gemma-b-b-ul2/model.safetensors"}
# Those of them it reads as published: safetensors, not converted to MLX.
_MLX_SERVE_PUBLISHED = ("gradium_phonon_tts", _MING)


def _sound(repo: str, format_: str, tags: set[str], config: str | None,
           architectures: Iterable[str], files: Iterable[str], projector: bool) -> list[str]:
    """The engines that know the family of a model for sound. llama.cpp keeps half of every
    such model it runs in a projector file its own converter makes, so a GGUF model without
    one is for another program (whisper.cpp, audio.cpp). mlx-serve reads some as
    they are published; every other safetensors model has to be converted first."""
    if format_ == "gguf":
        return ["llama-cpp"] if projector else []
    named = (config or "").lower()
    if _MING in (f"{named}:{a.lower()}" for a in architectures):
        named = _MING
    paths = list(files)
    build = build_folder(paths)
    needs = _MLX_SERVE_SOUND.get(named)
    served = needs is not None and (
        not needs or (f"{build}/" if build else "") + needs in paths)
    if format_ != "mlx":
        return [MLX_SERVE] if named in _MLX_SERVE_PUBLISHED and served else []
    if not named:
        words = set(re.split(r"[^a-z0-9]+", repo.rsplit("/", 1)[-1].lower())) | tags
        detected = not words.isdisjoint(_NO_MODEL_TYPE)
    else:
        detected = named.replace("-", "_") in _OMLX_SOUND
    return [*(["omlx"] if detected else []), *([MLX_SERVE] if served else [])]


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
                files: Iterable[str] = (), projector: bool = False,
                architectures: Iterable[str] = ()) -> list[str]:
    """The registry's engine names for a variant of this format in a repository with these
    source tags, for a model of this type. `config` is the `model_type` in its
    `config.json`, `architectures` that config's own list, `files` the variant's paths,
    `projector` whether it has one. Empty: nothing names an engine, so the format's
    default applies where there is one (`has_default`)."""
    said = {t.lower() for t in tags}
    if BASALT not in said or not said & _APPLE:
        if kind in SOUND:
            return _sound(repo, format_, said, config, architectures, files, projector)
        runs = format_ == "mlx" and (kind == "image" or _mlx_serve_video(config, files))
        return [MLX_SERVE] if runs else []
    if format_ == "gguf":   # an ordinary GGUF file, whatever made it
        return ["llama-cpp", BASALT]
    own = any(_OWN.search(text) for text in (repo.rsplit("/", 1)[-1], *said))
    return ["omlx", BASALT] if format_ == "mlx" and not own else [BASALT]

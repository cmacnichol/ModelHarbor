"""Which engine types a source repository says its files are for (docs/host-agent.md,
"Engine support"). Pure functions; no network.

Basalt, the Swift and MLX engine for Apple silicon (goodmai/basalt): the source tag `basalt`
alone does not name it, since an unrelated CUDA engine has the same name and tag, so a second
tag has to say MLX or Apple silicon. And mlx-serve (ddalcu/mlx-serve) for MLX models that make
images, which the format's default, oMLX, does not run (issue 372), and for the video models in
the layouts it reads (issue 436): not for every MLX video model. A model for sound names only
the engines that document or detect its family (issue 455), CrispASR for GGUF among them
(issue 470).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from modelharbor.sources.model_type import SOUND, ModelType
from modelharbor.sources.variants import build_folder

BASALT = "basalt"
MLX_SERVE = "mlx-serve"
CRISPASR = "crispasr"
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
# The GGUF speech and transcription families CrispASR loads, by the `general.architecture` in
# the file, compared as it is written: its own table (0.8.61, src/core/arch_backend_map.h, read
# 2027-01-01) without what neither speaks nor transcribes (language detection, punctuation,
# voice conversion, restoration, an upscaler, translation, music).
_CRISPASR_SOUND = frozenset((
    "ark-asr", "ark-tts", "ark_asr", "arkasr", "arktts", "audio8", "audio8-tts",
    "bananamind-tts", "bananamind_tts", "bark", "bark-tts", "bark_tts", "breeze-tts-2",
    "breeze-tts2", "breeze_tts_2", "canary", "canary-ctc", "canary-qwen", "canary_qwen",
    "chatterbox", "chatterbox_turbo", "cohere", "cohere-transcribe", "cohere-transcribe-v2",
    "confucius4", "confucius4-tts", "confucius4_tts", "cosyvoice3", "cosyvoice3-llm",
    "cosyvoice3-rl", "cosyvoice3-tts", "cosyvoice3-tts-rl", "cosyvoice3_tts", "csm", "csm-tts",
    "csm_tts", "cv3-rl", "data2vec", "data2vec-audio", "data2vec_audio", "dia", "dia-tts",
    "dia_tts", "dolphin", "dots-tts", "dots.tts", "dots_tts", "f5-tts", "f5_tts", "f5tts",
    "fastconformer-ctc", "fastpitch", "fastpitch-tts", "fastpitch_tts", "firereadasr",
    "firered", "firered-asr", "firered_asr", "fireredtts3", "fireredtts3-redae", "fun-asr",
    "fun_asr", "funasr", "gemma4_e2b", "gemma4e2b", "gigaam", "glm-asr", "glm_asr", "glmasr",
    "granite-nle", "granite-speech", "granite_nle", "granite_speech", "granitenle",
    "granitespeech", "haas", "haas-asr", "haas-ja", "haas_asr", "haas_ja", "higgs-audio-v3-stt",
    "higgs-stt", "higgs_stt", "hojo-asr", "hojo_asr", "hubert", "hubert-ctc", "index_echo",
    "indextts", "indextts-1.5", "indextts.gpt", "indextts_1_5", "irodori", "irodori-tts",
    "irodori_tts", "jais-asr", "jais_asr", "kartoffelbox", "kokoro", "kugelaudio",
    "kugelaudio-tts", "kugelaudio_tts", "kyutai-stt", "kyutai_stt", "kyutaistt", "lfm2-audio",
    "melo-tts", "melo_tts", "melotts", "mimo-asr", "mimo_asr", "mini-omni2", "mio-tts",
    "miotts", "moonshine", "moonshine-base", "moonshine-tiny", "moonshine_streaming",
    "moss-audio", "moss-diarize", "moss-transcribe", "moss-transcribe-diarize", "moss-tts",
    "moss-tts-delay", "moss-tts-local", "moss_audio", "moss_diarize", "moss_transcribe",
    "moss_transcribe_diarize", "moss_tts", "moss_tts_local", "nemotron", "nemotron-asr",
    "nemotron-streaming", "omniasr", "omniasr-300m", "omniasr-ctc", "omniasr-llm",
    "omniasr_ctc", "omniasr_llm", "omnivoice", "omnivoice-tts", "omnivoice_tts", "orpheus",
    "oute-tts", "oute_tts", "outetts", "paraformer", "parakeet", "parakeet-ja", "parakeet-tdt",
    "parakeet_ja", "parler-tts", "parler_tts", "parlertts", "piper", "piper-tts", "piper_tts",
    "pocket-tts", "pocket_tts", "pockettts", "qwen3-asr", "qwen3-tts", "qwen3_asr", "qwen3_tts",
    "qwen3asr", "qwen3tts", "sense-voice", "sense_voice", "sensevoice", "sensevoicesmall",
    "speecht5", "speecht5-tts", "speecht5_tts", "stt-fastconformer-ctc",
    "stt_fastconformer_ctc", "styletts2", "styletts2-ljspeech", "supertonic", "supertonic-tts",
    "supertonic_tts", "tada", "tada-1b", "tada-3b-ml", "tada-tts", "tada-tts-1b", "vibevoice",
    "vibevoice-asr", "vibevoice-asr-bitnet", "vibevoice-bitnet", "vibevoice-tts",
    "vibevoice_asr", "vibevoice_bitnet", "vits", "vits2", "voxcpm2", "voxcpm2-tts",
    "voxcpm2_tts", "voxtral", "voxtral-4b", "voxtral-tts", "voxtral4b", "voxtral_4b",
    "voxtral_tts", "wav2vec2", "wav2vec2-ctc", "whisper", "zonos", "zonos-tts", "zonos3",
    "zonos3-mini", "zonos_tts"))
# Other programs write the same names into files built differently (`qwen3tts` is
# llama.cpp's too, `qwen3-tts` that of qwentts.cpp), so the files must also be made for it: the
# repository says so with this source tag, or is by CrispASR's own publisher, who leaves the
# tag out of older ones (issue 470).
_CRISPASR_PUBLISHER = "cstr"


def _sound(repo: str, format_: str, tags: set[str], config: str | None,
           architectures: Iterable[str], files: Iterable[str], projector: bool) -> list[str]:
    """The engines that know the family of a model for sound. llama.cpp keeps half of every
    such model it runs in a projector file its own converter makes, so a GGUF model without
    one is for another program: CrispASR, or one not known here (whisper.cpp, audio.cpp).
    mlx-serve reads some as they are published; every other safetensors model has to be
    converted first."""
    if format_ == "gguf":
        if projector:
            return ["llama-cpp"]
        made_for = CRISPASR in tags or repo.split("/", 1)[0].lower() == _CRISPASR_PUBLISHER
        return [CRISPASR] if made_for and config in _CRISPASR_SOUND else []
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
    `config.json`, for GGUF the architecture in the files' header where the source gives it;
    `architectures` that config's own list, `files` the variant's paths, `projector` whether
    it has one. Empty: nothing names an engine, so the format's default applies where there is
    one (`has_default`)."""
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

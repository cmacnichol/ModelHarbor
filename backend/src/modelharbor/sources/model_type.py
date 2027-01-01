"""The model type: what a model produces, from the task its source gives.

Pure functions; no network. See docs/model-browser.md, "Model type".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

ModelType = Literal["text", "embedding", "reranker", "image", "video", "speech",
                    "transcription", "audio", "other", "unknown"]

# The source tasks of each type, by the Hub's names (`pipeline_tag`).
TASKS: dict[ModelType, tuple[str, ...]] = {
    "text": ("text-generation", "image-text-to-text", "any-to-any", "audio-text-to-text",
             "video-text-to-text", "visual-question-answering", "document-question-answering",
             "image-to-text", "translation", "summarization", "question-answering"),
    "embedding": ("feature-extraction", "sentence-similarity", "image-feature-extraction"),
    "reranker": ("text-ranking",),
    "image": ("text-to-image", "image-to-image", "image-text-to-image",
              "unconditional-image-generation"),
    "video": ("text-to-video", "image-to-video", "image-text-to-video", "video-to-video"),
    "speech": ("text-to-speech",),
    "transcription": ("automatic-speech-recognition",),
    "audio": ("text-to-audio", "audio-to-audio", "audio-classification",
              "voice-activity-detection"),
}
# The types of models for sound (issue 455): text to speech, speech to text, everything else.
SOUND: tuple[ModelType, ...] = ("speech", "transcription", "audio")
# Rerankers are often published under this task, or under an embedding one: a model is a
# reranker when a repository name says so. Any other text classifier is Other.
CLASSIFIER_TASK = "text-classification"
_RERANKER_TASKS = (CLASSIFIER_TASK, *TASKS["embedding"])
_RERANKER_NAME = re.compile(r"rerank|(?<![a-z])re-rank", re.IGNORECASE)
_RERANKER_WORD = "rerank"  # as a search word it finds both spellings (checked 2026-12-23)

# The Hub's other tasks, to know one among a repository's source tags. Two are left out
# there, since models of every kind carry them as a topic: `reinforcement-learning` and
# `robotics`. In the task field any name counts.
_OTHER_TASKS = frozenset((
    CLASSIFIER_TASK, "depth-estimation", "fill-mask", "graph-ml", "image-classification",
    "image-segmentation", "image-to-3d", "keypoint-detection", "mask-generation",
    "multiple-choice", "object-detection", "table-question-answering",
    "tabular-classification", "tabular-regression", "text-to-3d", "time-series-forecasting",
    "token-classification", "video-classification", "visual-document-retrieval",
    "zero-shot-classification", "zero-shot-image-classification",
    "zero-shot-object-detection"))
_TYPE_OF: dict[str, ModelType] = {task: kind for kind, tasks in TASKS.items() for task in tasks}


def find_task(pipeline_tag: str | None, tags: Sequence[str] = ()) -> str | None:
    """The task a repository names: its task field, else a task name among its source tags
    (the first that has a type of its own, else the first of the other tasks), else None."""
    if pipeline_tag:
        return pipeline_tag
    lowered = [t.lower() for t in tags]
    return next((t for t in lowered if t in _TYPE_OF), None) \
        or next((t for t in lowered if t in _OTHER_TASKS), None)


def model_type(task: str | None, *repos: str) -> ModelType:
    """The type for a source task. `repos`: the repository, and its base model's when the
    task is the base's; a name that says reranker decides for a text classifier
    and for the embedding tasks."""
    if not task:
        return "unknown"
    task = task.lower()
    if task in _RERANKER_TASKS and any(
            _RERANKER_NAME.search(r.rsplit("/", 1)[-1]) for r in repos):
        return "reranker"
    return _TYPE_OF.get(task, "other")


# Video models by the `model_type` in their `config.json`, for a repository that names no
# task (issue 436): LTX-Video, MiniMax-H3, Wan 2.2 TI2V and CogVideoX-Fun, as published for
# MLX. MiniMax-H3's image build has a `model_type` of its own.
VIDEO_CONFIGS = frozenset(("audiovideo", "minimax_h3", "ti2v", "cogvideox-fun-inpaint"))


# Models for sound by the `model_type` in their `config.json` or the architecture of their GGUF
# files, for a repository that names no task (issue 455). Without punctuation, since one model
# is written in several ways (`qwen3_tts`, `qwen3-tts`, `qwen3tts`). Only names no chat model
# has: conversions of these models also say `qwen3`, `qwen3vl`, `llama`, `dense` or `mimo`.
SOUND_CONFIGS: dict[ModelType, frozenset[str]] = {
    "speech": frozenset((
        "qwen3tts", "kokoro", "chatterbox", "chatterboxturbo", "vibevoice", "vibevoicestreaming",
        "kugelaudio", "audiodit", "longcataudiodit", "voxcpm", "voxcpm2", "zonos2", "zonos3",
        "zonos3mini", "zonos3small", "pockettts", "tinyvoca", "dia", "drama3", "fishdrama3",
        "fishqwen3omni", "mossttsdelay", "mossttslocal", "mossttsnano", "gradiumphonontts",
        "irodoritts", "csm", "soprano", "arktts", "omnivoice", "melotts", "voxtraltts",
        "lingv3tts", "maya2", "kittentts", "supertonic")),
    "transcription": frozenset((
        "whisper", "parakeet", "parakeettdt", "qwen3asr", "cohereasr", "cohereasrv2",
        "nemotronasr", "nemotrontranscribe", "nemospeechlm", "sensevoice", "funasrnano",
        "granitespeech", "granitespeech5ctc", "granitespeechnar", "voxtralrealtime",
        "mosstranscribediarize", "vibevoiceasr", "canary", "moonshine", "glmasr", "gigaam",
        "sovereignaitranscribe")),
    # sound to sound, music, voice activity
    "audio": frozenset((
        "deepfilternet", "mossformer2se", "samaudio", "lfmaudio", "acestep", "stableaudio3",
        "minimaxmusic3", "yue2", "heartmula", "stemfission", "dialoguesidon", "silerovad",
        "sortformer", "nemotrondiarization")),
}
# The MLX library that runs models for sound, as a repository's library or a source tag.
AUDIO_LIBRARY = "mlx-audio"


def type_by_library(library: str | None, tags: Sequence[str] = ()) -> ModelType:
    """The type of a model made for mlx-audio, else "unknown". For a repository that names no
    task: a task comes first. The source tags carry the `model_type` of its `config.json`,
    which says what kind of sound it is for; "audio" when none is a known one."""
    if AUDIO_LIBRARY not in (library, *tags):
        return "unknown"
    return next((kind for t in tags if (kind := type_by_config(t)) in SOUND), "audio")


def config_type(config: object) -> str | None:
    """The `model_type` a repository's `config.json` names, or None."""
    named = config.get("model_type") if isinstance(config, dict) else None
    return named if isinstance(named, str) and named else None


def config_architectures(config: object) -> list[str]:
    """The `architectures` a repository's `config.json` names."""
    named = config.get("architectures") if isinstance(config, dict) else None
    return [a for a in named if isinstance(a, str)] if isinstance(named, list) else []


def type_by_config(named: str | None) -> ModelType:
    """The type of a model whose `config.json` names this `model_type`, or whose GGUF files
    this architecture: "unknown" for all but the known models for video and sound. For a
    repository that names no task: a task comes first."""
    named = (named or "").lower()
    if named in VIDEO_CONFIGS:
        return "video"
    plain = re.sub(r"[^a-z0-9]", "", named)
    return next((kind for kind, names in SOUND_CONFIGS.items() if plain in names), "unknown")


def search_tasks(kind: ModelType) -> list[tuple[str, str]]:
    """What to ask the source for to find models of this type: each source tag, which is a
    task `model_type` can give it for or the library `type_by_library` knows, with a word to
    add to the search text ("" for none). The tasks that make a reranker only by name are
    searched with that word, or other models would fill the list. Empty for Other and
    Unknown, which no search can find."""
    asks = [(task, "") for task in TASKS.get(kind, ())]
    if kind == "reranker":
        asks += [(task, _RERANKER_WORD) for task in _RERANKER_TASKS]
    if kind in SOUND:
        asks.append((AUDIO_LIBRARY, ""))
    return asks

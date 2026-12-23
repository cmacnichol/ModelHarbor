"""The model type: what a model produces, from the task its source gives.

Pure functions; no network. See docs/model-browser.md, "Model type".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

ModelType = Literal["text", "embedding", "reranker", "image", "video", "audio", "other",
                    "unknown"]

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
    "audio": ("text-to-speech", "text-to-audio", "automatic-speech-recognition",
              "audio-to-audio", "audio-classification", "voice-activity-detection"),
}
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


def search_tasks(kind: ModelType) -> list[tuple[str, str]]:
    """What to ask the source for to find models of this type: each task `model_type` can
    give it for, with a word to add to the search text ("" for none). The tasks that make a
    reranker only by name are searched with that word, or other models would fill the list.
    Empty for Other and Unknown, which no search can find."""
    asks = [(task, "") for task in TASKS.get(kind, ())]
    if kind == "reranker":
        asks += [(task, _RERANKER_WORD) for task in _RERANKER_TASKS]
    return asks

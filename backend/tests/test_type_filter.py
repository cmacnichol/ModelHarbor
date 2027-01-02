"""Filtering a Discover search by model type (issue 287)."""

from types import SimpleNamespace
from typing import get_args

import pytest
from fastapi.testclient import TestClient

from modelharbor.app import create_app
from modelharbor.sources import huggingface
from modelharbor.sources.base import TypeFilter
from modelharbor.sources.huggingface import HuggingFaceSource
from modelharbor.sources.model_type import (
    AUDIO_LIBRARY,
    SOUND,
    TASKS,
    model_type,
    search_tasks,
)

GB = 10**9
TEXT_TASKS = len(TASKS["text"])


class Hub:
    """Stands in for HfApi as the Hub answers a search: a repository must carry every filter
    tag and every search word, best first, at most `limit` of them."""

    def __init__(self, *repos):
        # name, task field, source tags, downloads (the trending score too), size in GB
        self.repos = [SimpleNamespace(
            id=name if "/" in name else f"org/{name}", pipeline_tag=task,
            tags=[*tags, *([task] if task else [])], downloads=downloads, likes=0,
            trending_score=downloads, size=size) for name, task, tags, downloads, size in repos]
        self.calls: list[dict] = []
        self.sized: list[str] = []

    def list_models(self, *, search=None, filter=None, limit, expand, sort=None):  # noqa: A002
        kw = {"search": search, "filter": filter, "limit": limit, "expand": expand,
              "sort": sort}
        self.calls.append({k: v for k, v in kw.items() if v is not None or k == "search"})
        tags = [filter] if isinstance(filter, str) else filter or []
        rows = [m for m in self.repos if set(tags) <= set(m.tags)
                and all(w in m.id.lower() for w in (search or "").lower().split())]
        return iter(sorted(rows, key=lambda m: -m.downloads)[:limit])

    def model_info(self, repo, revision=None, files_metadata=False):
        self.sized.append(repo)
        m = next(m for m in self.repos if m.id == repo)
        return SimpleNamespace(id=repo, sha="a" * 40, tags=m.tags, siblings=[
            SimpleNamespace(rfilename="m-Q4_K_M.gguf", size=m.size * GB, lfs=None)])


def _source(*repos) -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = Hub(*repos)
    return src


def _repos(found) -> list[str]:
    return [m.repo.removeprefix("org/") for m in found]


# ------------------------------------------------------------------ the tasks to ask for
def test_the_filter_offers_every_type_that_has_tasks():
    assert get_args(TypeFilter) == ("any", *TASKS)


def test_a_type_asks_for_every_task_the_badge_gives_it_for():
    tasks = {t for ts in TASKS.values() for t in ts} | {"text-classification", "fill-mask"}
    for kind in TASKS:
        shown = {t for t in tasks
                 if kind in (model_type(t, "org/m"), model_type(t, "org/m-reranker"))}
        # The library that makes a model one for sound without a task is asked for beside them.
        assert {t for t, _ in search_tasks(kind)} == shown | (
            {AUDIO_LIBRARY} if kind in SOUND else set())
    assert search_tasks("other") == search_tasks("unknown") == []


def test_the_requests_of_a_type_are_its_tasks_times_the_formats():
    formats = ["mlx", "gguf", "safetensors"]
    counts = {}
    for kind in TASKS:
        src = _source()
        assert src.search("m", formats, "downloads", 30, None, kind) == []
        counts[kind] = len(src.api.calls)
        assert all(c["limit"] == 100 for c in src.api.calls)  # one page of the Hub's list
    # As docs/model-browser.md, "Filtering by model type", says; 33 is the most.
    assert counts == {"text": 33, "embedding": 9, "reranker": 15, "image": 12, "video": 12,
                      "speech": 6, "transcription": 6, "audio": 15}
    src = _source()
    src.search("m", ["any"], "downloads", 30, None, "image")
    # Sent side by side, so in any order.
    assert sorted(c["filter"] for c in src.api.calls) == [[t] for t in sorted(TASKS["image"])]


# ------------------------------------------------------------------ Any
def test_any_sends_the_requests_a_search_always_sent():
    expand = ["author", "downloads", "likes", "lastModified", "pipeline_tag", "library_name",
              "tags", "gated", "gguf", "siblings"]
    for args in ((), ("any",)):
        src = _source(("a", "text-generation", ["gguf"], 9, 1), ("b", None, ["mlx"], 5, 1))
        found = src.search("", ["mlx", "gguf"], "downloads", 30, None, *args)
        assert _repos(found) == ["a", "b"]  # a model without a task too
        assert src.api.calls == [
            {"search": None, "limit": 30, "expand": expand, "filter": f, "sort": "downloads"}
            for f in ("mlx", "gguf")]
        src.api.calls.clear()
        src.search("q", ["any"], "best", 30, None, *args)
        assert src.api.calls == [{"search": "q", "limit": 30, "expand": expand}]


# ------------------------------------------------------------------ what is listed
def test_the_tasks_and_formats_are_merged_once_each_in_the_sort_order():
    src = _source(("chat", "text-generation", ["gguf"], 50, 1),
                  ("vision", "image-text-to-text", ["mlx", "gguf"], 70, 1),
                  ("both", "text-generation", ["gguf", "translation"], 60, 1),
                  ("rare", "document-question-answering", ["mlx"], 10, 1),
                  ("picture", "text-to-image", ["gguf"], 99, 1),
                  ("plain", None, ["gguf"], 98, 1))
    for sort in ("downloads", "best", "trending"):  # a rare task's best does not come first
        found = src.search("", ["mlx", "gguf"], sort, 30, None, "text")
        assert _repos(found) == ["vision", "both", "chat", "rare"]
        assert {m.model_type for m in found} == {"text"}
    assert len(src.search("", ["mlx", "gguf"], "best", 2, None, "text")) == 2


def test_what_is_listed_follows_the_badge_and_not_the_task_searched():
    src = _source(("embed-GGUF", None, ["gguf", "feature-extraction"], 9, 1),
                  ("chat", "text-generation", ["gguf", "feature-extraction"], 99, 1))
    assert _repos(src.search("", ["gguf"], "downloads", 30, None, "embedding")) == ["embed-GGUF"]
    assert _repos(src.search("", ["gguf"], "downloads", 30, None, "text")) == ["chat"]


def test_an_audio_model_without_a_task_is_found_by_its_library():
    src = _source(("asr-8bit", None, ["mlx", "mlx-audio"], 50, 1),
                  ("tts", "text-to-speech", ["mlx", "mlx-audio"], 60, 1),
                  ("chat", "text-generation", ["mlx", "mlx-audio"], 99, 1),
                  ("whisper", None, ["mlx", "mlx-audio", "whisper"], 40, 1),
                  ("vad", None, ["mlx", "mlx-audio", "silero_vad"], 30, 1),
                  ("plain", None, ["mlx"], 98, 1))
    found = {kind: _repos(src.search("", ["mlx"], "downloads", 30, None, kind)) for kind in SOUND}
    # The config's `model_type` among the source tags says which; without a known one, Audio.
    assert found == {"speech": ["tts"], "transcription": ["whisper"],
                     "audio": ["asr-8bit", "vad"]}


def test_rerankers_are_listed_under_reranker_only():
    src = _source(("ranker", "text-ranking", ["gguf"], 50, 1),
                  ("bge-reranker", "text-classification", ["gguf"], 40, 1),
                  ("jina-Reranker", None, ["gguf", "feature-extraction"], 30, 1),
                  ("sentiment", "text-classification", ["gguf"], 99, 1),
                  ("embed", "feature-extraction", ["gguf"], 98, 1))
    assert _repos(src.search("", ["gguf"], "downloads", 30, None, "reranker")) == [
        "ranker", "bge-reranker", "jina-Reranker"]
    assert _repos(src.search("", ["gguf"], "downloads", 30, None, "embedding")) == ["embed"]


def test_a_reranker_is_found_behind_a_page_of_more_popular_classifiers():
    src = _source(*[(f"sentiment-{i}", "text-classification", ["gguf"], 1000 + i, 1)
                    for i in range(100)],
                  ("bge-reranker", "text-classification", ["gguf"], 1, 1))
    assert _repos(src.search("bge", ["gguf"], "downloads", 30, None, "reranker")) == [
        "bge-reranker"]
    assert {c["search"] for c in src.api.calls} == {"bge", "bge rerank"}


def test_families_are_still_grouped():
    src = _source(("m-4bit", "text-generation", ["mlx"], 9, 1),
                  ("m-8bit", "image-text-to-text", ["mlx"], 7, 1),
                  ("m-6bit", None, ["mlx"], 8, 1))
    [head] = src.search("", ["mlx"], "downloads", 30, None, "text")
    assert head.members == ["org/m-4bit", "org/m-8bit"] and head.downloads == 16


# ------------------------------------------------------------------ with the size limit
def test_the_size_limit_goes_before_the_cut_after_the_merge():
    src = _source(("big", "text-generation", ["gguf"], 99, 60),
                  ("big-vision", "image-text-to-text", ["gguf"], 98, 50),
                  ("small", "translation", ["gguf"], 5, 4),
                  ("small-picture", "text-to-image", ["gguf"], 97, 4))
    found = src.search("", ["gguf"], "downloads", 1, 10, "text")
    assert _repos(found) == ["small"] and found[0].smallest_bytes == 4 * GB
    assert "org/small-picture" not in src.api.sized  # another type's size is never read


def test_the_size_reads_of_a_type_are_bounded(monkeypatch):
    monkeypatch.setattr(huggingface, "MAX_SIZE_READS", 10)
    src = _source(*[(f"big-{i}", TASKS["text"][i % TEXT_TASKS], ["gguf"], 99 - i, 60)
                    for i in range(30)])
    assert src.search("", ["gguf"], "downloads", 30, 10, "text") == []
    assert sorted(src.api.sized) == sorted(f"org/big-{i}" for i in range(10))


# ------------------------------------------------------------------ the API
@pytest.fixture
def client(settings):
    app = create_app(settings)
    app.state.hf = _source(("chat", "text-generation", ["gguf"], 9, 1),
                           ("bge-reranker", "text-classification", ["gguf"], 5, 1))
    return TestClient(app)


def test_the_endpoint_takes_one_type(client):
    def get(**params):
        return client.get("/api/sources/hf/models", params={"format": "gguf", **params})

    assert [m["repo"] for m in get(type="reranker").json()] == ["org/bge-reranker"]
    assert len(get().json()) == len(get(type="any").json()) == 2
    for wrong in ("other", "unknown", "hologram"):  # no search can find these
        assert get(type=wrong).status_code == 422

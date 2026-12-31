"""The model type (issue 284): the mapping from source tasks, and where a search, the model
page and the MCP tools read it."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from huggingface_hub.errors import GatedRepoError
from test_api import _hub_error
from test_mcp_tools import _call

from modelharbor.app import create_app
from modelharbor.config import LLMConfig
from modelharbor.llm.client import LLMClient
from modelharbor.mcp_server import build
from modelharbor.sources.base import (
    ModelDetail,
    ModelSummary,
    SourceRateLimited,
    VariantInfo,
    fill_model_type,
    read_model,
    waits_on_rate_limit,
)
from modelharbor.sources.huggingface import HuggingFaceSource, group_families
from modelharbor.sources.model_type import find_task, model_type

GB = 10**9
TYPES = {
    "text": ["text-generation", "image-text-to-text", "any-to-any", "audio-text-to-text",
             "video-text-to-text", "visual-question-answering", "document-question-answering",
             "image-to-text", "translation", "summarization", "question-answering"],
    "embedding": ["feature-extraction", "sentence-similarity", "image-feature-extraction"],
    "reranker": ["text-ranking"],
    "image": ["text-to-image", "image-to-image", "image-text-to-image",
              "unconditional-image-generation"],
    "video": ["text-to-video", "image-to-video", "image-text-to-video", "video-to-video"],
    "speech": ["text-to-speech"],
    "transcription": ["automatic-speech-recognition"],
    "audio": ["text-to-audio", "audio-to-audio", "audio-classification",
              "voice-activity-detection"],
    "other": ["object-detection", "robotics", "some-future-task"],
}


# ------------------------------------------------------------------ the mapping
@pytest.mark.parametrize(("kind", "task"), [(k, t) for k, ts in TYPES.items() for t in ts])
def test_every_task_has_its_type(kind, task):
    assert model_type(find_task(task), "org/m") == kind


def test_no_task_is_unknown():
    assert find_task(None, ["gguf", "license:mit", "region:us"]) is None
    assert find_task("", []) is None
    assert model_type(None, "org/reranker") == "unknown"


def test_a_text_classifier_is_a_reranker_only_when_a_name_says_so():
    task = "text-classification"
    assert model_type(task, "org/bge-reranker-v2-m3") == "reranker"
    assert model_type(task, "org/Some-ReRank-0.6B") == "reranker"
    assert model_type(task, "org/some-re-rank") == "reranker"
    assert model_type(task, "org/quantized", "up/m-reranker") == "reranker"  # its base's name
    for other in ("org/sentiment", "reranker-lab/sentiment", "org/core-rank-7b"):
        assert model_type(task, other) == "other"
    assert model_type("text-generation", "org/m-reranker") == "text"  # not for every task


@pytest.mark.parametrize("task", TYPES["embedding"])
def test_an_embedding_task_is_a_reranker_when_a_name_says_so(task):
    assert model_type(task, "org/bge-reranker-v2-m3-GGUF") == "reranker"
    assert model_type(task, "org/quantized", "up/m-reranker") == "reranker"  # its base's name
    for other in ("org/bge-m3", "reranker-lab/embed", "org/core-rank-7b"):
        assert model_type(task, other) == "embedding"


def test_a_task_among_the_source_tags_counts_when_the_field_is_empty():
    assert find_task(None, ["gguf", "Feature-Extraction", "region:us"]) == "feature-extraction"
    assert find_task("text-generation", ["feature-extraction"]) == "text-generation"
    # A task with a type of its own comes before any other task, whatever their order.
    assert find_task(None, ["text-classification", "text-ranking"]) == "text-ranking"
    assert find_task(None, ["gguf", "object-detection"]) == "object-detection"
    # Topics that models of every kind carry say nothing about the type.
    assert find_task(None, ["reinforcement-learning", "robotics"]) is None


# ------------------------------------------------------------------ the source
class Hub:
    """Stands in for HfApi: repositories as (task, tags, base model), counting requests."""

    def __init__(self, **repos):
        self.repos = {f"org/{k}" if "/" not in k else k: v for k, v in repos.items()}
        self.lists = 0
        self.read: list[str] = []
        self.base_reads: list[dict] = []
        self.error: Exception | None = None

    def _info(self, repo):
        task, tags, base = self.repos[repo]
        return SimpleNamespace(
            id=repo, sha="a" * 40, tags=tags, pipeline_tag=task, downloads=1,
            card_data=SimpleNamespace(to_dict=lambda: {"base_model": base} if base else {}),
            siblings=[SimpleNamespace(rfilename="m-Q4_K_M.gguf", size=GB, lfs=None)])

    def list_models(self, **kw):
        self.lists += 1
        return [] if "author" in kw else [self._info(r) for r in self.repos
                                          if r.startswith("org/")]

    def model_info(self, repo, revision=None, files_metadata=False, expand=None, timeout=None):
        self.read.append(repo)
        if expand:
            self.base_reads.append({"repo": repo, "expand": expand, "timeout": timeout,
                                    "waits": waits_on_rate_limit()})
            if self.error:
                raise self.error
        return self._info(repo)


def _source(**repos) -> HuggingFaceSource:
    src = HuggingFaceSource()
    src.api = Hub(**repos)
    return src


def _page(src, repo="org/m-GGUF", revision=None) -> str:
    return fill_model_type(src, src.detail(repo, revision, 96)).summary.model_type


def test_a_search_reads_the_type_without_another_request():
    src = _source(**{"chat": ("image-text-to-text", ["gguf"], None),
                     "embed-GGUF": (None, ["gguf", "feature-extraction"], None),
                     "bge-reranker": ("text-classification", ["gguf"], None),
                     "m-reranker-GGUF": (None, ["gguf", "feature-extraction"], None),
                     "plain-GGUF": (None, ["gguf"], "up/m"),
                     "up/m": ("text-generation", [], None)})
    found = {m.repo: m.model_type for m in src.search("m", ["gguf", "mlx"], "best", 30)}
    assert found == {"org/chat": "text", "org/embed-GGUF": "embedding",
                     "org/bge-reranker": "reranker", "org/m-reranker-GGUF": "reranker",
                     "org/plain-GGUF": "unknown"}
    assert src.api.lists == 2 and src.api.read == []  # one search per format, as before


def test_a_family_shows_the_type_of_its_best_ranked_member_that_has_one():
    def rows(*types):
        return [ModelSummary(repo=f"org/m-{i}bit", model_type=t) for i, t in enumerate(types, 4)]

    [head] = group_families(rows("unknown", "embedding", "text"))
    assert head.repo == "org/m-4bit" and head.model_type == "embedding"
    [head] = group_families(rows("other", "text"))
    assert head.model_type == "other"
    [head] = group_families(rows("unknown", "unknown"))
    assert head.model_type == "unknown"


def test_the_page_reads_the_base_models_task_when_the_repository_has_none():
    src = _source(**{"m-GGUF": (None, ["gguf"], ["up/m", "up/second"]),
                     "up/m": ("text-to-image", [], None)})
    assert _page(src) == "image"
    [read] = src.api.base_reads   # another author's base, one light request
    assert read["repo"] == "up/m" and read["expand"] == ["pipeline_tag", "tags"]
    assert read["timeout"] and not read["waits"]
    assert _page(src, revision="b" * 40) == "image"  # a pinned page too


def test_the_base_models_source_tags_and_name_count():
    src = _source(**{"m-GGUF": (None, ["gguf"], "up/m"),
                     "up/m": (None, ["sentence-similarity"], None)})
    assert _page(src) == "embedding"
    src = _source(**{"m-GGUF": (None, ["gguf"], "up/bge-reranker"),
                     "up/bge-reranker": ("text-classification", [], None)})
    assert _page(src) == "reranker"
    src = _source(**{"m-GGUF": (None, ["gguf"], "up/m"), "up/m": (None, [], "up/older")})
    assert _page(src) == "unknown" and len(src.api.base_reads) == 1  # followed one step


def test_the_base_model_is_not_read_when_it_is_not_needed():
    src = _source(**{"m-GGUF": ("text-generation", ["gguf"], "up/m")})
    assert _page(src) == "text"
    src = _source(**{"m-GGUF": ("some-future-task", ["gguf"], "up/m")})
    assert _page(src) == "other" and src.api.base_reads == []
    for base in (None, "org/m-GGUF"):  # none named, or itself
        src = _source(**{"m-GGUF": (None, ["gguf"], base)})
        assert _page(src) == "unknown" and src.api.base_reads == []


def test_other_readers_of_a_repository_never_read_its_base():
    """The update check, matching and downloads read `repo_detail` and `detail`."""
    src = _source(**{"m-GGUF": (None, ["gguf"], "up/m"), "up/m": ("text-to-image", [], None)})
    assert src.repo_detail("org/m-GGUF").summary.model_type == "unknown"
    assert src.api.read == ["org/m-GGUF"]
    src.detail("org/m-GGUF", "b" * 40, 96)
    assert src.api.base_reads == []


# ------------------------------------------------------------------ the API and MCP
@pytest.fixture
def hub_client(settings):
    app = create_app(settings)
    app.state.hf = _source(**{"m-GGUF": (None, ["gguf"], "up/m"),
                              "up/m": ("text-to-speech", [], None)})
    app.state.hf.card = lambda repo, revision=None: "# m"
    return TestClient(app), app.state.hf.api


def test_the_page_endpoint_returns_the_base_models_type_and_the_raw_task(hub_client):
    client, _ = hub_client
    summary = client.get("/api/sources/hf/models/org/m-GGUF").json()["summary"]
    assert summary["model_type"] == "speech" and summary["pipeline_tag"] is None


@pytest.mark.parametrize("error", [
    SourceRateLimited("the source answered 429", 60),
    _hub_error(GatedRepoError, 403),
    httpx.ConnectError("no route"),
    ValueError("not JSON"),
])
def test_a_base_that_cannot_be_read_leaves_the_page_and_an_unknown_type(hub_client, error):
    client, hub = hub_client
    hub.error = error
    r = client.get("/api/sources/hf/models/org/m-GGUF")
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["model_type"] == "unknown" and r.json()["variants"]
    assert len(hub.base_reads) == 1


def test_the_mcp_tools_return_the_type(hub_client):
    client, _ = hub_client
    [found] = _call(build(client), "search_models", query="m")
    assert found["model_type"] == "unknown"
    assert _call(build(client), "get_source_model", repo="org/m-GGUF")["model_type"] == "speech"


# ------------------------------------------------------------------ no fit for video (issue 437)
def _verdicts(page: dict) -> set:
    return {x["fit"] for v in page["variants"] for x in (v, *v["tables"], *v["projectors"])}


@pytest.mark.parametrize("budget", [0.001, 96, 4096])
@pytest.mark.parametrize("task", ["text-to-video", None])  # its own, or only its base model's
def test_a_video_model_has_no_fit_on_the_page_in_mcp_or_for_the_assistant(settings, task, budget):
    app = create_app(settings)
    app.state.hf = _source(**{"m-GGUF": (task, ["gguf"], "up/m"),
                              "up/m": ("text-to-video", [], None)})
    app.state.hf.card = lambda repo, revision=None: "# m"
    asked: list[httpx.Request] = []

    def reply(request):
        asked.append(request)
        return httpx.Response(200, json={"choices": [
            {"message": {"content": '{"variant": "", "reason": "r"}'}}]})

    app.state.llm = LLMClient(LLMConfig(), None, httpx.MockTransport(reply))
    client = TestClient(app)
    assert client.put("/api/settings/hardware", json={
        "memory_gb": 4096, "memory_budget_gb": budget}).status_code == 200

    page = client.get("/api/sources/hf/models/org/m-GGUF").json()
    assert page["summary"]["model_type"] == "video"
    assert page["variants"] and _verdicts(page) == {None} and page["best_fit"] is None
    model = _call(build(client), "get_source_model", repo="org/m-GGUF")
    assert _verdicts(model) == {None} and model["best_fit"] is None
    client.post("/api/assistant/recommend", json={"repo": "org/m-GGUF"})
    prompt = json.loads(asked[0].content)["messages"][1]["content"]
    assert '"fit"' not in prompt and "need is not known" in prompt


@pytest.mark.parametrize("task", ["text-to-image", "text-generation", None])
def test_every_other_type_keeps_its_fit(settings, task):
    app = create_app(settings)
    app.state.hf = _source(**{"m-GGUF": (task, ["gguf"], None)})
    page = TestClient(app).get("/api/sources/hf/models/org/m-GGUF").json()
    assert _verdicts(page) == {"fits"} and page["best_fit"] == page["variants"][0]["id"]


def test_a_video_models_tables_and_projectors_have_no_fit():
    sized = {"size": 1, "total_bytes": 9, "fit": "fits"}
    variant = VariantInfo(
        key="Q4", format="gguf", quantization="Q4", total_bytes=9, fit="fits", files=[],
        dependencies=[], include=[], tables=[{"path": "t.gguf", **sized}],
        projectors=[{"path": "a.gguf", **sized}, {"path": "b.gguf", **sized}],
        projector="a.gguf")
    detail = ModelDetail(summary=ModelSummary(repo="org/m", model_type="video"), revision="r",
                         license=None, variants=[variant], best_fit="org/m#Q4")
    source = SimpleNamespace(detail=lambda *a: detail)
    page = read_model(source, "org/m", None, 96)
    assert _verdicts(page.model_dump()) == {None} and page.best_fit is None
    chosen = page.variants[0].with_projector("b.gguf")
    assert chosen.fit is None and chosen.with_table("t.gguf").fit is None

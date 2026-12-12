import json

import httpx
import pytest

from modelharbor.config import LLMConfig
from modelharbor.llm import tasks
from modelharbor.llm.client import LLMClient, LLMUnavailable, parse_json_object
from modelharbor.sources.base import ModelDetail, ModelSummary, VariantInfo


def client_replying(content: str, seen: list | None = None) -> LLMClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return LLMClient(LLMConfig(base_url="http://gw/v1"), "k", httpx.MockTransport(handler))


def test_parse_json_tolerates_fences_and_think():
    assert parse_json_object('<think>hmm {"x":0}</think>```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        parse_json_object("no json here")


def test_key_goes_in_header_not_url():
    seen: list[httpx.Request] = []
    client_replying('{"query":"qwen"}', seen).chat("s", "u")
    assert seen[0].headers["authorization"] == "Bearer k"
    assert "k" not in str(seen[0].url).split("//", 1)[1]
    assert json.loads(seen[0].content)["model"] == "automation-fast"


def test_parse_search_validates_enums():
    llm = client_replying('{"query":"qwen coder","formats":["exe","mlx","MLX","gguf"],'
                          '"sort":"downloads","max_gb":40}')
    assert tasks.parse_search(llm, "x") == {
        "query": "qwen coder", "formats": ["mlx", "gguf"], "sort": "downloads", "max_gb": 40.0}


def test_parse_search_accepts_one_format_and_drops_bad_values():
    llm = client_replying('{"query":"x","format":"gguf","sort":"newest","max_gb":-3}')
    assert tasks.parse_search(llm, "x") == {
        "query": "x", "formats": ["gguf"], "sort": "best", "max_gb": None}
    llm = client_replying('{"query":"x","formats":["any"],"max_gb":"40"}')
    assert tasks.parse_search(llm, "x")["formats"] == []


def test_assistant_search_returns_filters_and_runs_no_search(client):
    seen: list[httpx.Request] = []
    client.app.state.llm = client_replying(
        '{"query":"coder","formats":["mlx"],"sort":"best","max_gb":40}', seen)
    searched: list = []
    client.app.state.hf.search = lambda *a, **k: searched.append(a)
    r = client.post("/api/assistant/search", json={"text": "a coding model under 40 GB"})
    assert r.status_code == 200
    assert r.json() == {"query": "coder", "formats": ["mlx"], "sort": "best", "max_gb": 40.0}
    assert len(seen) == 1 and searched == []


def test_recommend_rejects_unknown_variant():
    detail = ModelDetail(
        summary=ModelSummary(repo="a/b"), revision="r", license=None,
        variants=[VariantInfo(key="Q4_K_M", format="gguf", quantization="Q4_K_M",
                              total_bytes=10, fit="fits", files=[], dependencies=[], include=[])],
    )
    out = tasks.recommend_variant(client_replying('{"variant":"Q9","reason":"r"}'), detail, 128, 96)
    assert out["variant"] is None and out["valid"] is False


def test_disabled_llm_raises():
    llm = LLMClient(LLMConfig(enabled=False), None)
    with pytest.raises(LLMUnavailable):
        llm.chat("s", "u")

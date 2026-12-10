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
    llm = client_replying('{"query":"qwen coder","format":"exe","sort":"downloads","max_gb":40}')
    assert tasks.parse_search(llm, "x") == {
        "query": "qwen coder", "format": "any", "sort": "downloads", "max_gb": 40.0}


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

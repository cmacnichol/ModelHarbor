"""Minimal OpenAI-compatible chat client for the Manifest gateway."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from modelharbor.config import LLMConfig
from modelharbor.llm.provider import KEY_ENV, ProviderTest, TestResult


class LLMUnavailable(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: LLMConfig, api_key: str | None,
                 transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self.key_set = bool(api_key)
        self._api_key = api_key
        self._transport = transport
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.Client(
            base_url=cfg.base_url.rstrip("/"), headers=headers, timeout=cfg.timeout_s,
            transport=transport,
        )

    def with_config(self, cfg: LLMConfig) -> LLMClient:
        """A client for another configuration with the same key (and transport)."""
        return self if cfg == self.cfg else LLMClient(cfg, self._api_key, self._transport)

    def check(self) -> ProviderTest:
        """The Test button: `GET <base_url>/models`, and is the configured name listed?
        No completion is requested, so nothing is spent and no user data is sent."""
        base, model = self.cfg.base_url, self.cfg.model

        def result(kind: TestResult, message: str, models: list[str] | None = None):
            return ProviderTest(ok=kind == "ok", result=kind, message=message,
                                base_url=base, model=model, models=(models or [])[:100])

        try:
            r = self._http.get("/models")
        except httpx.HTTPError as e:   # connection refused, DNS, TLS, timeout
            return result("unreachable", f"{base} could not be reached: "
                          f"{type(e).__name__}: {e}")
        if r.status_code in (401, 403):
            key = (f"{KEY_ENV} is set" if self.key_set else f"{KEY_ENV} is not set")
            return result("unauthorized", f"the provider refused the request "
                          f"(HTTP {r.status_code}); {key}")
        if not r.is_success:
            return result("error", f"the provider answered HTTP {r.status_code} to GET "
                          f"{base}/models")
        try:
            data = r.json()["data"]
            names = [str(m["id"]) for m in data if isinstance(m, dict) and "id" in m]
        except (ValueError, KeyError, TypeError):
            return result("error", "the provider's answer to GET /models is not an "
                          "OpenAI-compatible model list")
        if model not in names:
            return result("model_not_listed", f"the provider does not list {model!r} "
                          f"({len(names)} names listed)", names)
        return result("ok", f"the provider is reachable and lists {model!r}", names)

    def chat(self, system: str, user: str, temperature: float = 0.2,
             max_tokens: int = 800) -> str:
        if not self.cfg.enabled:
            raise LLMUnavailable("LLM calls are disabled in config (llm.enabled)")
        body = {
            "model": self.cfg.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        try:
            r = self._http.post("/chat/completions", json=body)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise LLMUnavailable(f"gateway call failed: {e}") from e
        try:
            content = r.json()["choices"][0]["message"]["content"]
        except (IndexError, KeyError, TypeError) as e:
            raise ValueError("missing message content") from e
        if not isinstance(content, str):
            raise ValueError("message content must be text")
        return content

    def chat_json(self, system: str, user: str, **kw: Any) -> dict:
        text = self.chat(system + "\nReply with one JSON object and nothing else.", user, **kw)
        return parse_json_object(text)


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


def parse_json_object(text: str) -> dict:
    """Extract the first JSON object from a model reply (fences and <think> tolerated)."""
    text = _THINK.sub("", text)
    m = _FENCE.search(text)
    candidate = m.group(1) if m else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in model reply")
    return json.loads(candidate[start : end + 1])

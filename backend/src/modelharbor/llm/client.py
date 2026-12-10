"""Minimal OpenAI-compatible chat client for the Manifest gateway."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from modelharbor.config import LLMConfig


class LLMUnavailable(RuntimeError):
    pass


class LLMClient:
    def __init__(self, cfg: LLMConfig, api_key: str | None,
                 transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.Client(
            base_url=cfg.base_url.rstrip("/"), headers=headers, timeout=cfg.timeout_s,
            transport=transport,
        )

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
        return r.json()["choices"][0]["message"]["content"] or ""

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

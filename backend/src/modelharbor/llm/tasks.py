"""Assistant tasks. Each returns validated, display-only data; none can trigger an action."""

from __future__ import annotations

import json
from typing import Any

from modelharbor.llm.client import LLMClient
from modelharbor.sources.base import ModelDetail

CARD_LIMIT = 12_000

SUMMARIZE = """You summarize Hugging Face model cards for a homelab operator choosing local models.
Fields: "summary" (2-3 sentences), "strengths" (list of short strings), "cautions" (list:
license limits, gating, known issues, required runtimes), "use_cases" (list of short strings).
Use only facts in the card. If the card does not say, leave the list empty."""

RECOMMEND = """You pick one variant of a model for a specific machine.
Fields: "variant" (must be one of the given keys exactly), "reason" (one or two sentences).
Prefer the highest quality variant marked "fits"; avoid "too-large"; mention trade-offs."""

SEARCH = """You turn a plain-language model search into filters for the Hugging Face API.
Fields: "query" (short search text, model family or name words only), "formats" (list of
gguf, mlx, safetensors; empty for any format), "sort" (one of best, downloads, likes,
updated, trending), "max_gb" (largest acceptable download in GB, number or null)."""

EXPLAIN = """You explain a storage-tier proposal to the operator in plain language: what will be
copied or removed, why, and what was blocked. Fields: "explanation" (under 120 words).
Do not recommend approving or rejecting; just explain."""

_FORMATS = ("gguf", "mlx", "safetensors")
_SORTS = {"best", "downloads", "likes", "updated", "trending"}


def summarize_card(llm: LLMClient, repo: str, card: str) -> dict[str, Any]:
    out = llm.chat_json(SUMMARIZE, f"Repository: {repo}\n\n{card[:CARD_LIMIT]}")
    return {
        "summary": str(out.get("summary", "")),
        "strengths": [str(x) for x in out.get("strengths", [])][:8],
        "cautions": [str(x) for x in out.get("cautions", [])][:8],
        "use_cases": [str(x) for x in out.get("use_cases", [])][:8],
    }


def recommend_variant(llm: LLMClient, detail: ModelDetail, memory_gb: float,
                      memory_budget_gb: float) -> dict[str, Any]:
    rows = [
        {"key": v.id, "quantization": v.quantization, "format": v.format,
         "gb": round(v.total_bytes / 1e9, 1), "fit": v.fit}
        for v in detail.variants
    ]
    user = (f"Model: {detail.summary.repo}\nMachine: Apple silicon, {memory_gb:g} GB unified "
            f"memory, about {memory_budget_gb:g} GB usable for weights and KV cache.\n"
            f"Variants: {json.dumps(rows)}")
    out = llm.chat_json(RECOMMEND, user)
    keys = {v.id for v in detail.variants}
    variant = out.get("variant")
    return {
        "variant": variant if variant in keys else None,
        "reason": str(out.get("reason", "")),
        "valid": variant in keys,
    }


def parse_search(llm: LLMClient, text: str) -> dict[str, Any]:
    """Suggested search filters, for the user to edit before any search runs."""
    out = llm.chat_json(SEARCH, text)
    max_gb = out.get("max_gb")
    named = out.get("formats", out.get("format"))
    named = named if isinstance(named, list) else [named]
    return {
        "query": str(out.get("query", "")).strip()[:100],
        "formats": list(dict.fromkeys(f for f in named if f in _FORMATS)),
        "sort": out.get("sort") if out.get("sort") in _SORTS else "best",
        "max_gb": float(max_gb) if isinstance(max_gb, int | float) and max_gb > 0 else None,
    }


def explain_proposal(llm: LLMClient, proposal: dict[str, Any]) -> dict[str, Any]:
    out = llm.chat_json(EXPLAIN, json.dumps(proposal, default=str))
    return {"explanation": str(out.get("explanation", ""))}

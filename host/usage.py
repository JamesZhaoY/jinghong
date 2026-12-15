"""Token-usage normalization shared by the LLM gateway and the orchestrator.

Kept in its own module so it can be unit-tested without importing the orchestrator (which
pulls in httpx and the whole agent stack).
"""

from __future__ import annotations

from typing import Any


def normalize_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """Map a provider's usage object onto one shape across all four protocols.

    OpenAI Chat / Responses report prompt_tokens/completion_tokens; Anthropic reports
    input_tokens/output_tokens (with cache reads split out); Gemini nests it under
    usageMetadata as promptTokenCount/candidatesTokenCount. Unrecognized fields are ignored
    so a provider adding new keys can never break accounting, and a missing object returns
    zeros rather than raising.
    """
    src = usage or {}
    if not isinstance(src, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}

    def _pick(*names: str) -> int:
        for n in names:
            v = src.get(n)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return int(v)
        return 0

    prompt = _pick("prompt_tokens", "input_tokens", "promptTokenCount", "inputTokenCount")
    completion = _pick("completion_tokens", "output_tokens", "candidatesTokenCount", "outputTokenCount")
    cached = _pick(
        "cache_read_input_tokens",
        "cached_tokens",
        "cacheReadInputTokenCount",
        "cachedContentTokenCount",
    )
    # Anthropic Messages API reports `input_tokens` EXCLUDING cache read/creation tokens,
    # whereas OpenAI Chat/Responses & Gemini include cached tokens inside `prompt_tokens`/
    # `input_tokens`/`promptTokenCount`. Only add Anthropic-exclusive cache keys so OpenAI
    # Responses (`input_tokens` + `cached_tokens`) is never double-counted.
    if (
        "input_tokens" in src
        and "prompt_tokens" not in src
        and "promptTokenCount" not in src
        and ("cache_read_input_tokens" in src or "cache_creation_input_tokens" in src)
    ):
        prompt = prompt + _pick("cache_read_input_tokens") + _pick("cache_creation_input_tokens")
    total = _pick("total_tokens", "totalTokenCount")
    # Some Gemini responses only report a total; that is better than reporting nothing.
    if not prompt and not completion and total:
        completion = total
    return {"prompt_tokens": prompt, "completion_tokens": completion, "cached_tokens": cached}


def usage_reported(usage: dict[str, int]) -> bool:
    """Whether a provider actually told us anything worth counting."""
    return bool(usage["prompt_tokens"] or usage["completion_tokens"])

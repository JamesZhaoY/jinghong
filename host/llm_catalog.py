"""Model catalog parsing and token-limit normalization helpers."""

from __future__ import annotations

import math
import re
from typing import Any, NotRequired, TypedDict

DEFAULT_MAX_TOKENS = 8192
MIN_MAX_TOKENS = 1
MAX_MAX_TOKENS = 65536
MAX_CONTEXT_WINDOW_TOKENS = 10_000_000

class ModelCatalogItem(TypedDict):
    id: str
    label: str
    max_output_tokens: NotRequired[int]
    context_window: NotRequired[int]
    reasoning_efforts: NotRequired[list[str]]
    reasoning_effort_supported: NotRequired[bool]


_REASONING_EFFORT_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_MAX_REASONING_EFFORTS = 16
_REASONING_PARAM_NAMES = frozenset(
    {"reasoning_effort", "reasoning", "thinking", "thinking_level", "thinking_budget", "effort"}
)


def normalize_reasoning_effort_token(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    if not _REASONING_EFFORT_TOKEN_RE.fullmatch(val):
        raise ValueError(f"无效的思考强度标识：{raw}")
    return val


def normalize_reasoning_efforts(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw_list:
        if isinstance(item, dict):
            item = item.get("value") or item.get("id") or item.get("effort") or item.get("level")
        if not isinstance(item, str):
            continue
        tok = item.strip().lower()
        if tok and _REASONING_EFFORT_TOKEN_RE.fullmatch(tok) and tok not in out:
            out.append(tok)
        if len(out) >= _MAX_REASONING_EFFORTS:
            break
    return out


def _model_reasoning_efforts(item: dict[str, Any]) -> list[str] | None:
    """Extract provider-advertised thinking/reasoning effort options without inventing hardcoded fallbacks."""
    caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
    reasoning = item.get("reasoning") if isinstance(item.get("reasoning"), dict) else {}
    thinking = item.get("thinking") if isinstance(item.get("thinking"), dict) else {}
    limits = item.get("limits") if isinstance(item.get("limits"), dict) else {}

    cap_re = caps.get("reasoning_effort")
    cap_re_vals = (
        cap_re.get("values") or cap_re.get("options") or cap_re.get("enum") or cap_re.get("supported")
        if isinstance(cap_re, dict)
        else cap_re
    )
    re_eff = reasoning.get("effort")
    re_eff_vals = (
        re_eff.get("values") or re_eff.get("options") or re_eff.get("enum") or re_eff.get("supported")
        if isinstance(re_eff, dict)
        else re_eff
    )
    candidates = (
        item.get("reasoning_efforts"),
        item.get("supported_reasoning_efforts"),
        item.get("reasoning_effort_options"),
        item.get("reasoning_effort_levels"),
        item.get("thinking_levels"),
        item.get("thinkingLevels"),
        item.get("supported_thinking_levels"),
        item.get("thinking_efforts"),
        item.get("effort_levels"),
        item.get("supported_efforts"),
        reasoning.get("efforts"),
        reasoning.get("supported_efforts"),
        reasoning.get("levels"),
        re_eff_vals,
        thinking.get("levels"),
        thinking.get("supported_levels"),
        thinking.get("efforts"),
        caps.get("reasoning_efforts"),
        caps.get("supported_reasoning_efforts"),
        caps.get("thinking_levels"),
        caps.get("effort_levels"),
        cap_re_vals,
        limits.get("reasoning_efforts"),
    )
    for raw in candidates:
        norm = normalize_reasoning_efforts(raw)
        if norm:
            return norm
    return None


def _model_supports_reasoning_effort(item: dict[str, Any]) -> bool:
    """Detect whether a provider advertises reasoning/thinking support without necessarily enumerating levels."""
    if _model_reasoning_efforts(item):
        return True
    supported_params = item.get("supported_parameters")
    if isinstance(supported_params, (list, tuple)):
        for param in supported_params:
            if isinstance(param, str) and param.strip().lower() in _REASONING_PARAM_NAMES:
                return True
    for flag_key in (
        "supports_reasoning",
        "supports_reasoning_effort",
        "reasoning_supported",
        "thinking_supported",
        "thinkingSupported",
        "supportsThinking",
    ):
        if item.get(flag_key) is True:
            return True
    caps = item.get("capabilities")
    if isinstance(caps, dict):
        if caps.get("reasoning") is True or caps.get("thinking") is True:
            return True
        cap_re = caps.get("reasoning_effort")
        if cap_re is True:
            return True
        if isinstance(cap_re, dict) and cap_re.get("supported") is not False and cap_re.get("enabled") is not False:
            if cap_re.get("supported") is True or cap_re.get("enabled") is True or bool(cap_re):
                return True
    reasoning = item.get("reasoning")
    if reasoning is True:
        return True
    if isinstance(reasoning, dict):
        if reasoning.get("supported") is False or reasoning.get("enabled") is False:
            return False
        if reasoning.get("supported") is True or reasoning.get("enabled") is True or bool(reasoning.get("effort")):
            return True
    thinking = item.get("thinking")
    if thinking is True:
        return True
    if isinstance(thinking, dict):
        if thinking.get("supported") is False or thinking.get("enabled") is False:
            return False
        if thinking.get("supported") is True or thinking.get("enabled") is True or bool(thinking.get("budget_tokens")):
            return True
    return False


def _coerce_pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            value = int(float(s)) if "." in s else int(s)
        except ValueError:
            return None
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = int(value)
    if type(value) is int and value > 0:
        return value
    return None


def _model_output_limit(item: dict[str, Any]) -> int | None:
    top_provider = item.get("top_provider")
    limits = item.get("limits")
    upstream_limit = top_provider.get("max_completion_tokens") if isinstance(top_provider, dict) else None
    limits_out = (
        (limits.get("max_output_tokens") or limits.get("output_tokens"))
        if isinstance(limits, dict)
        else None
    )
    for raw in (
        item.get("outputTokenLimit"),
        item.get("output_token_limit"),
        item.get("max_output_tokens"),
        item.get("maxOutputTokens"),
        item.get("max_completion_tokens"),
        upstream_limit,
        limits_out,
        item.get("max_tokens"),
    ):
        val = _coerce_pos_int(raw)
        if val is not None:
            return min(MAX_MAX_TOKENS, val)
    return None


def _model_context_window(item: dict[str, Any]) -> int | None:
    """Extract total/input context window tokens from OpenAI-compat, OpenRouter, LiteLLM, vLLM, Anthropic, or Gemini model metadata."""
    top_provider = item.get("top_provider")
    limits = item.get("limits")
    arch = item.get("architecture")
    tp_ctx = (
        (top_provider.get("context_length") or top_provider.get("context_window"))
        if isinstance(top_provider, dict)
        else None
    )
    lim_ctx = (
        (limits.get("context_window") or limits.get("context_length") or limits.get("max_input_tokens") or limits.get("input_tokens"))
        if isinstance(limits, dict)
        else None
    )
    arch_ctx = (
        (arch.get("context_length") or arch.get("context_window"))
        if isinstance(arch, dict)
        else None
    )
    for raw in (
        item.get("context_window"),
        item.get("context_length"),
        item.get("contextLength"),
        item.get("contextWindow"),
        item.get("max_context_length"),
        item.get("max_input_tokens"),
        item.get("maxInputTokens"),
        item.get("inputTokenLimit"),
        item.get("input_token_limit"),
        item.get("max_model_len"),
        item.get("num_ctx"),
        item.get("n_ctx"),
        tp_ctx,
        lim_ctx,
        arch_ctx,
    ):
        val = _coerce_pos_int(raw)
        if val is not None and val >= 1024:
            return min(MAX_CONTEXT_WINDOW_TOKENS, val)
    return None


def resolve_max_tokens(provider: dict[str, Any], *, fallback: int = DEFAULT_MAX_TOKENS) -> int:
    """Read the provider's output cap, clamping junk and out-of-range values into a sane band."""
    try:
        value = int(provider.get("max_tokens") or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        value = fallback
    return max(MIN_MAX_TOKENS, min(MAX_MAX_TOKENS, value))

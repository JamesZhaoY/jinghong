"""Context window resolution, cost estimation, and per-run budget guards.

Pure Python stdlib module so it can be unit-tested without importing the orchestrator
or the full agent runtime stack.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

__all__ = [
    "DEFAULT_FALLBACK_CONTEXT_WINDOW",
    "MODEL_CONTEXT_WINDOWS",
    "BudgetLimits",
    "resolve_context_window",
    "calibrate_observed_context_window",
    "compute_context_metrics",
    "estimate_cost_usd",
    "normalize_budget_limits",
    "check_budget_exceeded",
]

DEFAULT_FALLBACK_CONTEXT_WINDOW = 128_000

_CONTEXT_WARN_RATIO = 0.75
_CONTEXT_CRITICAL_RATIO = 0.90
_CACHED_INPUT_PRICE_FACTOR = 0.25

_MAX_BUDGET_STEPS = 10_000
_MAX_BUDGET_TOKENS = 100_000_000
_MAX_BUDGET_COST_USD = 10_000.0

# Known context windows, matched case-insensitively as substrings of the provider's model id.
# Order matters: the first match wins, so keep more specific ids above broader families
# (and longer family names above short 2-char prefixes like o1/o3/o4).
MODEL_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gemini-1.5-pro", 2_000_000),
    ("gemini-3", 1_000_000),
    ("gemini-2.5", 1_000_000),
    ("gemini-2", 1_000_000),
    ("gemini", 1_000_000),
    ("claude", 200_000),
    ("gpt-5", 400_000),
    ("gpt-4.1", 1_000_000),
    ("gpt-4o", 128_000),
    ("gpt-4-turbo", 128_000),
    ("gpt-3.5", 16_385),
    ("llama-4", 1_000_000),
    ("deepseek-v4", 1_000_000),
    ("deepseek-r2", 256_000),
    ("deepseek-v3.2", 163_840),
    ("deepseek", 128_000),
    ("minimax-01", 1_000_000),
    ("minimax-text-01", 1_000_000),
    ("minimax-m2", 200_000),
    ("minimax", 128_000),
    ("qwen-long", 1_000_000),
    ("qwen3-coder", 256_000),
    ("qwen3-max", 256_000),
    ("qwen3", 131_072),
    ("qwen", 128_000),
    ("kimi-k2.5", 256_000),
    ("kimi-k2-5", 256_000),
    ("kimi", 128_000),
    ("glm-4-long", 1_000_000),
    ("glm-5", 200_000),
    ("glm", 128_000),
    ("grok-4", 256_000),
    ("grok-3", 131_072),
    ("o1", 200_000),
    ("o3", 200_000),
    ("o4", 200_000),
)


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num <= 0:
        return 0
    return int(num)


def _clamp_int(value: Any, *, maximum: int) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        if value <= 0:
            return 0
        return min(value, maximum)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num <= 0:
        return 0
    if num >= maximum:
        return maximum
    return int(num)


def _clamp_float(value: Any, *, maximum: float) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num <= 0.0:
        return 0.0
    return min(num, maximum)


def _parse_nonneg_price(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _format_usd(amount: float) -> str:
    raw = f"{amount:.6f}".rstrip("0")
    int_part, _, frac_part = raw.partition(".")
    if len(frac_part) < 2:
        frac_part = frac_part.ljust(2, "0")
    return f"${int_part}.{frac_part}"


_SHORT_FAMILY_RES: dict[str, re.Pattern[str]] = {
    prefix: re.compile(rf"(?:^|[/:\-_.\s]){re.escape(prefix)}(?:$|[/:\-_.\s])")
    for prefix in ("o1", "o3", "o4")
}

# Explicit context tags inside model IDs such as `qwen2.5-1m`, `moonshot-v1-128k`, `doubao-pro-256k`, `model:200k`.
# Only small `m` values (1..10M) are treated as context windows so parameter counts like `135m`/`500m` never match.
_EXPLICIT_M_TAG_RE = re.compile(r"(?:^|[/:\-_.\s])([1-9]|10)m(?:$|[/:\-_.\s])")
_EXPLICIT_K_TAG_RE = re.compile(r"(?:^|[/:\-_.\s])(\d{1,4})k(?:$|[/:\-_.\s])")
_OBSERVED_WINDOW_TIERS: tuple[int, ...] = (
    160_000,
    200_000,
    256_000,
    400_000,
    512_000,
    1_000_000,
    2_000_000,
    4_000_000,
    10_000_000,
)


def _extract_model_window_tag(mid: str) -> int:
    m_match = _EXPLICIT_M_TAG_RE.search(mid)
    if m_match:
        return int(m_match.group(1)) * 1_000_000
    k_match = _EXPLICIT_K_TAG_RE.search(mid)
    if k_match:
        val_k = int(k_match.group(1))
        if 4 <= val_k <= 4096:
            return val_k * 1_000
    return 0


def resolve_context_window(model: str, explicit_window: int = 0) -> tuple[int, bool]:
    """Resolve a model's context window size in tokens.

    Returns ``(window_tokens, estimated)`` where ``estimated`` is ``False`` when
    ``explicit_window > 0``, the model id carries an explicit window suffix (e.g. ``-256k``/``-1m``),
    or the model id matches ``MODEL_CONTEXT_WINDOWS``, and ``(DEFAULT_FALLBACK_CONTEXT_WINDOW, True)``
    when unmatched or empty.
    """
    explicit = _safe_nonneg_int(explicit_window)
    if explicit > 0:
        return explicit, False
    mid = model.strip().lower() if isinstance(model, str) else ""
    if mid:
        tagged = _extract_model_window_tag(mid)
        if tagged > 0:
            return tagged, False
        for needle, window in MODEL_CONTEXT_WINDOWS:
            pattern = _SHORT_FAMILY_RES.get(needle)
            if pattern is not None:
                if pattern.search(mid):
                    return window, False
            elif needle in mid:
                return window, False
    return DEFAULT_FALLBACK_CONTEXT_WINDOW, True


def calibrate_observed_context_window(
    observed_prompt_tokens: int,
    current_window: int,
    *,
    explicit_window: int = 0,
    current_estimated: bool = False,
) -> tuple[int, bool]:
    """Promote an auto-resolved context window when real upstream prompt tokens exceed it.

    Explicit operator-configured windows (`explicit_window > 0`) are never overridden.
    """
    explicit = _safe_nonneg_int(explicit_window)
    if explicit > 0:
        return explicit, False
    win = max(1, _safe_nonneg_int(current_window) or DEFAULT_FALLBACK_CONTEXT_WINDOW)
    obs = _safe_nonneg_int(observed_prompt_tokens)
    if obs <= win:
        return win, current_estimated
    target = int(obs * 1.15)
    for tier in _OBSERVED_WINDOW_TIERS:
        if tier >= target:
            return tier, True
    return min(10_000_000, max(target, obs)), True


def compute_context_metrics(
    last_turn_prompt_tokens: int,
    *,
    model: str = "",
    explicit_window: int = 0,
    observed_max_prompt_tokens: int = 0,
) -> dict[str, Any]:
    """Compute context occupancy ratio, percentage, and warning level for the latest turn."""
    tokens = _safe_nonneg_int(last_turn_prompt_tokens)
    window, estimated = resolve_context_window(model, explicit_window=explicit_window)
    peak_obs = max(tokens, _safe_nonneg_int(observed_max_prompt_tokens))
    window, estimated = calibrate_observed_context_window(
        peak_obs,
        window,
        explicit_window=explicit_window,
        current_estimated=estimated,
    )
    raw_ratio = tokens / window
    context_ratio = round(raw_ratio, 4)
    context_pct = round(raw_ratio * 100.0, 1)
    if raw_ratio >= _CONTEXT_CRITICAL_RATIO:
        warning_level = "critical"
    elif raw_ratio >= _CONTEXT_WARN_RATIO:
        warning_level = "warn"
    else:
        warning_level = "normal"
    return {
        "last_turn_prompt_tokens": tokens,
        "context_window": window,
        "context_window_estimated": estimated,
        "context_ratio": context_ratio,
        "context_pct": context_pct,
        "warning_level": warning_level,
    }


def estimate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    *,
    cached_tokens: int = 0,
    input_price_per_1m: float = 0.0,
    output_price_per_1m: float = 0.0,
) -> float | None:
    """Estimate USD spend from token counts and per-1M-token pricing.

    Returns ``None`` when pricing is unset (both <= 0) or invalid (negative/non-finite).
    Cached prompt tokens are clamped to ``[0, prompt_tokens]`` and billed at 25% of
    ``input_price_per_1m``.
    """
    in_price = _parse_nonneg_price(input_price_per_1m)
    out_price = _parse_nonneg_price(output_price_per_1m)
    if in_price is None or out_price is None:
        return None
    if in_price <= 0.0 and out_price <= 0.0:
        return None

    prompt = _safe_nonneg_int(prompt_tokens)
    completion = _safe_nonneg_int(completion_tokens)
    cached = min(_safe_nonneg_int(cached_tokens), prompt)
    uncached_prompt = prompt - cached

    cost = (
        (uncached_prompt * in_price)
        + (cached * in_price * _CACHED_INPUT_PRICE_FACTOR)
        + (completion * out_price)
    ) / 1_000_000.0
    return round(cost, 6)


@dataclass(frozen=True)
class BudgetLimits:
    """Normalized per-run budget caps (0 disables a cap)."""

    max_steps: int = 0
    max_tokens: int = 0
    max_cost_usd: float = 0.0


def normalize_budget_limits(
    max_steps: Any = 0,
    max_tokens: Any = 0,
    max_cost_usd: Any = 0.0,
) -> BudgetLimits:
    """Validate and clamp per-run budget caps into safe bounds."""
    return BudgetLimits(
        max_steps=_clamp_int(max_steps, maximum=_MAX_BUDGET_STEPS),
        max_tokens=_clamp_int(max_tokens, maximum=_MAX_BUDGET_TOKENS),
        max_cost_usd=_clamp_float(max_cost_usd, maximum=_MAX_BUDGET_COST_USD),
    )


def check_budget_exceeded(
    *,
    step_idx: int,
    prompt_tokens: int,
    completion_tokens: int,
    limits: BudgetLimits,
    estimated_cost_usd: float | None = None,
) -> dict[str, Any] | None:
    """Evaluate configured budget limits in priority order: steps, tokens, cost.

    Returns a dict containing ``reason``, ``limit``, ``actual``, and a clear Chinese
    ``message`` when a cap is reached, or ``None`` when execution remains within budget.
    """
    step = _safe_nonneg_int(step_idx)
    if limits.max_steps > 0 and step >= limits.max_steps:
        return {
            "reason": "max_steps",
            "limit": limits.max_steps,
            "actual": step,
            "message": (
                f"已达到本轮步数上限（{step}/{limits.max_steps} 步），任务已暂停。"
                "如需扩展预算并继续执行，请发送「继续」。"
            ),
        }

    total_tokens = _safe_nonneg_int(prompt_tokens) + _safe_nonneg_int(completion_tokens)
    if limits.max_tokens > 0 and total_tokens >= limits.max_tokens:
        return {
            "reason": "max_tokens",
            "limit": limits.max_tokens,
            "actual": total_tokens,
            "message": (
                f"已达到本轮 Token 上限（{total_tokens:,}/{limits.max_tokens:,} tokens），任务已暂停。"
                "如需扩展预算并继续执行，请发送「继续」。"
            ),
        }

    if limits.max_cost_usd > 0 and estimated_cost_usd is not None and not isinstance(estimated_cost_usd, bool):
        try:
            cost = float(estimated_cost_usd)
        except (TypeError, ValueError, OverflowError):
            cost = float("nan")
        if math.isfinite(cost) and cost >= limits.max_cost_usd:
            return {
                "reason": "max_cost_usd",
                "limit": limits.max_cost_usd,
                "actual": cost,
                "message": (
                    f"已达到本轮预估费用上限（{_format_usd(cost)}/{_format_usd(limits.max_cost_usd)}），"
                    "任务已暂停。如需扩展预算并继续执行，请发送「继续」。"
                ),
            }

    return None

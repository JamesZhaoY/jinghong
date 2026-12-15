"""Unit tests for host.budget context metrics, cost estimation, and budget limits."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import math
import pytest

from host.budget import (
    BudgetLimits,
    DEFAULT_FALLBACK_CONTEXT_WINDOW,
    MODEL_CONTEXT_WINDOWS,
    check_budget_exceeded,
    compute_context_metrics,
    estimate_cost_usd,
    normalize_budget_limits,
    resolve_context_window,
)


def test_model_context_windows_contains_expected_models_and_specificity_order() -> None:
    keys = [needle for needle, _ in MODEL_CONTEXT_WINDOWS]
    mapping = dict(MODEL_CONTEXT_WINDOWS)

    expected = {
        "gemini-1.5-pro": 2_000_000,
        "gemini-2.5": 1_000_000,
        "gemini-2": 1_000_000,
        "gemini": 1_000_000,
        "claude": 200_000,
        "gpt-5": 400_000,
        "gpt-4.1": 1_000_000,
        "gpt-4o": 128_000,
        "gpt-4-turbo": 128_000,
        "gpt-3.5": 16_385,
        "o1": 200_000,
        "o3": 200_000,
        "o4": 200_000,
        "qwen": 128_000,
        "deepseek": 128_000,
        "glm": 128_000,
        "kimi": 128_000,
        "minimax": 128_000,
        "llama-4": 1_000_000,
    }
    for needle, window in expected.items():
        assert mapping[needle] == window

    # More specific Gemini entries must precede broader Gemini families.
    assert keys.index("gemini-1.5-pro") < keys.index("gemini")
    assert keys.index("gemini-2.5") < keys.index("gemini-2") < keys.index("gemini")
    # Longer named families should precede short 2-char prefixes like o1/o3/o4.
    assert keys.index("deepseek") < keys.index("o1")
    assert keys.index("minimax") < keys.index("o1")


@pytest.mark.parametrize(
    ("model", "expected_window"),
    [
        ("gemini-1.5-pro-002", 2_000_000),
        ("google/gemini-2.5-pro", 1_000_000),
        ("gemini-2.0-flash", 1_000_000),
        ("gemini-pro", 1_000_000),
        ("  Claude-3.7-Sonnet  ", 200_000),
        ("openai/gpt-5-mini", 400_000),
        ("gpt-4.1-mini", 1_000_000),
        ("gpt-4o-2024-11-20", 128_000),
        ("gpt-4-turbo-preview", 128_000),
        ("gpt-3.5-turbo", 16_385),
        ("o1-preview", 200_000),
        ("o3-mini", 200_000),
        ("o4-mini", 200_000),
        ("qwen-max", 128_000),
        ("deepseek-chat", 128_000),
        ("deepseek-pro1", 128_000),
        ("glm-4-plus", 128_000),
        ("kimi-k2", 128_000),
        ("MiniMax-M1", 128_000),
        ("meta-llama/Llama-4-Maverick-17B", 1_000_000),
    ],
)
def test_resolve_context_window_known_models(model: str, expected_window: int) -> None:
    window, estimated = resolve_context_window(model)
    assert window == expected_window
    assert estimated is False


def test_resolve_context_window_short_prefix_does_not_collide_with_substrings() -> None:
    assert resolve_context_window("mistral-nemo12b") == (DEFAULT_FALLBACK_CONTEXT_WINDOW, True)
    assert resolve_context_window("my-model-v3o3-beta") == (DEFAULT_FALLBACK_CONTEXT_WINDOW, True)
    assert resolve_context_window("openai/o3-mini") == (200_000, False)
    assert resolve_context_window("o1") == (200_000, False)


def test_resolve_context_window_explicit_and_fallback() -> None:
    # Explicit window overrides both known and unknown models.
    assert resolve_context_window("gpt-4o", explicit_window=64_000) == (64_000, False)
    assert resolve_context_window("custom/local-model", explicit_window=32_768) == (32_768, False)

    # Non-positive or boolean explicit_window is ignored.
    assert resolve_context_window("claude-sonnet", explicit_window=0) == (200_000, False)
    assert resolve_context_window("claude-sonnet", explicit_window=-500) == (200_000, False)
    assert resolve_context_window("claude-sonnet", explicit_window=True) == (200_000, False)  # type: ignore[arg-type]

    # Unknown or empty model falls back with estimated=True.
    assert resolve_context_window("custom/unlisted-llm") == (DEFAULT_FALLBACK_CONTEXT_WINDOW, True)
    assert resolve_context_window("") == (DEFAULT_FALLBACK_CONTEXT_WINDOW, True)
    assert resolve_context_window("   ") == (DEFAULT_FALLBACK_CONTEXT_WINDOW, True)


def test_compute_context_metrics_thresholds_and_rounding() -> None:
    # 0.749 -> normal
    below_warn = compute_context_metrics(74_900, explicit_window=100_000)
    assert below_warn == {
        "last_turn_prompt_tokens": 74_900,
        "context_window": 100_000,
        "context_window_estimated": False,
        "context_ratio": 0.749,
        "context_pct": 74.9,
        "warning_level": "normal",
    }

    # Exact 0.75 -> warn
    at_warn = compute_context_metrics(75_000, explicit_window=100_000)
    assert at_warn["context_ratio"] == 0.75
    assert at_warn["context_pct"] == 75.0
    assert at_warn["warning_level"] == "warn"

    # Just below critical (0.8999) -> warn
    below_crit = compute_context_metrics(89_990, explicit_window=100_000)
    assert below_crit["context_ratio"] == 0.8999
    assert below_crit["context_pct"] == 90.0
    assert below_crit["warning_level"] == "warn"

    # Exact 0.90 -> critical
    at_crit = compute_context_metrics(90_000, explicit_window=100_000)
    assert at_crit["context_ratio"] == 0.9
    assert at_crit["context_pct"] == 90.0
    assert at_crit["warning_level"] == "critical"

    # Over 100% -> critical with pct > 100 and 4-decimal ratio rounding
    over = compute_context_metrics(112_346, explicit_window=100_000)
    assert over["context_ratio"] == 1.1235
    assert over["context_pct"] == 112.3
    assert over["warning_level"] == "critical"


def test_compute_context_metrics_clamps_negative_and_marks_estimated() -> None:
    res = compute_context_metrics(-500, model="unknown-local")
    assert res["last_turn_prompt_tokens"] == 0
    assert res["context_window"] == DEFAULT_FALLBACK_CONTEXT_WINDOW
    assert res["context_window_estimated"] is True
    assert res["context_ratio"] == 0.0
    assert res["context_pct"] == 0.0
    assert res["warning_level"] == "normal"


def test_estimate_cost_usd_basic_and_cache_discount() -> None:
    # Uncached prompt + completion
    assert estimate_cost_usd(
        1_000_000,
        500_000,
        input_price_per_1m=3.0,
        output_price_per_1m=15.0,
    ) == 10.5

    # Cached tokens billed at 25% of input price:
    # 600k * $4/1M = $2.40, 400k * ($4 * 0.25)/1M = $0.40, 250k * $12/1M = $3.00 -> $5.80
    assert estimate_cost_usd(
        1_000_000,
        250_000,
        cached_tokens=400_000,
        input_price_per_1m=4.0,
        output_price_per_1m=12.0,
    ) == 5.8

    # Cached tokens clamped to prompt_tokens
    assert estimate_cost_usd(
        100_000,
        0,
        cached_tokens=500_000,
        input_price_per_1m=4.0,
        output_price_per_1m=0.0,
    ) == 0.1

    # Negative cached tokens clamped to 0
    assert estimate_cost_usd(
        100_000,
        0,
        cached_tokens=-50_000,
        input_price_per_1m=4.0,
        output_price_per_1m=0.0,
    ) == 0.4

    # Only output price configured
    assert estimate_cost_usd(
        500_000,
        200_000,
        input_price_per_1m=0.0,
        output_price_per_1m=10.0,
    ) == 2.0

    # Rounding to 6 decimal places
    assert estimate_cost_usd(
        123,
        456,
        input_price_per_1m=2.5,
        output_price_per_1m=10.0,
    ) == round((123 * 2.5 + 456 * 10.0) / 1_000_000.0, 6)

    # Zero tokens with valid positive pricing returns 0.0 (not None)
    assert estimate_cost_usd(0, 0, input_price_per_1m=3.0, output_price_per_1m=15.0) == 0.0


@pytest.mark.parametrize(
    ("in_price", "out_price"),
    [
        (0.0, 0.0),
        (-1.0, 0.0),
        (0.0, -2.5),
        (-1.0, 5.0),
        (5.0, -1.0),
        (math.nan, 5.0),
        (3.0, math.nan),
        (math.inf, 5.0),
        (3.0, -math.inf),
    ],
)
def test_estimate_cost_usd_invalid_or_unset_prices_return_none(in_price: float, out_price: float) -> None:
    assert (
        estimate_cost_usd(
            100_000,
            50_000,
            input_price_per_1m=in_price,
            output_price_per_1m=out_price,
        )
        is None
    )


def test_budget_limits_frozen_and_normalize_budget_limits() -> None:
    default = BudgetLimits()
    assert default == BudgetLimits(max_steps=0, max_tokens=0, max_cost_usd=0.0)
    with pytest.raises(FrozenInstanceError):
        default.max_steps = 5  # type: ignore[misc]

    # Normal values & numeric strings
    assert normalize_budget_limits(20, 500_000, 1.25) == BudgetLimits(20, 500_000, 1.25)
    assert normalize_budget_limits("15", "250000", "0.75") == BudgetLimits(15, 250_000, 0.75)

    # Negatives, invalid types, booleans, and non-finite values clamp to 0
    assert normalize_budget_limits(-5, -100, -0.5) == BudgetLimits(0, 0, 0.0)
    assert normalize_budget_limits("bad", None, "") == BudgetLimits(0, 0, 0.0)
    assert normalize_budget_limits(True, False, True) == BudgetLimits(0, 0, 0.0)
    assert normalize_budget_limits(math.nan, math.inf, -math.inf) == BudgetLimits(0, 0, 0.0)
    assert normalize_budget_limits(math.inf, math.nan, math.nan) == BudgetLimits(0, 0, 0.0)

    # Hard upper caps
    assert normalize_budget_limits(99_999, 999_999_999, 50_000.0) == BudgetLimits(
        max_steps=10_000,
        max_tokens=100_000_000,
        max_cost_usd=10_000.0,
    )
    assert normalize_budget_limits(10**400, 10**400, 1e300) == BudgetLimits(
        max_steps=10_000,
        max_tokens=100_000_000,
        max_cost_usd=10_000.0,
    )


def test_check_budget_exceeded_within_limits_returns_none() -> None:
    limits = BudgetLimits(max_steps=10, max_tokens=100_000, max_cost_usd=2.0)
    assert (
        check_budget_exceeded(
            step_idx=9,
            prompt_tokens=60_000,
            completion_tokens=39_999,
            limits=limits,
            estimated_cost_usd=1.9999,
        )
        is None
    )
    # Disabled limits (all 0) never trigger.
    assert (
        check_budget_exceeded(
            step_idx=999,
            prompt_tokens=10_000_000,
            completion_tokens=10_000_000,
            limits=BudgetLimits(),
            estimated_cost_usd=500.0,
        )
        is None
    )
    # Cost cap skipped when estimated_cost_usd is None or non-finite.
    cost_only = BudgetLimits(max_cost_usd=0.5)
    assert (
        check_budget_exceeded(
            step_idx=1,
            prompt_tokens=1000,
            completion_tokens=500,
            limits=cost_only,
            estimated_cost_usd=None,
        )
        is None
    )
    assert (
        check_budget_exceeded(
            step_idx=1,
            prompt_tokens=1000,
            completion_tokens=500,
            limits=cost_only,
            estimated_cost_usd=math.nan,
        )
        is None
    )


def test_check_budget_exceeded_all_three_reasons_and_priority() -> None:
    # 1. max_steps
    res_steps = check_budget_exceeded(
        step_idx=10,
        prompt_tokens=1000,
        completion_tokens=500,
        limits=BudgetLimits(max_steps=10, max_tokens=500_000, max_cost_usd=10.0),
        estimated_cost_usd=0.1,
    )
    assert res_steps is not None
    assert res_steps["reason"] == "max_steps"
    assert res_steps["limit"] == 10
    assert res_steps["actual"] == 10
    assert "继续" in res_steps["message"]

    # 2. max_tokens (steps still under cap)
    res_tokens = check_budget_exceeded(
        step_idx=3,
        prompt_tokens=80_000,
        completion_tokens=20_000,
        limits=BudgetLimits(max_steps=10, max_tokens=100_000, max_cost_usd=10.0),
        estimated_cost_usd=0.5,
    )
    assert res_tokens is not None
    assert res_tokens["reason"] == "max_tokens"
    assert res_tokens["limit"] == 100_000
    assert res_tokens["actual"] == 100_000
    assert "继续" in res_tokens["message"]

    # 3. max_cost_usd (steps and tokens under cap)
    res_cost = check_budget_exceeded(
        step_idx=2,
        prompt_tokens=10_000,
        completion_tokens=5_000,
        limits=BudgetLimits(max_steps=10, max_tokens=100_000, max_cost_usd=0.5),
        estimated_cost_usd=0.5123,
    )
    assert res_cost is not None
    assert res_cost["reason"] == "max_cost_usd"
    assert res_cost["limit"] == 0.5
    assert res_cost["actual"] == 0.5123
    assert "$0.5123" in res_cost["message"]
    assert "$0.50" in res_cost["message"]
    assert "继续" in res_cost["message"]

    # Priority order: max_steps beats max_tokens beats max_cost_usd
    all_hit = check_budget_exceeded(
        step_idx=10,
        prompt_tokens=100_000,
        completion_tokens=100_000,
        limits=BudgetLimits(max_steps=10, max_tokens=100_000, max_cost_usd=0.5),
        estimated_cost_usd=5.0,
    )
    assert all_hit is not None and all_hit["reason"] == "max_steps"

    tokens_and_cost_hit = check_budget_exceeded(
        step_idx=5,
        prompt_tokens=100_000,
        completion_tokens=100_000,
        limits=BudgetLimits(max_steps=10, max_tokens=100_000, max_cost_usd=0.5),
        estimated_cost_usd=5.0,
    )
    assert tokens_and_cost_hit is not None and tokens_and_cost_hit["reason"] == "max_tokens"

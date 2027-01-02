"""Unit and API tests for LLM fallback routing, role routing, pricing, and usage analytics."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from host.llm_key_pool import LLMHTTPError
from host.llm_routing import (
    DEFAULT_MODEL_PRICING,
    NonRetryableStreamError,
    VALID_ROLES,
    ensure_llm_analytics_schema,
    estimate_cost_usd,
    execute_with_fallback,
    get_routing_config,
    get_usage_summary,
    get_usage_timeseries,
    is_failover_eligible_error,
    list_custom_pricing,
    list_default_pricing,
    record_llm_usage,
    resolve_model_pricing,
    resolve_route_candidates,
    save_routing_config,
    upsert_custom_pricing,
)
from host.routes.llm_analytics import build_llm_analytics_router
from host.state_db import HostStateStore


def _make_store(tmp_path: Path) -> HostStateStore:
    store = HostStateStore(data_dir=tmp_path / "data")
    with store._lock, store._connect() as conn:
        ensure_llm_analytics_schema(conn)
    return store


def _seed_providers(store: HostStateStore) -> dict[str, dict[str, Any]]:
    p1 = store.upsert_provider(
        name="Primary OpenAI",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        models=["gpt-4o", "gpt-4o-mini"],
        api_key="sk-secret-primary-key-123456",
        is_default=True,
    )
    p2 = store.upsert_provider(
        name="Backup Anthropic",
        protocol="anthropic_messages",
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4",
        models=["claude-sonnet-4", "claude-haiku"],
        api_key="sk-ant-secret-key-987654",
    )
    p3 = store.upsert_provider(
        name="Backup Gemini",
        protocol="gemini_native",
        base_url="https://generativelanguage.googleapis.com",
        model="gemini-2.5-flash",
        models=["gemini-2.5-flash", "gemini-2.5-pro"],
        api_key="AIza-secret-gemini-key-555555",
    )
    p4 = store.upsert_provider(
        name="Backup DeepSeek",
        protocol="openai_chat",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        models=["deepseek-chat", "deepseek-reasoner"],
        api_key="sk-ds-secret-key-444444",
    )
    judge = store.upsert_provider(
        name="TypeSafe Judge",
        protocol="typesafe_systemone",
        base_url="https://api.typesafe.dev",
        model="jev-latest",
        api_key="ts-secret-judge-key-777777",
        is_judge=True,
    )
    return {"p1": p1, "p2": p2, "p3": p3, "p4": p4, "judge": judge}


def test_ensure_llm_analytics_schema_is_idempotent(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        with store._lock, store._connect() as conn:
            # Second call must be a clean no-op.
            ensure_llm_analytics_schema(conn)
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            indexes = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
        assert {"llm_usage_events", "llm_model_pricing", "llm_routing_config"}.issubset(tables)
        assert {
            "idx_llm_usage_events_ts",
            "idx_llm_usage_events_model_ts",
            "idx_llm_usage_events_site_ts",
            "idx_llm_usage_events_run_ts",
        }.issubset(indexes)
    finally:
        store.reset_connections()


def test_routing_config_crud_validation_and_audit(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        default_cfg = get_routing_config(store)
        assert default_cfg == {
            "fallback_enabled": False,
            "max_fallbacks": 2,
            "fallback_chain": [],
            "role_routes": {"compact": None, "subagent": None, "summary": None},
        }
        assert VALID_ROLES == ("primary", "compact", "subagent", "summary")

        saved = save_routing_config(
            store,
            {
                "fallback_enabled": True,
                "max_fallbacks": 3,
                "fallback_chain": [
                    {"provider_id": "p2", "model": "claude-sonnet-4", "label": "Primary backup"},
                    {"provider_id": "p2", "model": "claude-sonnet-4", "label": "Duplicate ignored"},
                    {"provider_id": "p3", "model": "gemini-2.5-flash"},
                ],
                "role_routes": {
                    "compact": {"provider_id": "p3", "model": "gemini-2.5-flash"},
                    "subagent": None,
                    "summary": {"provider_id": "p1", "model": "gpt-4o-mini"},
                },
            },
        )
        assert saved["fallback_enabled"] is True
        assert saved["max_fallbacks"] == 3
        assert len(saved["fallback_chain"]) == 2
        assert saved["fallback_chain"][0] == {
            "provider_id": "p2",
            "model": "claude-sonnet-4",
            "label": "Primary backup",
        }
        assert saved["fallback_chain"][1] == {"provider_id": "p3", "model": "gemini-2.5-flash"}
        assert saved["role_routes"]["compact"] == {"provider_id": "p3", "model": "gemini-2.5-flash"}
        assert saved["role_routes"]["subagent"] is None
        assert saved["role_routes"]["summary"] == {"provider_id": "p1", "model": "gpt-4o-mini"}
        assert get_routing_config(store) == saved

        with store._lock, store._connect() as conn:
            audit = conn.execute(
                "SELECT category, action, detail_json FROM audit_logs WHERE category = 'llm_routing' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert audit is not None
        assert audit["action"] == "update"

        # Validation failures.
        with pytest.raises(ValueError, match="max_fallbacks"):
            save_routing_config(store, {"max_fallbacks": 0})
        with pytest.raises(ValueError, match="max_fallbacks"):
            save_routing_config(store, {"max_fallbacks": 6})
        with pytest.raises(ValueError, match="max_fallbacks"):
            save_routing_config(store, {"max_fallbacks": True})
        with pytest.raises(ValueError, match="at most 8"):
            save_routing_config(
                store,
                {
                    "fallback_chain": [
                        {"provider_id": f"p{i}", "model": f"m{i}"} for i in range(9)
                    ]
                },
            )
        with pytest.raises(ValueError, match="non-empty"):
            save_routing_config(store, {"fallback_chain": [{"provider_id": "", "model": "gpt-4o"}]})
        with pytest.raises(ValueError, match="non-empty"):
            save_routing_config(store, {"fallback_chain": [{"provider_id": "p1", "model": "   "}]})
        with pytest.raises(ValueError, match="unsupported routing role"):
            save_routing_config(store, {"role_routes": {"unknown_role": None}})
        with pytest.raises(ValueError, match="non-empty"):
            save_routing_config(
                store,
                {"role_routes": {"compact": {"provider_id": "p1", "model": ""}}},
            )
    finally:
        store.reset_connections()


def test_resolve_route_candidates_dedup_role_override_and_bounds(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        provs = _seed_providers(store)
        p1, p2, p3, p4 = provs["p1"]["id"], provs["p2"]["id"], provs["p3"]["id"], provs["p4"]["id"]

        save_routing_config(
            store,
            {
                "fallback_enabled": True,
                "max_fallbacks": 2,
                "fallback_chain": [
                    {"provider_id": p1, "model": "gpt-4o"},  # duplicates requested target
                    {"provider_id": "deleted_prov", "model": "ghost-model"},  # missing provider
                    {"provider_id": p2, "model": "claude-sonnet-4"},
                    {"provider_id": p3, "model": "gemini-2.5-flash"},
                    {"provider_id": p4, "model": "deepseek-chat"},  # beyond max_fallbacks=2
                ],
                "role_routes": {
                    "compact": {"provider_id": p3, "model": "gemini-2.5-flash"},
                    "summary": {"provider_id": "deleted_prov", "model": "ghost-model"},
                },
            },
        )

        # Primary role: requested target first, then 2 deduplicated existing fallbacks (p4 dropped).
        primary_cands = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="primary",
        )
        assert [(c["provider_id"], c["model"], c["source"]) for c in primary_cands] == [
            (p1, "gpt-4o", "requested"),
            (p2, "claude-sonnet-4", "fallback"),
            (p3, "gemini-2.5-flash", "fallback"),
        ]

        # Compact role: role route first, then requested target, then deduplicated fallbacks.
        compact_cands = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="compact",
        )
        assert [(c["provider_id"], c["model"], c["source"]) for c in compact_cands] == [
            (p3, "gemini-2.5-flash", "role"),
            (p1, "gpt-4o", "requested"),
            (p2, "claude-sonnet-4", "fallback"),
            (p4, "deepseek-chat", "fallback"),
        ]

        # Forced model skips role override precedence.
        forced_cands = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="compact",
            force_model=True,
        )
        assert forced_cands[0]["provider_id"] == p1
        assert forced_cands[0]["source"] == "requested"

        # Role pointing to a deleted provider falls back cleanly to requested target.
        summary_cands = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="summary",
        )
        assert summary_cands[0]["provider_id"] == p1
        assert summary_cands[0]["source"] == "requested"

        # Disabling fallback_enabled omits fallback_chain entries while keeping role route.
        save_routing_config(
            store,
            {
                "fallback_enabled": False,
                "max_fallbacks": 2,
                "fallback_chain": [{"provider_id": p2, "model": "claude-sonnet-4"}],
                "role_routes": {"compact": {"provider_id": p3, "model": "gemini-2.5-flash"}},
            },
        )
        no_fb_primary = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="primary",
        )
        assert [(c["provider_id"], c["model"]) for c in no_fb_primary] == [(p1, "gpt-4o")]
        no_fb_compact = resolve_route_candidates(
            store,
            requested_provider_id=p1,
            requested_model="gpt-4o",
            role="compact",
        )
        assert [(c["provider_id"], c["model"]) for c in no_fb_compact] == [
            (p3, "gemini-2.5-flash"),
            (p1, "gpt-4o"),
        ]
    finally:
        store.reset_connections()


def test_is_failover_eligible_error_classification() -> None:
    # Eligible errors
    for code in (429, 500, 502, 503, 504, 529):
        assert is_failover_eligible_error(LLMHTTPError(code, f"HTTP {code}")) is True
    assert is_failover_eligible_error(httpx.ReadTimeout("timeout")) is True
    assert is_failover_eligible_error(httpx.ConnectError("refused")) is True
    assert is_failover_eligible_error(httpx.RemoteProtocolError("closed")) is True
    assert is_failover_eligible_error(TimeoutError("timed out")) is True
    assert is_failover_eligible_error(RuntimeError("Anthropic overloaded_error")) is True
    assert is_failover_eligible_error(RuntimeError("rate limit exceeded")) is True
    assert is_failover_eligible_error(RuntimeError("upstream unavailable")) is True

    # Non-eligible errors
    for code in (400, 401, 403, 404):
        assert is_failover_eligible_error(LLMHTTPError(code, f"HTTP {code}")) is False
    assert is_failover_eligible_error(RuntimeError("Invalid API key provided")) is False
    assert is_failover_eligible_error(asyncio.CancelledError()) is False
    assert is_failover_eligible_error(NonRetryableStreamError("HTTP 503 mid-stream")) is False


def test_execute_with_fallback_behavior() -> None:
    async def _run() -> None:
        candidates = [
            {"provider_id": "p1", "model": "gpt-4o"},
            {"provider_id": "p2", "model": "claude-sonnet-4"},
            {"provider_id": "p3", "model": "gemini-2.5-flash"},
            {"provider_id": "p4", "model": "deepseek-chat"},
        ]

        # 1. 429 -> 503 -> ok fails over cleanly and records attempts_log + invokes on_fallback.
        fallback_events: list[tuple[str, str, str]] = []

        async def _on_fb(prev: dict[str, Any], nxt: dict[str, Any], exc: Exception) -> None:
            fallback_events.append((prev["model"], nxt["model"], type(exc).__name__))

        async def _call_fail_twice(cand: dict[str, Any]) -> str:
            if cand["provider_id"] == "p1":
                raise LLMHTTPError(429, "HTTP 429 Too Many Requests")
            if cand["provider_id"] == "p2":
                raise LLMHTTPError(503, "HTTP 503 Service Unavailable")
            return f"ok:{cand['model']}"

        res, used, log = await execute_with_fallback(
            candidates, _call_fail_twice, on_fallback=_on_fb
        )
        assert res == "ok:gemini-2.5-flash"
        assert used["provider_id"] == "p3"
        assert len(log) == 3
        assert [row["status"] for row in log] == ["error", "error", "ok"]
        assert [row["failover_eligible"] for row in log] == [True, True, False]
        assert fallback_events == [
            ("gpt-4o", "claude-sonnet-4", "LLMHTTPError"),
            ("claude-sonnet-4", "gemini-2.5-flash", "LLMHTTPError"),
        ]

        # 2. HTTP 401 does NOT fail over.
        visited_401: list[str] = []

        async def _call_401(cand: dict[str, Any]) -> str:
            visited_401.append(cand["provider_id"])
            raise LLMHTTPError(401, "HTTP 401 Unauthorized")

        with pytest.raises(LLMHTTPError) as exc_401:
            await execute_with_fallback(candidates, _call_401)
        assert exc_401.value.status_code == 401
        assert visited_401 == ["p1"]
        assert len(getattr(exc_401.value, "llm_attempts_log", [])) == 1
        assert getattr(exc_401.value, "llm_attempts_log")[0]["failover_eligible"] is False

        # 3. max_fallbacks=1 stops after 2 total attempts (primary + 1 fallback).
        visited_cap: list[str] = []

        async def _call_always_503(cand: dict[str, Any]) -> str:
            visited_cap.append(cand["provider_id"])
            raise LLMHTTPError(503, "HTTP 503 overloaded")

        with pytest.raises(LLMHTTPError):
            await execute_with_fallback(candidates, _call_always_503, max_fallbacks=1)
        assert visited_cap == ["p1", "p2"]

        # 4. Streaming already started prevents failover even on retryable error.
        visited_stream: list[str] = []
        streamed = False

        async def _call_mid_stream_drop(cand: dict[str, Any]) -> str:
            nonlocal streamed
            visited_stream.append(cand["provider_id"])
            streamed = True
            raise httpx.RemoteProtocolError("peer closed mid-stream")

        with pytest.raises(httpx.RemoteProtocolError):
            await execute_with_fallback(
                candidates, _call_mid_stream_drop, has_streamed=lambda: streamed
            )
        assert visited_stream == ["p1"]

        # 5. CancelledError propagates immediately without failover.
        visited_cancel: list[str] = []

        async def _call_cancel(cand: dict[str, Any]) -> str:
            visited_cancel.append(cand["provider_id"])
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await execute_with_fallback(candidates, _call_cancel)
        assert visited_cancel == ["p1"]

    asyncio.run(_run())


def test_pricing_matching_custom_overrides_and_cached_cost_math(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        # Built-in defaults include major families.
        for key in (
            "gpt-4o",
            "gpt-4o-mini",
            "gpt-4.1",
            "gpt-5",
            "o3",
            "o4-mini",
            "claude-3-5-sonnet",
            "claude-3-7-sonnet",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-haiku",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "deepseek-chat",
            "deepseek-reasoner",
            "kimi",
            "qwen",
            "glm",
        ):
            assert key in DEFAULT_MODEL_PRICING

        # Longest prefix beats shorter prefix (`gpt-4o-mini` vs `gpt-4o`).
        p_mini = resolve_model_pricing(store, "openai/gpt-4o-mini-2024-07-18")
        assert p_mini is not None
        assert p_mini["model_pattern"] == "gpt-4o-mini"
        assert p_mini["source"] == "default"

        # Short token `o3` does not falsely match unrelated substrings.
        assert resolve_model_pricing(store, "my-custom-v3o3-beta") is None
        p_o3 = resolve_model_pricing(store, "openai/o3-2025-04-16")
        assert p_o3 is not None and p_o3["model_pattern"] == "o3"

        # Cached token math:
        # gpt-4o: input=2.50, output=10.00, cached_input=1.25 per 1M.
        # prompt=1_000_000, cached=400_000 -> uncached=600_000.
        # completion=200_000.
        # cost = (600_000 * 2.50 + 400_000 * 1.25 + 200_000 * 10.00) / 1e6 = 1.50 + 0.50 + 2.00 = 4.00
        cost = estimate_cost_usd(
            store,
            "gpt-4o-2024-11-20",
            prompt_tokens=1_000_000,
            completion_tokens=200_000,
            cached_tokens=400_000,
        )
        assert cost == pytest.approx(4.0, rel=1e-6)

        # Cached tokens exceeding prompt_tokens are clamped cleanly to prompt_tokens.
        cost_clamped = estimate_cost_usd(
            store,
            "gpt-4o",
            prompt_tokens=100_000,
            completion_tokens=0,
            cached_tokens=500_000,
        )
        assert cost_clamped == pytest.approx(0.125, rel=1e-6)

        # Unknown model returns 0.0.
        assert estimate_cost_usd(store, "local/unpriced-model", prompt_tokens=50_000, completion_tokens=10_000) == 0.0

        # Custom override takes precedence over built-in pricing.
        updated = upsert_custom_pricing(
            store,
            [
                {
                    "model_pattern": "gpt-4o",
                    "input_per_1m": 10.0,
                    "output_per_1m": 20.0,
                    "cached_input_per_1m": 1.0,
                }
            ],
        )
        assert len(updated) == 1
        assert updated[0]["model_pattern"] == "gpt-4o"

        overridden = resolve_model_pricing(store, "gpt-4o-2024-11-20")
        assert overridden is not None
        assert overridden["source"] == "custom"
        assert overridden["input_per_1m"] == 10.0

        custom_cost = estimate_cost_usd(
            store,
            "gpt-4o-2024-11-20",
            prompt_tokens=1_000_000,
            completion_tokens=500_000,
            cached_tokens=500_000,
        )
        # (500k * 10 + 500k * 1 + 500k * 20) / 1e6 = 5.0 + 0.5 + 10.0 = 15.5
        assert custom_cost == pytest.approx(15.5, rel=1e-6)

        # Deleting custom override reverts to default.
        after_del = upsert_custom_pricing(store, [], delete_patterns=["gpt-4o"])
        assert after_del == []
        assert list_custom_pricing(store) == []
        reverted = resolve_model_pricing(store, "gpt-4o")
        assert reverted is not None and reverted["source"] == "default"
        assert len(list_default_pricing()) == len(DEFAULT_MODEL_PRICING)
    finally:
        store.reset_connections()


def test_usage_recording_summary_and_timeseries(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        now_dt = datetime.now(timezone.utc)
        today_noon = datetime(now_dt.year, now_dt.month, now_dt.day, 12, 0, tzinfo=timezone.utc)
        if today_noon > now_dt:
            today_ts = now_dt.timestamp() - 60.0
        else:
            today_ts = today_noon.timestamp()
        two_days_ago_ts = (today_noon - timedelta(days=2)).timestamp()
        old_ts = (today_noon - timedelta(days=45)).timestamp()

        ev1 = record_llm_usage(
            store,
            run_id="run_1",
            site="example.com",
            role="primary",
            provider_id="p1",
            provider_name="OpenAI",
            model="gpt-4o",
            prompt_tokens=100_000,
            completion_tokens=20_000,
            cached_tokens=40_000,
            latency_ms=420.5,
            ts=today_ts,
        )
        ev2 = record_llm_usage(
            store,
            run_id="run_1",
            site="example.com",
            role="compact",
            provider_id="p3",
            provider_name="Gemini",
            model="gemini-2.5-flash",
            prompt_tokens=200_000,
            completion_tokens=10_000,
            cached_tokens=100_000,
            latency_ms=180.0,
            fallback_from="p1::gpt-4o",
            ts=today_ts,
        )
        ev3 = record_llm_usage(
            store,
            run_id="run_2",
            site="shop.test",
            role="subagent",
            provider_id="p2",
            provider_name="Anthropic",
            model="claude-sonnet-4",
            prompt_tokens=50_000,
            completion_tokens=10_000,
            cached_tokens=0,
            latency_ms=650.0,
            ts=two_days_ago_ts,
        )
        # Outside 30d window — must be excluded from 30d summary & 7d timeseries.
        record_llm_usage(
            store,
            run_id="run_old",
            site="legacy.test",
            role="primary",
            provider_id="p1",
            provider_name="OpenAI",
            model="gpt-4o",
            prompt_tokens=500_000,
            completion_tokens=100_000,
            cached_tokens=0,
            ts=old_ts,
        )

        summary = get_usage_summary(store, days=30)
        assert summary["days"] == 30
        assert summary["total_calls"] == 3
        assert summary["total_prompt_tokens"] == 350_000
        assert summary["total_completion_tokens"] == 40_000
        assert summary["total_cached_tokens"] == 140_000
        assert summary["cache_hit_rate"] == pytest.approx(140_000 / 350_000, rel=1e-5)
        assert summary["fallback_count"] == 1
        expected_cost = round(ev1["cost_usd"] + ev2["cost_usd"] + ev3["cost_usd"], 6)
        assert summary["total_cost_usd"] == pytest.approx(expected_cost, rel=1e-5)

        models_map = {row["model"]: row for row in summary["by_model"]}
        assert set(models_map.keys()) == {"gpt-4o", "gemini-2.5-flash", "claude-sonnet-4"}
        assert models_map["gemini-2.5-flash"]["fallback_count"] == 1

        sites_map = {row["site"]: row for row in summary["by_site"]}
        assert set(sites_map.keys()) == {"example.com", "shop.test"}
        assert sites_map["example.com"]["calls"] == 2

        roles_map = {row["role"]: row for row in summary["by_role"]}
        assert set(roles_map.keys()) == {"primary", "compact", "subagent"}

        series = get_usage_timeseries(store, days=7)
        assert len(series) == 7
        assert sum(pt["calls"] for pt in series) == 3
        today_str = datetime.fromtimestamp(today_ts, tz=timezone.utc).date().isoformat()
        two_days_str = datetime.fromtimestamp(two_days_ago_ts, tz=timezone.utc).date().isoformat()
        by_date = {pt["date"]: pt for pt in series}
        assert by_date[today_str]["calls"] == 2
        assert by_date[two_days_str]["calls"] == 1
        zero_days = [pt for pt in series if pt["calls"] == 0]
        assert len(zero_days) == 5
    finally:
        store.reset_connections()


def test_llm_analytics_fastapi_router(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        provs = _seed_providers(store)
        p1_id = provs["p1"]["id"]
        p2_id = provs["p2"]["id"]
        judge_id = provs["judge"]["id"]

        app = FastAPI()
        ctx = SimpleNamespace(store=store)
        app.include_router(build_llm_analytics_router(ctx))  # type: ignore[arg-type]

        with TestClient(app) as client:
            # GET /api/llm/routing returns routing + non-secret chat provider summaries only.
            r_get = client.get("/api/llm/routing")
            assert r_get.status_code == 200
            body = r_get.json()
            assert "routing" in body and "providers" in body
            returned_ids = {p["id"] for p in body["providers"]}
            assert p1_id in returned_ids
            assert p2_id in returned_ids
            assert judge_id not in returned_ids
            # Ensure secrets are never exposed.
            raw_text = r_get.text
            assert "sk-secret-primary-key-123456" not in raw_text
            assert "api_key" not in body["providers"][0]

            # PUT /api/llm/routing saves valid config.
            r_put = client.put(
                "/api/llm/routing",
                json={
                    "fallback_enabled": True,
                    "max_fallbacks": 2,
                    "fallback_chain": [
                        {"provider_id": p2_id, "model": "claude-sonnet-4", "label": "Anthropic backup"}
                    ],
                    "role_routes": {
                        "compact": {"provider_id": p2_id, "model": "claude-haiku"},
                        "subagent": None,
                        "summary": None,
                    },
                },
            )
            assert r_put.status_code == 200
            assert r_put.json()["routing"]["fallback_enabled"] is True
            assert len(r_put.json()["routing"]["fallback_chain"]) == 1

            # Invalid routing payload returns 400.
            r_bad = client.put(
                "/api/llm/routing",
                json={"fallback_enabled": True, "max_fallbacks": 9, "fallback_chain": [], "role_routes": {}},
            )
            assert r_bad.status_code == 400

            # GET /api/llm/pricing
            p_get = client.get("/api/llm/pricing")
            assert p_get.status_code == 200
            assert p_get.json()["custom"] == []
            assert len(p_get.json()["defaults"]) == len(DEFAULT_MODEL_PRICING)

            # PUT /api/llm/pricing upsert & delete
            p_put = client.put(
                "/api/llm/pricing",
                json={
                    "entries": [
                        {
                            "model_pattern": "my-custom-model",
                            "input_per_1m": 1.25,
                            "output_per_1m": 5.0,
                            "cached_input_per_1m": 0.25,
                        }
                    ]
                },
            )
            assert p_put.status_code == 200
            assert len(p_put.json()["custom"]) == 1
            assert p_put.json()["custom"][0]["model_pattern"] == "my-custom-model"

            p_bad = client.put(
                "/api/llm/pricing",
                json={"entries": [{"model_pattern": "bad", "input_per_1m": -1.0, "output_per_1m": 1.0}]},
            )
            assert p_bad.status_code == 400

            # Record usage and query summary + timeseries.
            record_llm_usage(
                store,
                run_id="run_api",
                site="docs.test",
                role="primary",
                provider_id=p1_id,
                provider_name="Primary OpenAI",
                model="my-custom-model-v2",
                prompt_tokens=1_000_000,
                completion_tokens=100_000,
                cached_tokens=200_000,
            )

            s_resp = client.get("/api/llm/analytics/summary?days=30")
            assert s_resp.status_code == 200
            s_data = s_resp.json()
            assert s_data["total_calls"] == 1
            # (800k * 1.25 + 200k * 0.25 + 100k * 5.0) / 1e6 = 1.0 + 0.05 + 0.50 = 1.55
            assert s_data["total_cost_usd"] == pytest.approx(1.55, rel=1e-5)

            t_resp = client.get("/api/llm/analytics/timeseries?days=7")
            assert t_resp.status_code == 200
            t_data = t_resp.json()
            assert t_data["days"] == 7
            assert len(t_data["series"]) == 7
            assert sum(pt["calls"] for pt in t_data["series"]) == 1

            # Out-of-range days returns 422.
            assert client.get("/api/llm/analytics/summary?days=0").status_code == 422
            assert client.get("/api/llm/analytics/timeseries?days=999").status_code == 422
    finally:
        store.reset_connections()

"""Offline tests for AI call diagnostics, error classification, and token calibration."""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any

import httpx
import pytest

from host import llm_gateway as lg
from host.ai_diagnostics import Diagnostics, classify_error, current_trace
from host.llm_gateway import LLMHTTPError, UnifiedLLMGateway
from host.state_db import HostStateStore

_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture()
def store(tmp_path: Any) -> HostStateStore:
    return HostStateStore(data_dir=tmp_path)


@pytest.fixture()
def diag(store: HostStateStore) -> Diagnostics:
    diagnostics = Diagnostics(store)
    diagnostics.ensure_schema()
    return diagnostics


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def _sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(lg, "asyncio_sleep", _sleep)
    return delays


def _install_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("timeout", None)
        kwargs.pop("proxy", None)
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(lg.httpx, "AsyncClient", factory)


def _provider(**overrides: Any) -> dict[str, Any]:
    provider = {
        "id": "prov-1",
        "model": "gpt-test",
        "protocol": "openai_chat",
        "base_url": "https://api.secret-host.example/v1",
        "api_key": "sk-super-secret-key-123456",
        "input_price_per_1m": 2.0,
        "output_price_per_1m": 8.0,
    }
    provider.update(overrides)
    return provider


def _ok_json(usage: dict[str, Any] | None = None) -> httpx.Response:
    body: dict[str, Any] = {
        "model": "gpt-test-returned",
        "choices": [{"message": {"role": "assistant", "content": "hi"}}],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body, headers={"content-type": "application/json"})


def _sse_body() -> bytes:
    frames = [
        {"choices": [{"delta": {"reasoning_content": "think"}}]},
        {"choices": [{"delta": {"content": "hel"}}]},
        {"choices": [{"delta": {"content": "lo"}}], "usage": {"prompt_tokens": 55, "completion_tokens": 9}},
    ]
    lines = [f"data: {json.dumps(frame)}\n\n" for frame in frames]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (LLMHTTPError(401, "HTTP 401"), "auth"),
        (LLMHTTPError(403, "HTTP 403"), "auth"),
        (LLMHTTPError(429, "HTTP 429"), "rate_limit"),
        (LLMHTTPError(408, "HTTP 408"), "timeout"),
        (LLMHTTPError(504, "HTTP 504"), "timeout"),
        (LLMHTTPError(524, "HTTP 524"), "timeout"),
        (LLMHTTPError(400, "HTTP 400: context_length_exceeded"), "context_limit"),
        (LLMHTTPError(500, "HTTP 500: internal error"), "upstream"),
        (LLMHTTPError(503, "HTTP 503"), "upstream"),
        (httpx.ConnectError("connection refused"), "network"),
        (httpx.ReadTimeout("timed out"), "timeout"),
        (json.JSONDecodeError("bad", "{", 0), "parse"),
        (asyncio.CancelledError(), "cancelled"),
        (ValueError("Unsupported AI provider protocol: x"), "unknown"),
        (RuntimeError("invalid api key"), "auth"),
        (RuntimeError("maximum context length exceeded"), "context_limit"),
        (None, "unknown"),
    ],
)
def test_classify_error_stable_kinds(exc: Any, expected: str) -> None:
    assert classify_error(exc) == expected


def test_scope_nesting_and_current_trace(diag: Diagnostics) -> None:
    assert current_trace() is None
    with diag.scope("run-a", "plan", step=2) as outer:
        assert current_trace() is outer
        assert outer.run_id == "run-a"
        assert outer.phase == "plan"
        assert outer.step == 2
        with diag.scope("run-b", "observe", step=5):
            active = current_trace()
            assert active is not None
            assert active.run_id == "run-b"
            assert active.phase == "observe"
            assert active.step == 5
        assert current_trace().run_id == "run-a"
    assert current_trace() is None


async def test_scope_isolated_between_tasks(diag: Diagnostics) -> None:
    async def worker(run_id: str, phase: str) -> None:
        with diag.scope(run_id, phase):
            await asyncio.sleep(0)
            active = current_trace()
            assert active is not None
            assert active.run_id == run_id
            assert active.phase == phase

    await asyncio.gather(worker("run-one", "plan"), worker("run-two", "observe"))


def test_trace_lifecycle_whitelist_and_metrics(diag: Diagnostics) -> None:
    provider = _provider()
    trace = diag.mark_started(
        "run-life",
        "model",
        1,
        provider=provider,
        estimated_tokens=100,
    )
    running = diag.list_traces("run-life")
    assert running["total"] == 1
    item = running["items"][0]
    assert item["status"] == "running"
    assert item["provider"] == "prov-1"
    assert item["model"] == "gpt-test"
    assert item["protocol"] == "openai_chat"
    serialized = json.dumps(item, ensure_ascii=False)
    assert "api.secret-host.example" not in serialized
    assert "sk-super-secret-key-123456" not in serialized

    first = diag.mark_first_token(trace, 12.7)
    assert first == 13
    diag.finish(
        trace,
        "ok",
        duration_ms=345.6,
        retries=1,
        http_status=200,
        usage={"prompt_tokens": 150, "completion_tokens": 20, "cached_tokens": 10},
    )
    result = diag.list_traces("run-life")
    assert result["total"] == 1
    item = result["items"][0]
    assert item["status"] == "ok"
    assert item["duration_ms"] == 346
    assert item["first_token_ms"] == 13
    assert item["retries"] == 1
    assert item["http_status"] == 200
    assert item["error_kind"] == ""
    assert item["prompt_tokens"] == 150
    assert item["completion_tokens"] == 20
    assert item["cached_tokens"] == 10
    assert item["estimated_tokens"] == 100
    assert item["cost_usd"] == pytest.approx(0.000445)
    assert isinstance(item["started_at"], float)
    assert set(item.keys()) == {
        "id",
        "run_id",
        "phase",
        "step",
        "provider",
        "model",
        "protocol",
        "status",
        "started_at",
        "duration_ms",
        "first_token_ms",
        "retries",
        "http_status",
        "error_kind",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "estimated_tokens",
        "cost_usd",
    }


def test_list_traces_order_pagination_and_purge(diag: Diagnostics) -> None:
    for step in range(3):
        trace = diag.mark_started("run-list", "model", step, provider=_provider())
        diag.finish(trace, "ok")
    page = diag.list_traces("run-list", limit=2, offset=1)
    assert page["total"] == 3
    assert [item["step"] for item in page["items"]] == [1, 0]

    other = diag.mark_started("run-other", "plan", 0, provider=_provider())
    diag.finish(other, "ok")
    assert diag.purge_run("run-list") == 3
    assert diag.list_traces("run-list")["total"] == 0
    assert diag.list_traces("run-other")["total"] == 1
    assert diag.list_traces(None)["total"] == 1


def test_recover_stale_running_and_recreated_database(tmp_path: Any) -> None:
    first_store = HostStateStore(data_dir=tmp_path)
    first_diag = Diagnostics(first_store)
    first_diag.mark_started("run-crash", "model", provider=_provider())
    assert first_diag.list_traces("run-crash")["items"][0]["status"] == "running"

    recovered = Diagnostics(first_store)
    assert recovered.recover_stale_running(older_than_seconds=3600) == 0
    assert recovered.recover_stale_running() == 1
    item = recovered.list_traces("run-crash")["items"][0]
    assert item["status"] == "cancelled"
    assert item["error_kind"] == "restart_recovery"

    (tmp_path / "host_state.db").unlink()
    fresh_store = HostStateStore(data_dir=tmp_path)
    fresh_diag = Diagnostics(fresh_store)
    fresh_diag.mark_started("run-fresh", "model", provider=_provider())
    assert fresh_diag.list_traces("run-fresh")["total"] == 1


def test_finish_recovers_after_sqlite_lock(store, diag):
    trace = diag.mark_started("run-locked", provider=_provider(), estimated_tokens=100)
    with store._connect(immediate=True):
        trace.finish("ok", prompt_tokens=130, duration_ms=15)
        assert not trace.finished
        pending = diag.list_traces("run-locked")
        assert pending["persist_pending"] and pending["items"][0]["status"] == "ok"
    page = diag.list_traces("run-locked")
    assert trace.finished and not page["persist_pending"]
    assert page["items"][0]["duration_ms"] == 15
    trace.finish("error")
    assert Diagnostics(store).list_traces("run-locked")["items"][0]["status"] == "ok"
    with store._connect() as conn:
        assert conn.execute("SELECT samples FROM ai_token_calibrations").fetchone()[0] == 1


def test_latest_phase_ignores_pagination_and_insert_order(diag):
    diag.mark_started("current", "model", started_at=30).finish("ok")
    diag.mark_started("current", "tool", started_at=20).finish("cancelled")
    diag.mark_started("current", "model", started_at=10).finish("error")
    diag.mark_started("other", "model", started_at=40).finish("error")
    page = diag.list_traces("current", limit=1, offset=2)
    assert page["items"][0]["status"] == "error"
    assert [item["status"] for item in page["latest_by_phase"]] == ["ok", "cancelled"]


def test_calibration_exact_isolation_and_outlier_filter(store: HostStateStore, diag: Diagnostics) -> None:
    provider = _provider(id="p-cal", model="m-cal", protocol="openai_chat")
    assert diag.calibrate(provider, 100) == 100

    ok_trace = diag.mark_started("r-cal", "model", provider=provider, estimated_tokens=100)
    diag.finish(ok_trace, "ok", usage={"prompt_tokens": 150, "completion_tokens": 10})
    assert diag.calibrate(provider, 100) == 150
    assert diag.calibrate(provider, 1000) == 1500
    assert diag.calibrate({"id": "p-cal"}, 100) == 100
    assert diag.calibrate({"id": "p-cal", "model": "other"}, 100) == 100
    assert diag.calibrate({"id": "p-cal", "model": "m-cal"}, 100) == 150
    assert diag.calibrate({"id": "p-cal", "model": "m-cal", "protocol": "anthropic_messages"}, 100) == 100
    assert diag.calibrate("p-cal", 100, model="m-cal", protocol="openai_chat") == 150
    assert diag.calibrate(provider, 0) == 0

    extreme = diag.mark_started("r-cal", "model", provider=provider, estimated_tokens=100)
    diag.finish(extreme, "ok", usage={"prompt_tokens": 5000, "completion_tokens": 1})
    zero = diag.mark_started("r-cal", "model", provider=provider, estimated_tokens=100)
    diag.finish(zero, "ok", usage={"prompt_tokens": 0, "completion_tokens": 5})
    assert diag.calibrate(provider, 100) == 150

    persisted = Diagnostics(store)
    assert persisted.calibrate(provider, 100) == 150

    for _ in range(4):
        sample = diag.mark_started("r-cal", "model", provider=provider, estimated_tokens=100)
        diag.finish(sample, "ok", usage={"prompt_tokens": 150, "completion_tokens": 1})
    outlier = diag.mark_started("r-cal", "model", provider=provider, estimated_tokens=100)
    diag.finish(outlier, "ok", usage={"prompt_tokens": 400, "completion_tokens": 1})
    assert diag.calibrate(provider, 100) == 150


async def test_gateway_complete_logs_usage_cost_and_calibration(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok_json(
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "prompt_tokens_details": {"cached_tokens": 30},
            }
        )

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    provider = _provider()
    long_system = "You are a careful diagnostic assistant. " * 4
    with diag.scope("run-complete", "plan", step=3):
        resp = await gateway.complete(
            provider,
            system_prompt=long_system,
            messages=[{"role": "user", "content": "hello"}],
        )
    assert resp.content == "hi"
    item = diag.list_traces("run-complete")["items"][0]
    assert item["status"] == "ok"
    assert item["phase"] == "plan"
    assert item["step"] == 3
    assert item["provider"] == "prov-1"
    assert item["model"] == "gpt-test"
    assert item["protocol"] == "openai_chat"
    assert item["duration_ms"] >= 0
    assert item["first_token_ms"] is None
    assert item["retries"] == 0
    assert item["http_status"] == 200
    assert item["error_kind"] == ""
    assert item["prompt_tokens"] == 100
    assert item["completion_tokens"] == 20
    assert item["cached_tokens"] == 30
    assert item["estimated_tokens"] > 0
    assert item["cost_usd"] == pytest.approx(0.000315)
    expected = math.ceil(100 * (100 / item["estimated_tokens"]))
    assert diag.calibrate(provider, 100) == expected


async def test_gateway_stream_first_token_retries_and_no_callback(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="retry me")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(),
        )

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    with diag.scope("run-stream", "execute", step=1):
        resp = await gateway.stream_complete(
            _provider(),
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert resp.content == "hello"
    item = diag.list_traces("run-stream")["items"][0]
    assert item["status"] == "ok"
    assert item["phase"] == "execute"
    assert item["retries"] == 1
    assert item["http_status"] == 200
    assert item["first_token_ms"] is not None
    assert item["first_token_ms"] <= item["duration_ms"]
    assert item["prompt_tokens"] == 55
    assert item["completion_tokens"] == 9
    assert calls["n"] == 2


async def test_gateway_key_rotation_increments_retries(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, json={"error": {"message": "invalid api key"}})
        return _ok_json({"prompt_tokens": 20, "completion_tokens": 4})

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    provider = _provider(api_key="", api_keys=["key-one-123456", "key-two-123456"])
    with diag.scope("run-rotate", "model"):
        resp = await gateway.complete(
            provider,
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert resp.content == "hi"
    item = diag.list_traces("run-rotate")["items"][0]
    assert item["status"] == "ok"
    assert item["retries"] == 1
    assert item["http_status"] == 200


async def test_gateway_error_and_cancel_classification(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    def auth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "unauthorized"}})

    _install_client(monkeypatch, auth_handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    with diag.scope("run-error", "model"):
        with pytest.raises(LLMHTTPError):
            await gateway.complete(
                _provider(),
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
            )
    item = diag.list_traces("run-error")["items"][0]
    assert item["status"] == "error"
    assert item["error_kind"] == "auth"
    assert item["http_status"] == 401

    def stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(),
        )

    _install_client(monkeypatch, stream_handler)

    async def _cancel(_chunk: str) -> None:
        raise asyncio.CancelledError()

    with diag.scope("run-cancel", "model"):
        with pytest.raises(asyncio.CancelledError):
            await gateway.stream_complete(
                _provider(),
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                on_text_delta=_cancel,
            )
    item = diag.list_traces("run-cancel")["items"][0]
    assert item["status"] == "cancelled"
    assert item["error_kind"] == "cancelled"
    assert item["first_token_ms"] is not None


async def test_gateway_network_error_without_http_status(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    with diag.scope("run-net", "model"):
        with pytest.raises(httpx.ConnectError):
            await gateway.complete(
                _provider(),
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                max_attempts=2,
            )
    item = diag.list_traces("run-net")["items"][0]
    assert item["status"] == "error"
    assert item["error_kind"] == "network"
    assert item["http_status"] is None
    assert item["retries"] == 1


async def test_gateway_vision_always_uses_vision_phase(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok_json({"prompt_tokens": 1300, "completion_tokens": 7})

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    with diag.scope("run-vision", "model", step=4):
        resp = await gateway.vision_complete(
            _provider(),
            system_prompt="sys",
            user_prompt="what is this",
            image_b64="aGVsbG8=",
        )
    assert resp.content == "hi"
    item = diag.list_traces("run-vision")["items"][0]
    assert item["status"] == "ok"
    assert item["phase"] == "vision"
    assert item["step"] == 4
    assert item["estimated_tokens"] >= 1200
    assert item["prompt_tokens"] == 1300
    assert item["completion_tokens"] == 7


async def test_gateway_diagnostics_failure_is_isolated(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    _install_client(monkeypatch, lambda request: _ok_json({"prompt_tokens": 5, "completion_tokens": 2}))

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("diagnostics store offline")

    monkeypatch.setattr(diag, "mark_started", broken)
    monkeypatch.setattr(diag, "finish", broken)
    gateway = UnifiedLLMGateway(diagnostics=diag)
    with diag.scope("run-broken", "model"):
        resp = await gateway.complete(
            _provider(),
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert resp.content == "hi"


async def test_gateway_without_diagnostics_is_noop(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    _install_client(monkeypatch, lambda request: _ok_json({"prompt_tokens": 5, "completion_tokens": 2}))
    gateway = UnifiedLLMGateway()
    resp = await gateway.complete(
        _provider(),
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
    )
    assert resp.content == "hi"
    assert diag.list_traces(None)["total"] == 0


async def test_concurrent_gateway_traces_isolated_by_task(
    monkeypatch: pytest.MonkeyPatch, diag: Diagnostics
) -> None:
    entered = {"n": 0}
    both = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        entered["n"] += 1
        if entered["n"] >= 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=2.0)
        return _ok_json({"prompt_tokens": 30, "completion_tokens": 5})

    _install_client(monkeypatch, handler)
    gateway = UnifiedLLMGateway(diagnostics=diag)

    async def worker(run_id: str, phase: str) -> None:
        with diag.scope(run_id, phase, step=1):
            await gateway.complete(
                _provider(id=f"p-{run_id}"),
                system_prompt="sys",
                messages=[{"role": "user", "content": run_id}],
            )

    await asyncio.gather(worker("run-a", "plan"), worker("run-b", "observe"))
    a = diag.list_traces("run-a")
    b = diag.list_traces("run-b")
    assert a["total"] == 1 and b["total"] == 1
    assert a["items"][0]["run_id"] == "run-a"
    assert a["items"][0]["phase"] == "plan"
    assert a["items"][0]["provider"] == "p-run-a"
    assert b["items"][0]["run_id"] == "run-b"
    assert b["items"][0]["phase"] == "observe"
    assert b["items"][0]["provider"] == "p-run-b"

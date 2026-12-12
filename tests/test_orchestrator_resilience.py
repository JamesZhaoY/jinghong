"""Resilience tests: tool error classification, proxy-slot lifecycle, and context budgeting."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from host.agent_orchestrator import (
    CONTEXT_CHAR_BUDGET,
    MAX_SLOTS,
    ActiveRunState,
    AgentOrchestrator,
    context_char_budget_for_model,
)


def _make_orchestrator(tmp_path: Path) -> AgentOrchestrator:
    """Build an orchestrator with fully mocked collaborators (no Docker / network)."""

    class _Store:
        def __init__(self) -> None:
            self.data_dir = tmp_path / "data"
            self.data_dir.mkdir(parents=True, exist_ok=True)

        def get_provider(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"id": "p1", "model": "test-model", "protocol": "openai_chat"}

        def get_settings(self) -> dict[str, Any]:
            return {}

    return AgentOrchestrator(
        store=_Store(),  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )


# --- P0-2: tool error classification -----------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected_kind", "expected_retryable"),
    [
        (TimeoutError("read timed out"), "retryable", True),
        (asyncio.TimeoutError(), "retryable", True),
        (httpx.ConnectError("connection refused"), "config", False),
        (httpx.ReadTimeout("read timeout"), "retryable", True),
        (KeyError("url"), "fatal", False),
        (ValueError("bad url"), "fatal", False),
        (TypeError("wrong arg"), "fatal", False),
        (RuntimeError("sandbox 503 service unavailable"), "retryable", True),
        (RuntimeError("未配置视觉辅助模型"), "config", False),
        (RuntimeError("captcha unsolvable, needs_human"), "needs_human", False),
        (RuntimeError("something odd"), "retryable", True),
    ],
)
def test_classify_tool_error_maps_kinds(
    exc: BaseException, expected_kind: str, expected_retryable: bool
) -> None:
    payload = AgentOrchestrator._classify_tool_error("some_tool", exc)
    assert payload["error_kind"] == expected_kind
    assert payload["retryable"] is expected_retryable
    # Backwards compatibility: existing readers only look at ``error``.
    assert payload["error"]
    assert payload["tool"] == "some_tool"
    assert payload["hint"]


def test_classify_tool_error_preserves_original_message() -> None:
    payload = AgentOrchestrator._classify_tool_error("t", ValueError("exact message"))
    assert payload["error"] == "exact message"
    assert payload["exception"] == "ValueError"


# --- P0-3: proxy-slot lifecycle ----------------------------------------------------------


def test_slot_allocation_is_bounded_and_reusable(tmp_path: Path) -> None:
    orc = _make_orchestrator(tmp_path)
    for i in range(MAX_SLOTS):
        assert orc.get_slot_id_for_session(f"run_{i}") == i + 1
    # Idempotent for an existing session.
    assert orc.get_slot_id_for_session("run_0") == 1
    # Once every slot is taken, the next session falls back deterministically in range.
    fallback = orc.get_slot_id_for_session("run_overflow")
    assert 1 <= fallback <= MAX_SLOTS


def test_release_run_slots_frees_children_and_reuses_slot(tmp_path: Path) -> None:
    orc = _make_orchestrator(tmp_path)
    orc.get_slot_id_for_session("run_a")
    orc.get_slot_id_for_session("run_a__b1")
    orc.get_slot_id_for_session("run_a__b2")
    # A sibling run shares the "run_a" prefix but is a different run.
    orc.get_slot_id_for_session("run_ab")

    released = orc._release_run_slots("run_a")
    assert released == 3
    assert "run_a" not in orc._session_slots
    assert "run_a__b1" not in orc._session_slots
    assert "run_a__b2" not in orc._session_slots
    assert "run_ab" in orc._session_slots

    # Freed slots are handed out again.
    assert orc.get_slot_id_for_session("run_new") == 1


def test_release_ignores_empty_run_id(tmp_path: Path) -> None:
    orc = _make_orchestrator(tmp_path)
    orc.get_slot_id_for_session("run_x")
    assert orc._release_run_slots("") == 0
    assert "run_x" in orc._session_slots


# --- P1-2: adaptive context budget -------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expect_large"),
    [
        ("gemini-2.0-flash", True),  # 1M window
        ("claude-3-5-sonnet", False),  # 200k window
        ("gpt-4o-mini", False),  # 128k window
    ],
)
def test_context_budget_scales_with_model_window(model: str, expect_large: bool) -> None:
    budget = context_char_budget_for_model(model)
    if expect_large:
        assert budget > CONTEXT_CHAR_BUDGET
    else:
        assert budget <= CONTEXT_CHAR_BUDGET


def test_context_budget_falls_back_for_unknown_model() -> None:
    assert context_char_budget_for_model("") == CONTEXT_CHAR_BUDGET
    assert context_char_budget_for_model("totally-unknown-model") == CONTEXT_CHAR_BUDGET


def test_fit_context_uses_model_budget(tmp_path: Path) -> None:
    orc = _make_orchestrator(tmp_path)
    run = ActiveRunState(run_id="run_budget", title="t", provider_id="p1")
    big = "x" * 400_000
    run.messages.append({"role": "tool", "tool_call_id": "c1", "name": "big", "content": big})

    # Gemini budget (~2.4M chars) leaves it untouched.
    orc._fit_context(run, model="gemini-2.0-flash")
    assert run.messages[0]["content"] == big

    # A 128k-window model forces compression into a retained-evidence reference.
    orc._fit_context(run, model="gpt-4o")
    assert len(run.messages[0]["content"]) < len(big)
    assert '"truncated": true' in run.messages[0]["content"]


# --- Output truncation: drop the half-written reply, retry once with chunked writes ------


def _make_loop_orchestrator(tmp_path: Path) -> AgentOrchestrator:
    """Orchestrator whose store tolerates persistence, for driving `_agent_loop` directly."""

    class _Store:
        def __init__(self) -> None:
            self.data_dir = tmp_path / "data"
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.saved: list[dict[str, Any]] = []

        def get_provider(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"id": "p1", "model": "test-model", "protocol": "openai_chat", "max_tokens": 4096}

        def get_settings(self) -> dict[str, Any]:
            return {}

        def save_agent_run(self, run_id: str, **kwargs: Any) -> None:
            self.saved.append({"run_id": run_id, **kwargs})

    return AgentOrchestrator(
        store=_Store(),  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )


@pytest.mark.asyncio
async def test_length_truncation_drops_partial_reply_and_retries_once(tmp_path: Path) -> None:
    from host.llm_gateway import NormalizedLLMResponse

    orc = _make_loop_orchestrator(tmp_path)
    truncated = NormalizedLLMResponse(content="正文写到一半就断了", finish_reason="length")
    finished = NormalizedLLMResponse(content="已分块写入 /sandbox/workspace/doc.md", finish_reason="stop")
    orc.llm_gw.stream_complete = AsyncMock(side_effect=[truncated, finished])

    run = ActiveRunState(run_id="run_trunc", title="t", provider_id="p1")
    run.messages.append({"role": "user", "content": "生成正式文档"})
    await orc._agent_loop(run)

    # The half-written assistant turn must not survive into the retry's context.
    assert all(m.get("content") != "正文写到一半就断了" for m in run.messages)
    second_call = orc.llm_gw.stream_complete.await_args_list[-1]
    sent = second_call.kwargs["messages"]
    retry_note = [m for m in sent if m.get("role") == "user" and "max_tokens" in str(m.get("content"))]
    assert retry_note, "retry turn must instruct the model to switch to chunked writes"
    assert run.status == "completed"
    assert run.truncation_retried is True
    assert orc.llm_gw.stream_complete.await_count == 2


@pytest.mark.asyncio
async def test_second_truncation_stops_with_hint(tmp_path: Path) -> None:
    from host.llm_gateway import NormalizedLLMResponse

    orc = _make_loop_orchestrator(tmp_path)
    trunc = NormalizedLLMResponse(content="又断了", finish_reason="length")
    orc.llm_gw.stream_complete = AsyncMock(side_effect=[trunc, trunc])

    run = ActiveRunState(run_id="run_trunc2", title="t", provider_id="p1")
    run.messages.append({"role": "user", "content": "生成正式文档"})
    await orc._agent_loop(run)

    assert run.status == "stopped"
    assert orc.llm_gw.stream_complete.await_count == 2
    errors = [e for e in run.events if e.get("kind") == "error"]
    assert errors and errors[-1]["finish_reason"] == "length" and errors[-1].get("hint")


@pytest.mark.asyncio
async def test_delete_run_waits_for_inflight_persistence_before_deleting_row(tmp_path: Path) -> None:
    class _Store:
        def __init__(self) -> None:
            self.data_dir = tmp_path / "data-delete-race"
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.saved = threading.Event()
            self.release_save = threading.Event()
            self.operations: list[str] = []

        def save_agent_run(self, _run_id: str, **_kwargs: Any) -> None:
            self.saved.set()
            self.release_save.wait(timeout=5)
            self.operations.append("save")

        def delete_agent_run(self, _run_id: str) -> bool:
            self.operations.append("delete")
            return True

    store = _Store()
    orc = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orc.evidence = type("Evidence", (), {"purge_run": lambda *_a: None})()
    run = ActiveRunState(run_id="run_delete", title="t", provider_id="p1")
    orc.active_runs[run.run_id] = run

    orc._persist_run(run)
    assert await asyncio.to_thread(store.saved.wait, 2)
    delete_task = asyncio.create_task(orc.delete_run(run.run_id))
    await asyncio.sleep(0.05)
    assert "delete" not in store.operations

    store.release_save.set()
    assert await delete_task is True
    assert store.operations == ["save", "delete"]

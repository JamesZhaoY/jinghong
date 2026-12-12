"""Resilience tests: tool error classification, proxy-slot lifecycle, and context budgeting."""

from __future__ import annotations

import asyncio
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

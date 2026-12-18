"""Tests for non-destructive context auto-compaction, overflow self-healing, and manual compact API."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.context_compactor import (
    build_compacted_wire_messages,
    estimate_message_tokens,
    estimate_text_tokens,
    find_compaction_cutoff,
    is_context_overflow_error,
    partition_atomic_groups,
)
from host.llm_gateway import LLMHTTPError, NormalizedLLMResponse, NormalizedToolCall
from host.notifications import NotificationDispatcher
from host.state_db import HostStateStore


class _NullNotifier(NotificationDispatcher):
    def __init__(self) -> None:
        super().__init__(config_loader=lambda: {"enabled": False})

    def emit(self, event: str, **kwargs: Any) -> None:  # type: ignore[override]
        return None


def _make_store_and_provider(tmp_path: Path, *, context_window: int = 16_000) -> tuple[HostStateStore, dict[str, Any]]:
    store = HostStateStore(tmp_path)
    prov = store.upsert_provider(
        name="CompactModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="test-compact-model",
        api_key="sk-test-compact",
        context_window=context_window,
    )
    return store, prov


def test_cjk_token_estimator_and_overflow_classifier() -> None:
    ascii_tok = estimate_text_tokens("a" * 400)
    cjk_tok = estimate_text_tokens("中" * 400)
    # Chinese text should cost significantly more tokens per char than ASCII
    assert cjk_tok > ascii_tok * 2

    # Tool call arguments contribute to message token estimate
    msg_with_args = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc_1", "name": "browser_eval", "arguments": {"script": "x" * 1200}}],
    }
    assert estimate_message_tokens(msg_with_args) >= 300

    # Overflow errors recognized across OpenAI / Anthropic / Gemini
    assert is_context_overflow_error(RuntimeError("OpenAI HTTP 400: context_length_exceeded"))
    assert is_context_overflow_error(RuntimeError("Anthropic HTTP 400: prompt is too long: 210000 tokens"))
    assert is_context_overflow_error(RuntimeError("Gemini HTTP 400: input token count exceeds the maximum number of tokens"))
    # Auth / rate-limit errors must NEVER be confused with context overflow
    assert not is_context_overflow_error(LLMHTTPError(401, "HTTP 401: invalid context window api key"))
    assert not is_context_overflow_error(LLMHTTPError(429, "HTTP 429: too many tokens per minute"))


def test_atomic_group_cutting_and_protocol_safe_wire_messages() -> None:
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "第1轮任务：" + ("甲" * 1500)},
        {
            "role": "assistant",
            "content": "开始抓取",
            "tool_calls": [{"id": "c1", "name": "browser_open", "arguments": {"url": "https://a.test"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "browser_open", "content": '{"ok": true, "body": "' + ("乙" * 2000) + '"}'},
        {"role": "assistant", "content": "第1轮完成：" + ("丙" * 1500)},
        {"role": "user", "content": "第2轮任务：检查结果"},
        {
            "role": "assistant",
            "content": "检查中",
            "tool_calls": [{"id": "c2", "name": "sandbox_exec", "arguments": {"cmd": "ls"}}],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "sandbox_exec", "content": '{"ok": true}'},
        {"role": "assistant", "content": "第2轮完成"},
        {"role": "user", "content": "第3轮继续"},
    ]
    groups = partition_atomic_groups(msgs, 0)
    # Tool calls + their tool responses stay in a single atomic group
    assert (1, 3) in groups
    assert (5, 7) in groups

    cutoff = find_compaction_cutoff(msgs, prev_cutoff=0, context_window=8_000, aggressive=False)
    assert cutoff > 0
    # Cutoff must NEVER land on a `tool` message
    assert msgs[cutoff]["role"] != "tool"

    comp = {
        "summary": "【目标与约束】完成抓取与检查。",
        "covered_message_count": cutoff,
        "compaction_count": 1,
    }
    wire = build_compacted_wire_messages(
        msgs,
        comp,
        workflow_plan={"goal": "交付测试", "steps": [{"id": "s1", "title": "抓包", "status": "completed"}]},
    )
    assert wire[0]["role"] == "user"
    assert "上下文压缩交接摘要" in wire[0]["content"]
    assert "当前工作流计划" in wire[0]["content"]
    # If tail starts with `user`, an assistant bridge must be inserted to keep strict alternation
    if msgs[cutoff]["role"] == "user":
        assert wire[1]["role"] == "assistant"
        assert wire[2]["role"] == "user"
    # Zero orphaned leading tool messages
    assert wire[1]["role"] != "tool"


def test_auto_compaction_triggers_mid_run_with_llm_summary_and_preserves_messages(tmp_path: Path) -> None:
    store, prov = _make_store_and_provider(tmp_path, context_window=32_000)
    seen_wire_lengths: list[int] = []
    complete_calls = 0

    class _LLM:
        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            seen_wire_lengths.append(len(messages))
            if len(seen_wire_lengths) == 1:
                return NormalizedLLMResponse(
                    content="调用工具",
                    tool_calls=[NormalizedToolCall(id="tc_1", name="task_checkpoint", arguments={"label": "阶段一", "next_action": "继续"})],
                    # Report high real prompt tokens (>= 80% of 32,000 = 25,600) to trigger auto-compaction on step 2
                    usage={"prompt_tokens": 26_800, "completion_tokens": 150},
                )
            return NormalizedLLMResponse(
                content="已基于压缩摘要顺利完成任务。",
                tool_calls=[],
                usage={"prompt_tokens": 9_100, "completion_tokens": 80},
            )

        async def complete(self, _prov: Any, *, system_prompt: str, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            nonlocal complete_calls
            complete_calls += 1
            if "context-compaction" in system_prompt:
                return NormalizedLLMResponse(
                    content="【目标与约束】完成自动压缩验证。\n【已完成与关键结论】阶段一已完成。",
                    tool_calls=[],
                    usage={"prompt_tokens": 1_200, "completion_tokens": 120},
                )
            return NormalizedLLMResponse(content="自动压缩会话", tool_calls=[])

    events: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_LLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, data: events.append(data),
        notifier=_NullNotifier(),
    )

    async def scenario() -> None:
        # Seed prior conversation turns so auto-compaction has earlier history to fold
        store.save_agent_run(
            run_id="run_auto_cmp",
            title="Auto Compact Test",
            provider_id=prov["id"],
            status="completed",
            messages=[
                {"role": "user", "content": "历史第1轮：" + ("需求说明" * 200)},
                {"role": "assistant", "content": "历史第1轮回复：" + ("分析内容" * 200)},
                {"role": "user", "content": "历史第2轮：" + ("补充要求" * 200)},
                {"role": "assistant", "content": "历史第2轮回复：" + ("阶段结论" * 200)},
            ],
            events=[],
        )
        await orch.start_or_continue_run(
            prompt="第3轮执行并触发自动压缩",
            provider_id=prov["id"],
            run_id="run_auto_cmp",
        )
        run = orch.active_runs["run_auto_cmp"]
        assert run.task is not None
        await run.task

        # Original `run.messages` retains ALL original turns (non-destructive!)
        assert len(run.messages) >= 7
        assert run.context_compaction.get("compaction_count") == 1
        assert run.context_compaction.get("trigger") == "auto"
        assert run.context_compaction.get("used_llm") is True
        assert "完成自动压缩验证" in run.context_compaction.get("summary", "")
        assert any(e.get("kind") == "context_compacted" for e in run.events)
        assert complete_calls >= 1

        # Persisted to SQLite compaction_json cleanly
        if run.persist_future is not None:
            await run.persist_future
        saved = store.get_agent_run("run_auto_cmp")
        assert saved is not None
        assert saved["compaction"]["compaction_count"] == 1
        assert "完成自动压缩验证" in saved["compaction"]["summary"]

    asyncio.run(scenario())


def test_overflow_recovery_retries_once_and_falls_back_deterministically(tmp_path: Path) -> None:
    store, prov = _make_store_and_provider(tmp_path, context_window=200_000)
    stream_attempts = 0
    seen_second_call_msgs: list[dict[str, Any]] = []

    class _LLM:
        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            nonlocal stream_attempts
            stream_attempts += 1
            if stream_attempts == 1:
                raise RuntimeError("OpenAI Chat HTTP 400: This model's maximum context length is 32768 tokens (context_length_exceeded)")
            seen_second_call_msgs.extend(messages)
            return NormalizedLLMResponse(content="超限自愈成功。", tool_calls=[], usage={"prompt_tokens": 2000, "completion_tokens": 50})

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            # Simulate summarizer LLM failure -> must gracefully use deterministic fallback!
            raise RuntimeError("summarizer temporarily unreachable")

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_LLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, _data: None,
        notifier=_NullNotifier(),
    )

    async def scenario() -> None:
        store.save_agent_run(
            run_id="run_overflow_rec",
            title="Overflow Recovery",
            provider_id=prov["id"],
            status="completed",
            messages=[
                {"role": "user", "content": "任务目标：抓取站点 A 的登录流程"},
                {"role": "assistant", "content": "已抓取并得到 ev_abc12345 证据"},
                {"role": "user", "content": "继续分析脚本"},
                {"role": "assistant", "content": "已分析完毕"},
            ],
            events=[],
        )
        await orch.start_or_continue_run(prompt="总结输出", provider_id=prov["id"], run_id="run_overflow_rec")
        run = orch.active_runs["run_overflow_rec"]
        assert run.task is not None
        await run.task

        assert stream_attempts == 2
        assert run.status == "completed"
        assert run.context_compaction["trigger"] == "overflow_recovery"
        assert run.context_compaction["used_llm"] is False
        assert "ev_abc12345" in run.context_compaction["summary"]
        assert seen_second_call_msgs[0]["role"] == "user"
        assert "上下文压缩交接摘要" in seen_second_call_msgs[0]["content"]

    asyncio.run(scenario())


def test_manual_compact_http_endpoint_auth_status_codes_and_secret_scrubbing(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    app = create_workbench_app(tmp_path)
    app.state.auth.set_account("admin", "AdminPass123!")
    store: HostStateStore = app.state.store
    prov = store.upsert_provider(
        name="ManualCompactModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="gpt-4.1-mini",
        api_key="sk-manual-secret-99999999",
    )
    vault_item = store.create_vault_entry(
        site="bank.example.com",
        label="Vault Secret",
        account="bob",
        secret="TopSecretPassword!888",
        kind="account",
    )
    assert vault_item["id"]

    store.save_agent_run(
        run_id="run_manual_db",
        title="Manual Compact DB Run",
        provider_id=prov["id"],
        status="completed",
        messages=[
            {"role": "user", "content": "第一轮使用密码 TopSecretPassword!888 进行排查"},
            {"role": "assistant", "content": "第一轮排查结论：接口返回正常"},
            {"role": "user", "content": "第二轮补充验证"},
            {"role": "assistant", "content": "第二轮验证通过"},
        ],
        events=[],
    )

    # Stub LLM complete to fail so deterministic fallback runs offline deterministically
    async def _fail_complete(*_a: Any, **_k: Any) -> NormalizedLLMResponse:
        raise RuntimeError("offline")

    app.state.llm_gw.complete = _fail_complete  # type: ignore[method-assign]

    with TestClient(app) as client:
        # 1. Unauthenticated -> 401
        assert client.post("/api/agent/runs/run_manual_db/compact").status_code == 401

        assert client.post("/api/auth/login", json={"username": "admin", "password": "AdminPass123!"}).status_code == 200

        # 2. Unknown run -> 404
        assert client.post("/api/agent/runs/run_nonexistent/compact").status_code == 404

        # 3. Active running run -> 409
        app.state.orchestrator.active_runs["run_busy"] = ActiveRunState(
            run_id="run_busy",
            title="Busy",
            provider_id=prov["id"],
            status="running",
        )
        assert client.post("/api/agent/runs/run_busy/compact").status_code == 409

        # 4. Completed SQLite run -> 200 + secrets redacted from summary + persisted
        r_ok = client.post("/api/agent/runs/run_manual_db/compact")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["compacted"] is True
        assert body["compaction"]["trigger"] == "manual"
        assert "TopSecretPassword!888" not in body["compaction"]["summary"]
        assert "sk-manual-secret-99999999" not in body["compaction"]["summary"]

        # 5. GET run detail includes redacted compaction state
        r_get = client.get("/api/agent/runs/run_manual_db?include_messages=true&tail_rounds=1")
        assert r_get.status_code == 200
        got = r_get.json()
        assert got["compaction"]["compaction_count"] == 1
        assert "TopSecretPassword!888" not in str(got["compaction"])

        # 6. `scrub_vault_secrets_from_runs` also scrubs `compaction_json`
        store.update_agent_run_compaction(
            "run_manual_db",
            {**got["compaction"], "summary": "leaked TopSecretPassword!888 in summary"},
        )
        scrub_res = store.scrub_vault_secrets_from_runs(run_ids=["run_manual_db"])
        assert scrub_res["scrubbed_runs"] == 1
        reloaded = store.get_agent_run("run_manual_db")
        assert reloaded is not None
        assert "TopSecretPassword!888" not in reloaded["compaction"]["summary"]


def test_interleaved_tool_groups_single_giant_msg_and_deleted_run_never_resurrected(tmp_path: Path) -> None:
    # 1. Interleaved user hint inside parallel tool batch stays ONE atomic group & never emits orphan tool
    interleaved = [
        {"role": "user", "content": "并行检查"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_a", "name": "browser_snapshot", "arguments": {}},
                {"id": "tc_b", "name": "sandbox_exec", "arguments": {"cmd": "ls"}},
            ],
        },
        {"role": "tool", "tool_call_id": "tc_a", "name": "browser_snapshot", "content": '{"ok": true}'},
        {"role": "user", "content": "[提示] 页面出现人机验证"},
        {"role": "tool", "tool_call_id": "tc_b", "name": "sandbox_exec", "content": '{"ok": true}'},
        {"role": "user", "content": "继续下一步"},
        {"role": "assistant", "content": "已完成"},
    ]
    groups = partition_atomic_groups(interleaved, 0)
    # Assistant(tc_a, tc_b) through tool(tc_b) must merge into a single atomic group (1, 5)
    assert (1, 5) in groups
    # Defensively filter orphaned tool if a legacy compaction cursor landed mid-batch at index 3
    wire_orphan_guard = build_compacted_wire_messages(
        interleaved,
        {"summary": "前序摘要", "covered_message_count": 3, "compaction_count": 1},
    )
    assert not any(m.get("role") == "tool" and m.get("tool_call_id") == "tc_b" for m in wire_orphan_guard)

    # 2. Single oversized user message (> 1500 tokens) is foldable instead of deadlocking
    giant_msgs = [
        {"role": "user", "content": "超长日志：" + ("甲" * 12_000)},
        {"role": "assistant", "content": "收到"},
        {"role": "user", "content": "继续"},
    ]
    cutoff = find_compaction_cutoff(giant_msgs, prev_cutoff=0, context_window=32_000, fixed_overhead_tokens=17_500)
    assert cutoff >= 1

    # 3. Overflow detector recognizes Anthropic HTTP 413 request_too_large and rejects 404/500
    assert is_context_overflow_error(LLMHTTPError(413, "HTTP 413: request_too_large: Request exceeds the maximum size"))
    assert not is_context_overflow_error(LLMHTTPError(404, "HTTP 404: model context window endpoint not found"))
    assert not is_context_overflow_error(LLMHTTPError(500, "HTTP 500: internal context length service crash"))

    # 4. Concurrent delete during SQLite manual compaction must NEVER resurrect deleted row
    store, prov = _make_store_and_provider(tmp_path)
    store.save_agent_run(
        run_id="run_del_race",
        title="Delete Race",
        provider_id=prov["id"],
        status="completed",
        messages=[
            {"role": "user", "content": "一"},
            {"role": "assistant", "content": "二"},
            {"role": "user", "content": "三"},
            {"role": "assistant", "content": "四"},
        ],
        events=[],
    )
    events_sent: list[dict[str, Any]] = []

    class _DeletingLLM:
        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            # Delete run while summarizer LLM is in flight
            store.delete_agent_run("run_del_race")
            return NormalizedLLMResponse(content="【目标与约束】摘要", tool_calls=[])

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_DeletingLLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, d: events_sent.append(d),
        notifier=_NullNotifier(),
    )

    async def _run_race() -> None:
        try:
            await orch.compact_run_context("run_del_race")
            raise AssertionError("expected KeyError when run deleted mid-compact")
        except KeyError:
            pass
        # Row stays deleted, no phantom WS events broadcast, lock cleaned up
        assert store.get_agent_run("run_del_race") is None
        assert events_sent == []
        assert "run_del_race" not in orch._manual_compact_locks

    asyncio.run(_run_race())


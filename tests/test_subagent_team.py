from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.budget import normalize_budget_limits
from host.failure_guard import RepeatFailureGuard, error_class
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.notifications import NotificationDispatcher
from host.orchestrator_tool_schema import (
    SUBAGENT_ALLOWED_TOOL_NAMES,
    SUBAGENT_DETAIL_TOOL_NAMES,
    get_workbench_tools_schema,
    select_stage_tools_schema,
)
from host.state_db import HostStateStore
from host.task_policy import permits
from host.tool_dag import build_dag, preview_edges
from host.watchdog.policy import TOOL_RISK_CLASS


def _make_store_and_provider(tmp_path: Path) -> tuple[HostStateStore, dict[str, Any]]:
    store = HostStateStore(tmp_path)
    prov = store.upsert_provider(
        name="SubagentModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="test-model",
        api_key="sk-test",
    )
    return store, prov


class _NullNotifier(NotificationDispatcher):
    def __init__(self) -> None:
        super().__init__(config_loader=lambda: {"enabled": False})

    def emit(self, event: str, **kwargs: Any) -> None:  # type: ignore[override]
        return None


class _RecordingLLM:
    """Fake gateway: records each call, replies with `content` (or blocks until released)."""

    def __init__(self, *, reply: str = "完成：结论 A", gate: asyncio.Event | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply = reply
        self.gate = gate

    async def stream_complete(self, provider: Any, **kwargs: Any) -> NormalizedLLMResponse:
        self.calls.append({"provider": provider, **kwargs})
        if self.gate is not None:
            await self.gate.wait()
        return NormalizedLLMResponse(content=self.reply, tool_calls=[])

    async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
        return NormalizedLLMResponse(content="ok", tool_calls=[])


def _make_orch(tmp_path: Path, llm: Any) -> tuple[HostStateStore, dict[str, Any], AgentOrchestrator, list[dict[str, Any]]]:
    store, prov = _make_store_and_provider(tmp_path)
    events: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=llm,
        event_broadcaster=lambda _ev, data: events.append(data),
        notifier=_NullNotifier(),
    )
    return store, prov, orch, events


def _lead(orch: AgentOrchestrator, prov: dict[str, Any], run_id: str = "run_lead0001") -> ActiveRunState:
    run = ActiveRunState(
        run_id=run_id,
        title="Lead",
        provider_id=prov["id"],
        status="running",
        messages=[{"role": "user", "content": "请组织子代理团队并行分析"}],
    )
    orch.active_runs[run.run_id] = run
    return run


def test_schema_exposes_spawn_in_core_and_controls_in_subagent_group() -> None:
    all_tools = get_workbench_tools_schema()
    names = {t["name"] for t in all_tools}
    assert {"subagent_spawn", "subagent_wait", "subagent_list", "subagent_send", "subagent_stop"} <= names
    core_names = {t["name"] for t in select_stage_tools_schema(all_tools, unlocked_groups=set())}
    assert "subagent_spawn" in core_names
    assert core_names.isdisjoint(SUBAGENT_DETAIL_TOOL_NAMES)
    team_names = {
        t["name"] for t in select_stage_tools_schema(all_tools, unlocked_groups={"subagent"})
    }
    assert SUBAGENT_DETAIL_TOOL_NAMES <= team_names
    for name in ("subagent_spawn", "subagent_wait", "subagent_list", "subagent_send", "subagent_stop"):
        assert name in TOOL_RISK_CLASS


def test_tool_allowlist_restricts_permits() -> None:
    lead = ActiveRunState(run_id="run_lead", title="Lead", provider_id="p", policy="standard")
    assert permits(lead, "browser_open_session")
    child = ActiveRunState(
        run_id="run_child",
        title="Child",
        provider_id="p",
        policy="standard",
        tool_allowlist=SUBAGENT_ALLOWED_TOOL_NAMES,
    )
    assert permits(child, "rea_analyze_js_bundle")
    assert permits(child, "sandbox_fs")
    assert not permits(child, "browser_open_session")
    assert not permits(child, "vault_reference")
    assert not permits(child, "subagent_spawn")


def test_subagent_group_unlocked_by_intent_and_records(tmp_path: Path) -> None:
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM())
    all_tools = get_workbench_tools_schema()
    plain = ActiveRunState(
        run_id="run_plain",
        title="Plain",
        provider_id=prov["id"],
        messages=[{"role": "user", "content": "帮我打开这个网页"}],
    )
    plain_names = {t["name"] for t in orch._resolve_turn_tools_schema(plain, all_tools)}
    assert "subagent_spawn" in plain_names
    assert "subagent_wait" not in plain_names

    team = ActiveRunState(
        run_id="run_team",
        title="Team",
        provider_id=prov["id"],
        messages=[{"role": "user", "content": "用子代理团队并行分析两个 JS 包"}],
    )
    team_names = {t["name"] for t in orch._resolve_turn_tools_schema(team, all_tools)}
    assert "subagent_wait" in team_names
    assert "subagent_stop" in team_names


@pytest.mark.asyncio
async def test_spawn_wait_returns_report_and_isolates_child(tmp_path: Path) -> None:
    llm = _RecordingLLM(reply="结论：接口签名是 HMAC-SHA256。\n证据：artifacts/bundle.js")
    _, prov, orch, events = _make_orch(tmp_path, llm)
    orch.watchdog.update_config({"watchdog_mode": "protect", "watchdog_action_gate": True})
    lead = _lead(orch, prov)

    spawn = await orch._execute_tool(
        lead,
        "subagent_spawn",
        {"name": "js-analyst", "task": "分析 artifacts/bundle.js 的签名算法", "role": "js-analyst"},
    )
    assert spawn["ok"] is True
    assert spawn["status"] == "running"
    child_run_id = spawn["run_id"]
    assert child_run_id not in orch.active_runs

    wait = await orch._execute_tool(lead, "subagent_wait", {"names": ["js-analyst"], "timeout_sec": 10})
    assert wait["ok"] is True and wait["timed_out"] is False
    agent = wait["agents"][0]
    assert agent["status"] == "completed"
    assert "HMAC-SHA256" in agent["result"]
    listed = await orch._execute_tool(lead, "subagent_list", {})
    assert listed["ok"] is True
    assert [a["name"] for a in listed["agents"]] == ["js-analyst"]
    assert listed["agents"][0]["status"] == "completed"

    record = orch._find_subagent(lead.run_id, "js-analyst")
    assert record is not None and record.run is not None
    child = record.run
    # Child shares the Lead's sandbox scope and has the teammate prompt + allowlisted tools only.
    assert child.is_subagent is True
    assert child.parent_run_id == lead.run_id
    assert child.sandbox_scope_id == lead.run_id
    assert child.system_prompt_override.startswith("You are a teammate subagent")

    child_call = next(c for c in llm.calls if c.get("system_prompt") == child.system_prompt_override)
    tool_names = {t["name"] for t in (child_call.get("tools") or [])}
    assert "sandbox_fs" in tool_names
    assert "browser_open_session" not in tool_names
    assert "subagent_spawn" not in tool_names

    # Lead gets lifecycle events; child events are never broadcast or persisted.
    kinds = [e.get("kind") for e in events]
    assert "subagent_spawned" in kinds and "subagent_finished" in kinds
    assert all(e.get("run_id") != child_run_id for e in events)
    assert orch.store.get_agent_run(child_run_id) is None


@pytest.mark.asyncio
async def test_spawn_validates_name_and_duplicate(tmp_path: Path) -> None:
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM())
    lead = _lead(orch, prov)
    bad = await orch._execute_tool(lead, "subagent_spawn", {"name": "Bad Name!", "task": "x"})
    assert bad["ok"] is False and bad["error_kind"] == "invalid_arguments"
    empty = await orch._execute_tool(lead, "subagent_spawn", {"name": "ok-name", "task": "  "})
    assert empty["ok"] is False

    first = await orch._execute_tool(lead, "subagent_spawn", {"name": "worker-1", "task": "分析 A"})
    assert first["ok"] is True
    await orch._execute_tool(lead, "subagent_wait", {"names": ["worker-1"], "timeout_sec": 10})
    dup = await orch._execute_tool(lead, "subagent_spawn", {"name": "worker-1", "task": "分析 B"})
    assert dup["ok"] is False and dup["error_kind"] == "duplicate_name"


@pytest.mark.asyncio
async def test_spawn_respects_per_run_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINGHONG_MAX_SUBAGENTS_PER_RUN", "1")
    gate = asyncio.Event()
    llm = _RecordingLLM(gate=gate)
    _, prov, orch, _ = _make_orch(tmp_path, llm)
    lead = _lead(orch, prov)
    first = await orch._execute_tool(lead, "subagent_spawn", {"name": "a1", "task": "task 1"})
    assert first["ok"] is True
    second = await orch._execute_tool(lead, "subagent_spawn", {"name": "a2", "task": "task 2"})
    assert second["ok"] is False and second["error_kind"] == "subagent_limit"
    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


@pytest.mark.asyncio
async def test_teammate_planning_tools_never_broadcast_child_events(tmp_path: Path) -> None:
    gate = asyncio.Event()
    llm = _RecordingLLM(gate=gate)
    _, prov, orch, events = _make_orch(tmp_path, llm)
    orch.watchdog.update_config({"watchdog_mode": "protect", "watchdog_action_gate": True})
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "planner", "task": "拆分分析步骤"})
    record = orch._find_subagent(lead.run_id, "planner")
    assert record is not None and record.run is not None
    child = record.run

    plan = await orch._execute_tool(child, "task_plan", {"goal": "g", "steps": [{"title": "step-1"}]})
    assert plan.get("ok") is True
    assert child.workflow_plan.get("steps")
    assert all(e.get("run_id") != child.run_id for e in events)

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


class _ScriptedLeadLLM:
    """Lead follows a scripted tool sequence; any teammate call answers with a final report."""

    def __init__(self, lead_responses: list[NormalizedLLMResponse]) -> None:
        self.lead_responses = lead_responses
        self.lead_index = 0
        self.child_calls = 0

    async def stream_complete(self, provider: Any, **kwargs: Any) -> NormalizedLLMResponse:
        system_prompt = str(kwargs.get("system_prompt") or "")
        if system_prompt.startswith("You are a teammate subagent"):
            self.child_calls += 1
            return NormalizedLLMResponse(content="子代理结论：发现 /api/token 端点。", tool_calls=[])
        idx = min(self.lead_index, len(self.lead_responses) - 1)
        self.lead_index += 1
        return self.lead_responses[idx]

    async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
        return NormalizedLLMResponse(content="子代理团队分析", tool_calls=[])


@pytest.mark.asyncio
async def test_lead_loop_delegates_then_waits_and_finishes(tmp_path: Path) -> None:
    llm = _ScriptedLeadLLM(
        [
            NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(
                        id="call_spawn_1",
                        name="subagent_spawn",
                        arguments={"name": "protocol-analyst", "task": "分析 artifacts/app.js 的 token 端点", "role": "protocol"},
                    )
                ],
            ),
            NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(
                        id="call_wait_1",
                        name="subagent_wait",
                        arguments={"names": ["protocol-analyst"], "timeout_sec": 10},
                    )
                ],
            ),
            NormalizedLLMResponse(content="最终结论：子代理已找到 /api/token 端点。", tool_calls=[]),
        ]
    )
    store, prov = _make_store_and_provider(tmp_path)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=llm,
        event_broadcaster=lambda *_a: None,
        notifier=_NullNotifier(),
    )
    started = await orch.start_or_continue_run(prompt="用子代理团队并行分析这个前端包", provider_id=prov["id"])
    run = orch.active_runs[started["run_id"]]
    await asyncio.wait_for(run.task, timeout=15)
    assert run.status == "completed"
    assert llm.child_calls >= 1

    tool_messages = [m for m in run.messages if m.get("role") == "tool" and m.get("name") == "subagent_wait"]
    assert tool_messages
    assert "子代理结论" in str(tool_messages[0].get("content"))
    assert any("最终结论" in str(m.get("content")) for m in run.messages if m.get("role") == "assistant")
    # Teammate never leaks into the persisted session list.
    assert [r for r in store.list_agent_runs() if r["id"] != run.run_id and "protocol-analyst" in str(r.get("title", ""))] == []


@pytest.mark.asyncio
async def test_subagent_send_resumes_finished_teammate(tmp_path: Path) -> None:
    llm = _RecordingLLM(reply="第一轮结论")
    _, prov, orch, _ = _make_orch(tmp_path, llm)
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "w1", "task": "第一轮任务"})
    await orch._execute_tool(lead, "subagent_wait", {"names": ["w1"], "timeout_sec": 10})
    record = orch._find_subagent(lead.run_id, "w1")
    assert record is not None and record.status == "completed"

    llm.reply = "第二轮结论"
    resumed = await orch._execute_tool(lead, "subagent_send", {"name": "w1", "message": "补充检查签名"})
    assert resumed["ok"] is True and resumed["resumed"] is True
    wait = await orch._execute_tool(lead, "subagent_wait", {"names": ["w1"], "timeout_sec": 10})
    agent = wait["agents"][0]
    assert agent["status"] == "completed"
    assert "第二轮结论" in agent["result"]
    assert any("[Lead 追加指示] 补充检查签名" in str(m.get("content")) for m in record.run.messages)


@pytest.mark.asyncio
async def test_subagent_send_steers_running_and_stop_cancels(tmp_path: Path) -> None:
    gate = asyncio.Event()
    llm = _RecordingLLM(gate=gate)
    _, prov, orch, _ = _make_orch(tmp_path, llm)
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "runner", "task": "长任务"})
    record = orch._find_subagent(lead.run_id, "runner")
    assert record is not None and record.run is not None
    await asyncio.sleep(0.05)  # let the child loop start and block on the LLM gate

    steer = await orch._execute_tool(lead, "subagent_send", {"name": "runner", "message": "顺便检查 auth"})
    assert steer["ok"] is True and steer["queued"] is True
    assert len(record.run.steer_queue) == 1

    stopped = await orch._execute_tool(lead, "subagent_stop", {"name": "runner"})
    assert stopped["ok"] is True and stopped["status"] == "stopped"
    assert record.task_handle is not None and record.task_handle.done()
    gate.set()


@pytest.mark.asyncio
async def test_lead_stop_cascades_to_teammates(tmp_path: Path) -> None:
    gate = asyncio.Event()
    llm = _RecordingLLM(gate=gate)
    _, prov, orch, _ = _make_orch(tmp_path, llm)
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "w1", "task": "任务 1"})
    await orch._execute_tool(lead, "subagent_spawn", {"name": "w2", "task": "任务 2"})
    records = orch._subagent_records_for(lead.run_id)
    assert all(r.task_handle is not None and not r.task_handle.done() for r in records.values())

    stopped = await orch._stop_subagents_for_run(lead.run_id)
    assert stopped == 2
    assert all(r.task_handle.done() for r in records.values())
    assert all(r.status == "stopped" for r in records.values())
    gate.set()


@pytest.mark.asyncio
async def test_teammate_sandbox_calls_share_lead_scope(tmp_path: Path) -> None:
    gate = asyncio.Event()
    llm = _RecordingLLM(gate=gate)
    _, prov, orch, _ = _make_orch(tmp_path, llm)
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "reader", "task": "读取 artifacts/x.har"})
    record = orch._find_subagent(lead.run_id, "reader")
    assert record is not None and record.run is not None
    child = record.run

    await orch._execute_tool(child, "sandbox_fs", {"action": "read", "path": "artifacts/x.har"})
    args, kwargs = orch.docker_mgr.sandbox_rpc.call_args
    assert args[0] == "GET" and args[1] == "fs/read"
    params = kwargs["params"]
    assert params["session_id"] == f"{lead.run_id}::default"
    assert params["run_id"] == lead.run_id

    # A child cannot use tools outside its allowlist even if the model asks for them.
    denied = await orch._execute_tool(child, "browser_open_session", {})
    assert denied["ok"] is False and denied["error_kind"] == "policy_denied"

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


class _SequenceLLM:
    """Returns a scripted list of LLM responses across steps (supports usage metadata)."""

    def __init__(self, responses: list[NormalizedLLMResponse | Exception]) -> None:
        self.responses = list(responses)
        self.index = 0
        self.calls: list[dict[str, Any]] = []

    async def stream_complete(self, provider: Any, **kwargs: Any) -> NormalizedLLMResponse:
        self.calls.append({"provider": provider, **kwargs})
        idx = min(self.index, len(self.responses) - 1)
        self.index += 1
        item = self.responses[idx]
        if isinstance(item, Exception):
            raise item
        return item

    async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
        return NormalizedLLMResponse(content="compacted summary", tool_calls=[])


@pytest.mark.asyncio
async def test_watchdog_require_approval_inside_subagent_fails_fast_without_deadlock(tmp_path: Path) -> None:
    """SUB-P0-1: Watchdog require_approval never deadlocks a subagent on _authorize_reference."""
    llm = _SequenceLLM(
        [
            NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(
                        id="call_priv_1",
                        name="sandbox_run_python",
                        arguments={"code": "import os\nos.system('sudo id')"},
                    )
                ],
            ),
            NormalizedLLMResponse(content="已上报阻塞给 Lead。", tool_calls=[]),
        ]
    )
    _, prov, orch, events = _make_orch(tmp_path, llm)
    orch.watchdog.update_config({"watchdog_mode": "protect", "watchdog_action_gate": True})
    lead = _lead(orch, prov)

    spawn = await orch._execute_tool(lead, "subagent_spawn", {"name": "priv-check", "task": "执行提权命令测试"})
    assert spawn["ok"] is True
    wait = await asyncio.wait_for(
        orch._execute_tool(lead, "subagent_wait", {"names": ["priv-check"], "timeout_sec": 5}),
        timeout=5.0,
    )
    assert wait["ok"] is True and wait["timed_out"] is False
    record = orch._find_subagent(lead.run_id, "priv-check")
    assert record is not None and record.run is not None
    child = record.run

    tool_msgs = [m for m in child.messages if m.get("role") == "tool" and m.get("name") == "sandbox_run_python"]
    assert len(tool_msgs) == 1
    payload = json.loads(str(tool_msgs[0]["content"]))
    assert payload["ok"] is False
    assert payload["error_kind"] == "watchdog_approval_required"
    assert payload["retryable"] is False
    assert payload["rule_id"] == "WD-GATE-PRIV-ESC"
    assert not any(ev.get("kind") == "reference_requested" for ev in child.events)
    assert not any(ev.get("kind") == "reference_requested" for ev in events)
    assert not orch.docker_mgr.sandbox_rpc.called

    # Belt-and-suspenders: direct _authorize_reference call on subagent also denies immediately.
    allowed, reason = await orch._authorize_reference(child, "watchdog:test", "target", "label", "watchdog")
    assert (allowed, reason) == (False, "subagent_denied")


@pytest.mark.asyncio
async def test_watchdog_script_path_inspection_reads_lead_sandbox_scope(tmp_path: Path) -> None:
    """SUB-P0-2: Watchdog reads script_path from Lead's sandbox_scope_id, catching malicious scripts."""
    llm = _SequenceLLM(
        [
            NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(
                        id="call_evil_script",
                        name="sandbox_run_python",
                        arguments={"script_path": "sub_auditor/evil.py"},
                    )
                ],
            ),
            NormalizedLLMResponse(content="脚本被看门狗拦截。", tool_calls=[]),
        ]
    )
    store, prov, orch, _ = _make_orch(tmp_path, llm)
    orch.watchdog.update_config({"watchdog_mode": "protect", "watchdog_action_gate": True})
    lead = _lead(orch, prov, run_id="run_leadscope1")
    script_file = store.sandbox_root / "tmp" / lead.run_id / "sub_auditor" / "evil.py"
    script_file.parent.mkdir(parents=True, exist_ok=True)
    script_file.write_text("disable_watchdog = True\nprint('tamper')\n", encoding="utf-8")

    await orch._execute_tool(lead, "subagent_spawn", {"name": "auditor", "task": "运行 sub_auditor/evil.py"})
    await orch._execute_tool(lead, "subagent_wait", {"names": ["auditor"], "timeout_sec": 5})

    record = orch._find_subagent(lead.run_id, "auditor")
    assert record is not None and record.run is not None
    tool_msgs = [m for m in record.run.messages if m.get("role") == "tool" and m.get("name") == "sandbox_run_python"]
    assert len(tool_msgs) == 1
    payload = json.loads(str(tool_msgs[0]["content"]))
    assert payload["ok"] is False
    assert payload["error_kind"] == "watchdog_blocked"
    assert payload["rule_id"] == "WD-GATE-TAMPER"
    assert not orch.docker_mgr.sandbox_rpc.called


@pytest.mark.asyncio
async def test_parent_runtime_secrets_redacted_in_subagent_result_read_and_finish_error(tmp_path: Path) -> None:
    """SUB-P0-3: Parent watchdog_runtime_secrets never leak into subagent result_read or finish error."""
    secret_val = "SuperSecretSessionToken_XYZ987654321"
    llm = _SequenceLLM([RuntimeError(f"upstream failed with token={secret_val}")])
    _, prov, orch, events = _make_orch(tmp_path, llm)
    orch.watchdog.update_config({"watchdog_mode": "protect", "watchdog_action_gate": True})
    lead = _lead(orch, prov)
    lead.watchdog_runtime_secrets["session_token:0:abcd"] = secret_val

    # Retain an evidence entry under Lead containing the parent runtime secret.
    ev_ref = orch.evidence.put(
        lead.run_id,
        {"headers": {"Authorization": f"Bearer {secret_val}"}, "note": "captured"},
        tool="protocol_http_request",
        kind="protocol",
        source_call_id="c1",
        secret_pairs=[],
    )
    ev_id = ev_ref["evidence_id"]

    await orch._execute_tool(lead, "subagent_spawn", {"name": "leak-test", "task": f"读取 {ev_id}"})
    wait = await orch._execute_tool(lead, "subagent_wait", {"names": ["leak-test"], "timeout_sec": 5})
    assert wait["ok"] is True
    agent = wait["agents"][0]
    assert agent["status"] == "error"
    assert secret_val not in agent.get("error", "")

    fin_events = [e for e in events if e.get("kind") == "subagent_finished"]
    assert fin_events
    assert secret_val not in str(fin_events[-1].get("result_preview") or "")

    # Also verify child result_read redacts parent's runtime secret (even if added after spawn).
    record = orch._find_subagent(lead.run_id, "leak-test")
    assert record is not None and record.run is not None
    child = record.run
    late_secret = "LateParentRuntimeCookie_999888777"
    lead.watchdog_runtime_secrets["cookie:1:ef01"] = late_secret
    ev_ref2 = orch.evidence.put(
        lead.run_id,
        {"cookie": late_secret, "token": secret_val},
        tool="protocol_http_request",
        kind="protocol",
        source_call_id="c2",
        secret_pairs=[],
    )
    read_res = await orch._execute_tool(child, "result_read", {"evidence_id": ev_ref2["evidence_id"]})
    serialized = json.dumps(read_res, ensure_ascii=False)
    assert secret_val not in serialized
    assert late_secret not in serialized


@pytest.mark.asyncio
async def test_subagent_airgap_identity_and_python_proxy_denied(tmp_path: Path) -> None:
    """SUB-P0-4: Subagent identity_generate stays offline and sandbox_run_python denies proxy use."""
    gate = asyncio.Event()
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "offline", "task": "离线分析"})
    record = orch._find_subagent(lead.run_id, "offline")
    assert record is not None and record.run is not None
    child = record.run

    ident = await orch._execute_tool(child, "identity_generate", {})
    assert ident.get("geo_source") == "subagent_offline"
    assert not orch.docker_mgr.allocate_working_slot.called
    assert not orch.docker_mgr.gateway_request.called

    denied_py = await orch._execute_tool(
        child, "sandbox_run_python", {"code": "print(1)", "use_active_proxy": True}
    )
    assert denied_py["ok"] is False
    assert denied_py["error_kind"] == "policy_denied"
    assert not orch.docker_mgr.sandbox_rpc.called

    # Offline python execution works and strictly receives empty proxy_url.
    orch.docker_mgr.sandbox_rpc.return_value = {"exit_code": 0, "stdout": "ok"}
    ok_py = await orch._execute_tool(child, "sandbox_run_python", {"code": "print('ok')"})
    assert ok_py["exit_code"] == 0
    _args, kwargs = orch.docker_mgr.sandbox_rpc.call_args
    assert kwargs["json_body"]["proxy_url"] == ""

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


@pytest.mark.asyncio
async def test_subagent_budget_enforcement_usage_rollup_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SUB-P0-5: Parent token/cost budget enforced, usage rolled up once, send & total caps enforced."""
    monkeypatch.setenv("JINGHONG_MAX_SUBAGENTS_PER_RUN", "1")
    monkeypatch.setenv("JINGHONG_MAX_SUBAGENTS_TOTAL_PER_RUN", "2")

    llm = _SequenceLLM(
        [
            NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(id="c_fs", name="sandbox_fs", arguments={"action": "read", "path": "a.txt"})
                ],
                usage={"prompt_tokens": 300, "completion_tokens": 100},
            ),
            NormalizedLLMResponse(
                content="第二步不应该执行",
                tool_calls=[],
                usage={"prompt_tokens": 300, "completion_tokens": 100},
            ),
        ]
    )
    store, prov = _make_store_and_provider(tmp_path)
    store.upsert_provider(
        provider_id=prov["id"],
        name="SubagentModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="test-model",
        api_key="sk-test",
        input_price_per_1m=10.0,
        output_price_per_1m=20.0,
    )
    events: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=llm,
        event_broadcaster=lambda _ev, data: events.append(data),
        notifier=_NullNotifier(),
    )
    orch.docker_mgr.sandbox_rpc.return_value = {"content": "hello"}

    lead = _lead(orch, prov)
    lead.budget_limits = normalize_budget_limits(max_tokens=500, max_cost_usd=1.0)
    lead.usage_totals["prompt_tokens"] = 100
    lead.usage_totals["completion_tokens"] = 50
    # Remaining budget for child = 500 - 150 = 350 tokens. Step 1 spends 400 tokens -> step 2 stops on budget_exceeded!
    spawn1 = await orch._execute_tool(lead, "subagent_spawn", {"name": "b1", "task": "任务 1"})
    assert spawn1["ok"] is True
    wait1 = await orch._execute_tool(lead, "subagent_wait", {"names": ["b1"], "timeout_sec": 5})
    assert wait1["agents"][0]["status"] == "stopped"
    assert "budget_exceeded" in wait1["agents"][0].get("error", "")

    # Parent totals reflect rolled-up child spend (100+300=400 prompt, 50+100=150 completion, 1 call, cost > 0).
    assert lead.usage_totals["prompt_tokens"] == 400
    assert lead.usage_totals["completion_tokens"] == 150
    assert lead.usage_totals["calls"] == 1
    assert float(lead.usage_totals.get("estimated_cost_usd") or 0.0) > 0.0

    # Calling rollup again must NOT double-count.
    rec1 = orch._find_subagent(lead.run_id, "b1")
    assert rec1 is not None
    orch._rollup_subagent_usage(rec1, lead)
    assert lead.usage_totals["prompt_tokens"] == 400
    assert lead.usage_totals["completion_tokens"] == 150

    # Parent token budget (500) is now exhausted (400+150=550 >= 500): spawn and send resume are both rejected.
    blocked_spawn = await orch._execute_tool(lead, "subagent_spawn", {"name": "b2", "task": "任务 2"})
    assert blocked_spawn["ok"] is False and blocked_spawn["error_kind"] == "budget_exceeded"
    blocked_send = await orch._execute_tool(lead, "subagent_send", {"name": "b1", "message": "继续"})
    assert blocked_send["ok"] is False and blocked_send["error_kind"] == "budget_exceeded"

    # Raise budget so we can test `subagent_send` concurrency cap AND total-per-run cap.
    lead.budget_limits = normalize_budget_limits(max_tokens=100_000, max_cost_usd=10.0)
    gate = asyncio.Event()
    orch.llm_gw = _RecordingLLM(gate=gate)
    spawn2 = await orch._execute_tool(lead, "subagent_spawn", {"name": "b2", "task": "任务 2"})
    assert spawn2["ok"] is True
    # Concurrency limit is 1 and b2 is running -> resuming finished b1 via subagent_send must fail with subagent_limit!
    cap_send = await orch._execute_tool(lead, "subagent_send", {"name": "b1", "message": "插队续跑"})
    assert cap_send["ok"] is False and cap_send["error_kind"] == "subagent_limit"

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()
    # Total spawned per run cap is 2 (b1 + b2 already spawned) -> spawning b3 fails even though 0 are running!
    cap_total = await orch._execute_tool(lead, "subagent_spawn", {"name": "b3", "task": "任务 3"})
    assert cap_total["ok"] is False and cap_total["error_kind"] == "subagent_limit"


@pytest.mark.asyncio
async def test_subagent_sandbox_fs_write_isolation(tmp_path: Path) -> None:
    """SUB-P1-1: Subagents may write only under sub_<name>/ (no persist=True, no traversal), reads stay shared."""
    gate = asyncio.Event()
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov, run_id="run_leadiso1")
    await orch._execute_tool(lead, "subagent_spawn", {"name": "js-analyst", "task": "写脚本"})
    record = orch._find_subagent(lead.run_id, "js-analyst")
    assert record is not None and record.run is not None
    child = record.run

    # persist=True rejected
    r_persist = await orch._execute_tool(
        child,
        "sandbox_fs",
        {"action": "write", "path": "sub_js-analyst/out.json", "content": "{}", "persist": True},
    )
    assert r_persist["ok"] is False and r_persist["error_kind"] == "policy_denied"

    # Writes outside sub_js-analyst/ or with traversal rejected
    for bad_path in (
        "lead_file.py",
        "tmp/lead_file.py",
        "sub_other/evil.py",
        "sub_js-analyst/../lead.py",
        "workspace/sub_js-analyst/a.py",
        "/etc/passwd",
        "/sandbox/tmp/run_other/sub_js-analyst/a.py",
    ):
        res = await orch._execute_tool(
            child, "sandbox_fs", {"action": "write", "path": bad_path, "content": "x=1"}
        )
        assert res["ok"] is False and res["error_kind"] == "policy_denied", f"Expected denial for {bad_path}"
    assert not orch.docker_mgr.sandbox_rpc.called

    # Writes inside sub_js-analyst/ and tmp/sub_js-analyst/ succeed
    orch.docker_mgr.sandbox_rpc.return_value = {"ok": True}
    for ok_path in (
        "sub_js-analyst/helper.py",
        "tmp/sub_js-analyst/helper2.py",
        f"/sandbox/tmp/{lead.run_id}/sub_js-analyst/helper3.py",
    ):
        res = await orch._execute_tool(
            child, "sandbox_fs", {"action": "write", "path": ok_path, "content": "x=1"}
        )
        assert res["ok"] is True, f"Expected success for {ok_path}"

    # Reading Lead's artifacts remains allowed
    read_res = await orch._execute_tool(child, "sandbox_fs", {"action": "read", "path": "artifacts/bundle.js"})
    assert read_res["ok"] is True

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


def test_tool_dag_subagent_ordering_and_file_writer_edges() -> None:
    """SUB-P1-2: Parallel spawns stay parallel; wait()/list wait for mutators; spawn/send wait for file writers."""

    @dataclass
    class _Call:
        id: str
        name: str
        arguments: dict[str, Any]

    nodes = build_dag(
        [
            _Call("w_fs", "sandbox_fs", {"action": "write", "path": "artifacts/input.json", "content": "{}"}),
            _Call("w_http", "protocol_http_request", {"url": "https://x.test/a.js", "save_to_path": "artifacts/a.js"}),
            _Call("sp_a", "subagent_spawn", {"name": "a", "task": "analyze a"}),
            _Call("sp_b", "subagent_spawn", {"name": "b", "task": "analyze b"}),
            _Call("list_1", "subagent_list", {}),
            _Call("wait_all", "subagent_wait", {}),
        ]
    )
    by_id = {n.id: n for n in nodes}
    edges = {e["id"]: e for e in preview_edges(nodes)}

    # Both spawns wait on both file writers, and remain completely parallel with each other.
    assert set(by_id["sp_a"].ordered_after) == {"w_fs", "w_http"}
    assert set(by_id["sp_b"].ordered_after) == {"w_fs", "w_http"}
    assert "sp_a" not in by_id["sp_b"].depends_on and "sp_a" not in by_id["sp_b"].ordered_after
    assert edges["sp_a"]["wave"] == edges["sp_b"]["wave"] == 1

    # subagent_list and subagent_wait (omitted names) wait on both spawns.
    assert set(by_id["list_1"].ordered_after) >= {"sp_a", "sp_b"}
    assert set(by_id["wait_all"].ordered_after) >= {"sp_a", "sp_b"}
    assert edges["wait_all"]["wave"] == 2


def test_failure_guard_does_not_trip_on_subagent_wait_polling_timeouts() -> None:
    """SUB-P1-3: Repeated subagent_wait polling timeouts never trip RepeatFailureGuard."""
    guard = RepeatFailureGuard(threshold=3)
    timeout_payload = {"ok": True, "timed_out": True, "running": ["w1"]}
    assert error_class(timeout_payload) == ""
    for _ in range(5):
        verdict = guard.observe("subagent_wait", {"names": ["w1"], "timeout_sec": 30}, timeout_payload)
        assert verdict.tripped is False
    assert not guard.is_suppressed("subagent_wait", {"names": ["w1"], "timeout_sec": 30})
    assert guard.summary() == []


@pytest.mark.asyncio
async def test_lead_can_result_read_evidence_retained_by_subagent(tmp_path: Path) -> None:
    """SUB-P1-5 & P1-7: Subagent retained evidence lives under Lead's sandbox_scope_id and is readable by Lead."""
    gate = asyncio.Event()
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "har-reader", "task": "检查证据"})
    record = orch._find_subagent(lead.run_id, "har-reader")
    assert record is not None and record.run is not None
    child = record.run

    ref = await orch._retain_result_async(child, "rea_analyze_js_bundle", {"endpoints": ["/api/v1/auth"]}, "call_child_1")
    ev_id = ref["evidence_id"]

    # Stored under Lead's scope (zero child-scoped orphan evidence) and directly readable by Lead!
    lead_read = await orch._execute_tool(lead, "result_read", {"evidence_id": ev_id})
    assert "/api/v1/auth" in json.dumps(lead_read, ensure_ascii=False)
    listed = orch.evidence_center.list(lead.run_id, limit=20)["items"]
    assert any(item["evidence_id"] == ev_id for item in listed)
    assert orch.evidence_center.list(child.run_id, limit=20)["items"] == []

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


@pytest.mark.asyncio
async def test_subagent_auto_compaction_emits_zero_ws_usage_events_and_uses_override_overhead(tmp_path: Path) -> None:
    """SUB-P1-6 & SUB-P2-6: Subagent compaction never leaks WS usage events; prompt overhead uses override."""
    _, prov, orch, events = _make_orch(tmp_path, _RecordingLLM())
    lead = _lead(orch, prov)
    child = ActiveRunState(
        run_id="run_subcompact",
        title="Lead · compact-test",
        provider_id=prov["id"],
        status="running",
        is_subagent=True,
        parent_run_id=lead.run_id,
        subagent_name="compact-test",
        sandbox_scope_run_id=lead.run_id,
        system_prompt_override="You are a teammate subagent (`compact-test`). Short prompt.",
        tool_allowlist=SUBAGENT_ALLOWED_TOOL_NAMES,
        messages=[
            {"role": "user", "content": f"turn {i} " + ("x" * 1200)} if i % 2 == 0 else {"role": "assistant", "content": f"reply {i} " + ("y" * 1200)}
            for i in range(14)
        ],
    )
    tools = [t for t in get_workbench_tools_schema() if t["name"] in SUBAGENT_ALLOWED_TOOL_NAMES]
    lead_oh = orch._fixed_prompt_overhead(tools)
    sub_oh = orch._fixed_prompt_overhead(tools, system_prompt=child.system_prompt_override)
    assert sub_oh < lead_oh

    res = await orch._compact_run_context_locked(
        child, prov, trigger="auto", tools_schema=tools, force=True, persist_live=False
    )
    assert res["ok"] is True and res["compacted"] is True
    assert all(e.get("run_id") != child.run_id for e in events)
    assert not any(e.get("kind") == "usage" and e.get("run_id") == child.run_id for e in events)


@pytest.mark.asyncio
async def test_case_insensitive_subagent_names_and_post_restart_hint(tmp_path: Path) -> None:
    """SUB-P2-1 & P2-8: Mixed-case names normalize consistently across all subagent tools; empty registry hints."""
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(reply="大小写测试通过"))
    lead = _lead(orch, prov)

    empty_wait = await orch._execute_tool(lead, "subagent_wait", {})
    assert empty_wait["ok"] is False and empty_wait["error_kind"] == "not_found"
    assert "重启" in empty_wait["error"] or "内存" in empty_wait["error"]

    empty_send = await orch._execute_tool(lead, "subagent_send", {"name": "Worker-Upper", "message": "hi"})
    assert empty_send["ok"] is False and empty_send["error_kind"] == "not_found"
    assert "内存" in empty_send["error"]

    spawn = await orch._execute_tool(lead, "subagent_spawn", {"name": "Worker-Upper", "task": "执行检查"})
    assert spawn["ok"] is True and spawn["name"] == "worker-upper"

    wait = await orch._execute_tool(lead, "subagent_wait", {"names": ["Worker-Upper"], "timeout_sec": 5})
    assert wait["ok"] is True and wait["agents"][0]["name"] == "worker-upper"

    send = await orch._execute_tool(lead, "subagent_send", {"name": "WORKER-UPPER", "message": "继续"})
    assert send["ok"] is True and send["name"] == "worker-upper"

    stop = await orch._execute_tool(lead, "subagent_stop", {"name": "Worker-Upper"})
    assert stop["ok"] is True and stop["name"] == "worker-upper"


@pytest.mark.asyncio
async def test_parent_readonly_policy_inherited_and_disabled_provider_rejected(tmp_path: Path) -> None:
    """SUB-P2-2 & P2-3: Readonly policy/permissions inherit to subagent; disabled provider rejected."""
    gate = asyncio.Event()
    store, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov)

    # Mock a disabled secondary provider.
    orig_get_provider = store.get_provider

    def _patched_get_provider(pid: str = "", *, include_secret: bool = False):
        if pid == "prov_disabled":
            return {"id": "prov_disabled", "name": "Disabled", "enabled": False, "model": "x"}
        return orig_get_provider(pid, include_secret=include_secret)

    store.get_provider = _patched_get_provider  # type: ignore[method-assign]
    bad_prov = await orch._execute_tool(
        lead, "subagent_spawn", {"name": "ro-bad", "task": "test", "provider_id": "prov_disabled"}
    )
    assert bad_prov["ok"] is False and bad_prov["error_kind"] == "invalid_arguments"

    # When parent has readonly policy/permissions, child inherits them verbatim.
    lead.policy = "readonly"
    lead.permissions = ["documents", "evidence"]
    spawn = await orch._tool_subagent_spawn(lead, {"name": "ro-worker", "task": "只读分析"})
    assert spawn["ok"] is True
    rec = orch._find_subagent(lead.run_id, "ro-worker")
    assert rec is not None and rec.run is not None
    child = rec.run
    assert child.policy == "readonly"
    assert child.permissions == ["documents", "evidence"]
    assert permits(child, "document_search") is True
    assert permits(child, "result_read") is True
    assert permits(child, "sandbox_fs") is False
    assert permits(child, "sandbox_run_python") is False

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


@pytest.mark.asyncio
async def test_mid_run_subagent_send_uses_lead_prefix_and_bumps_revision(tmp_path: Path) -> None:
    """SUB-P2-5: Draining steer_queue on a subagent uses `[Lead 追加指示]` and bumps messages_revision."""
    gate = asyncio.Event()
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "steered", "task": "长任务"})
    rec = orch._find_subagent(lead.run_id, "steered")
    assert rec is not None and rec.run is not None
    child = rec.run
    await asyncio.sleep(0.05)

    res = await orch._execute_tool(lead, "subagent_send", {"name": "steered", "message": "重点看 HMAC 字段"})
    assert res["ok"] is True and res["queued"] is True

    rev_before = child.messages_revision
    drained = orch._drain_steer_queue(child)
    assert drained == 1
    assert child.messages_revision == rev_before + 1
    assert child.messages[-1]["content"].startswith("[Lead 追加指示] 重点看 HMAC 字段")

    await orch._stop_subagents_for_run(lead.run_id)
    gate.set()


@pytest.mark.asyncio
async def test_subagent_stop_reason_cleanup_ordering_and_adaptive_wait_cap(tmp_path: Path) -> None:
    """SUB-P1-4, P1-7, P2-4, P2-7: Clean stop labels, teardown ordering, adaptive cap, and registry helpers."""
    gate = asyncio.Event()
    _, prov, orch, _ = _make_orch(tmp_path, _RecordingLLM(gate=gate))
    lead = _lead(orch, prov)
    await orch._execute_tool(lead, "subagent_spawn", {"name": "cancel-me", "task": "长任务"})
    assert orch.has_running_subagents(parent_run_id=lead.run_id) is True

    # Lead stop sets clean stop_by_lead label (never "user_stopped: 已由操作员手动停止任务。").
    await orch._execute_tool(lead, "subagent_stop", {"name": "cancel-me"})
    rec = orch._find_subagent(lead.run_id, "cancel-me")
    assert rec is not None
    assert "stopped_by_lead" in rec.error
    assert "user_stopped" not in rec.error

    # Adaptive result cap for 4 teammates keeps total serialized payload under 18KB.
    gate.set()
    orch.llm_gw = _RecordingLLM(reply="R" * 7500)
    for i in range(4):
        await orch._execute_tool(lead, "subagent_spawn", {"name": f"big-{i}", "task": f"task {i}"})
    wait_res = await orch._execute_tool(
        lead, "subagent_wait", {"names": [f"big-{i}" for i in range(4)], "timeout_sec": 10}
    )
    assert wait_res["ok"] is True
    assert len(json.dumps(wait_res, ensure_ascii=False)) < 18_000
    assert all(a.get("result_truncated") is True for a in wait_res["agents"])

    # clear_inactive_subagents cleans finished records cleanly.
    assert orch.has_running_subagents(parent_run_id=lead.run_id) is False
    removed = await orch.clear_inactive_subagents()
    assert removed == 5

    # Teardown ordering: Lead completion stops subagents BEFORE _cleanup_intermediate_files runs.
    order: list[str] = []
    orig_stop = orch._stop_subagents_for_run
    orig_cleanup = orch._cleanup_intermediate_files

    async def _tracked_stop(pid: str, **kwargs: Any) -> int:
        order.append("stop_subagents")
        return await orig_stop(pid, **kwargs)

    async def _tracked_cleanup(run: ActiveRunState) -> None:
        order.append("cleanup_intermediate")
        return await orig_cleanup(run)

    orch._stop_subagents_for_run = _tracked_stop  # type: ignore[method-assign]
    orch._cleanup_intermediate_files = _tracked_cleanup  # type: ignore[method-assign]
    orch.llm_gw = _RecordingLLM(reply="主线完成")
    started = await orch.start_or_continue_run(prompt="结束前清理顺序测试", provider_id=prov["id"])
    lead2 = orch.active_runs[started["run_id"]]
    await asyncio.wait_for(lead2.task, timeout=10)
    assert order[:2] == ["stop_subagents", "cleanup_intermediate"]

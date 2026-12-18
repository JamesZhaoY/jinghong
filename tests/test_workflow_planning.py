"""Tests for structured workflow planning, upgraded tool DAG scheduling,
strategy stall detection, context-compaction protection, persistence, and
interactive plan step actions.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator, get_workbench_tools_schema
from host.app import create_workbench_app
from host.failure_guard import RepeatFailureGuard
from host.llm_gateway import UnifiedLLMGateway
from host.state_db import HostStateStore
from host.tool_dag import (
    DependencyPolicy,
    NodeState,
    ToolDagScheduler,
    build_dag,
    preview_edges,
    serialization_keys,
)
from host.workflow_plan import (
    apply_operator_step_action,
    apply_plan_update,
    compute_plan_summary,
    normalize_workflow_plan,
    synthesize_plan_from_checkpoint,
)


@dataclass
class FakeCall:
    id: str
    name: str
    arguments: dict[str, Any]


# ---------------------------------------------------------------------------
# 1. Workflow plan engine
# ---------------------------------------------------------------------------


def test_workflow_plan_full_creation_cycle_breaking_and_incremental_updates() -> None:
    plan, warnings, err = apply_plan_update(
        None,
        {
            "goal": "分析登录协议并实现自动化",
            "steps": [
                {"id": "s1", "title": "抓包登录流程", "status": "doing", "depends_on": ["s2"]},
                {"id": "s2", "title": "逆向签名算法", "status": "todo", "depends_on": ["s1"]},
                {"id": "s3", "title": "验证协议脚本", "status": "pending", "depends_on": ["s2", "missing"]},
            ],
        },
        now=1000.0,
    )
    assert err is None
    assert plan["revision"] == 1
    assert plan["source"] == "explicit"
    assert [s["status"] for s in plan["steps"]] == ["in_progress", "pending", "pending"]
    # Cycle s1 <-> s2 must be broken with a warning, and unknown dep 'missing' stripped.
    assert any("循环依赖" in w for w in warnings)
    assert plan["steps"][2]["depends_on"] == ["s2"]

    summary = compute_plan_summary(plan)
    assert summary["total"] == 3
    assert summary["in_progress"] == 1
    assert summary["current_step"]["id"] == "s1"

    # Incremental single-step update
    plan2, w2, err2 = apply_plan_update(
        plan,
        {"step_id": "s1", "status": "done", "note": "已导出 HAR"},
        now=1010.0,
    )
    assert err2 is None and w2 == []
    assert plan2["revision"] == 2
    assert plan2["steps"][0]["status"] == "completed"
    assert plan2["steps"][0]["note"] == "已导出 HAR"

    # Batch incremental updates
    plan3, w3, err3 = apply_plan_update(
        plan2,
        {
            "updates": [
                {"step_id": "s2", "status": "completed"},
                {"step_id": "3", "status": "in_progress", "note": "开始验证"},
            ]
        },
        now=1020.0,
    )
    assert err3 is None and w3 == []
    assert plan3["revision"] == 3
    assert plan3["steps"][1]["status"] == "completed"
    assert plan3["steps"][2]["status"] == "in_progress"
    sum3 = compute_plan_summary(plan3)
    assert sum3["completed"] == 2
    assert sum3["percent"] == 67
    assert sum3["current_step"]["id"] == "s3"

    # Unknown step returns clear error
    _, _, err_bad = apply_plan_update(plan3, {"step_id": "s99", "status": "completed"})
    assert err_bad and "未匹配" in err_bad


def test_workflow_plan_checkpoint_synthesis_respects_explicit_plans() -> None:
    cp = {
        "label": "阶段 1",
        "completed": ["已抓取登录 HAR", "已定位签名函数"],
        "next_action": "编写 Python 协议复现脚本",
        "acceptance_criteria": ["成功获取访问令牌"],
        "saved_at": 2000.0,
    }
    auto_plan = synthesize_plan_from_checkpoint(cp, None, fallback_goal="测试任务", now=2000.0)
    assert auto_plan is not None
    assert auto_plan["source"] == "auto"
    statuses = [s["status"] for s in auto_plan["steps"]]
    assert statuses == ["completed", "completed", "in_progress", "pending"]

    # An explicit plan must NOT be overwritten by auto checkpoint synthesis
    explicit_plan, _ = normalize_workflow_plan(
        {"goal": "显式计划", "source": "explicit", "steps": [{"id": "s1", "title": "步骤一"}]},
        now=2005.0,
    )
    assert synthesize_plan_from_checkpoint(cp, explicit_plan, now=2010.0) is None


def test_workflow_plan_operator_actions() -> None:
    plan, _ = normalize_workflow_plan(
        {
            "goal": "注册验证",
            "steps": [
                {"id": "s1", "title": "分配代理", "status": "in_progress"},
                {"id": "s2", "title": "租用邮箱", "status": "pending"},
                {"id": "s3", "title": "提交注册", "status": "blocked", "note": "超时"},
            ],
        },
        now=3000.0,
    )
    # Focus s2 demotes s1 from in_progress -> pending
    focused, step = apply_operator_step_action(plan, "s2", "focus", note="先处理邮箱", now=3010.0)
    assert step["id"] == "s2" and step["status"] == "in_progress"
    assert focused["steps"][0]["status"] == "pending"
    assert focused["steps"][1]["status"] == "in_progress"
    assert "先处理邮箱" in focused["steps"][1]["note"]

    # Skip s2
    skipped, step2 = apply_operator_step_action(focused, "s2", "skip", now=3020.0)
    assert step2["status"] == "skipped"
    assert skipped["steps"][1]["status"] == "skipped"

    # Retry blocked s3 activates it as in_progress
    retried, step3 = apply_operator_step_action(skipped, "s3", "retry", now=3030.0)
    assert step3["status"] == "in_progress"
    assert retried["steps"][2]["status"] == "in_progress"

    with pytest.raises(ValueError):
        apply_operator_step_action(retried, "s3", "invalid_action")
    with pytest.raises(KeyError):
        apply_operator_step_action(retried, "nonexistent", "focus")


def test_workflow_plan_long_duplicate_ids_bad_ts_and_malformed_operator_plan() -> None:
    # Regression for Critical #1 (32-char duplicate IDs must not infinite loop),
    # Medium #10 (case-insensitive IDs, bad updated_at, punctuation-only deps),
    # and Medium #8 (empty-title step preceding target step in operator action).
    long_id = "a" * 32
    plan, _ = normalize_workflow_plan(
        {
            "goal": "边界测试",
            "updated_at": "not-a-timestamp",
            "steps": [
                {"id": long_id, "title": "步骤 A", "updated_at": "2026-01-01T00:00:00Z"},
                {"id": long_id, "title": "步骤 B", "depends_on": ["---", long_id]},
                {"id": long_id.upper(), "title": "步骤 C"},
            ],
        },
        now=4000.0,
    )
    ids = [s["id"] for s in plan["steps"]]
    assert len(ids) == 3
    assert len({i.lower() for i in ids}) == 3
    assert all(len(i) <= 32 for i in ids)
    # Punctuation-only dep "---" must not synthesize a bogus "s0"
    assert plan["steps"][1]["depends_on"] == [long_id]

    malformed = {
        "goal": "含空标题步骤",
        "revision": 2,
        "steps": [
            {"id": "bad", "title": "   ", "status": "pending"},
            {"id": "s1", "title": "有效步骤一", "status": "pending"},
            {"id": "s2", "title": "有效步骤二", "status": "pending"},
        ],
    }
    updated, matched = apply_operator_step_action(malformed, "s2", "skip", now=4010.0)
    assert matched["id"] == "s2"
    assert matched["status"] == "skipped"
    assert len(updated["steps"]) == 2


# ---------------------------------------------------------------------------
# 2. Upgraded Tool DAG planner
# ---------------------------------------------------------------------------


def test_dag_cross_tool_file_script_proxy_and_artifact_edges() -> None:
    nodes = build_dag(
        [
            FakeCall("p1", "proxy_allocate_slot", {"browser_id": "b1"}),
            FakeCall("w1", "sandbox_fs", {"action": "write", "path": "./work/probe.py", "content": "print(1)"}),
            FakeCall(
                "r1",
                "sandbox_run_python",
                {"script_path": "/sandbox/work/probe.py", "use_active_proxy": True, "browser_id": "b1"},
            ),
            FakeCall("h1", "protocol_http_request", {"url": "https://example.com", "save_to_path": "out/resp.json"}),
            FakeCall("read1", "sandbox_fs", {"action": "read", "path": "./out/resp.json"}),
        ]
    )
    by_id = {n.id: n for n in nodes}
    # r1 must depend on BOTH p1 (active proxy on b1) and w1 (same normalized script file)
    assert "p1" in by_id["r1"].depends_on
    assert "w1" in by_id["r1"].depends_on
    # read1 must depend on h1 (save_to_path -> sandbox_fs read)
    assert "h1" in by_id["read1"].depends_on
    # Verify waves in preview_edges
    waves = {e["id"]: e["wave"] for e in preview_edges(nodes)}
    assert waves["p1"] == 0 and waves["w1"] == 0 and waves["h1"] == 0
    assert waves["r1"] == 1 and waves["read1"] == 1


def test_dag_browser_export_artifacts_precedes_rea_inspection() -> None:
    nodes = build_dag(
        [
            FakeCall("exp", "browser_export_artifacts", {"browser_id": "default"}),
            FakeCall("rea", "rea_inspect_har_capture", {"capture_path": "captures/a.har"}),
        ]
    )
    assert "exp" in nodes[1].depends_on


def test_dag_rea_file_hazards_and_reverse_python_http_edge() -> None:
    nodes = build_dag(
        [
            FakeCall("dl", "protocol_http_request", {"url": "https://x/a.js", "save_to_path": "artifacts/bundle/a.js"}),
            FakeCall("js", "rea_analyze_js_bundle", {"input_path": "artifacts/bundle"}),
            FakeCall("env", "rea_build_agent_env", {"har_path": "artifacts/bundle/a.js", "output_dir": "out/env"}),
            FakeCall("any_t", "rea_call_any_tool", {"tool_name": "inspect", "arguments": {"path": "artifacts/bundle/a.js"}}),
            FakeCall("py1", "sandbox_run_python", {"script_path": "work/run.py"}),
            FakeCall("dl2", "protocol_http_request", {"url": "https://x/run.py", "save_to_path": "work/run.py"}),
        ]
    )
    by_id = {n.id: n for n in nodes}
    assert "dl" in by_id["js"].depends_on
    assert "dl" in by_id["env"].depends_on
    assert "dl" in by_id["any_t"].depends_on
    assert "py1" in by_id["dl2"].depends_on


@pytest.mark.asyncio
async def test_dag_reference_approvals_serialize_without_cross_cancellation() -> None:
    nodes = build_dag(
        [
            FakeCall("ref1", "vault_reference", {"entry_id": "e1"}),
            FakeCall("ref2", "vault_card_cvv", {"entry_id": "e2"}),
        ]
    )
    assert "approval:reference" in serialization_keys("vault_reference", {"entry_id": "e1"})
    assert "approval:reference" in serialization_keys("vault_card_cvv", {"entry_id": "e2"})
    # Approval serialization uses ordered_after (not hard depends_on) so denying ref1 does not cancel ref2
    assert nodes[1].depends_on == []
    assert nodes[1].ordered_after == ["ref1"]

    order: list[str] = []

    async def runner(node):
        order.append(f"start:{node.id}")
        await asyncio.sleep(0.02)
        order.append(f"end:{node.id}")
        if node.id == "ref1":
            return {"ok": False, "error": "denied"}
        return {"ok": True}

    settled = await ToolDagScheduler(
        nodes,
        runner,
        is_success=lambda res: isinstance(res, dict) and res.get("ok") is True,
    ).run()
    assert order == ["start:ref1", "end:ref1", "start:ref2", "end:ref2"]
    assert settled[0].state is NodeState.FAILED
    assert settled[1].state is NodeState.SUCCEEDED


@pytest.mark.asyncio
async def test_dag_task_plan_and_checkpoint_barriers_default_all_succeeded_and_honor_explicit_join() -> None:
    # Default policy MUST be ALL_SUCCEEDED so optimistic pre-generated task_plan / task_checkpoint
    # arguments are cancelled if upstream work in the same batch fails.
    nodes = build_dag(
        [
            FakeCall("t1", "protocol_http_request", {"url": "https://bad.invalid"}),
            FakeCall("plan", "task_plan", {"step_id": "s1", "status": "completed"}),
            FakeCall("cp", "task_checkpoint", {"label": "不应写入的乐观检查点"}),
            FakeCall("val", "task_validate", {"goal": "完成"}),
        ]
    )
    assert nodes[1].policy is DependencyPolicy.ALL_SUCCEEDED
    assert nodes[2].policy is DependencyPolicy.ALL_SUCCEEDED
    assert nodes[3].policy is DependencyPolicy.ALL_SUCCEEDED

    ran: list[str] = []

    async def runner(node):
        ran.append(node.id)
        if node.id == "t1":
            return {"ok": False, "error": "network_error"}
        return {"ok": True}

    settled = await ToolDagScheduler(
        nodes,
        runner,
        is_success=lambda res: isinstance(res, dict) and res.get("ok") is True,
    ).run()
    assert ran == ["t1"]
    assert settled[1].state is NodeState.CANCELLED
    assert settled[2].state is NodeState.CANCELLED
    assert settled[3].state is NodeState.CANCELLED

    # Explicit `_join: "all_settled"` still allows barrier execution after upstream failure.
    nodes_explicit = build_dag(
        [
            FakeCall("t1", "protocol_http_request", {"url": "https://bad.invalid"}),
            FakeCall("plan", "task_plan", {"step_id": "s1", "status": "blocked", "_join": "all_settled"}),
        ]
    )
    assert nodes_explicit[1].policy is DependencyPolicy.ALL_SETTLED
    ran2: list[str] = []

    async def runner2(node):
        ran2.append(node.id)
        return {"ok": False, "error": "err"} if node.id == "t1" else {"ok": True}

    settled2 = await ToolDagScheduler(
        nodes_explicit,
        runner2,
        is_success=lambda res: isinstance(res, dict) and res.get("ok") is True,
    ).run()
    assert ran2 == ["t1", "plan"]
    assert settled2[1].state is NodeState.SUCCEEDED


# ---------------------------------------------------------------------------
# 3. Strategy stall guard
# ---------------------------------------------------------------------------


def test_failure_guard_strategy_stall_detects_varying_args_and_resets_on_success() -> None:
    guard = RepeatFailureGuard(threshold=3)
    # 4 failures of the same tool with DIFFERENT arguments (does not trip exact repeat breaker)
    for i in range(4):
        verdict = guard.observe("browser_click", {"target": f"btn_{i}"}, {"error": "element not found"})
        assert not verdict.tripped
        stall = guard.check_strategy_stall("browser_click")
        if i < 3:
            assert stall is None
        else:
            assert stall is not None
            assert stall["scope"] == "tool"
            assert stall["tool"] == "browser_click"
            assert stall["tool_streak"] == 4
            assert stall["suggested_pivot"]

    # Cooldown: 5th failure does not re-fire immediately; 6th re-fires (+2 cadence)
    guard.observe("browser_click", {"target": "btn_4"}, {"error": "element not found"})
    assert guard.check_strategy_stall("browser_click") is None
    guard.observe("browser_click", {"target": "btn_5"}, {"error": "element not found"})
    stall6 = guard.check_strategy_stall("browser_click")
    assert stall6 is not None and stall6["tool_streak"] == 6

    # Non-bookkeeping success fully resets all streaks (even after 2 more failures, must stay < threshold)
    guard.observe("browser_snapshot", {}, {"ok": True})
    guard.observe("browser_click", {"target": "btn_6"}, {"error": "element not found"})
    guard.observe("browser_click", {"target": "btn_7"}, {"error": "element not found"})
    guard.observe("browser_click", {"target": "btn_8"}, {"error": "element not found"})
    assert guard.check_strategy_stall("browser_click") is None
    # Bookkeeping tool success (task_plan) does NOT erase the active browser_click streak
    guard.observe("task_plan", {"step_id": "s1", "status": "blocked"}, {"ok": True})
    guard.observe("browser_click", {"target": "btn_9"}, {"error": "element not found"})
    stall_after = guard.check_strategy_stall("browser_click")
    assert stall_after is not None and stall_after["tool_streak"] == 4

    # Window expiry resets stale streaks
    guard._tool_fail_ts["browser_click"] -= guard.window_sec + 10
    guard._global_fail_ts -= guard.window_sec + 10
    guard.observe("browser_click", {"target": "btn_10"}, {"error": "element not found"})
    assert guard.check_strategy_stall("browser_click") is None


def test_failure_guard_global_strategy_stall_across_tools() -> None:
    guard = RepeatFailureGuard(threshold=3)
    tools = ["protocol_http_request", "browser_goto", "sandbox_run_python", "mail_wait_verification", "vision_solve_captcha"]
    stall = None
    for idx, tool in enumerate(tools):
        guard.observe(tool, {"i": idx}, {"error": f"err_{idx}", "error_kind": f"k{idx}"})
        stall = guard.check_strategy_stall(tool)
    assert stall is not None
    assert stall["scope"] == "global"
    assert stall["global_streak"] == 5
    # Global stall must carry multi-tool recent_kinds and NOT blame vision_solve_captcha specifically
    assert stall["recent_kinds"] == ["k0", "k1", "k2", "k3", "k4"]
    assert "验证码" not in stall["suggested_pivot"]


# ---------------------------------------------------------------------------
# 4. Orchestrator, SQLite persistence, redaction, compaction protection & API
# ---------------------------------------------------------------------------


def test_state_db_workflow_plan_persistence_and_vault_scrub(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    vault_entry = store.create_vault_entry(
        site="secret.example.com",
        kind="account",
        label="测试账号",
        account="alice@example.com",
        secret="SuperSecretPlanLeak987654",
    )
    assert vault_entry["id"]

    plan = {
        "goal": "登录 secret.example.com",
        "revision": 1,
        "source": "explicit",
        "steps": [{"id": "s1", "title": "提交密码 SuperSecretPlanLeak987654", "status": "in_progress", "depends_on": [], "note": "", "updated_at": 100.0}],
        "updated_at": 100.0,
    }
    store.save_agent_run(
        "run_plan_db1",
        title="Plan DB Test",
        provider_id="p1",
        status="stopped",
        messages=[],
        events=[],
        workflow_plan=plan,
    )
    loaded = store.get_agent_run("run_plan_db1")
    assert loaded is not None
    assert loaded["workflow_plan"]["goal"] == "登录 secret.example.com"

    # Saving again with empty workflow_plan preserves existing plan_json
    store.save_agent_run(
        "run_plan_db1",
        title="Plan DB Test",
        provider_id="p1",
        status="stopped",
        messages=[],
        events=[],
    )
    loaded2 = store.get_agent_run("run_plan_db1")
    assert loaded2 is not None and len(loaded2["workflow_plan"]["steps"]) == 1

    # Scrubbing vault secrets also redacts plan_json
    scrubbed = store.scrub_vault_secrets_from_runs()
    assert scrubbed["scrubbed_runs"] >= 1
    loaded3 = store.get_agent_run("run_plan_db1")
    assert loaded3 is not None
    assert "SuperSecretPlanLeak987654" not in json.dumps(loaded3["workflow_plan"], ensure_ascii=False)


@pytest.mark.asyncio
async def test_orchestrator_task_plan_tool_redaction_and_compaction_protection(tmp_path: Path) -> None:
    # Ensure task_plan is registered in tool schemas
    tool_names = {t.get("name") or t.get("function", {}).get("name") for t in get_workbench_tools_schema()}
    assert "task_plan" in tool_names

    store = HostStateStore(tmp_path / "data")
    vault_entry = store.create_vault_entry(
        site="demo.site",
        kind="api_key",
        label="API Key",
        account="demo",
        secret="sk-live-secret-token-xyz98765",
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=None,  # type: ignore[arg-type]
        mail_gw=None,  # type: ignore[arg-type]
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda _ev, _data: None,
    )
    run = ActiveRunState(run_id="run_plan_orch1", title="Plan Orch", provider_id="p1", status="running")
    assert vault_entry["id"]
    orch.active_runs[run.run_id] = run
    store.save_agent_run(run.run_id, title=run.title, provider_id=run.provider_id, status="running", messages=[], events=[])

    # Execute task_plan with a secret accidentally embedded in note -> must be redacted
    res = await orch._execute_tool(
        run,
        "task_plan",
        {
            "goal": "完成站点任务",
            "steps": [
                {"id": "s1", "title": "步骤一", "status": "in_progress", "note": "使用 sk-live-secret-token-xyz98765"},
                {"id": "s2", "title": "步骤二", "status": "pending", "depends_on": ["s1"]},
            ],
        },
    )
    assert res["ok"] is True
    assert res["saved"] is True
    assert "sk-live-secret-token-xyz98765" not in json.dumps(res["plan"], ensure_ascii=False)
    assert "sk-live-secret-token-xyz98765" not in json.dumps(run.workflow_plan, ensure_ascii=False)
    saved = store.get_agent_run(run.run_id)
    assert saved is not None and len(saved["workflow_plan"]["steps"]) == 2
    assert any(ev.get("kind") == "workflow_plan" for ev in run.events)

    # _fit_context must protect the LATEST task_plan & task_checkpoint tool outputs from compaction
    big_blob = "X" * 4000
    old_plan_content = json.dumps({"ok": True, "plan": {"goal": "old", "blob": big_blob}})
    latest_plan_content = json.dumps({"ok": True, "plan": {"goal": "latest_keep", "blob": big_blob}})
    latest_cp_content = json.dumps({"ok": True, "checkpoint": {"label": "cp_keep", "blob": big_blob}})
    run.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "goal"}]
    # Push old_plan, latest_plan, a failed task_plan error stub, and latest_cp before many recent turns
    run.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c_old_plan", "type": "function", "function": {"name": "task_plan", "arguments": "{}"}}]})
    run.messages.append({"role": "tool", "tool_call_id": "c_old_plan", "name": "task_plan", "content": old_plan_content})
    run.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c_new_plan", "type": "function", "function": {"name": "task_plan", "arguments": "{}"}}]})
    run.messages.append({"role": "tool", "tool_call_id": "c_new_plan", "name": "task_plan", "content": latest_plan_content})
    run.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c_err_plan", "type": "function", "function": {"name": "task_plan", "arguments": "{}"}}]})
    run.messages.append({"role": "tool", "tool_call_id": "c_err_plan", "name": "task_plan", "content": json.dumps({"ok": False, "error": "bad step"})})
    run.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": "c_cp", "type": "function", "function": {"name": "task_checkpoint", "arguments": "{}"}}]})
    run.messages.append({"role": "tool", "tool_call_id": "c_cp", "name": "task_checkpoint", "content": latest_cp_content})
    for idx in range(14):
        run.messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c_other_{idx}", "type": "function", "function": {"name": "browser_snapshot", "arguments": "{}"}}]})
        run.messages.append({"role": "tool", "tool_call_id": f"c_other_{idx}", "name": "browser_snapshot", "content": f'{{"page": "{idx}", "data": "{big_blob}"}}'})

    orch._fit_context(run, explicit_window=8000)
    by_call_id = {m.get("tool_call_id"): str(m.get("content") or "") for m in run.messages if m.get("role") == "tool"}
    # Latest task_plan and task_checkpoint survive intact without compaction
    assert "latest_keep" in by_call_id["c_new_plan"]
    assert "cp_keep" in by_call_id["c_cp"]
    # Older superseded task_plan was compacted to save context budget
    assert len(by_call_id["c_old_plan"]) < len(old_plan_content)


def test_plan_action_http_api_idle_and_running_steer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "data")
    with TestClient(app) as client:
        store = app.state.store
        orch = app.state.orchestrator
        plan = {
            "goal": "API 测试计划",
            "revision": 1,
            "source": "explicit",
            "steps": [
                {"id": "s1", "title": "步骤一", "status": "in_progress", "depends_on": [], "note": "", "updated_at": 100.0},
                {"id": "s2", "title": "步骤二", "status": "pending", "depends_on": ["s1"], "note": "", "updated_at": 100.0},
            ],
            "updated_at": 100.0,
        }
        store.save_agent_run(
            "run_plan_api1",
            title="API Plan Run",
            provider_id="p_none",
            status="stopped",
            messages=[],
            events=[],
            workflow_plan=plan,
        )

        # GET /api/agent/runs/{run_id} returns workflow_plan
        r_get = client.get("/api/agent/runs/run_plan_api1")
        assert r_get.status_code == 200
        assert r_get.json()["workflow_plan"]["goal"] == "API 测试计划"

        # POST /plan/action on idle run updates and persists the plan
        r_skip = client.post(
            "/api/agent/runs/run_plan_api1/plan/action",
            json={"step_id": "s2", "action": "skip", "note": "暂时不需要"},
        )
        assert r_skip.status_code == 200
        body = r_skip.json()
        assert body["ok"] is True
        assert body["steered"] is False
        assert body["workflow_plan"]["steps"][1]["status"] == "skipped"
        assert "暂时不需要" in body["workflow_plan"]["steps"][1]["note"]

        # Invalid action -> 400; missing step or missing run -> 404
        assert client.post("/api/agent/runs/run_plan_api1/plan/action", json={"step_id": "s1", "action": "bogus"}).status_code == 400
        assert client.post("/api/agent/runs/run_plan_api1/plan/action", json={"step_id": "nope", "action": "focus"}).status_code == 404
        assert client.post("/api/agent/runs/run_missing_xyz/plan/action", json={"step_id": "s1", "action": "focus"}).status_code == 404

        # Live running run gets steered automatically
        async def _check_live_steer() -> dict[str, Any]:
            blocker = asyncio.Event()
            live = ActiveRunState(
                run_id="run_plan_live1",
                title="Live Plan Run",
                provider_id="p_none",
                status="running",
                workflow_plan=plan,
            )
            live.task = asyncio.create_task(blocker.wait())
            orch.active_runs[live.run_id] = live
            store.save_agent_run(
                live.run_id,
                title=live.title,
                provider_id=live.provider_id,
                status="running",
                messages=[],
                events=[],
                workflow_plan=plan,
            )
            try:
                res = await orch.apply_plan_step_action(live.run_id, step_id="s2", action="focus", note="优先处理")
                assert res["steered"] is True
                assert res.get("steer_id") and "[s2] 步骤二" in str(res.get("steer_content") or "")
                assert len(live.steer_queue) == 1
                assert "[s2] 步骤二" in live.steer_queue[0]["content"]

                # Waiting-for-human active run ALSO queues the step directive so resume sees it
                live.status = "waiting_for_human"
                res_wait = await orch.apply_plan_step_action(live.run_id, step_id="s1", action="skip", note="人工阶段跳过")
                assert res_wait["steered"] is True
                assert res_wait.get("steer_id") and "[s1] 步骤一" in str(res_wait.get("steer_content") or "")
                assert len(live.steer_queue) == 2
                assert "[s1] 步骤一" in live.steer_queue[1]["content"]
                return res
            finally:
                blocker.set()
                await live.task
                orch.active_runs.pop(live.run_id, None)

        res_live = asyncio.run(_check_live_steer())
        assert res_live["workflow_plan"]["steps"][1]["status"] == "in_progress"
        assert res_live["workflow_plan"]["steps"][0]["status"] == "pending"

"""Tests for Workstream 2: Host integrated browser controls, manual takeover, browser_act_batch, and embedded noVNC."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import (
    ActiveRunState,
    AgentOrchestrator,
    VaultHandleGrant,
    make_browser_session_key,
)
from host.app import create_workbench_app
from host.docker_manager import DockerSandboxManager
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.orchestrator_prompt import SYSTEM_PROMPT
from host.orchestrator_tool_schema import (
    BROWSER_DETAIL_TOOL_NAMES,
    get_workbench_tools_schema,
    select_stage_tools_schema,
)
from host.state_db import HostStateStore
from host.watchdog import (
    TOOL_INBOUND_POLICY,
    TOOL_RISK_CLASS,
    WatchdogConfig,
    evaluate_action_gate,
)

TINY_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _make_orch(tmp_path: Path, **overrides: Any) -> tuple[HostStateStore, AgentOrchestrator]:
    store = HostStateStore(tmp_path / "data")
    docker_mgr = overrides.pop(
        "docker_mgr",
        types.SimpleNamespace(
            _reserved_slots=set(),
            allocate_working_slot=AsyncMock(
                return_value={
                    "slot": {
                        "slot_id": 1,
                        "proxy_url": "http://proxy-gateway:19001",
                        "geo_profile": {"ip": "1.2.3.4", "country_code": "US", "locale": "en-US"},
                    }
                }
            ),
            sandbox_rpc=AsyncMock(return_value={"ok": True}),
            gateway_request=AsyncMock(return_value={"closed_connections": 0}),
        ),
    )
    mail_gw = overrides.pop("mail_gw", AsyncMock())
    llm_gw = overrides.pop("llm_gw", AsyncMock())
    broadcaster = overrides.pop("event_broadcaster", lambda *_a, **_k: None)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,  # type: ignore[arg-type]
        mail_gw=mail_gw,  # type: ignore[arg-type]
        llm_gw=llm_gw,  # type: ignore[arg-type]
        event_broadcaster=broadcaster,
    )
    return store, orch


# ---------------------------------------------------------------------------
# 1. One-Click Manual Takeover (Orchestrator + _agent_loop + HTTP endpoint)
# ---------------------------------------------------------------------------


def _alive_task() -> Any:
    return types.SimpleNamespace(done=lambda: False)


def _done_task() -> Any:
    return types.SimpleNamespace(done=lambda: True)


def test_request_manual_takeover_states(tmp_path: Path) -> None:
    emitted: list[dict[str, Any]] = []
    _, orch = _make_orch(
        tmp_path,
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )

    with pytest.raises(KeyError):
        orch.request_manual_takeover("run_missing")

    deleted_run = ActiveRunState(run_id="run_del", title="del", provider_id="p1", deleted=True)
    orch.active_runs[deleted_run.run_id] = deleted_run
    with pytest.raises(KeyError):
        orch.request_manual_takeover("run_del")

    idle_run = ActiveRunState(run_id="run_done", title="done", provider_id="p1", status="completed")
    orch.active_runs[idle_run.run_id] = idle_run
    res_idle = orch.request_manual_takeover("run_done")
    assert res_idle == {
        "ok": True,
        "run_id": "run_done",
        "status": "completed",
        "taken_over": False,
        "pending": False,
    }

    # Stale/no-task, done-task, stop_requested, and finishing runs must NOT accept takeover
    no_task_run = ActiveRunState(run_id="run_notask", title="nt", provider_id="p1", status="running")
    orch.active_runs[no_task_run.run_id] = no_task_run
    assert orch.request_manual_takeover("run_notask")["taken_over"] is False

    done_task_run = ActiveRunState(run_id="run_donetask", title="dt", provider_id="p1", status="running", task=_done_task())
    orch.active_runs[done_task_run.run_id] = done_task_run
    assert orch.request_manual_takeover("run_donetask")["taken_over"] is False

    stop_run = ActiveRunState(
        run_id="run_stop", title="st", provider_id="p1", status="running", stop_requested=True, task=_alive_task()
    )
    orch.active_runs[stop_run.run_id] = stop_run
    assert orch.request_manual_takeover("run_stop") == {
        "ok": True,
        "run_id": "run_stop",
        "status": "running",
        "taken_over": False,
        "pending": False,
    }

    # Browser / manual_takeover waiting_for_human returns already_waiting=True
    wait_run = ActiveRunState(
        run_id="run_wait",
        title="wait",
        provider_id="p1",
        status="waiting_for_human",
        task=_alive_task(),
        events=[{"kind": "waiting_for_human", "hitl_kind": "browser", "manual_takeover": True}],
    )
    orch.active_runs[wait_run.run_id] = wait_run
    res_wait = orch.request_manual_takeover("run_wait")
    assert res_wait["taken_over"] is True
    assert res_wait["already_waiting"] is True

    # Structured HITL gates (choice/otp/input/confirm) must NOT falsely report browser takeover!
    for gate in ("choice", "multi_choice", "otp", "input", "confirm"):
        s_run = ActiveRunState(
            run_id=f"run_hitl_{gate}",
            title=gate,
            provider_id="p1",
            status="waiting_for_human",
            task=_alive_task(),
            events=[{"kind": "waiting_for_human", "hitl_kind": gate, "reason": "请选择"}],
        )
        orch.active_runs[s_run.run_id] = s_run
        s_res = orch.request_manual_takeover(s_run.run_id)
        assert s_res["taken_over"] is False
        assert s_res["already_waiting"] is False
        assert s_res["gate_kind"] == gate

    # Pending reference approval must NOT report browser takeover!
    ref_run = ActiveRunState(
        run_id="run_ref",
        title="ref",
        provider_id="p1",
        status="waiting_for_human",
        task=_alive_task(),
        pending_reference={"request_id": "req_1", "kind": "vault"},
    )
    orch.active_runs[ref_run.run_id] = ref_run
    res_ref = orch.request_manual_takeover("run_ref")
    assert res_ref["taken_over"] is False
    assert res_ref["already_waiting"] is False
    assert res_ref["gate_kind"] == "vault"

    live_run = ActiveRunState(
        run_id="run_live", title="live", provider_id="p1", status="running", task=_alive_task()
    )
    orch.active_runs[live_run.run_id] = live_run
    res_live = orch.request_manual_takeover("run_live", browser_id="b2", reason="手动处理登录")
    assert res_live == {
        "ok": True,
        "run_id": "run_live",
        "status": "running",
        "taken_over": True,
        "pending": True,
    }
    assert live_run.manual_takeover_requested is True
    assert live_run.manual_takeover_browser_id == "b2"
    assert live_run.manual_takeover_reason == "手动处理登录"
    action_evs = [e for e in emitted if e.get("kind") == "browser_action"]
    assert len(action_evs) == 1
    assert action_evs[0]["browser_id"] == "b2"
    assert action_evs[0]["action"] == "takeover_requested"
    assert action_evs[0]["active"] is True
    # Ephemeral browser_action MUST NOT bloat run.events!
    assert live_run.events == []


@pytest.mark.asyncio
async def test_agent_loop_manual_takeover_pauses_before_tool_wave_and_resumes_cleanly(tmp_path: Path) -> None:
    emitted: list[dict[str, Any]] = []
    store, orch = _make_orch(
        tmp_path,
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    prov = store.upsert_provider(
        name="MockProv",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_keys=["sk-test-1234567890"],
    )

    step = 0
    seen_messages_on_step2: list[dict[str, Any]] = []
    rpc_calls: list[str] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_calls.append(path)
        return {"ok": True, "url": "https://example.test/after-human", "title": "Logged In"}

    orch.docker_mgr = types.SimpleNamespace(  # type: ignore[assignment]
        _reserved_slots=set(),
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_takeover_pre", title="Takeover Pre-Wave", provider_id=prov["id"])
    run.messages.append({"role": "user", "content": "打开页面并点击按钮"})
    orch.active_runs[run.run_id] = run

    async def _stream_complete(_prov: Any, *, messages: list[dict[str, Any]], **_kw: Any) -> NormalizedLLMResponse:
        nonlocal step
        step += 1
        if step == 1:
            # Operator clicks "Takeover" while LLM is streaming tool calls!
            orch.request_manual_takeover(run.run_id, browser_id="default", reason="我来手动点一下登录")
            return NormalizedLLMResponse(
                content="准备点击登录",
                tool_calls=[
                    NormalizedToolCall(id="tc_stale_click", name="browser_click", arguments={"target": "e3"})
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 10},
            )
        seen_messages_on_step2.extend(messages)
        return NormalizedLLMResponse(content="人工接管后已完成。", tool_calls=[], usage={"prompt_tokens": 140, "completion_tokens": 12})

    orch.llm_gw = types.SimpleNamespace(stream_complete=_stream_complete)  # type: ignore[assignment]

    loop_task = asyncio.create_task(orch._agent_loop(run))
    # Wait until loop transitions to waiting_for_human
    for _ in range(100):
        if run.status == "waiting_for_human":
            break
        await asyncio.sleep(0.01)
    assert run.status == "waiting_for_human"
    # The stale browser_click MUST NOT have been dispatched to sandbox!
    assert "browser/click" not in rpc_calls

    wait_ev = next(e for e in reversed(emitted) if e.get("kind") == "waiting_for_human")
    assert wait_ev["hitl_kind"] == "browser"
    assert wait_ev["show_browser"] is True
    assert wait_ev["browser_id"] == "default"
    assert wait_ev["title"] == "人工接管浏览器"
    assert "手动点一下登录" in wait_ev["reason"]

    # Resume with operator note
    orch.resume_from_human(run.run_id, note="已登录并进入控制台")
    await asyncio.wait_for(loop_task, timeout=3.0)
    assert run.status == "completed"
    assert "browser/click" not in rpc_calls

    # Message ordering must remain wire-valid: assistant(tool_calls) -> tool(tc_stale_click) -> user([人工接管完成])
    roles_tail = [m["role"] for m in seen_messages_on_step2[-3:]]
    assert roles_tail == ["assistant", "tool", "user"]
    assert seen_messages_on_step2[-2]["tool_call_id"] == "tc_stale_click"
    assert "人工接管完成" in seen_messages_on_step2[-1]["content"]
    assert "已登录并进入控制台" in seen_messages_on_step2[-1]["content"]
    assert "browser_snapshot" in seen_messages_on_step2[-1]["content"]


@pytest.mark.asyncio
async def test_agent_loop_manual_takeover_pauses_right_after_tool_wave(tmp_path: Path) -> None:
    store, orch = _make_orch(tmp_path)
    prov = store.upsert_provider(
        name="MockProv",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_keys=["sk-test-1234567890"],
    )
    run = ActiveRunState(run_id="run_takeover_post", title="Takeover Post-Wave", provider_id=prov["id"])
    run.messages.append({"role": "user", "content": "点击一下页面"})
    orch.active_runs[run.run_id] = run

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/click":
            # Operator clicks takeover while tool wave is executing!
            orch.request_manual_takeover(run.run_id, browser_id="default")
            return {"ok": True, "url": "https://example.test/step1", "title": "Step1"}
        return {"ok": True}

    orch.docker_mgr = types.SimpleNamespace(  # type: ignore[assignment]
        _reserved_slots=set(),
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[method-assign]

    step = 0

    async def _stream_complete(_prov: Any, **_kw: Any) -> NormalizedLLMResponse:
        nonlocal step
        step += 1
        if step == 1:
            return NormalizedLLMResponse(
                content="",
                tool_calls=[NormalizedToolCall(id="tc1", name="browser_click", arguments={"target": "e1"})],
            )
        return NormalizedLLMResponse(content="继续完成", tool_calls=[])

    orch.llm_gw = types.SimpleNamespace(stream_complete=_stream_complete)  # type: ignore[assignment]

    loop_task = asyncio.create_task(orch._agent_loop(run))
    for _ in range(100):
        if run.status == "waiting_for_human":
            break
        await asyncio.sleep(0.01)
    assert run.status == "waiting_for_human"
    assert step == 1  # Paused BEFORE LLM step 2!

    orch.resume_from_human(run.run_id, note="操作完成")
    await asyncio.wait_for(loop_task, timeout=3.0)
    assert run.status == "completed"
    assert step == 2
    assert any("[人工接管完成]" in str(m.get("content") or "") for m in run.messages)


# ---------------------------------------------------------------------------
# 2. Workbench Operator Browser Controls, URL Safety & Takeover HTTP Routes
# ---------------------------------------------------------------------------


def test_operator_browser_routes_url_validation_taint_and_takeover_api(tmp_path: Path) -> None:
    rpc_calls: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []

    async def _fake_rpc(self: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_calls.append((method, path, kwargs.get("params"), kwargs.get("json_body")))
        if path == "browser/start":
            return {"session_id": kwargs["json_body"]["session_id"], "running": True, "reused": False}
        if path == "browser/tabs":
            return {
                "session_id": kwargs["params"]["session_id"],
                "running": True,
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://claude.ai", "title": "Claude", "active": True}],
            }
        if path == "browser/goto":
            url = kwargs["json_body"]["url"]
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "url": url,
                "title": "Navigated",
                "active_tab_id": "t1",
                "tabs": [
                    {"tab_id": "t1", "url": url, "active": True},
                    {"tab_id": "t2", "url": "https://bank.test/pay", "active": False},
                ],
            }
        if path == "browser/back":
            return {"session_id": kwargs["json_body"]["session_id"], "url": "https://prev.test", "active_tab_id": "t1"}
        if path == "browser/forward":
            return {"session_id": kwargs["json_body"]["session_id"], "url": "https://next.test", "active_tab_id": "t1"}
        if path == "browser/reload":
            return {"session_id": kwargs["json_body"]["session_id"], "url": "https://next.test", "active_tab_id": "t1"}
        if path == "browser/tabs/new":
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "opened_tab_id": "t3",
                "active_tab_id": "t3",
                "url": kwargs["json_body"]["url"] or "about:blank",
            }
        if path == "browser/tabs/switch":
            return {"session_id": kwargs["json_body"]["session_id"], "active_tab_id": kwargs["json_body"]["tab_id"]}
        if path == "browser/tabs/close":
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "closed": True,
                "closed_tab_id": kwargs["json_body"]["tab_id"],
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://claude.ai", "active": True}],
            }
        return {"ok": True}

    with patch.object(DockerSandboxManager, "sandbox_rpc", _fake_rpc):
        app = create_workbench_app(data_dir=tmp_path / "app_data")
        with TestClient(app) as client:
            # Unauthenticated calls must be rejected (401)
            assert client.get("/api/browser/tabs?session_id=s1").status_code == 401
            assert client.post("/api/browser/navigate", json={"session_id": "s1", "url": "claude.ai"}).status_code == 401
            assert client.post("/api/agent/runs/run_x/takeover", json={}).status_code == 401

            # Authenticate
            setup = client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"})
            assert setup.status_code == 200

            # /api/browser/start omits chromeless when unspecified (preserving reuse) and forwards explicit values
            r_st1 = client.post("/api/browser/start", json={"session_id": "run_nav::default", "use_proxy": False})
            assert r_st1.status_code == 200
            assert rpc_calls[-1][1] == "browser/start"
            assert "chromeless" not in rpc_calls[-1][3]

            r_st_true = client.post(
                "/api/browser/start",
                json={"session_id": "run_nav::default", "use_proxy": False, "chromeless": True},
            )
            assert r_st_true.status_code == 200
            assert rpc_calls[-1][3]["chromeless"] is True

            r_st2 = client.post(
                "/api/browser/start",
                json={"session_id": "run_nav::default", "use_proxy": False, "chromeless": False},
            )
            assert r_st2.status_code == 200
            assert rpc_calls[-1][3]["chromeless"] is False

            # /api/browser/start forwards the resolved effective humanize level: explicit request
            # wins, omitted resolves through system default -> product default ('balanced') so a
            # reused session never silently retains a stale prior override like 'off'.
            r_hz_off = client.post(
                "/api/browser/start",
                json={"session_id": "run_nav::default", "use_proxy": False, "humanize": "off"},
            )
            assert r_hz_off.status_code == 200
            assert rpc_calls[-1][3]["humanize"] == "off"

            r_hz_strict = client.post(
                "/api/browser/start",
                json={"session_id": "run_nav::default", "use_proxy": False, "humanize": "strict"},
            )
            assert r_hz_strict.status_code == 200
            assert rpc_calls[-1][3]["humanize"] == "strict"

            r_hz_none = client.post("/api/browser/start", json={"session_id": "run_nav::default", "use_proxy": False})
            assert r_hz_none.status_code == 200
            assert rpc_calls[-1][3]["humanize"] == "balanced"

            # Invalid enum is rejected by pydantic instead of being silently dropped
            r_hz_bad = client.post(
                "/api/browser/start",
                json={"session_id": "run_nav::default", "use_proxy": False, "humanize": "turbo"},
            )
            assert r_hz_bad.status_code == 422

            # GET /api/browser/tabs
            r_tabs = client.get("/api/browser/tabs", params={"session_id": "run_nav::default"})
            assert r_tabs.status_code == 200
            assert r_tabs.json()["active_tab_id"] == "t1"
            assert rpc_calls[-1] == ("GET", "browser/tabs", {"session_id": "run_nav::default"}, None)

            # POST /api/browser/navigate normalizes bare domains & localhost & about:blank, sets require_running=True
            for raw_url, expected_url in (
                ("claude.ai", "https://claude.ai"),
                ("example.com:8443/login", "https://example.com:8443/login"),
                ("localhost:3000/app", "http://localhost:3000/app"),
                ("about:blank", "about:blank"),
                ("https://openai.com/docs", "https://openai.com/docs"),
            ):
                resp = client.post("/api/browser/navigate", json={"session_id": "run_nav::default", "url": raw_url})
                assert resp.status_code == 200, f"failed for {raw_url}: {resp.text}"
                assert rpc_calls[-1][1] == "browser/goto"
                assert rpc_calls[-1][3] == {
                    "session_id": "run_nav::default",
                    "url": expected_url,
                    "require_running": True,
                    "lightweight": True,
                }

            # Strictly reject unsafe URL schemes BEFORE hitting sandbox_rpc
            before_count = len(rpc_calls)
            for bad_url in (
                "",
                "   ",
                "javascript:alert(1)",
                "JAVASCRIPT:void(0)",
                "file:///etc/passwd",
                "file:/etc/passwd",
                "data:text/html,<script>alert(1)</script>",
                "about:config",
                "about:debugging",
                "vbscript:msgbox(1)",
                "chrome://settings",
                "ftp://files.example.com",
                "http://",
                "https://bad.test/\nHeader: x",
            ):
                resp = client.post("/api/browser/navigate", json={"session_id": "run_nav::default", "url": bad_url})
                assert resp.status_code == 400, f"expected 400 for {bad_url!r}, got {resp.status_code}"
            assert len(rpc_calls) == before_count

            # Navigating Tab t1 away from tainted URL clears t1 taint while preserving sibling Tab t2 taint!
            orch = app.state.orchestrator
            key = ("run_nav", "default")
            orch._browser_tab_taint[key] = {
                "t1": "https://bank.test/login",
                "t2": "https://bank.test/pay",
            }
            orch._sync_browser_taint_mirrors(key)
            r_nav_t1 = client.post("/api/browser/navigate", json={"session_id": "run_nav::default", "url": "claude.ai"})
            assert r_nav_t1.status_code == 200
            assert "t1" not in orch._browser_tab_taint.get(key, {})
            assert "t2" in orch._browser_tab_taint.get(key, {})

            # Back / Forward / Reload
            assert client.post("/api/browser/back", json={"session_id": "run_nav::default"}).status_code == 200
            assert rpc_calls[-1][1] == "browser/back"
            assert client.post("/api/browser/forward", json={"session_id": "run_nav::default"}).status_code == 200
            assert rpc_calls[-1][1] == "browser/forward"
            assert client.post("/api/browser/reload", json={"session_id": "run_nav::default"}).status_code == 200
            assert rpc_calls[-1][1] == "browser/reload"
            assert rpc_calls[-1][3] == {"session_id": "run_nav::default", "lightweight": True}

            # Tabs new / switch / close
            r_new_empty = client.post("/api/browser/tabs/new", json={"session_id": "run_nav::default"})
            assert r_new_empty.status_code == 200
            assert rpc_calls[-1][3] == {
                "session_id": "run_nav::default",
                "url": "",
                "switch": True,
                "lightweight": True,
            }

            r_new_domain = client.post("/api/browser/tabs/new", json={"session_id": "run_nav::default", "url": "github.com"})
            assert r_new_domain.status_code == 200
            assert rpc_calls[-1][3] == {
                "session_id": "run_nav::default",
                "url": "https://github.com",
                "switch": True,
                "lightweight": True,
            }

            assert client.post(
                "/api/browser/tabs/new", json={"session_id": "run_nav::default", "url": "javascript:alert(1)"}
            ).status_code == 400

            assert client.post("/api/browser/tabs/switch", json={"session_id": "run_nav::default", "tab_id": ""}).status_code == 400
            r_sw = client.post("/api/browser/tabs/switch", json={"session_id": "run_nav::default", "tab_id": "t2"})
            assert r_sw.status_code == 200
            assert rpc_calls[-1][3] == {"session_id": "run_nav::default", "tab_id": "t2", "lightweight": True}
            # Switching onto tainted t2 must NEVER clear t2's taint
            assert "t2" in orch._browser_tab_taint.get(key, {})

            # Closing t2 prunes t2's taint cleanly
            r_cl = client.post("/api/browser/tabs/close", json={"session_id": "run_nav::default", "tab_id": "t2"})
            assert r_cl.status_code == 200
            assert rpc_calls[-1][3] == {"session_id": "run_nav::default", "tab_id": "t2", "lightweight": True}
            assert "t2" not in orch._browser_tab_taint.get(key, {})

            # Takeover endpoint
            assert client.post("/api/agent/runs/run_missing/takeover", json={}).status_code == 404
            live = ActiveRunState(
                run_id="run_api_tk", title="tk", provider_id="p1", status="running", task=_alive_task()
            )
            orch.active_runs[live.run_id] = live
            r_tk = client.post(
                "/api/agent/runs/run_api_tk/takeover",
                json={"browser_id": "default", "reason": "接管调试"},
            )
            assert r_tk.status_code == 200
            assert r_tk.json()["taken_over"] is True
            assert live.manual_takeover_requested is True


# ---------------------------------------------------------------------------
# 3. browser_act_batch, skip_overlay, Vault/CVV/Taint, Watchdog Policy & HUD Events
# ---------------------------------------------------------------------------


def test_browser_act_batch_schema_core_isolation_and_watchdog_registration() -> None:
    all_tools = get_workbench_tools_schema()
    all_names = {t["name"] for t in all_tools}
    assert "browser_act_batch" in all_names
    assert "browser_act_batch" in BROWSER_DETAIL_TOOL_NAMES
    assert TOOL_RISK_CLASS["browser_act_batch"] == "state_change"
    assert TOOL_INBOUND_POLICY["browser_act_batch"] == ("web_page", "browser_interaction", "untrusted_external")
    assert "browser_act_batch" in SYSTEM_PROMPT

    # CORE schema (non-browser run) stays untouched and excludes browser_act_batch
    core_tools = select_stage_tools_schema(all_tools, unlocked_groups=set())
    core_names = {t["name"] for t in core_tools}
    assert "browser_act_batch" not in core_names

    # Unlocking browser group mounts browser_act_batch
    browser_tools = select_stage_tools_schema(all_tools, unlocked_groups={"browser"})
    assert "browser_act_batch" in {t["name"] for t in browser_tools}


def test_watchdog_policy_evaluates_every_step_in_browser_act_batch() -> None:
    cfg = WatchdogConfig(mode="protect", action_gate=True)
    checkout_ctx = {
        "url": "https://shop.example/checkout",
        "title": "Order Checkout",
        "has_payment_fields": True,
        "elements": {
            "e1": {"tag": "input", "type": "email", "name": "email"},
            "e2": {"tag": "button", "type": "submit", "text": "Pay Now"},
            "e3": {"tag": "button", "type": "button", "text": "Cancel"},
        },
    }

    # 1. Batch with click on "Pay Now" triggers require_approval
    d_pay = evaluate_action_gate(
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e1", "text": "buyer@example.com"},
                {"action": "click", "target": "e2"},
            ]
        },
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_pay.decision == "require_approval"
    assert d_pay.category == "payment"
    assert "buyer@example.com" not in d_pay.target

    # 2. Batch with type(press_enter=True) on checkout page triggers require_approval
    d_enter_type = evaluate_action_gate(
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e1", "text": "secret_val", "press_enter": True},
            ]
        },
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_enter_type.decision == "require_approval"
    assert d_enter_type.category == "payment"
    assert "secret_val" not in d_enter_type.target

    # 3. Batch with press_key: "Enter" on checkout page triggers require_approval
    d_enter_key = evaluate_action_gate(
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e1", "text": "a@b.com"},
                {"action": "press_key", "key": "Enter"},
            ]
        },
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_enter_key.decision == "require_approval"
    assert d_enter_key.category == "payment"

    # 4. Ordinary batch on non-sensitive page is allowed (allow_with_notice)
    normal_ctx = {
        "url": "https://docs.example/search",
        "title": "Docs",
        "has_payment_fields": False,
        "elements": {
            "e1": {"tag": "input", "type": "text", "name": "q"},
            "e2": {"tag": "button", "type": "button", "text": "Search"},
        },
    }
    d_ok = evaluate_action_gate(
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e1", "text": "camoucat"},
                {"action": "click", "target": "e2"},
            ]
        },
        config=cfg,
        page_context=normal_ctx,
    )
    assert d_ok.decision == "allow_with_notice"


@pytest.mark.asyncio
async def test_browser_act_batch_vault_cvv_taint_skip_overlay_and_live_hud_events(tmp_path: Path) -> None:
    emitted: list[dict[str, Any]] = []
    rpc_log: list[tuple[str, str, dict[str, Any] | None]] = []
    screenshot_calls = 0

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal screenshot_calls
        body = dict(kwargs.get("json_body") or {}) if kwargs.get("json_body") is not None else None
        rpc_log.append((method, path, body))
        if path == "browser/screenshot":
            screenshot_calls += 1
            return {
                "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                "url": "https://shop.test/pay",
                "title": "Pay",
                "active_tab_id": "t1",
            }
        if path == "browser/act-batch":
            await asyncio.sleep(0.01)
            return {
                "ok": True,
                "url": "https://shop.test/pay",
                "title": "Pay Form",
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://shop.test/pay", "active": True}],
                "interactive_elements": [
                    {"ref": "e1", "selector": "#email", "value": "leased@shop.test"},
                    {"ref": "e2", "selector": "#password", "type": "password", "value": "VaultSuperPw!88"},
                    {"ref": "e3", "selector": "#cvv", "value": "842"},
                ],
                "text_preview": "Submitted password VaultSuperPw!88 and cvv 842",
            }
        if path == "browser/type":
            return {
                "ok": True,
                "url": "https://shop.test/login",
                "title": "Login",
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://shop.test/login", "active": True}],
            }
        return {"ok": True, "url": "https://shop.test/home", "title": "Home", "active_tab_id": "t1"}

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(_reserved_slots=set(), sandbox_rpc=_fake_rpc),
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    orch.hub = types.SimpleNamespace(clients={object()})  # type: ignore[attr-defined]

    run = ActiveRunState(run_id="run_batch_sec", title="Batch Security", provider_id="p1", turn_seq=1)
    orch.active_runs[run.run_id] = run
    key = (run.run_id, "default")
    sid = make_browser_session_key(run.run_id, "default")

    # Seed page context, leased email placeholder, vault password handle, and single-use CVV handle
    orch._browser_page_contexts[key] = {
        "url": "https://shop.test/pay",
        "title": "Pay Form",
        "elements": {
            "e1": {"tag": "input", "type": "email", "name": "email"},
            "e2": {"tag": "input", "type": "password", "name": "password"},
            "e3": {"tag": "input", "type": "text", "name": "cvv"},
        },
    }
    ph_email = run.watchdog_scope.register_restorable(
        "EMAIL",
        "leased@shop.test",
        kind="email",
        source_trust="trusted_operator",
        source="mail_lease",
        bound_origin="site:shop.test",
    )
    pw_handle = "{{vault:vault_pw1}}"
    cvv_handle = "{{vault:vault_card1.cvv}}"
    run.vault_handles[pw_handle] = VaultHandleGrant(
        handle=pw_handle, entry_id="vault_pw1", secret="VaultSuperPw!88", scope="once", turn_id=1, remaining_uses=1
    )
    run.vault_handles[cvv_handle] = VaultHandleGrant(
        handle=cvv_handle,
        entry_id="vault_card1",
        secret="842",
        scope="once",
        turn_id=1,
        remaining_uses=1,
        redact=False,
    )
    run.seen_vault_secrets["vault_pw1"] = "VaultSuperPw!88"

    # Disallowed vault handle placement in click step must fail WITHOUT burning single-use handles!
    bad_res = await orch._execute_tool(
        run,
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e2", "text": pw_handle},
                {"action": "click", "target": cvv_handle},
            ]
        },
    )
    assert bad_res["ok"] is False
    assert bad_res["error_kind"] == "vault_field_not_allowed"
    assert pw_handle in run.vault_handles and run.vault_handles[pw_handle].remaining_uses == 1
    assert cvv_handle in run.vault_handles and run.vault_handles[cvv_handle].remaining_uses == 1

    # Schedule a background preview right before batch -> batch MUST cancel it (P0 fix preserved!)
    await orch._schedule_browser_preview(
        run,
        sid,
        "default",
        action="before_batch",
        url_hint="https://shop.test/home",
        active_tab_id="t1",
        open_tab_ids={"t1"},
    )
    assert key in orch._browser_preview_tasks

    res = await orch._execute_tool(
        run,
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "e1", "text": ph_email},
                {"action": "type", "target": "e2", "text": pw_handle},
                {"action": "type", "target": "e3", "text": cvv_handle},
                {"action": "click", "target": "#submit"},
            ]
        },
    )
    await asyncio.sleep(0.02)

    # 1. Verify sandbox RPC payload
    batch_call = next(body for _m, p, body in rpc_log if p == "browser/act-batch")
    assert batch_call is not None
    assert batch_call["session_id"] == sid
    assert batch_call["steps"][0]["text"] == "leased@shop.test"
    assert batch_call["steps"][1]["text"] == "VaultSuperPw!88"
    assert batch_call["steps"][2]["text"] == "842"
    assert batch_call["steps"][3] == {"action": "click", "target": "#submit"}
    # Only steps 1 (vault password) and 2 (vault CVV) are marked skip_overlay_steps!
    assert batch_call["skip_overlay_steps"] == [1, 2]

    # 2. Pending preview task cancelled & tainted -> ZERO screenshots taken!
    assert screenshot_calls == 0
    assert orch._is_tab_tainted(key, "t1") is True
    assert ("vault_card1", "842") in orch._get_all_cvv_scrubbers(key)

    # 3. Returned snapshot has vault values masked & echoed secrets/CVV scrubbed!
    res_dump = json.dumps(res, ensure_ascii=False)
    assert "VaultSuperPw!88" not in res_dump
    assert "842" not in res_dump
    el_by_ref = {el["ref"]: el for el in res["interactive_elements"]}
    assert el_by_ref["e2"]["value"] == "[masked]"
    assert el_by_ref["e3"]["value"] == "[masked]"

    # 4. Live HUD browser_action events emitted active=True then active=False, ZERO secrets leaked!
    hud_evs = [e for e in emitted if e.get("kind") == "browser_action" and e.get("action") == "browser_act_batch"]
    assert len(hud_evs) == 2
    assert hud_evs[0]["active"] is True
    assert hud_evs[0]["label"] == "正在批量操作页面"
    assert hud_evs[1]["active"] is False
    hud_dump = json.dumps(
        [{k: v for k, v in e.items() if k != "ts"} for e in hud_evs],
        ensure_ascii=False,
    )
    assert "VaultSuperPw!88" not in hud_dump
    assert "842" not in hud_dump

    # 5. Standalone browser_type sets skip_overlay=True for sensitive inputs and False for ordinary inputs
    await orch._execute_tool(run, "browser_type", {"target": "#password", "text": "AnyPass123!"})
    type_sens = [body for _m, p, body in rpc_log if p == "browser/type"][-1]
    assert type_sens is not None and type_sens["skip_overlay"] is True

    await orch._execute_tool(run, "browser_type", {"target": "#search", "text": "hello world"})
    type_plain = [body for _m, p, body in rpc_log if p == "browser/type"][-1]
    assert type_plain is not None and type_plain["skip_overlay"] is False

    # 6. Non-sensitive browser_act_batch on untainted browser schedules preview & sets skip_overlay_steps=[]
    orch._clear_browser_taint(key)
    res_clean = await orch._execute_tool(
        run,
        "browser_act_batch",
        {"steps": [{"action": "click", "target": "#tab-news"}, {"action": "scroll", "delta_y": 300}]},
    )
    assert res_clean["ok"] is True
    clean_batch_call = [body for _m, p, body in rpc_log if p == "browser/act-batch"][-1]
    assert clean_batch_call is not None and clean_batch_call["skip_overlay_steps"] == []
    task = orch._browser_preview_tasks.get(key)
    if task is not None:
        await task
    assert screenshot_calls == 1


@pytest.mark.asyncio
async def test_browser_action_hud_events_emitted_with_finally_cleanup_across_tools(tmp_path: Path) -> None:
    emitted: list[dict[str, Any]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/click":
            raise RuntimeError("element detached")
        return {"ok": True, "url": "https://example.test", "title": "Ex", "active_tab_id": "t1"}

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(
            _reserved_slots=set(),
            allocate_working_slot=AsyncMock(return_value={"slot": {"slot_id": 1, "proxy_url": "http://p:1"}}),
            sandbox_rpc=_fake_rpc,
        ),
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    run = ActiveRunState(run_id="run_hud", title="HUD", provider_id="p1")
    orch.active_runs[run.run_id] = run

    await orch._execute_tool(run, "browser_goto", {"url": "https://example.test"})
    await orch._execute_tool(run, "browser_scroll", {"delta_y": 200})
    await orch._execute_tool(run, "browser_press_key", {"key": "Tab"})
    await orch._execute_tool(run, "browser_drag", {"target": "e1", "delta_x": 120})
    with pytest.raises(RuntimeError, match="element detached"):
        await orch._execute_tool(run, "browser_click", {"target": "e9"})

    for act in ("browser_goto", "browser_scroll", "browser_press_key", "browser_drag", "browser_click"):
        pair = [e for e in emitted if e.get("kind") == "browser_action" and e.get("action") == act]
        assert len(pair) == 2, f"expected start+end browser_action for {act}, got {pair}"
        assert pair[0]["active"] is True
        assert pair[1]["active"] is False


# ---------------------------------------------------------------------------
# 4. Embedded noVNC Viewer & Integrated Clipboard Toggle
# ---------------------------------------------------------------------------


def test_novnc_viewer_html_embedded_view_only_and_clipboard_wiring(tmp_path: Path) -> None:
    app = create_workbench_app(data_dir=tmp_path / "viewer_data")
    with TestClient(app) as client:
        setup = client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"})
        assert setup.status_code == 200

        resp = client.get("/novnc/viewer.html?embedded=1&view_only=1&session_id=run1::default")
        assert resp.status_code == 200
        html = resp.text
        assert "initParams.get('embedded') === '1'" in html
        assert "initParams.get('view_only') === '1'" in html
        assert "onClipboardChange:" in html
        assert "type: 'clipboard_state'" in html
        assert "d.type === 'setViewOnly'" in html
        assert "d.type === 'toggleClipboard'" in html
        assert "curRfb.viewOnly = viewOnly" in html
        assert "tools.toggleClipboard()" in html
        assert "tools.setViewOnly(viewOnly)" in html
        assert "rfb.blur?.()" in html
        assert "if (!viewOnly && rfb) rfb.focus()" in html


def test_desktop_tools_embedded_mode_hides_nav_and_toggles_clipboard() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    js_probe = r"""
import assert from 'node:assert/strict';

// Minimal DOM shim for testing mountTools embedded & standalone behavior in Node.
class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.style = { setProperty(k, v) { this[k] = v; } };
    this.dataset = {};
    this.attrs = {};
    this.hidden = false;
    this.offsetWidth = 340;
    this.offsetHeight = 40;
    this.classList = {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (this._set.has(c)) this._set.delete(c); else this._set.add(c);
        } else if (force) this._set.add(c); else this._set.delete(c);
      },
      contains(c) { return this._set.has(c); },
    };
    this._innerHTML = '';
    this._listeners = {};
  }
  set innerHTML(v) {
    this._innerHTML = String(v);
    if (this._innerHTML.includes('<nav')) {
      const nav = new FakeEl('nav');
      const grip = new FakeEl('button');
      grip.classList.add('grip');
      nav.append(grip);
      this.children = [nav];
      nav.parentNode = this;
    }
  }
  get innerHTML() { return this._innerHTML; }
  append(...nodes) {
    for (const n of nodes) {
      if (n instanceof FakeEl) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter(c => c !== this);
      this.parentNode = null;
    }
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c.contains(node));
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(type, fn) { (this._listeners[type] ||= []).push(fn); }
  querySelector(sel) {
    if (sel === 'nav') return this.children.find(c => c.tagName === 'NAV') || null;
    if (sel === '.grip') return this.children.find(c => c.classList.contains('grip')) || null;
    if (sel === 'section') return this.children.find(c => c.tagName === 'SECTION') || null;
    return new FakeEl('div');
  }
}

const body = new FakeEl('body');
globalThis.document = {
  body,
  createElement: tag => new FakeEl(tag),
  addEventListener() {},
  hasFocus: () => true,
  activeElement: null,
};
globalThis.window = { parent: null, addEventListener() {} };
globalThis.window.parent = globalThis.window;
globalThis.innerWidth = 1280;
globalThis.innerHeight = 800;
globalThis.ResizeObserver = class { observe() {} };
globalThis.MutationObserver = class { observe() {} };
Object.defineProperty(globalThis, 'navigator', { value: { platform: 'MacIntel' }, configurable: true });

const { mountTools } = await import('./host/desktop-tools.js');

// 1. Embedded mode: hides <nav>, exposes toggleClipboard & isClipboardOpen, fires onClipboardChange
const states = [];
let focused = 0;
const toolsEmb = mountTools(() => ({ focus() { focused += 1; } }), {
  embedded: true,
  onClipboardChange: open => states.push(open),
});
const embRoot = body.children.at(-1);
assert.equal(embRoot.dataset.embedded, '1');
assert.equal(embRoot.querySelector('nav').style.display, 'none');
assert.equal(toolsEmb.isClipboardOpen(), false);

// Before connected (root.hidden=true), toggleClipboard does not open
assert.equal(toolsEmb.toggleClipboard(), false);
assert.equal(toolsEmb.isClipboardOpen(), false);

// After connect, root.hidden=false (shortcuts stay active!) while <nav> remains display:none
toolsEmb.setConnected(true);
assert.equal(embRoot.hidden, false);
assert.equal(embRoot.querySelector('nav').style.display, 'none');

// Open clipboard programmatically
assert.equal(toolsEmb.toggleClipboard(), true);
assert.equal(toolsEmb.isClipboardOpen(), true);
const panel = embRoot.querySelector('section');
assert.ok(panel, 'clipboard section should mount');
assert.equal(panel.classList.contains('below'), true);
assert.equal(panel.style.top, '12px');
assert.equal(states.at(-1), true);

// Close clipboard programmatically
assert.equal(toolsEmb.toggleClipboard(), false);
assert.equal(toolsEmb.isClipboardOpen(), false);
assert.equal(embRoot.querySelector('section'), null);
assert.equal(states.at(-1), false);
assert.ok(focused >= 1);

// Open again, then disconnect -> auto-closes and notifies false
assert.equal(toolsEmb.toggleClipboard(), true);
toolsEmb.setConnected(false);
assert.equal(toolsEmb.isClipboardOpen(), false);
assert.equal(states.at(-1), false);

// 2. Standalone mode (no 2nd arg): keeps <nav> visible
const toolsStd = mountTools(() => ({ focus() {} }));
const stdRoot = body.children.at(-1);
assert.equal(stdRoot.dataset.embedded, undefined);
assert.notEqual(stdRoot.querySelector('nav').style.display, 'none');
assert.equal(typeof toolsStd.setConnected, 'function');
assert.equal(typeof toolsStd.toggleClipboard, 'function');
assert.equal(typeof toolsStd.isClipboardOpen, 'function');
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node embedded desktop-tools test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 5. P0 / P1 / P2 Code Review Regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_2_tool_dag_serializes_browser_act_batch_and_cancels_on_goto_failure() -> None:
    from host.tool_dag import NodeState, ToolDagScheduler, build_dag, preview_edges

    calls = [
        NormalizedToolCall(id="c1", name="browser_goto", arguments={"url": "https://a.test", "browser_id": "b1"}),
        NormalizedToolCall(
            id="c2",
            name="browser_act_batch",
            arguments={"browser_id": "b1", "steps": [{"action": "click", "target": "e1"}]},
        ),
        NormalizedToolCall(id="c3", name="browser_click", arguments={"target": "e2", "browser_id": "b1"}),
        NormalizedToolCall(
            id="c4",
            name="browser_act_batch",
            arguments={"browser_id": "b2", "steps": [{"action": "click", "target": "e1"}]},
        ),
    ]
    nodes = build_dag(calls)
    by_id = {n.id: n for n in nodes}
    assert by_id["c2"].depends_on == ["c1"]
    assert by_id["c3"].depends_on == ["c2"]
    assert by_id["c4"].depends_on == []
    waves = {e["id"]: e["wave"] for e in preview_edges(nodes)}
    assert waves == {"c1": 0, "c2": 1, "c3": 2, "c4": 0}

    ran: list[str] = []

    async def _runner(node: Any) -> dict[str, Any]:
        ran.append(node.id)
        if node.id == "c1":
            return {"ok": False, "error": "net::ERR_CONNECTION_REFUSED"}
        return {"ok": True}

    sched = ToolDagScheduler(
        nodes,
        _runner,
        is_success=lambda res: isinstance(res, dict) and res.get("ok") is not False and not res.get("error"),
    )
    settled = await sched.run()
    state_by_id = {n.id: n.state for n in settled}
    assert state_by_id["c1"] is NodeState.FAILED
    assert state_by_id["c2"] is NodeState.CANCELLED
    assert state_by_id["c3"] is NodeState.CANCELLED
    assert state_by_id["c4"] is NodeState.SUCCEEDED
    assert "c2" not in ran and "c3" not in ran and "c4" in ran


def test_p0_3_p0_4_watchdog_policy_type_button_newline_chords_and_batch_aggregation() -> None:
    cfg = WatchdogConfig(mode="protect", action_gate=True)
    strict_cfg = WatchdogConfig(mode="strict", action_gate=True)
    checkout_ctx = {
        "url": "https://shop.example/checkout",
        "title": "Checkout",
        "has_payment_fields": True,
        "elements": {
            "e1": {"tag": "input", "type": "email", "name": "email"},
            "e2": {"tag": "button", "type": "submit", "text": "Pay Now"},
            "e3": {"tag": "button", "type": "button", "text": "Confirm Payment"},
            "e4": {"tag": "button", "type": "button", "text": "Delete Account"},
        },
    }

    # 1. browser_type targeting a payment submit button MUST require approval even when press_enter=False
    d_btn = evaluate_action_gate(
        "browser_type",
        {"target": "e2", "text": "noop", "press_enter": False},
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_btn.decision == "require_approval"
    assert d_btn.category == "payment"

    # Normal text input on checkout without newline/press_enter remains allowed
    d_input = evaluate_action_gate(
        "browser_type",
        {"target": "e1", "text": "buyer@example.com", "press_enter": False},
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_input.decision == "allow_with_notice"

    # 2. browser_type with \n or \r inside text triggers approval identically to press_enter=True
    for newline_text in ("buyer@example.com\n", "buyer@example.com\r", "a\r\nb"):
        d_nl = evaluate_action_gate(
            "browser_type",
            {"target": "e1", "text": newline_text, "press_enter": False},
            config=cfg,
            page_context=checkout_ctx,
        )
        assert d_nl.decision == "require_approval"
        assert d_nl.category == "payment"
        assert "buyer@example.com" not in d_nl.target

    # Newline inside browser_act_batch type step also triggers approval without leaking text
    d_batch_nl = evaluate_action_gate(
        "browser_act_batch",
        {"steps": [{"action": "type", "target": "e1", "text": "topsecret_pw\n"}]},
        config=cfg,
        page_context=checkout_ctx,
    )
    assert d_batch_nl.decision == "require_approval"
    assert "topsecret_pw" not in d_batch_nl.target
    assert "topsecret_pw" not in d_batch_nl.reason

    # 3. browser_press_key chord bypasses: Shift+Enter, Control+Enter, Alt+Spacebar
    for chord in ("Shift+Enter", "Control+Enter", "Meta+Return", "Alt+Spacebar", "Control+Space"):
        d_chord = evaluate_action_gate(
            "browser_press_key",
            {"key": chord},
            config=cfg,
            page_context=checkout_ctx,
        )
        assert d_chord.decision == "require_approval", f"expected approval for chord {chord}"
        assert d_chord.category == "payment"

    # 4. Multi-gated browser_act_batch aggregates ALL gated steps (no shadowing behind step 0!)
    d_single = evaluate_action_gate(
        "browser_act_batch",
        {"steps": [{"action": "click", "target": "e2"}]},
        config=strict_cfg,
        page_context=checkout_ctx,
    )
    d_multi = evaluate_action_gate(
        "browser_act_batch",
        {
            "steps": [
                {"action": "click", "target": "e2"},
                {"action": "click", "target": "e4"},
                {"action": "press_key", "key": "Control+Enter"},
            ]
        },
        config=strict_cfg,
        page_context=checkout_ctx,
    )
    assert d_multi.decision == "require_approval"
    assert "3 处高风险步骤" in d_multi.reason
    assert "第 1 步" in d_multi.reason
    assert "第 2 步" in d_multi.reason
    assert "第 3 步" in d_multi.reason
    assert "step[0]" in d_multi.approval_label
    assert "step[1]" in d_multi.approval_label
    assert "step[2]" in d_multi.approval_label
    assert d_multi.approval_target != d_single.approval_target


def test_p1_5_p1_6_p1_7_governor_failure_guard_watchdog_ctx_and_run_history(tmp_path: Path) -> None:
    from host.failure_guard import RepeatFailureGuard
    from host.run_history import _is_visible_round_start, _slice_run_history
    from host.workflow_governor import WorkflowGovernor, find_blind_post_nav_refs

    # 1. find_blind_post_nav_refs catches blind snapshot refs inside browser_act_batch
    flagged = find_blind_post_nav_refs(
        [
            NormalizedToolCall(id="c1", name="browser_goto", arguments={"url": "https://a.test"}),
            NormalizedToolCall(
                id="c2",
                name="browser_act_batch",
                arguments={
                    "steps": [
                        {"action": "type", "target": "e1", "text": "hello"},
                        {"action": "click", "target": "@e2"},
                    ]
                },
            ),
            NormalizedToolCall(
                id="c3",
                name="browser_act_batch",
                arguments={"steps": [{"action": "click", "target": "#explicit-css"}]},
            ),
        ]
    )
    assert "c2" in flagged
    assert "e1" in flagged["c2"] and "@e2" in flagged["c2"]
    assert "c3" not in flagged

    # 2. WorkflowGovernor tracks browser_act_batch page sigs, stagnation, and mail_misses reset
    gov = WorkflowGovernor(no_progress_limit=2, mail_miss_limit=2)
    snap_a = {
        "url": "https://a.test/form",
        "title": "Form",
        "interactive_elements": [{"ref": "e1", "tag": "button", "text": "Go"}],
        "text_preview": "Form page",
    }
    snap_b = {
        "url": "https://a.test/done",
        "title": "Done",
        "interactive_elements": [],
        "text_preview": "Done page",
    }
    batch_args = {"steps": [{"action": "click", "target": "e1"}]}
    gov.observe("browser_goto", {"url": "https://a.test/form"}, snap_a)
    # Two unchanged browser_act_batch calls trip stagnation breaker
    gov.observe("browser_act_batch", batch_args, snap_a)
    dir2 = gov.observe("browser_act_batch", batch_args, snap_a)
    assert dir2 is not None and dir2["code"] == "no_progress_action"
    pre = gov.preflight("browser_act_batch", batch_args)
    assert pre is not None and pre["error_kind"] == "workflow_no_progress"
    # Mail miss lockout clears when browser_act_batch causes a real page change
    gov.observe("mail_wait_verification", {"email": "u@a.test"}, {"found": False, "email": "u@a.test"})
    gov.observe("mail_wait_verification", {"email": "u@a.test"}, {"found": False, "email": "u@a.test"})
    assert gov.preflight("mail_wait_verification", {"email": "u@a.test"}) is not None
    gov.observe("browser_act_batch", {"steps": [{"action": "click", "target": "#submit"}]}, snap_b)
    assert gov.preflight("mail_wait_verification", {"email": "u@a.test"}) is None

    # 3. RepeatFailureGuard browser interaction pivot hint includes browser_act_batch
    fg = RepeatFailureGuard(tool_stall_threshold=3)
    for i in range(3):
        fg.observe("browser_act_batch", {"steps": [{"action": "click", "target": f"#b{i}"}]}, {"ok": False, "error": "not found"})
    stall = fg.check_strategy_stall("browser_act_batch")
    assert stall is not None
    assert "browser_snapshot" in stall["suggested_pivot"]

    # 4. _update_watchdog_page_context accepts browser_act_batch directly
    _, orch = _make_orch(tmp_path)
    orch._update_watchdog_page_context(
        "r1",
        "default",
        "browser_act_batch",
        {
            "url": "https://shop.test/checkout",
            "title": "Pay",
            "interactive_elements": [{"ref": "e9", "tag": "button", "type": "submit", "text": "Pay Now"}],
        },
    )
    ctx = orch._get_watchdog_page_context("r1", "default", target="e9")
    assert ctx["url"] == "https://shop.test/checkout"
    assert ctx["element"]["type"] == "submit"

    # 5. run_history treats [人工接管完成] as internal (NOT a new visible round)
    msgs = [
        {"role": "user", "content": "帮我完成登录"},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "[人工接管完成] 操作员已完成实时浏览器操作，请继续。"},
        {"role": "assistant", "content": "继续完成"},
    ]
    assert _is_visible_round_start(msgs[0]) is True
    assert _is_visible_round_start(msgs[2]) is False
    sliced_msgs, _, win = _slice_run_history(msgs, [], tail_rounds=1)
    assert win["total_rounds"] == 1
    assert len(sliced_msgs) == 4


def test_p2_1_p2_2_browser_action_ephemeral_cvv_scrub_and_event_hub_backpressure(tmp_path: Path) -> None:
    from host.event_hub import EventHub, _ClientQueue, _is_droppable

    emitted: list[dict[str, Any]] = []
    _, orch = _make_orch(
        tmp_path,
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    run = ActiveRunState(run_id="run_hud_cvv", title="CVV", provider_id="p1")
    orch.active_runs[run.run_id] = run
    key = (run.run_id, "default")
    orch._browser_tab_cvv_scrubbers[key] = {"t1": [("vault_card1", "842")]}
    orch._sync_browser_taint_mirrors(key)

    orch._emit_browser_action(
        run,
        "default",
        "browser_click",
        "点击确认安全码 842",
        active=True,
        url="https://pay.example/step/842/confirm",
        title="Confirm CVV 842",
    )
    # Emitted via _broadcast, NEVER appended to run.events
    assert run.events == []
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev["kind"] == "browser_action"
    assert ev["run_id"] == run.run_id
    dumped = json.dumps({k: v for k, v in ev.items() if k != "ts"}, ensure_ascii=False)
    assert "842" not in dumped

    # EventHub backpressure: active=True is droppable, active=False is non-droppable/reliable
    assert _is_droppable("agent_event", {"kind": "browser_action", "active": True}) is True
    assert _is_droppable("agent_event", {"kind": "browser_action", "active": False}) is False
    assert _is_droppable("browser_action", {"active": True}) is True
    assert _is_droppable("browser_action", {"active": False}) is False

    hub = EventHub()
    hub.emit("agent_event", {"kind": "thinking", "step": 1})
    base_seq = hub.current_seq
    hub.emit("agent_event", {"kind": "browser_action", "active": True, "label": "working"})
    hub.emit("agent_event", {"kind": "browser_action", "active": False, "label": "done"})
    replayed = [json.loads(frame)["data"] for frame in hub.replay_since(base_seq)]
    assert all(not (d.get("kind") == "browser_action" and d.get("active") is True) for d in replayed)
    assert any(d.get("kind") == "browser_action" and d.get("active") is False for d in replayed)

    q = _ClientQueue(maxsize=2)
    assert q.put_nowait(True, "pulse1") is True
    assert q.put_nowait(True, "pulse2") is True
    # Another active=True droppable pulse drops silently
    assert q.put_nowait(True, "pulse3") is True
    # Reliable active=False evicts oldest droppable pulse and enqueues cleanly
    assert q.put_nowait(False, "done_signal") is True
    assert len(q) == 2


@pytest.mark.asyncio
async def test_p1_3_p1_4_manual_takeover_suppresses_notifications_stops_multi_tool_wave_and_cleans_up_finally(
    tmp_path: Path,
) -> None:
    from host.remote_approval import RemoteApprovalManager

    emitted: list[dict[str, Any]] = []
    notify_calls: list[dict[str, Any]] = []
    fake_notifier = types.SimpleNamespace(
        notify=lambda *a, **kw: notify_calls.append({"args": a, "kwargs": kw}),
        dispatch=lambda *a, **kw: notify_calls.append({"args": a, "kwargs": kw}),
    )
    store, orch = _make_orch(
        tmp_path,
        notifier=fake_notifier,
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    orch._notify_safe = lambda event, **kw: notify_calls.append({"event": event, **kw})  # type: ignore[method-assign]
    prov = store.upsert_provider(
        name="MockProv",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_keys=["sk-test-1234567890"],
    )

    run = ActiveRunState(run_id="run_tk_wave", title="Wave Takeover", provider_id=prov["id"])
    run.messages.append({"role": "user", "content": "连续点击两个按钮"})
    orch.active_runs[run.run_id] = run

    rpc_targets: list[str] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/click":
            tgt = kwargs["json_body"]["target"]
            rpc_targets.append(tgt)
            if tgt == "e1":
                # Operator requests takeover while tool #1 of a 2-tool wave is running!
                orch.request_manual_takeover(run.run_id, browser_id="default")
            return {"ok": True, "url": "https://example.test/step", "title": "Step"}
        return {"ok": True}

    orch.docker_mgr = types.SimpleNamespace(  # type: ignore[assignment]
        _reserved_slots=set(),
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[method-assign]

    step = 0
    seen_step2_msgs: list[dict[str, Any]] = []

    async def _stream_complete(_prov: Any, *, messages: list[dict[str, Any]], **_kw: Any) -> NormalizedLLMResponse:
        nonlocal step
        step += 1
        if step == 1:
            return NormalizedLLMResponse(
                content="",
                tool_calls=[
                    NormalizedToolCall(id="tc_1", name="browser_click", arguments={"target": "e1"}),
                    NormalizedToolCall(id="tc_2", name="browser_click", arguments={"target": "e2"}),
                ],
            )
        seen_step2_msgs.extend(messages)
        return NormalizedLLMResponse(content="完成", tool_calls=[])

    orch.llm_gw = types.SimpleNamespace(stream_complete=_stream_complete)  # type: ignore[assignment]

    loop_task = asyncio.create_task(orch._agent_loop(run))
    run.task = loop_task
    for _ in range(100):
        if run.status == "waiting_for_human":
            break
        await asyncio.sleep(0.01)
    assert run.status == "waiting_for_human"
    # Tool #2 MUST NOT have been executed in sandbox!
    assert rpc_targets == ["e1"]
    # External notification MUST be suppressed for manual takeover!
    assert not any(c.get("event") == "waiting_for_human" for c in notify_calls)
    # RemoteApprovalManager MUST refuse to mint URL / card context for manual_takeover
    ram = RemoteApprovalManager(orchestrator=orch)
    assert ram.build_action_url("waiting_for_human", run.run_id, {"public_base_url": "https://wb.example"}) == ""
    assert ram.build_card_context("waiting_for_human", run.run_id) == {}

    orch.resume_from_human(run.run_id, note="已接管操作")
    await asyncio.wait_for(loop_task, timeout=3.0)
    assert run.status == "completed"
    # Valid assistant -> tool(tc_1) -> tool(tc_2) -> user([人工接管完成]) wire pairing!
    tail_roles = [m["role"] for m in seen_step2_msgs[-4:]]
    assert tail_roles == ["assistant", "tool", "tool", "user"]
    tc2_payload = json.loads(seen_step2_msgs[-2]["content"])
    assert tc2_payload["skipped"] is True and tc2_payload["manual_takeover"] is True

    # Finally cleanup: if loop aborts while manual_takeover_requested is still True, emits active=False & resets fields
    run2 = ActiveRunState(run_id="run_tk_abort", title="Abort", provider_id=prov["id"])
    run2.messages.append({"role": "user", "content": "abort test"})
    orch.active_runs[run2.run_id] = run2
    emitted.clear()

    async def _boom_stream(*_a: Any, **_kw: Any) -> NormalizedLLMResponse:
        run2.manual_takeover_requested = True
        run2.manual_takeover_browser_id = "b9"
        run2.manual_takeover_reason = "pending reason"
        raise RuntimeError("boom")

    orch.llm_gw = types.SimpleNamespace(stream_complete=_boom_stream)  # type: ignore[assignment]
    t2 = asyncio.create_task(orch._agent_loop(run2))
    run2.task = t2
    await asyncio.wait_for(t2, timeout=3.0)
    assert run2.manual_takeover_requested is False
    assert run2.manual_takeover_browser_id == "default"
    assert run2.manual_takeover_reason == ""
    cancel_evs = [
        e for e in emitted if e.get("kind") == "browser_action" and e.get("action") == "takeover_requested" and e.get("active") is False
    ]
    assert len(cancel_evs) == 1
    assert cancel_evs[0]["browser_id"] == "b9"


def test_p1_1_p1_2_p2_4_operator_routes_active_guard_ssrf_port_mismatch_navigated_and_taint_race(
    tmp_path: Path,
) -> None:
    rpc_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    back_navigated = False
    bump_taint_during_nav = False
    orch_holder: dict[str, Any] = {}

    async def _fake_rpc(self: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_calls.append((method, path, kwargs.get("json_body")))
        if path == "browser/back":
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "navigated": back_navigated,
                "url": "https://clean.test/home" if back_navigated else "https://bank.test/pay",
                "active_tab_id": "t1",
            }
        if path == "browser/forward":
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "navigated": False,
                "url": "https://clean.test/other",
                "active_tab_id": "t1",
            }
        if path == "browser/goto":
            if bump_taint_during_nav:
                key = ("run_race", "default")
                orch_holder["orch"]._browser_taint_gen[key] = orch_holder["orch"]._browser_taint_gen.get(key, 0) + 1
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "url": kwargs["json_body"]["url"],
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": kwargs["json_body"]["url"], "active": True}],
            }
        if path == "browser/tabs/new":
            return {
                "session_id": kwargs["json_body"]["session_id"],
                "opened_tab_id": "t_bg",
                "active_tab_id": "t1" if not kwargs["json_body"].get("switch") else "t_bg",
                "url": kwargs["json_body"].get("url") or "about:blank",
            }
        return {"ok": True, "active_tab_id": "t1"}

    with patch.object(DockerSandboxManager, "sandbox_rpc", _fake_rpc):
        app = create_workbench_app(data_dir=tmp_path / "op_routes_data")
        with TestClient(app) as client:
            assert client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"}).status_code == 200
            orch = app.state.orchestrator
            orch_holder["orch"] = orch

            # 1. Active-run guard returns 409 on ALL 7 mutating routes while status == "running"
            running_run = ActiveRunState(
                run_id="run_busy", title="busy", provider_id="p1", status="running", task=_alive_task()
            )
            orch.active_runs[running_run.run_id] = running_run
            before_rpc = len(rpc_calls)
            for path, body in (
                ("/api/browser/navigate", {"session_id": "run_busy::default", "url": "example.com"}),
                ("/api/browser/back", {"session_id": "run_busy::default"}),
                ("/api/browser/forward", {"session_id": "run_busy::default"}),
                ("/api/browser/reload", {"session_id": "run_busy::default"}),
                ("/api/browser/tabs/new", {"session_id": "run_busy::default"}),
                ("/api/browser/tabs/switch", {"session_id": "run_busy::default", "tab_id": "t1"}),
                ("/api/browser/tabs/close", {"session_id": "run_busy::default", "tab_id": "t1"}),
            ):
                r409 = client.post(path, json=body)
                assert r409.status_code == 409, f"expected 409 for {path}, got {r409.status_code}"
            assert len(rpc_calls) == before_rpc

            # Once paused in waiting_for_human, operator navigation succeeds
            running_run.status = "waiting_for_human"
            assert client.post("/api/browser/navigate", json={"session_id": "run_busy::default", "url": "example.com"}).status_code == 200

            # 2. session_id vs run_id / browser_id mismatch returns 400
            assert (
                client.post(
                    "/api/browser/navigate",
                    json={"session_id": "run_a::default", "run_id": "run_b", "url": "example.com"},
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/browser/navigate",
                    json={"session_id": "run_a::b1", "browser_id": "b2", "url": "example.com"},
                ).status_code
                == 400
            )

            # 3. Invalid port & internal control-plane / metadata hosts rejected with 400
            for bad_url in (
                "http://example.com:99999/test",
                "http://example.com:0/test",
                "http://example.com:notaport/test",
                "http://proxy-gateway:18080/slots",
                "http://sandbox:8000/health",
                "http://workbench:10000/api/auth/status",
                "http://169.254.169.254/latest/meta-data/",
                "169.254.169.254/latest/meta-data/",
                "http://[::ffff:169.254.169.254]/latest/meta-data/",
            ):
                resp = client.post("/api/browser/navigate", json={"session_id": "run_x::default", "url": bad_url})
                assert resp.status_code == 400, f"expected 400 for {bad_url!r}, got {resp.status_code}"

            # 4. back/forward with navigated=False MUST NOT clear fail-closed taint
            key_bf = ("run_bf", "default")
            orch._browser_tab_taint[key_bf] = {"t1": ""}  # fail-closed unknown origin
            orch._sync_browser_taint_mirrors(key_bf)
            back_navigated = False
            assert client.post("/api/browser/back", json={"session_id": "run_bf::default"}).status_code == 200
            assert orch._is_tab_tainted(key_bf, "t1") is True
            assert client.post("/api/browser/forward", json={"session_id": "run_bf::default"}).status_code == 200
            assert orch._is_tab_tainted(key_bf, "t1") is True
            # When navigated=True onto a clean URL, taint DOES clear
            back_navigated = True
            assert client.post("/api/browser/back", json={"session_id": "run_bf::default"}).status_code == 200
            assert orch._is_tab_tainted(key_bf, "t1") is False

            # 5. tabs/new forwards switch=False and does NOT overwrite foreground page context
            orch._browser_page_contexts[("run_bg", "default")] = {
                "url": "https://shop.test/checkout",
                "title": "Checkout",
                "elements": {"e1": {"tag": "button", "text": "Pay"}},
            }
            r_bg = client.post(
                "/api/browser/tabs/new",
                json={"session_id": "run_bg::default", "url": "https://docs.test", "switch": False},
            )
            assert r_bg.status_code == 200
            assert rpc_calls[-1][2] == {
                "session_id": "run_bg::default",
                "url": "https://docs.test",
                "switch": False,
                "lightweight": True,
            }
            assert orch._browser_page_contexts[("run_bg", "default")]["url"] == "https://shop.test/checkout"

            # 5b. Lightweight same-URL reload invalidates stale watchdog elements
            orch._browser_page_contexts[("run_reload_lw", "default")] = {
                "url": "https://shop.test/pay",
                "title": "Pay",
                "elements": {"e1": {"tag": "input", "type": "password"}},
                "has_payment_fields": True,
            }
            orch._update_watchdog_page_context(
                "run_reload_lw",
                "default",
                "browser_snapshot",
                {"url": "https://shop.test/pay", "title": "Pay", "lightweight": True},
            )
            assert orch._browser_page_contexts[("run_reload_lw", "default")]["elements"] == {}
            assert orch._browser_page_contexts[("run_reload_lw", "default")]["has_payment_fields"] is False

            # 6. Taint race guard: concurrent taint_gen bump during navigate RPC prevents clearing taint
            key_race = ("run_race", "default")
            orch._browser_tab_taint[key_race] = {"t1": "https://bank.test/pay"}
            orch._sync_browser_taint_mirrors(key_race)
            bump_taint_during_nav = True
            assert (
                client.post("/api/browser/navigate", json={"session_id": "run_race::default", "url": "https://clean.test"}).status_code
                == 200
            )
            assert orch._is_tab_tainted(key_race, "t1") is True


@pytest.mark.asyncio
async def test_p2_3_p2_6_batch_null_defaults_grant_preservation_untaint_preview_open_chromeless_and_cvv3(
    tmp_path: Path,
) -> None:
    rpc_log: list[tuple[str, dict[str, Any]]] = []
    screenshot_calls = 0

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal screenshot_calls
        body = dict(kwargs.get("json_body") or {})
        rpc_log.append((path, body))
        if path == "browser/screenshot":
            screenshot_calls += 1
            return {
                "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                "url": "https://shop.test/done",
                "title": "Done",
                "active_tab_id": "t1",
            }
        if path == "browser/act-batch":
            return {
                "ok": True,
                "url": "https://shop.test/done",
                "title": "Done",
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://shop.test/done", "active": True}],
                "stopped_reason": "navigated",
            }
        if path == "browser/start":
            return {"session_id": body.get("session_id", "s"), "running": True, "reused": False}
        return {"ok": True}

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(
            _reserved_slots=set(),
            allocate_working_slot=AsyncMock(return_value={"slot": {"slot_id": 1, "proxy_url": "http://p:1"}}),
            sandbox_rpc=_fake_rpc,
        ),
    )
    orch.hub = types.SimpleNamespace(clients={object()})  # type: ignore[attr-defined]
    run = ActiveRunState(run_id="run_p2_batch", title="P2", provider_id="p1", turn_seq=1)
    orch.active_runs[run.run_id] = run

    # 1. browser_open_session only forwards chromeless when explicitly provided
    await orch._execute_tool(run, "browser_open_session", {"use_active_proxy": False})
    assert "chromeless" not in rpc_log[-1][1]
    await orch._execute_tool(run, "browser_open_session", {"use_active_proxy": False, "chromeless": False})
    assert rpc_log[-1][1]["chromeless"] is False

    # 2. 3-digit CVV recognized by _is_sensitive_typed_value
    cvv_h = "{{vault:vault_c1.cvv}}"
    run.vault_handles[cvv_h] = VaultHandleGrant(
        handle=cvv_h, entry_id="vault_c1", secret="842", scope="once", turn_id=1, remaining_uses=1, redact=False
    )
    assert orch._is_sensitive_typed_value(run, "842") is True
    assert orch._is_sensitive_typed_value(run, "84") is False

    # 3. Malformed step AFTER a vault step MUST NOT burn single-use vault grant
    bad_malformed = await orch._execute_tool(
        run,
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "#cvv", "text": cvv_h},
                {"action": "scroll", "delta_y": "not_an_int"},
            ]
        },
    )
    assert bad_malformed["ok"] is False
    assert cvv_h in run.vault_handles and run.vault_handles[cvv_h].remaining_uses == 1

    # 4. Explicit delta_y=None and ms=None default cleanly to 500 without crashing
    ok_nulls = await orch._execute_tool(
        run,
        "browser_act_batch",
        {
            "steps": [
                {"action": "type", "target": "#cvv", "text": cvv_h},
                {"action": "scroll", "delta_y": None},
                {"action": "wait", "ms": None},
            ]
        },
    )
    assert ok_nulls["ok"] is True
    batch_body = [b for p, b in rpc_log if p == "browser/act-batch"][-1]
    assert batch_body["steps"][1] == {"action": "scroll", "delta_y": 500}
    assert batch_body["steps"][2] == {"action": "wait", "ms": 500}

    # 5. Non-sensitive browser_act_batch navigating off a previously tainted page clears taint & refreshes preview
    key = (run.run_id, "default")
    orch._browser_tab_taint[key] = {"t1": "https://shop.test/pay"}
    orch._sync_browser_taint_mirrors(key)
    screenshot_calls = 0
    nav_res = await orch._execute_tool(
        run,
        "browser_act_batch",
        {"steps": [{"action": "click", "target": "#continue"}]},
    )
    assert nav_res["ok"] is True
    task = orch._browser_preview_tasks.get(key)
    if task is not None:
        await task
    assert orch._is_tab_tainted(key, "t1") is False
    assert screenshot_calls == 1


def test_p0_5_p2_7_desktop_tools_view_only_blocks_upload_focus_and_embedded_resize_widens_left() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    js_probe = r"""
import assert from 'node:assert/strict';

class FakeEl {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.style = { setProperty(k, v) { this[k] = v; } };
    this.dataset = {};
    this.attrs = {};
    this.hidden = false;
    this.disabled = false;
    this.readOnly = false;
    this.value = '';
    this.textContent = '';
    this.offsetWidth = 340;
    this.offsetHeight = 126;
    this._captured = new Set();
    this.classList = {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      toggle(c, force) {
        if (force === undefined) {
          if (this._set.has(c)) this._set.delete(c); else this._set.add(c);
        } else if (force) this._set.add(c); else this._set.delete(c);
      },
      contains(c) { return this._set.has(c); },
    };
    this._innerHTML = '';
    this._bySel = {};
  }
  setPointerCapture(id) { this._captured.add(id); }
  hasPointerCapture(id) { return this._captured.has(id); }
  set innerHTML(v) {
    this._innerHTML = String(v);
    if (this._innerHTML.includes('<nav')) {
      const nav = new FakeEl('nav');
      const grip = new FakeEl('button');
      grip.classList.add('grip');
      nav.append(grip);
      this.children = [nav];
      nav.parentNode = this;
    } else if (this._innerHTML.includes('data-action="sandbox"')) {
      this._bySel = {
        '.settings': new FakeEl('button'),
        '.options': new FakeEl('div'),
        '[name=sync]': new FakeEl('input'),
        '[name=sandbox]': new FakeEl('input'),
        'textarea': new FakeEl('textarea'),
        '[data-action=local]': new FakeEl('button'),
        '[data-action=sandbox]': new FakeEl('button'),
        '[data-action=close]': new FakeEl('button'),
        '.size': new FakeEl('span'),
        'output': new FakeEl('output'),
      };
    }
  }
  get innerHTML() { return this._innerHTML; }
  append(...nodes) {
    for (const n of nodes) {
      if (n instanceof FakeEl) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter(c => c !== this);
      this.parentNode = null;
    }
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c.contains(node));
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener() {}
  focus() {}
  select() {}
  querySelector(sel) {
    if (this._bySel[sel]) return this._bySel[sel];
    if (sel === 'nav') return this.children.find(c => c.tagName === 'NAV') || null;
    if (sel === '.grip') return this.children.find(c => c.classList.contains('grip')) || null;
    if (sel === 'section') return this.children.find(c => c.tagName === 'SECTION') || null;
    return new FakeEl('div');
  }
}

const body = new FakeEl('body');
globalThis.document = {
  body,
  createElement: tag => new FakeEl(tag),
  addEventListener() {},
  hasFocus: () => true,
  activeElement: null,
};
globalThis.window = { parent: null, addEventListener() {} };
globalThis.window.parent = globalThis.window;
globalThis.innerWidth = 1280;
globalThis.innerHeight = 800;
globalThis.ResizeObserver = class { observe() {} };
globalThis.MutationObserver = class { observe() {} };
Object.defineProperty(globalThis, 'navigator', { value: { platform: 'MacIntel', clipboard: { readText: async () => 'hello' } }, configurable: true });
let fetchCalls = 0;
globalThis.fetch = async () => { fetchCalls += 1; return { ok: true, json: async () => ({ text: 'ok' }) }; };

const { mountTools } = await import('./host/desktop-tools.js');

let focused = 0;
const rfb = { viewOnly: true, focus() { focused += 1; } };
const tools = mountTools(() => rfb, { embedded: true });
tools.setConnected(true);
tools.setViewOnly(true);

assert.equal(tools.toggleClipboard(), true);
const root = body.children.at(-1);
const panel = root.querySelector('section');
const sendBtn = panel.querySelector('[data-action=sandbox]');
const output = panel.querySelector('output');
const field = panel.querySelector('textarea');
field.value = 'blocked text';

// 1. In viewOnly=true, "复制至沙箱" button is disabled and invoking onclick does NOT call fetch
assert.equal(sendBtn.disabled, true);
await sendBtn.onclick();
assert.equal(fetchCalls, 0);
assert.match(output.textContent, /只读/);

// 2. Closing clipboard while viewOnly=true MUST NOT call rfb.focus()
assert.equal(tools.toggleClipboard(), false);
assert.equal(focused, 0);

// 3. Switching viewOnly=false re-enables "复制至沙箱" and restores focusDesktop
rfb.viewOnly = false;
tools.setViewOnly(false);
assert.equal(tools.toggleClipboard(), true);
const panel2 = root.querySelector('section');
assert.equal(panel2.querySelector('[data-action=sandbox]').disabled, false);

// 4. Embedded resize handle widens the right-anchored panel when dragging left (clientX decreases)
const handle = panel2.querySelector('.size');
handle.onpointerdown({ button: 0, pointerId: 1, clientX: 900, clientY: 200 });
handle.onpointermove({ pointerId: 1, clientX: 820, clientY: 240 });
assert.equal(panel2.style.width, '420px');
assert.equal(panel2.style.left, `${1280 - 420 - 12}px`);
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_probe],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node viewOnly/resize test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

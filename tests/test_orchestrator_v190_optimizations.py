"""Regression and unit tests for v1.90 Workstream 2 orchestrator optimizations."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from host.agent_orchestrator import (
    ActiveRunState,
    AgentOrchestrator,
    _SENSITIVE_TYPE_TARGET_RE,
    make_browser_session_key,
)
from host.chat_uploads import save_chat_upload
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.orchestrator_prompt import SYSTEM_PROMPT
from host.orchestrator_tool_schema import (
    BROWSER_DETAIL_TOOL_NAMES,
    get_workbench_tools_schema,
    select_stage_tools_schema,
)
from host.orchestrator_watchdog import _PAYMENT_FIELD_RE
from host.state_db import HostStateStore
from host.tool_dag import ToolDagScheduler, build_dag, resource_keys
from host.yescaptcha import DEFAULT_POLL_SCHEDULE, YesCaptchaClient, aclose_pooled_clients

TINY_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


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
# 1. P0 Fix: Separate proxy_slots from live browsers + lazy slot claim + eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_proxy_slots_separated_from_browser_slots_no_turn2_leak_and_eviction(tmp_path: Path) -> None:
    store, orch = _make_orch(tmp_path)
    all_tools = get_workbench_tools_schema()

    run = ActiveRunState(run_id="run_proto_only", title="Pure Protocol", provider_id="p1")
    run.messages.append({"role": "user", "content": "测试 https://api.example.com/v1/health 接口"})
    orch.active_runs[run.run_id] = run

    # Non-network tools must NOT claim proxy slots in self._session_slots
    await orch._execute_tool(run, "password_generate", {"length": 16})
    await orch._execute_tool(run, "vault_search", {"query": "example"})
    await orch._execute_tool(run, "task_plan", {"goal": "check api", "steps": [{"title": "probe"}]})
    assert orch._session_slots == {}
    assert run.proxy_slots == {}
    assert run.browser_slots == {}

    # proxy_allocate_slot & protocol_http_request populate run.proxy_slots (NOT run.browser_slots!)
    sid = make_browser_session_key(run.run_id, "default")
    await orch._execute_tool(run, "proxy_allocate_slot", {"region": "us"})
    assert sid in run.proxy_slots
    assert run.browser_slots == {}
    assert sid in orch._session_slots

    await orch._execute_tool(run, "protocol_http_request", {"url": "https://api.example.com/v1/health"})
    assert run.browser_slots == {}
    assert sid in run.proxy_slots

    # Turn 2 tool selection must STILL NOT mount the 18 BROWSER_DETAIL_TOOL_NAMES
    turn2_tools = orch._resolve_turn_tools_schema(run, all_tools)
    turn2_names = {t["name"] for t in turn2_tools}
    assert turn2_names.isdisjoint(BROWSER_DETAIL_TOOL_NAMES)

    # Idle terminal protocol run with lingering active_slot/proxy_slots MUST release slots and be evicted
    run.status = "completed"
    run.last_persisted_at = time.monotonic() - 3600.0
    run.last_persist_ok = True

    # Add a second idle terminal run that HAS a live browser -> must NOT be evicted
    live_run = ActiveRunState(run_id="run_live_br", title="Live Browser", provider_id="p1", status="completed")
    live_run.last_persisted_at = time.monotonic() - 3600.0
    live_run.last_persist_ok = True
    live_sid = make_browser_session_key(live_run.run_id, "default")
    live_run.browser_slots[live_sid] = {"slot_id": 2, "proxy_url": "http://proxy-gateway:19002"}
    orch._browser_active_sids[(live_run.run_id, "default")] = live_sid
    orch.active_runs[live_run.run_id] = live_run

    evicted = orch.evict_idle_runs(idle_sec=60.0)
    assert evicted == 1
    assert run.run_id not in orch.active_runs
    assert sid not in orch._session_slots
    assert run.proxy_slots == {}
    assert run.active_slot == {}
    assert live_run.run_id in orch.active_runs


@pytest.mark.asyncio
async def test_p0_agent_loop_finally_releases_protocol_run_slots(tmp_path: Path) -> None:
    store, orch = _make_orch(tmp_path)
    prov = store.upsert_provider(
        name="MockProv",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_keys=["sk-test-1234567890"],
    )
    step = 0

    async def _stream_complete(*_a: Any, **_kw: Any) -> NormalizedLLMResponse:
        nonlocal step
        step += 1
        if step == 1:
            return NormalizedLLMResponse(
                content="probe",
                tool_calls=[
                    NormalizedToolCall(
                        id="c1",
                        name="protocol_http_request",
                        arguments={"url": "https://api.example.com/ping"},
                    )
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 10},
            )
        return NormalizedLLMResponse(content="done", tool_calls=[], usage={"prompt_tokens": 120, "completion_tokens": 10})

    orch.llm_gw = types.SimpleNamespace(stream_complete=_stream_complete)  # type: ignore[assignment]
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_proto_release", title="Proto Release", provider_id=prov["id"])
    run.messages.append({"role": "user", "content": "测试接口连通性"})
    orch.active_runs[run.run_id] = run

    await orch._agent_loop(run)
    assert run.status == "completed"
    # Pure protocol run has no live browser -> slots released on completion!
    assert orch._session_slots == {}
    assert run.proxy_slots == {}
    assert run.active_slot == {}


# ---------------------------------------------------------------------------
# 2. P0 Fix: _auto_resolve_page_challenge GET snapshot, no duplicate preview, max_rounds=6
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_auto_resolve_page_challenge_uses_get_snapshot_max_rounds_6_and_single_preview(
    tmp_path: Path,
) -> None:
    rpc_log: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_log.append((method, path, kwargs.get("params"), kwargs.get("json_body")))
        if path == "browser/goto":
            return {
                "url": "https://target.test/register",
                "human_verification_required": True,
                "verification_reason": "Turnstile",
                "active_tab_id": "t1",
            }
        if path == "browser/snapshot":
            assert method == "GET", f"browser/snapshot MUST use GET, got {method}"
            assert kwargs.get("params") == {"session_id": "run_auto::default"}
            return {
                "url": "https://target.test/register",
                "title": "Cleared",
                "human_verification_required": False,
                "active_tab_id": "t1",
            }
        return {"ok": True}

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(
            _reserved_slots=set(),
            sandbox_rpc=_fake_rpc,
            gateway_request=AsyncMock(return_value={"ok": True}),
        ),
    )
    captcha_args: list[dict[str, Any]] = []

    async def _fake_captcha_driver(_run: Any, _sid: str, args: dict[str, Any]) -> dict[str, Any]:
        captcha_args.append(dict(args))
        return {"ok": True, "solved": True, "rounds": [{"round": 1}]}

    orch._captcha_driver = _fake_captcha_driver  # type: ignore[method-assign]
    orch._capture_browser_preview = AsyncMock(return_value=None)  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_auto", title="Auto Captcha", provider_id="p1")
    res = await orch._execute_tool(
        run,
        "browser_goto",
        {"url": "https://target.test/register", "auto_solve_captcha": True},
    )
    assert res["human_verification_required"] is False
    assert res["auto_captcha"]["solved"] is True
    assert captcha_args == [{"action": "solve", "max_rounds": 6, "auto_external": True}]
    assert any(m == "GET" and p == "browser/snapshot" for m, p, _, _ in rpc_log)
    # Exactly ONE preview capture (from browser_goto, NOT duplicated inside _auto_resolve_page_challenge)
    assert orch._capture_browser_preview.await_count == 1


# ---------------------------------------------------------------------------
# 3. P0 Fix: ToolDagScheduler parallel result_read & mail_wait_verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_tool_dag_parallel_result_read_and_distinct_mail_wait() -> None:
    assert "exclusive" not in resource_keys("result_read", {"evidence_id": "ev_1"})
    assert resource_keys("mail_wait_verification", {"email": "Alice@One.test"}) == ("mail:alice@one.test",)
    assert resource_keys("mail_wait_verification", {"email": "bob@two.test"}) == ("mail:bob@two.test",)

    # 3 result_read calls execute concurrently
    read_calls = [
        NormalizedToolCall(id=f"r{i}", name="result_read", arguments={"evidence_id": f"ev_{i}"})
        for i in range(3)
    ]
    nodes = build_dag(read_calls)
    assert all(n.depends_on == [] for n in nodes)

    active = 0
    peak = 0

    async def _runner(node: Any) -> dict[str, Any]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.04)
        active -= 1
        return {"ok": True, "id": node.id}

    sched = ToolDagScheduler(nodes, _runner)
    await sched.run()
    assert peak == 3

    # Distinct email mailboxes poll concurrently; same email serializes
    mail_calls = [
        NormalizedToolCall(id="m1", name="mail_wait_verification", arguments={"email": "a@one.test"}),
        NormalizedToolCall(id="m2", name="mail_wait_verification", arguments={"email": "b@two.test"}),
        NormalizedToolCall(id="m3", name="mail_wait_verification", arguments={"email": "a@one.test"}),
    ]
    m_nodes = build_dag(mail_calls)
    assert m_nodes[0].depends_on == []
    assert m_nodes[1].depends_on == []
    assert m_nodes[2].depends_on == ["m1"]

    m_active = 0
    m_peak = 0

    async def _m_runner(node: Any) -> dict[str, Any]:
        nonlocal m_active, m_peak
        m_active += 1
        m_peak = max(m_peak, m_active)
        await asyncio.sleep(0.04)
        m_active -= 1
        return {"ok": True}

    await ToolDagScheduler(m_nodes, _m_runner).run()
    assert m_peak == 2


# ---------------------------------------------------------------------------
# 4. P0 + P1 Fix: workflow_batch slot reservation, zero 2nd python subprocess,
#    semaphore-aware delay, parallel setup, live batch_progress, secret cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_p1_workflow_batch_optimizations(tmp_path: Path) -> None:
    emitted: list[dict[str, Any]] = []
    free_slots = [12, 13, 14, 15]
    in_flight_slots: set[int] = set()
    slot_collisions: list[int] = []
    released_slots: list[int] = []
    py_calls: list[dict[str, Any]] = []

    setup_overlap_proxy_waiting = asyncio.Event()
    setup_overlap_mail_reached = asyncio.Event()
    parallel_setup_observed = False

    async def _reserve_free_slot() -> int:
        s = free_slots.pop()
        if s in in_flight_slots:
            slot_collisions.append(s)
        in_flight_slots.add(s)
        return s

    async def _release_reserved_slot(slot_id: int) -> None:
        in_flight_slots.discard(slot_id)
        released_slots.append(slot_id)
        free_slots.append(slot_id)

    async def _alloc_slot(**kwargs: Any) -> dict[str, Any]:
        nonlocal parallel_setup_observed
        sid = int(kwargs.get("slot_id") or 0)
        assert sid > 0, "workflow_run_batch must pass reserved slot_id to allocate_working_slot"
        setup_overlap_proxy_waiting.set()
        try:
            await asyncio.wait_for(setup_overlap_mail_reached.wait(), timeout=0.5)
            parallel_setup_observed = True
        except asyncio.TimeoutError:
            pass
        return {
            "slot": {
                "slot_id": sid,
                "proxy_url": f"http://proxy-gateway:{19000 + sid}",
                "geo_profile": {"ip": f"198.51.100.{sid}", "country_code": "JP", "locale": "ja-JP"},
            }
        }

    mail_seq = 0

    async def _lease_mail(**kwargs: Any) -> dict[str, Any]:
        nonlocal mail_seq
        mail_seq += 1
        setup_overlap_mail_reached.set()
        await asyncio.wait_for(setup_overlap_proxy_waiting.wait(), timeout=0.5)
        return {
            "ok": True,
            "email": f"user{mail_seq}@batch.test",
            "usage_id": f"u_{mail_seq}",
            "site_key": kwargs.get("site_key", ""),
        }

    store, orch = _make_orch(
        tmp_path,
        mail_gw=types.SimpleNamespace(lease_address=_lease_mail),
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        if path == "fs/write":
            # Simulate host bind-mount file creation under store.sandbox_root/tmp/run_<id>/
            target = store.sandbox_root / "tmp" / "run_batch_v190" / body["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body["content"], encoding="utf-8")
            return {"path": f"/sandbox/tmp/run_batch_v190/{body['path']}"}
        if path == "exec/python":
            py_calls.append(body)
            # Echo the generated password to verify redaction still happens before cleanup!
            pw_arg = body["args"][body["args"].index("--pw") + 1] if "--pw" in body.get("args", []) else ""
            return {
                "exit_code": 0,
                "stdout": f'leaked={pw_arg}\n{{"ok": true, "summary": "done pw={pw_arg}"}}\n',
                "stderr": "",
            }
        return {"ok": True}

    orch.docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        reserve_free_slot=_reserve_free_slot,
        release_reserved_slot=_release_reserved_slot,
        allocate_working_slot=_alloc_slot,
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"ok": True}),
    )  # type: ignore[assignment]

    run = ActiveRunState(run_id="run_batch_v190", title="Batch v190", provider_id="p1")
    t0 = time.monotonic()
    res = await orch._execute_tool(
        run,
        "workflow_run_batch",
        {
            "script_path": "worker.py",
            "count": 4,
            "concurrency": 2,
            "delay_ms": 20,
            "use_proxy": True,
            "lease_mail": True,
            "site_key": "example.test",
            "generate_password": True,
            "write_case_file": True,
            "script_args": ["--pw", "{password}", "--cfg", "{case_file}"],
        },
        tool_call_id="tc_batch_99",
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert res["ok"] is True
    assert res["total"] == 4
    assert res["succeeded"] == 4
    assert slot_collisions == []
    assert in_flight_slots == set()
    assert len(released_slots) == 4
    assert parallel_setup_observed is True
    # Zero 2nd Python cleanup subprocesses because host bind-mount unlinked all 4 case files directly!
    assert len(py_calls) == 4
    assert all(c.get("script_path") == "worker.py" for c in py_calls)
    tmp_dir = store.sandbox_root / "tmp" / "run_batch_v190"
    assert list(tmp_dir.glob("_batch_case_*.json")) == []
    # Live batch_progress events emitted matching frontend contract
    prog_events = [e for e in emitted if e.get("kind") == "batch_progress"]
    assert len(prog_events) == 4
    assert [e["completed"] for e in prog_events] == [1, 2, 3, 4]
    for ev in prog_events:
        assert ev["tool_call_id"] == "tc_batch_99"
        assert ev["total"] == 4
        lc = ev["latest_case"]
        assert set(lc.keys()) >= {"index", "ok", "proxy_ip", "proxy_country", "mail_status", "exit_code", "error"}
        assert lc["ok"] is True
        assert lc["proxy_country"] == "JP"
        assert lc["exit_code"] == 0
    # Batch passwords stay in run.watchdog_runtime_secrets AND are merged into run.watchdog_scope
    batch_pw_entries = [(k, v) for k, v in run.watchdog_runtime_secrets.items() if k.startswith("batch_pw_")]
    assert len(batch_pw_entries) == 4
    scope_known = dict(run.watchdog_scope.snapshot_known_secrets())
    for k, v in batch_pw_entries:
        assert scope_known.get(k) == v
    for row in res["cases"]:
        assert "done pw=" in row["summary"]
        assert "{{vault:" in row["summary"]
    assert elapsed_ms < 2000.0


@pytest.mark.asyncio
async def test_p0_workflow_batch_batched_fallback_cleanup_uses_one_python_call(tmp_path: Path) -> None:
    py_calls: list[dict[str, Any]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        if path == "fs/write":
            # Remote sandbox: does NOT write to host disk -> host unlink returns False
            return {"path": f"/sandbox/tmp/run_remote/{body['path']}"}
        if path == "exec/python":
            py_calls.append(body)
            return {"exit_code": 0, "stdout": '{"ok": true}\n', "stderr": ""}
        return {"ok": True}

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(_reserved_slots=set(), sandbox_rpc=_fake_rpc),
    )
    run = ActiveRunState(run_id="run_remote", title="Remote Batch", provider_id="p1")
    res = await orch._execute_tool(
        run,
        "workflow_run_batch",
        {
            "script_path": "worker.py",
            "count": 3,
            "concurrency": 3,
            "delay_ms": 0,
            "use_proxy": False,
            "write_case_file": True,
        },
    )
    assert res["ok"] is True
    worker_calls = [c for c in py_calls if c.get("script_path") == "worker.py"]
    cleanup_calls = [c for c in py_calls if c.get("code") and "os.remove" in c["code"]]
    assert len(worker_calls) == 3
    # ONE batched cleanup call for all 3 case files instead of 3 separate subprocesses!
    assert len(cleanup_calls) == 1


# ---------------------------------------------------------------------------
# 5. P1 Auxiliary LLM thinking off + max_tokens cap + async multimodal hydration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_auxiliary_llm_calls_disable_thinking_and_cap_max_tokens(tmp_path: Path) -> None:
    seen_title_provs: list[dict[str, Any]] = []
    seen_vision_provs: list[dict[str, Any]] = []

    async def _complete(prov: dict[str, Any], **_kw: Any) -> NormalizedLLMResponse:
        seen_title_provs.append(dict(prov))
        return NormalizedLLMResponse(content="测试会话标题")

    async def _vision_complete(prov: dict[str, Any], **_kw: Any) -> NormalizedLLMResponse:
        seen_vision_provs.append(dict(prov))
        if "TILES:" in _kw.get("user_prompt", ""):
            return NormalizedLLMResponse(content="TILES: 0,2")
        return NormalizedLLMResponse(content="ANSWER: 8K9P\nSTEPS: input into box")

    store, orch = _make_orch(
        tmp_path,
        llm_gw=types.SimpleNamespace(complete=_complete, vision_complete=_vision_complete),
        docker_mgr=types.SimpleNamespace(
            sandbox_rpc=AsyncMock(
                return_value={
                    "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                    "image_mime": "image/jpeg",
                    "width": 100,
                    "height": 100,
                    "url": "https://example.test",
                    "title": "Test",
                }
            )
        ),
    )
    store.upsert_provider(
        provider_id="vis_p",
        name="Vision",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        api_key="sk-vis",
        is_vision=True,
    )

    title = await orch._generate_ai_title(
        {
            "id": "main_p",
            "model": "o3",
            "reasoning_effort": "high",
            "reasoning_efforts": ["low", "medium", "high"],
            "max_tokens": 8192,
        },
        "请帮我测试登录接口",
    )
    assert title == "测试会话标题"
    assert seen_title_provs[-1]["reasoning_effort"] == "low"
    assert seen_title_provs[-1]["max_tokens"] == 64
    assert seen_title_provs[-1]["model"] == "o3"

    run = ActiveRunState(run_id="run_aux", title="aux", provider_id="main_p")
    vs = await orch._vision_solve_captcha(run, "run_aux::default", {"question": "read code"})
    assert vs["ok"] is True
    # gpt-4o has no reasoning_effort configured -> must NOT inject reasoning_effort="off"/"none"!
    assert not seen_vision_provs[-1].get("reasoning_effort")
    assert seen_vision_provs[-1]["max_tokens"] == 512

    pick = await orch._vision_pick_tiles(
        {
            "id": "vis_p",
            "model": "gemini-2.5-flash",
            "reasoning_effort": "medium",
            "reasoning_efforts": ["off", "low", "medium", "high"],
            "max_tokens": 4096,
        },
        instruction="buses",
        state={
            "tiles": [{"index": 0, "row": 0, "col": 0}, {"index": 2, "row": 0, "col": 2}],
            "shot": {"image_b64": base64.b64encode(TINY_JPEG).decode("ascii"), "image_mime": "image/jpeg"},
        },
    )
    assert pick["ok"] is True
    assert seen_vision_provs[-1]["reasoning_effort"] == "off"
    assert seen_vision_provs[-1]["max_tokens"] == 512
    assert seen_vision_provs[-1]["id"] == "vis_p"


@pytest.mark.asyncio
async def test_p1_multimodal_hydration_cache_skips_completed_turns_and_parallel_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, orch = _make_orch(tmp_path)
    img1 = save_chat_upload(store.sandbox_root, TINY_PNG, filename="old.png")
    img2 = save_chat_upload(store.sandbox_root, TINY_PNG, filename="curr.png")
    img3 = save_chat_upload(store.sandbox_root, TINY_PNG, filename="curr2.png")

    read_calls: list[str] = []
    import host.agent_orchestrator as ao_mod

    orig_loader = ao_mod.load_image_attachment_b64

    def _counting_loader(root: Path, uid: str) -> tuple[str, str] | None:
        read_calls.append(uid)
        return orig_loader(root, uid)

    monkeypatch.setattr(ao_mod, "load_image_attachment_b64", _counting_loader)

    # Turn 1 already has a final assistant text reply -> its image MUST be skipped!
    # Turn 2 has a tool-call assistant turn (not completed) + is latest real user turn -> KEPT!
    messages = [
        {"role": "user", "content": "看旧图", "attachments": [img1]},
        {"role": "assistant", "content": "旧图已分析完毕。"},
        {"role": "user", "content": "看新图", "attachments": [img2, img3]},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "task_plan", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "t1", "name": "task_plan", "content": "{}"},
    ]

    wire1, hydrated1 = await orch._hydrate_multimodal_messages_async(messages)
    assert "images" not in wire1[0]
    assert len(wire1[2]["images"]) == 2
    assert [h["id"] for h in hydrated1] == [img2["id"], img3["id"]]
    assert read_calls == [img2["id"], img3["id"]]

    # Second hydration hits LRU cache -> zero extra disk reads!
    wire2, hydrated2 = await orch._hydrate_multimodal_messages_async(messages)
    assert len(wire2[2]["images"]) == 2
    assert len(hydrated2) == 2
    assert read_calls == [img2["id"], img3["id"]]

    # Parallel vision fallback runs concurrently across multiple images
    store.upsert_provider(
        provider_id="vis_fb",
        name="VisFB",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        api_key="sk-vis-fb",
        is_vision=True,
    )
    active = 0
    peak = 0

    async def _par_vision(prov: dict[str, Any], **kw: Any) -> NormalizedLLMResponse:
        nonlocal active, peak
        assert not prov.get("reasoning_effort")
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.04)
        active -= 1
        return NormalizedLLMResponse(content=f"parsed:{kw['user_prompt'][:30]}")

    orch.llm_gw = types.SimpleNamespace(vision_complete=_par_vision)  # type: ignore[assignment]
    fb_msgs = await orch._fallback_multimodal_messages_to_text(messages, hydrated1)
    assert peak == 2
    assert "curr.png" in fb_msgs[2]["content"]
    assert "curr2.png" in fb_msgs[2]["content"]


# ---------------------------------------------------------------------------
# 6. P1 SYSTEM_PROMPT deduplication & CORE tool schema slimming
# ---------------------------------------------------------------------------


def test_p1_system_prompt_and_core_tool_schema_slimming() -> None:
    # SYSTEM_PROMPT shrunk by >= 30% from 30,681 chars while keeping all essential rules
    assert len(SYSTEM_PROMPT) < 21_500
    for must_keep in (
        "protocol_http_request",
        "captcha_driver",
        "vision_solve_captcha",
        "captcha_solve_external",
        "browser_wait_for_human",
        "workflow_run_batch",
        "document_propose_archive",
        "source_propose_code",
        "vault_reference",
        "vault_card_cvv",
        "result_read",
        "task_validate",
    ):
        assert must_keep in SYSTEM_PROMPT

    all_tools = get_workbench_tools_schema()
    core_tools = select_stage_tools_schema(all_tools, unlocked_groups=set())
    core_chars = len(json.dumps(core_tools, ensure_ascii=False))
    assert core_chars < 28_000  # down from 31,703

    open_schema = next(t for t in core_tools if t["name"] == "browser_open_session")
    fp_schema = open_schema["parameters"]["properties"]["fingerprint"]
    assert fp_schema["type"] == "object"
    assert fp_schema.get("additionalProperties") is True
    assert "properties" not in fp_schema
    assert len(json.dumps(open_schema, ensure_ascii=False)) < 2_500


# ---------------------------------------------------------------------------
# 7. P1 Captcha host state reuse, include_shot=False, sitekey routing/fast-track,
#    and YesCaptcha stepped polling + pooled client
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_captcha_host_reuses_apply_state_include_shot_and_policy_fast_track(tmp_path: Path) -> None:
    rpc_bodies: list[dict[str, Any]] = []
    grid_tiles = [{"index": i, "row": i // 3, "col": i % 3} for i in range(9)]

    async def _rpc(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        rpc_bodies.append(body)
        if body.get("action") == "probe":
            return {
                "ok": True,
                "url": "https://site.test/signup",
                "kind": "recaptcha_grid",
                "sitekey": "6Le_GRID_KEY",
                "instruction": "Select cars",
                "tiles": grid_tiles,
                "shot": {"image_b64": "Zm9v", "width": 300, "height": 300, "image_mime": "image/jpeg"},
            }
        # First apply returns FULL updated grid state + shot -> Round 2 must reuse without calling probe!
        apply_count = sum(1 for b in rpc_bodies if b.get("action") == "apply")
        if apply_count == 1:
            return {
                "ok": True,
                "executed": [{"action": "click_tile", "ok": True}],
                "state": {
                    "url": "https://site.test/signup",
                    "kind": "recaptcha_grid",
                    "sitekey": "6Le_GRID_KEY",
                    "instruction": "Select cars",
                    "tiles": grid_tiles,
                },
                "shot": {"image_b64": "YmFy", "width": 300, "height": 300, "image_mime": "image/jpeg"},
            }
        return {"ok": True, "executed": [{"action": "click_submit", "ok": True}], "state": {"url": "https://site.test/signup", "kind": "none"}}

    store, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(sandbox_rpc=_rpc),
    )
    store.upsert_provider(
        provider_id="v1",
        name="Vis",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        api_key="sk-v",
        is_vision=True,
    )
    orch._vision_pick_tiles = AsyncMock(  # type: ignore[method-assign]
        side_effect=[{"ok": True, "tiles": [0, 3]}, {"ok": True, "tiles": [], "none": True}]
    )
    run = ActiveRunState(run_id="run_cap_reuse", title="cap", provider_id="p1")
    res = await orch._captcha_driver(run, "run_cap_reuse::default", {"action": "solve", "max_rounds": 4})
    assert res["ok"] is True
    probes = [b for b in rpc_bodies if b.get("action") == "probe"]
    applies = [b for b in rpc_bodies if b.get("action") == "apply"]
    assert len(probes) == 1, f"Expected 1 probe (Round 2 reused apply state), got {len(probes)}"
    assert len(applies) == 2
    assert applies[0]["include_shot"] is True

    # Non-grid apply (turnstile) sends include_shot=False
    rpc_bodies.clear()

    async def _rpc_ts(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        rpc_bodies.append(body)
        if body.get("action") == "probe":
            return {"ok": True, "url": "https://ts.test/login", "kind": "turnstile", "sitekey": "0x4TS_KEY", "tiles": []}
        return {"ok": True, "executed": 2, "state": {"url": "https://ts.test/login", "kind": "none"}}

    orch.docker_mgr = types.SimpleNamespace(sandbox_rpc=_rpc_ts)  # type: ignore[assignment]
    res_ts = await orch._captcha_driver(run, "run_cap_reuse::default", {"action": "solve", "max_rounds": 2})
    assert res_ts["ok"] is True
    assert next(b for b in rpc_bodies if b["action"] == "apply")["include_shot"] is False
    # Policy recorded outcome scoped by sitekey
    assert orch.captcha_policy.decide("https://ts.test/login", sitekey="0x4TS_KEY").path == "direct"

    # Repeated local failures on (url, sitekey) fast-track to auto_external & forward website_url + website_key!
    orch.captcha_policy.record_failure("https://hard.test/reg", sitekey="sk_hard_1", kind="recaptcha_grid")
    orch.captcha_policy.record_failure("https://hard.test/reg", sitekey="sk_hard_1", kind="recaptcha_grid")
    ext_rpcs: list[dict[str, Any]] = []

    async def _rpc_hard(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        ext_rpcs.append(body)
        if body.get("action") == "probe":
            return {
                "ok": True,
                "url": "https://hard.test/reg",
                "kind": "recaptcha_grid",
                "sitekey": "sk_hard_1",
                "tiles": grid_tiles,
                "shot": {"image_b64": "Zm9v"},
            }
        return {"ok": True, "executed": [{"action": "inject_token", "ok": True}], "state": {"kind": "none", "url": "https://hard.test/reg"}}

    orch.docker_mgr = types.SimpleNamespace(sandbox_rpc=_rpc_hard)  # type: ignore[assignment]
    fake_yc = types.SimpleNamespace(
        configured=True,
        solve_token=AsyncMock(return_value={"ok": True, "token": "tok_fast", "task_id": "t1", "task_type": "NoCaptchaTaskProxyless"}),
    )
    orch.yescaptcha_client = lambda: fake_yc  # type: ignore[method-assign]
    orch._vision_pick_tiles = AsyncMock(side_effect=AssertionError("fast-track must skip local vision"))  # type: ignore[method-assign]

    res_ft = await orch._captcha_driver(run, "run_cap_reuse::default", {"action": "solve", "auto_external": True})
    assert res_ft["ok"] is True
    assert res_ft["fallback_from"] == "policy_repeated_local_failures"
    # Forwarded website_url + website_key -> NO second probe inside _captcha_solve_external!
    assert sum(1 for b in ext_rpcs if b.get("action") == "probe") == 1
    # Post-inject apply used include_shot=False
    inject_apply = next(b for b in ext_rpcs if b.get("action") == "apply")
    assert inject_apply["include_shot"] is False
    fake_yc.solve_token.assert_awaited_once()
    assert fake_yc.solve_token.await_args.kwargs["website_url"] == "https://hard.test/reg"
    assert fake_yc.solve_token.await_args.kwargs["website_key"] == "sk_hard_1"


@pytest.mark.asyncio
async def test_p1_yescaptcha_stepped_polling_and_pooled_client(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def _record_sleep(sec: float) -> None:
        sleeps.append(round(sec, 2))

    monkeypatch.setattr("host.yescaptcha.asyncio.sleep", _record_sleep)

    poll_count = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path.endswith("/createTask"):
            return httpx.Response(200, json={"errorId": 0, "taskId": "task_step_1"})
        poll_count += 1
        if poll_count < 7:
            return httpx.Response(200, json={"errorId": 0, "status": "processing"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"token": "tok_ok"}})

    yc = YesCaptchaClient(client_key="k_test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as mock_http:
        res = await yc.solve_token(
            kind="turnstile",
            website_url="https://example.org",
            website_key="sk_1",
            client=mock_http,
        )
    assert res["ok"] is True
    assert tuple(sleeps[:6]) == DEFAULT_POLL_SCHEDULE
    assert sleeps[6] == DEFAULT_POLL_SCHEDULE[-1]

    # Pooled AsyncClient is reused across multiple calls on the same event loop
    c1, close1 = YesCaptchaClient._acquire_client(None)
    c2, close2 = YesCaptchaClient._acquire_client(None)
    assert c1 is c2
    assert close1 is False and close2 is False
    await aclose_pooled_clients()


# ---------------------------------------------------------------------------
# 8. P1 Coalesced async preview, cached health refresh, module regexes, persist skip flags
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_coalesced_preview_skips_when_no_clients_and_coalesces_bursts(tmp_path: Path) -> None:
    shot_calls = 0
    gate = asyncio.Event()

    async def _rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal shot_calls
        if path == "browser/screenshot":
            shot_calls += 1
            await gate.wait()
            return {
                "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                "url": "https://example.test/page",
                "title": "Page",
            }
        return {"ok": True}

    _, orch = _make_orch(tmp_path, docker_mgr=types.SimpleNamespace(sandbox_rpc=_rpc))
    run = ActiveRunState(run_id="run_prev", title="prev", provider_id="p1")
    orch.active_runs[run.run_id] = run

    # 1. With hub having NO connected clients, _schedule_browser_preview skips screenshot RPC
    orch.hub = types.SimpleNamespace(clients=set())  # type: ignore[attr-defined]
    orch._browser_sensitive_taint[(run.run_id, "default")] = "https://example.test/login"
    await orch._schedule_browser_preview(
        run,
        f"{run.run_id}::default",
        "default",
        action="nav",
        url_hint="https://example.test/dashboard",
        is_navigation=True,
        allow_taint_clear=True,
    )
    assert shot_calls == 0
    # Taint STILL cleared synchronously on navigation even though screenshot was skipped!
    assert (run.run_id, "default") not in orch._browser_sensitive_taint

    # 2. With a connected client, 1 in-flight call + 4 rapid arrivals coalesce into 2 screenshots (click_0 + click_4)
    orch.hub = types.SimpleNamespace(clients={object()})  # type: ignore[attr-defined]
    await orch._schedule_browser_preview(
        run,
        f"{run.run_id}::default",
        "default",
        action="click_0",
        url_hint="https://example.test/p0",
    )
    await asyncio.sleep(0.01)
    assert shot_calls == 1  # click_0 is now in-flight awaiting gate
    for i in range(1, 5):
        await orch._schedule_browser_preview(
            run,
            f"{run.run_id}::default",
            "default",
            action=f"click_{i}",
            url_hint=f"https://example.test/p{i}",
        )
    assert shot_calls == 1  # Still only 1 worker task running
    gate.set()
    task = orch._browser_preview_tasks.get((run.run_id, "default"))
    if task is not None:
        await task
    assert shot_calls == 2  # 1st in-flight (`click_0`) + 1 coalesced latest (`click_4`), NOT 5!
    meta = orch.get_browser_preview_meta(run.run_id, "default")
    assert meta is not None and meta["action"] == "click_4"


@pytest.mark.asyncio
async def test_p1_refresh_browser_preview_uses_cached_docker_health(tmp_path: Path) -> None:
    health_calls: list[float] = []
    rpc_paths: list[str] = []

    async def _cached_health(*, max_age: float = 0.0) -> dict[str, Any]:
        health_calls.append(max_age)
        return {
            "online": True,
            "sandbox_reachable": True,
            "sandbox": {
                "browser_sessions": {
                    "run_cached_h::default": {"running": True, "current_url": "https://cached.test/home"}
                }
            },
        }

    async def _rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_paths.append(path)
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                "url": "https://cached.test/home",
                "title": "Cached Home",
            }
        raise AssertionError(f"Unexpected uncached RPC path: {path}")

    _, orch = _make_orch(
        tmp_path,
        docker_mgr=types.SimpleNamespace(health=_cached_health, sandbox_rpc=_rpc),
    )
    meta = await orch.refresh_browser_preview("run_cached_h", "default")
    assert meta is not None
    assert meta["url"] == "https://cached.test/home"
    assert health_calls == [1.5]
    assert rpc_paths == ["browser/screenshot"]


def test_p1_module_level_compiled_regexes_and_persist_skip_flags(tmp_path: Path) -> None:
    assert isinstance(_SENSITIVE_TYPE_TARGET_RE, re.Pattern)
    assert isinstance(_PAYMENT_FIELD_RE, re.Pattern)
    assert _SENSITIVE_TYPE_TARGET_RE.search("#password") is not None
    assert _PAYMENT_FIELD_RE.search("card_number") is not None

    # Verify _persist_run sends skip_events_update & skip_execution_capture when supported
    recorded: list[dict[str, Any]] = []

    class _V190Store(HostStateStore):
        def save_agent_run(
            self,
            run_id: str,
            *,
            title: str,
            provider_id: str,
            status: str,
            messages: list[dict[str, Any]],
            events: list[dict[str, Any]],
            folder_id: str | None = None,
            usage: dict[str, Any] | None = None,
            checkpoint: dict[str, Any] | None = None,
            workflow_plan: dict[str, Any] | None = None,
            compaction: dict[str, Any] | None = None,
            messages_json_override: str | None = None,
            events_json_override: str | None = None,
            skip_messages_update: bool = False,
            skip_events_update: bool = False,
            skip_execution_capture: bool = False,
        ) -> None:
            recorded.append(
                {
                    "skip_messages_update": skip_messages_update,
                    "skip_events_update": skip_events_update,
                    "skip_execution_capture": skip_execution_capture,
                    "events_json_override": events_json_override,
                }
            )
            super().save_agent_run(
                run_id,
                title=title,
                provider_id=provider_id,
                status=status,
                messages=messages,
                events=events,
                folder_id=folder_id,
                usage=usage,
                checkpoint=checkpoint,
                workflow_plan=workflow_plan,
                compaction=compaction,
                messages_json_override=messages_json_override,
                events_json_override=events_json_override,
                skip_messages_update=skip_messages_update,
            )

    store = _V190Store(tmp_path / "data")
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="run_skip_p", title="Skip Test", provider_id="p1", execution_id="exec_1")
    run.messages.append({"role": "user", "content": "hi"})
    orch._record_event(run, "user_message", {"content": "hi"}, persist=False)

    # 1st persist: nothing skipped
    orch._persist_run(run)
    assert recorded[-1]["skip_messages_update"] is False
    assert recorded[-1]["skip_events_update"] is False
    assert recorded[-1]["skip_execution_capture"] is False

    # 2nd persist with NO new messages/events/status: ALL three skip flags True and events_json_override skipped!
    orch._persist_run(run)
    assert recorded[-1]["skip_messages_update"] is True
    assert recorded[-1]["skip_events_update"] is True
    assert recorded[-1]["skip_execution_capture"] is True
    assert recorded[-1]["events_json_override"] is None

    # 3rd persist after a non-exec event (`thinking`): events written, execution capture STILL skipped!
    orch._record_event(run, "thinking", {"step": 1}, persist=False)
    orch._persist_run(run)
    assert recorded[-1]["skip_events_update"] is False
    assert recorded[-1]["skip_execution_capture"] is True

    # 4th persist after status change -> execution capture runs!
    run.status = "completed"
    orch._persist_run(run)
    assert recorded[-1]["skip_execution_capture"] is False


# ---------------------------------------------------------------------------
# 9. Stream B Adversarial Review Regression Tests (P0-1, P1-2, P1-3, P1-5, P1-9, P1-10, P2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_1_stale_preview_worker_cannot_race_browser_type_or_clear_taint(tmp_path: Path) -> None:
    capture_calls: list[dict[str, Any]] = []
    screenshot_calls = 0

    async def _rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal screenshot_calls
        if path == "browser/screenshot":
            screenshot_calls += 1
            return {
                "image_b64": base64.b64encode(TINY_JPEG).decode("ascii"),
                "url": "https://bank.test/dashboard",
                "title": "Dash",
                "active_tab_id": "tab_1",
            }
        if path == "browser/type":
            # Yield control during browser/type so any uncancelled preview worker would run right here!
            await asyncio.sleep(0.02)
            return {
                "ok": True,
                "url": "https://bank.test/checkout",
                "active_tab_id": "tab_1",
                "tabs": [{"tab_id": "tab_1"}],
            }
        return {"ok": True}

    _, orch = _make_orch(tmp_path, docker_mgr=types.SimpleNamespace(_reserved_slots=set(), sandbox_rpc=_rpc))
    orch.hub = types.SimpleNamespace(clients={object()})  # type: ignore[attr-defined]
    orig_capture = orch._capture_browser_preview

    async def _spy_capture(run: Any, sid: str, bid: str, **kw: Any) -> Any:
        capture_calls.append(dict(kw))
        return await orig_capture(run, sid, bid, **kw)

    orch._capture_browser_preview = _spy_capture  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_p0_race", title="P0 Race", provider_id="p1")
    orch.active_runs[run.run_id] = run
    sid = f"{run.run_id}::default"
    key = (run.run_id, "default")

    # Schedule a navigation preview (allow_taint_clear=True, url=/dashboard) BEFORE browser_type runs.
    await orch._schedule_browser_preview(
        run,
        sid,
        "default",
        action="nav_before_type",
        url_hint="https://bank.test/dashboard",
        is_navigation=True,
        allow_taint_clear=True,
        active_tab_id="tab_1",
        open_tab_ids={"tab_1"},
    )
    assert key in orch._browser_preview_tasks

    # Immediately invoke browser_type on a password input before the preview worker gets to execute.
    await orch._execute_tool(
        run,
        "browser_type",
        {"target": "#password", "text": "SuperSecret123!"},
    )
    await asyncio.sleep(0.03)

    # 1. browser_type cancelled the pending preview task & cleared pending queue -> 0 screenshots!
    assert screenshot_calls == 0
    assert key not in orch._browser_preview_pending
    # 2. Sensitive taint for /checkout is preserved (NEVER cleared by stale /dashboard preview)!
    assert orch._is_tab_tainted(key, "tab_1") is True
    assert orch._browser_tab_taint[key]["tab_1"] == "https://bank.test/checkout"

    # 3. Even if a preview worker were NOT cancelled and ran after taint_gen/open_gen changed,
    #    generation checks MUST skip it AND worker ALWAYS passes allow_taint_clear=False!
    orch._browser_tab_taint[key] = {"tab_1": "https://bank.test/checkout"}
    orch._browser_taint_gen[key] = 5
    orch._browser_open_gen[key] = 10
    await orch._schedule_browser_preview(
        run,
        sid,
        "default",
        action="clean_click",
        url_hint="https://bank.test/other",
        is_navigation=False,
        allow_taint_clear=False,
        active_tab_id="tab_2",
        open_tab_ids={"tab_1", "tab_2"},
    )
    # Bump taint_gen before the newly created worker wakes up -> stale item must be skipped!
    orch._browser_taint_gen[key] += 1
    task = orch._browser_preview_tasks.get(key)
    if task is not None:
        await task
    assert screenshot_calls == 0

    # 4. Non-stale worker call MUST pass allow_taint_clear=False to _capture_browser_preview.
    capture_calls.clear()
    orch._browser_tab_taint.pop(key, None)
    orch._browser_sensitive_taint.pop(key, None)
    await orch._schedule_browser_preview(
        run,
        sid,
        "default",
        action="nav_clean",
        url_hint="https://bank.test/public",
        is_navigation=True,
        allow_taint_clear=True,
        active_tab_id="tab_2",
        open_tab_ids={"tab_2"},
    )
    task = orch._browser_preview_tasks.get(key)
    if task is not None:
        await task
    assert len(capture_calls) == 1
    assert capture_calls[0]["allow_taint_clear"] is False


@pytest.mark.asyncio
async def test_p1_2_workflow_batch_detail_order_stage_redaction_partial_mail_and_cancel_cleanup(
    tmp_path: Path,
) -> None:
    # 1. detail_evidence_id comes BEFORE cases, stage is redacted, and batch_pw stays in WatchdogScope
    store, orch = _make_orch(tmp_path)

    async def _fake_rpc_ok(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        if path == "exec/python":
            pw_arg = body["args"][body["args"].index("--pw") + 1]
            return {
                "exit_code": 0,
                "stdout": json.dumps({"ok": True, "stage": f"submit_{pw_arg}", "summary": f"pw={pw_arg}"}) + "\n",
                "stderr": "",
            }
        return {"ok": True}

    orch.docker_mgr = types.SimpleNamespace(_reserved_slots=set(), sandbox_rpc=_fake_rpc_ok)  # type: ignore[assignment]
    orch._retain_result_async = AsyncMock(return_value={"evidence_id": "ev_batch_detail_1"})  # type: ignore[method-assign]
    orch.evidence = object()  # type: ignore[assignment]

    run = ActiveRunState(run_id="run_b_order", title="Order", provider_id="p1")
    res = await orch._execute_tool(
        run,
        "workflow_run_batch",
        {
            "script_path": "worker.py",
            "count": 1,
            "use_proxy": False,
            "generate_password": True,
            "script_args": ["--pw", "{password}"],
        },
    )
    keys_order = list(res.keys())
    assert "detail_evidence_id" in keys_order
    assert keys_order.index("detail_evidence_id") < keys_order.index("cases")
    assert "{{vault:" in res["cases"][0]["stage"]
    # Generated password remains in watchdog_runtime_secrets & watchdog_scope for subsequent turns
    pw_vals = [v for k, v in run.watchdog_runtime_secrets.items() if k.startswith("batch_pw_")]
    assert len(pw_vals) == 1
    assert pw_vals[0] not in res["cases"][0]["stage"]
    assert any(v == pw_vals[0] for _, v in run.watchdog_scope.snapshot_known_secrets())

    # 2. Partial setup failure: proxy fails while mail succeeded -> orphaned mail reservation reported failed & released!
    reported_usages: list[dict[str, Any]] = []
    released_leases: list[str] = []

    async def _lease_ok(**_kw: Any) -> dict[str, Any]:
        return {"ok": True, "email": "orphan@batch.test", "usage_id": "u_orphan_1", "lease_id": "lease_orphan_1"}

    async def _report_usage(**kw: Any) -> dict[str, Any]:
        reported_usages.append(dict(kw))
        return {"ok": True}

    def _release_lease(lid: str) -> dict[str, Any]:
        released_leases.append(lid)
        return {"released": True}

    async def _alloc_fail(**_kw: Any) -> dict[str, Any]:
        raise RuntimeError("proxy pool exhausted")

    orch.mail_gw = types.SimpleNamespace(
        lease_address=_lease_ok,
        report_usage=_report_usage,
        release_lease=_release_lease,
    )  # type: ignore[assignment]
    orch.docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        allocate_working_slot=_alloc_fail,
        sandbox_rpc=AsyncMock(return_value={"ok": True}),
    )  # type: ignore[assignment]

    res_partial = await orch._execute_tool(
        run,
        "workflow_run_batch",
        {
            "script_path": "worker.py",
            "count": 1,
            "use_proxy": True,
            "lease_mail": True,
            "site_key": "example.test",
        },
    )
    assert res_partial["ok"] is False
    assert res_partial["cases"][0]["stage"] == "proxy_allocate"
    assert len(reported_usages) == 1
    assert reported_usages[0]["usage_id"] == "u_orphan_1"
    assert reported_usages[0]["status"] == "failed"
    assert released_leases == ["lease_orphan_1"]

    # 3. CancelledError during fallback cleanup RPC STILL releases allocated_slot_ids!
    released_slots: list[int] = []

    async def _reserve_slot() -> int:
        return 9

    async def _release_slot(slot_id: int) -> None:
        released_slots.append(slot_id)

    async def _alloc_slot_for_cancel(**kw: Any) -> dict[str, Any]:
        # Return a different slot_id (10) than reserved_slot (9) so slot 10 stays in allocated_slot_ids
        # until the outer batch finally runs!
        return {"slot": {"slot_id": 10, "proxy_url": "http://proxy-gateway:19010", "geo_profile": {"ip": "1.1.1.1"}}}

    async def _rpc_cancel_on_cleanup(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        if path == "fs/write":
            return {"path": f"/sandbox/tmp/remote_only/{body['path']}"}
        if path == "exec/python" and body.get("code") and "os.remove" in body["code"]:
            raise asyncio.CancelledError("cancelled during file cleanup")
        return {"exit_code": 0, "stdout": '{"ok": true}\n', "stderr": ""}

    orch.docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        reserve_free_slot=_reserve_slot,
        release_reserved_slot=_release_slot,
        allocate_working_slot=_alloc_slot_for_cancel,
        sandbox_rpc=_rpc_cancel_on_cleanup,
    )  # type: ignore[assignment]

    with pytest.raises(asyncio.CancelledError):
        await orch._execute_tool(
            run,
            "workflow_run_batch",
            {
                "script_path": "worker.py",
                "count": 1,
                "use_proxy": True,
                "write_case_file": True,
            },
        )
    assert 9 in released_slots
    assert 10 in released_slots


def test_p1_3_auxiliary_provider_reasoning_effort_safe_downgrade() -> None:
    from host.llm_gateway import UnifiedLLMGateway

    # 1. Provider with NO reasoning_effort (e.g. gpt-4o) must NOT get reasoning_effort="off"/"none"!
    p_4o = AgentOrchestrator._auxiliary_provider({"model": "gpt-4o", "max_tokens": 4096}, max_tokens=64)
    assert not p_4o.get("reasoning_effort")
    assert p_4o["max_tokens"] == 64
    gw = UnifiedLLMGateway()
    _, _, body_4o = gw._build_openai_chat_request(
        {**p_4o, "base_url": "https://api.openai.com/v1", "api_key": "sk-test"},
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        stream=False,
    )
    assert "reasoning_effort" not in body_4o

    # 2. Provider supporting off/none downgrades to "off"
    p_off = AgentOrchestrator._auxiliary_provider(
        {"model": "gemini-2.5-flash", "reasoning_effort": "high", "reasoning_efforts": ["off", "low", "high"]},
        max_tokens=512,
    )
    assert p_off["reasoning_effort"] == "off"
    assert p_off["max_tokens"] == 512

    p_none = AgentOrchestrator._auxiliary_provider(
        {"model": "gpt-5.1", "reasoning_effort": "high", "supported_efforts": ["none", "low", "high"]},
        max_tokens=512,
    )
    assert p_none["reasoning_effort"] == "off"

    # 3. Provider supporting minimal (but not off/none) downgrades to "minimal"
    p_min = AgentOrchestrator._auxiliary_provider(
        {"model": "gpt-5", "reasoning_effort": "high", "reasoning_efforts": ["minimal", "low", "medium", "high"]},
        max_tokens=512,
    )
    assert p_min["reasoning_effort"] == "minimal"

    # 4. Provider supporting only low/medium/high (e.g. o3) downgrades to "low"
    p_o3 = AgentOrchestrator._auxiliary_provider(
        {"model": "o3", "reasoning_effort": "high", "reasoning_efforts": ["low", "medium", "high"], "max_tokens": 32},
        max_tokens=64,
    )
    assert p_o3["reasoning_effort"] == "low"
    assert p_o3["max_tokens"] == 32  # respects smaller existing max_tokens

    # 5. Provider with reasoning_effort set but unknown supported_efforts clears to ""
    p_unk = AgentOrchestrator._auxiliary_provider(
        {"model": "o1", "reasoning_effort": "high"},
        max_tokens=64,
    )
    assert p_unk["reasoning_effort"] == ""


@pytest.mark.asyncio
async def test_p1_5_identity_generate_guard_and_register_session_slot_proxy_sync(tmp_path: Path) -> None:
    _, orch = _make_orch(tmp_path)
    all_tools = get_workbench_tools_schema()
    run = ActiveRunState(run_id="run_ident_guard", title="Ident Guard", provider_id="p1")
    run.messages.append({"role": "user", "content": "测试接口并生成身份"})
    orch.active_runs[run.run_id] = run
    sid = make_browser_session_key(run.run_id, "default")

    # Pure protocol run calls identity_generate without country_code -> must NOT pollute run.browser_slots!
    res = await orch._execute_tool(run, "identity_generate", {})
    assert res.get("username") or res.get("identities")
    assert sid in run.proxy_slots
    assert sid not in run.browser_slots
    turn2_names = {t["name"] for t in orch._resolve_turn_tools_schema(run, all_tools)}
    assert turn2_names.isdisjoint(BROWSER_DETAIL_TOOL_NAMES)

    # register_session_slot must update BOTH run.browser_slots AND run.proxy_slots!
    rotated_slot = {"slot_id": 7, "proxy_url": "http://proxy-gateway:19007", "geo_profile": {"ip": "9.9.9.9"}}
    orch.register_session_slot(sid, 7, run_id=run.run_id, slot_info=rotated_slot)
    assert run.browser_slots[sid]["slot_id"] == 7
    assert run.proxy_slots[sid]["slot_id"] == 7
    assert run.proxy_slots[sid]["proxy_url"] == "http://proxy-gateway:19007"


def test_p1_10_record_event_all_20_exec_kinds_and_proposal_counts(tmp_path: Path) -> None:
    from host.executions import _EVENT_KINDS as EXEC_EVENT_KINDS

    assert len(EXEC_EVENT_KINDS) == 20
    emitted: list[dict[str, Any]] = []
    store, orch = _make_orch(
        tmp_path,
        event_broadcaster=lambda ev, data: emitted.append(data) if ev == "agent_event" else None,
    )
    store.count_pending_proposals = lambda: 3  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_ev20", title="Ev20", provider_id="p1", execution_id="exec_ev20")
    prev_seq = run.exec_event_seq
    for kind in sorted(EXEC_EVENT_KINDS):
        orch._record_event(run, kind, {"detail": kind}, persist=False)
        assert run.exec_event_seq == prev_seq + 1, f"{kind} must increment run.exec_event_seq"
        prev_seq = run.exec_event_seq

    # Non-execution event does NOT bump exec_event_seq
    orch._record_event(run, "thinking", {"step": 1}, persist=False)
    assert run.exec_event_seq == 20

    # Proposal creation events all include pending_proposals
    emitted.clear()
    for p_kind in (
        "proposal",
        "document_proposal_created",
        "source_proposal_created",
        "vault_proposal_created",
        "proposal_created",
    ):
        ev = orch._record_event(run, p_kind, {"proposal_id": "prop_1"}, persist=False)
        assert ev is not None and ev.get("pending_proposals") == 3
    assert all(e.get("pending_proposals") == 3 for e in emitted)


@pytest.mark.asyncio
async def test_p2_multimodal_keeps_latest_image_across_one_followup_turn(tmp_path: Path) -> None:
    store, orch = _make_orch(tmp_path)
    img1 = save_chat_upload(store.sandbox_root, TINY_PNG, filename="shot1.png")

    # Turn 2 immediate text-only follow-up after Turn 1 image + assistant final reply -> KEEP Turn 1 image!
    msgs_turn2 = [
        {"role": "user", "content": "看看这张截图", "attachments": [img1]},
        {"role": "assistant", "content": "这是登录页。"},
        {"role": "user", "content": "再仔细看看截图右下角的报错信息"},
    ]
    wire2, hydrated2 = await orch._hydrate_multimodal_messages_async(msgs_turn2)
    assert len(wire2[0].get("images") or []) == 1
    assert [h["id"] for h in hydrated2] == [img1["id"]]

    # Turn 3 (second text-only follow-up) -> Turn 1 image is now skipped!
    msgs_turn3 = msgs_turn2 + [
        {"role": "assistant", "content": "右下角显示 403。"},
        {"role": "user", "content": "好的，换下一个任务吧"},
    ]
    wire3, hydrated3 = await orch._hydrate_multimodal_messages_async(msgs_turn3)
    assert "images" not in wire3[0]
    assert hydrated3 == []


def test_p1_9_host_captcha_challenge_non_reuse_and_expired_policy_ignored(tmp_path: Path) -> None:
    from host.captcha_policy import CaptchaPolicy
    from host.orchestrator_captcha import _extract_reusable_applied_state

    # recaptcha_challenge (empty tiles) MUST return None so Round 2 re-probes after tiles render
    assert (
        _extract_reusable_applied_state(
            {"state": {"url": "https://site.test/reg", "kind": "recaptcha_challenge", "tiles": []}}
        )
        is None
    )

    # Expired policy records with consecutive_failures >= 2 must NOT trigger external fast-track
    _, orch = _make_orch(tmp_path)
    fake_now = [1_700_000_000.0]
    orch.captcha_policy = CaptchaPolicy(ttl_seconds=3600, now=lambda: fake_now[0])
    orch.captcha_policy.record_failure("https://expire.test/reg", sitekey="sk_exp", kind="recaptcha_grid")
    orch.captcha_policy.record_failure("https://expire.test/reg", sitekey="sk_exp", kind="recaptcha_grid")
    assert orch._policy_prefers_external_fast_track("https://expire.test/reg", sitekey="sk_exp") is True

    # Advance past TTL -> policy record expired -> must return False!
    fake_now[0] += 7200.0
    assert orch._policy_prefers_external_fast_track("https://expire.test/reg", sitekey="sk_exp") is False


@pytest.mark.asyncio
async def test_p2_yescaptcha_pooled_client_uses_noop_cookie_jar() -> None:
    from host.yescaptcha import _NoOpCookieJar

    client, should_close = YesCaptchaClient._acquire_client(None)
    assert should_close is False
    assert isinstance(client.cookies.jar, _NoOpCookieJar)
    # Verify cookies are never retained even if added via extract_cookies
    client.cookies.jar.extract_cookies(None, None)
    assert len(client.cookies) == 0
    await aclose_pooled_clients()

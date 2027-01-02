"""End-to-end regression tests for P0/P1/P2 workflow optimizations."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.evidence_store import EvidenceStore
from host.executions import evaluate_rules
from host.failure_guard import RepeatFailureGuard
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.orchestrator_tool_schema import get_workbench_tools_schema
from host.state_db import HostStateStore
from host.watchdog.policy import TOOL_RISK_CLASS, WatchdogConfig, evaluate_action_gate
from host.workflow_governor import (
    WorkflowGovernor,
    compute_page_signature,
    compute_sandbox_artifact_fingerprint,
    find_blind_post_nav_refs,
)


def _import_camoucat_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object},
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)
    from sandbox import path_guard
    import sandbox.camoucat_driver as cd

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


# ---------------------------------------------------------------------------
# P0-1: RepeatFailureGuard precision (script edit, proxy rotation, new turn)
# ---------------------------------------------------------------------------


def test_p0_1_failure_guard_unblocks_after_script_write_proxy_rotation_and_new_turn() -> None:
    fg = RepeatFailureGuard(threshold=3)

    # 1. Iterative script debugging: run fails -> edit script -> must NOT accumulate to 30m suppression
    for i in range(4):
        verdict = fg.observe("sandbox_run_python", {"script_path": "bot.py"}, {"exit_code": 1, "stderr": f"err {i}"})
        assert not verdict.tripped
        fg.observe("sandbox_fs", {"action": "write", "path": "/sandbox/tmp/run_abc/bot.py"}, {"ok": True})
    assert not fg.is_suppressed("sandbox_run_python", {"script_path": "bot.py"})

    # 3 consecutive unedited failures still trip as expected
    for _ in range(3):
        fg.observe("sandbox_run_python", {"script_path": "bot.py"}, {"exit_code": 1})
    assert fg.is_suppressed("sandbox_run_python", {"script_path": "bot.py"})
    # Writing a fix immediately unblocks the suppressed script!
    fg.observe("sandbox_fs", {"action": "write", "path": "bot.py"}, {"ok": True})
    assert not fg.is_suppressed("sandbox_run_python", {"script_path": "bot.py"})

    # 2. Proxy rotation clears protocol_http_request blocks on that browser_id only
    req_b1 = {"url": "https://api.example.com/v1/register", "browser_id": "b1"}
    req_b2 = {"url": "https://api.example.com/v1/register", "browser_id": "b2"}
    for _ in range(3):
        fg.observe("protocol_http_request", req_b1, {"protocol_supported": False, "status_code": 403})
        fg.observe("protocol_http_request", req_b2, {"protocol_supported": False, "status_code": 403})
    assert fg.is_suppressed("protocol_http_request", req_b1)
    assert fg.is_suppressed("protocol_http_request", req_b2)

    fg.observe("proxy_allocate_slot", {"browser_id": "b1"}, {"ok": True, "slot_id": 3})
    assert not fg.is_suppressed("protocol_http_request", req_b1)
    assert fg.is_suppressed("protocol_http_request", req_b2)

    # 3. Follow-up user turn resets stale suppressions
    fg.reset_for_new_turn()
    assert not fg.is_suppressed("protocol_http_request", req_b2)


# ---------------------------------------------------------------------------
# P0-2 & P0-3: WorkflowGovernor page signature, PageDown exemption & run_id REA cache
# ---------------------------------------------------------------------------


def test_p0_2_governor_page_signature_precision_and_navigation_key_exemption() -> None:
    base_snap = {
        "url": "https://app.example.com/signup",
        "title": "Sign up",
        "interactive_elements": [
            {"ref": "e1", "tag": "input", "type": "email", "value": ""},
            {"ref": "e2", "tag": "input", "type": "checkbox", "checked": False},
        ],
        "text_preview": "A" * 450 + "tail_v1",
    }
    # Value, checked state, text beyond char 400, and scrollY must all change the signature
    assert compute_page_signature(base_snap) != compute_page_signature(
        {
            **base_snap,
            "interactive_elements": [
                {"ref": "e1", "tag": "input", "type": "email", "value": "user@example.com"},
                {"ref": "e2", "tag": "input", "type": "checkbox", "checked": False},
            ],
        }
    )
    assert compute_page_signature(base_snap) != compute_page_signature(
        {
            **base_snap,
            "interactive_elements": [
                {"ref": "e1", "tag": "input", "type": "email", "value": ""},
                {"ref": "e2", "tag": "input", "type": "checkbox", "checked": True},
            ],
        }
    )
    assert compute_page_signature(base_snap) != compute_page_signature(
        {**base_snap, "text_preview": "A" * 450 + "tail_v2"}
    )
    assert compute_page_signature(base_snap) != compute_page_signature({**base_snap, "scrollY": 640})

    # Navigation/scrolling keys (PageDown, Tab) are never hard-blocked, while Enter on unchanged DOM IS blocked
    gov = WorkflowGovernor(no_progress_limit=2, mail_miss_limit=2)
    gov.observe("browser_goto", {"url": base_snap["url"]}, base_snap)
    for _ in range(5):
        assert gov.preflight("browser_press_key", {"key": "PageDown"}) is None
        gov.observe("browser_press_key", {"key": "PageDown"}, base_snap)
        assert gov.preflight("browser_press_key", {"key": "Tab"}) is None
        gov.observe("browser_press_key", {"key": "Tab"}, base_snap)

    gov.observe("browser_press_key", {"key": "Enter"}, base_snap)
    gov.observe("browser_press_key", {"key": "Enter"}, base_snap)
    blk_enter = gov.preflight("browser_press_key", {"key": "Enter"})
    assert blk_enter is not None and blk_enter["error_kind"] == "workflow_no_progress"

    # Mail poll lockouts clear when real browser DOM/URL progress occurs (e.g. fixing form & clicking send)
    mail_args = {"email": "test@example.com"}
    gov.observe("mail_wait_verification", mail_args, {"found": False, "email": "test@example.com"})
    gov.observe("mail_wait_verification", mail_args, {"found": False, "email": "test@example.com"})
    assert gov.preflight("mail_wait_verification", mail_args) is not None
    progressed_snap = {**base_snap, "text_preview": "Verification code sent to test@example.com!"}
    gov.observe("browser_click", {"target": "e3"}, progressed_snap)
    assert gov.preflight("mail_wait_verification", mail_args) is None


def test_p0_3_rea_artifact_fingerprint_handles_prefixed_run_id_browser_subdir_and_no_empty_hit(
    tmp_path: Path,
) -> None:
    sb_root = tmp_path / "sandbox"
    # Production run_id ALREADY begins with `run_`!
    prod_run_id = "run_9f8e7d6c5b"
    default_bundle = sb_root / "artifacts" / prod_run_id / "web_bundle"
    default_bundle.mkdir(parents=True)
    (default_bundle / "main.js").write_text("const v = 1;", encoding="utf-8")

    b2_har = sb_root / "artifacts" / prod_run_id / "browsers" / "b2" / "cap1" / "network.har"
    b2_har.parent.mkdir(parents=True)
    b2_har.write_text('{"log":{"entries":[]}}', encoding="utf-8")

    fp_default = compute_sandbox_artifact_fingerprint(
        sb_root, "/sandbox/artifacts/web_bundle", run_id=prod_run_id
    )
    fp_b2 = compute_sandbox_artifact_fingerprint(
        sb_root, "/sandbox/artifacts/cap1/network.har", run_id=prod_run_id, browser_id="b2"
    )
    assert fp_default.startswith("d:1:")
    assert fp_b2.startswith("f:")

    gov = WorkflowGovernor(
        artifact_fingerprint_fn=lambda p, bid="default": compute_sandbox_artifact_fingerprint(
            sb_root, p, run_id=prod_run_id, browser_id=bid
        )
    )
    # Valid existing artifact caches cleanly and invalidates on in-place content edit (even same byte length!)
    gov.observe("rea_analyze_js_bundle", {"input_path": "/sandbox/artifacts/web_bundle"}, {"evidence_id": "ev_1"})
    hit = gov.preflight("rea_analyze_js_bundle", {"input_path": "artifacts/web_bundle"})
    assert hit is not None and hit["cached_by_workflow"] is True

    # Same byte-length edit (`const v = 1;` -> `const v = 2;`) changes content digest -> cache invalidated!
    (default_bundle / "main.js").write_text("const v = 2;", encoding="utf-8")
    assert gov.preflight("rea_analyze_js_bundle", {"input_path": "artifacts/web_bundle"}) is None

    # Non-existent artifact path (`fs_fp == ""`) must NEVER produce a false `"" == ""` cache hit!
    gov.observe("rea_analyze_js_bundle", {"input_path": "/sandbox/artifacts/missing_dir"}, {"evidence_id": "ev_ghost"})
    assert gov.preflight("rea_analyze_js_bundle", {"input_path": "/sandbox/artifacts/missing_dir"}) is None


# ---------------------------------------------------------------------------
# P0-4: Token cache collision resistance & thread-safe async evidence retain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_4_token_cache_resists_dict_id_reuse_and_async_retain_is_thread_safe(tmp_path: Path) -> None:
    run = ActiveRunState(run_id="run_tok", title="t", provider_id="p1")
    small_msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "1", "name": "browser_snapshot", "arguments": "{}"}],
    }
    tok_small = AgentOrchestrator._estimate_message_tokens_cached(run, small_msg)
    freed_id = id(small_msg)
    del small_msg

    for _ in range(64):
        big_msg = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "2", "name": "sandbox_fs", "arguments": "X" * 28000}],
        }
        if id(big_msg) == freed_id:
            tok_big = AgentOrchestrator._estimate_message_tokens_cached(run, big_msg)
            assert tok_big > tok_small + 4000
            break

    # Concurrent DAG evidence retention while mutating runtime secrets must never raise RuntimeError
    store = HostStateStore(tmp_path / "data")
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run_ev = ActiveRunState(run_id="run_race_ev", title="t", provider_id="p1")

    async def _mutate_secrets() -> None:
        for i in range(60):
            run_ev.watchdog_runtime_secrets[f"k_{i}"] = f"secret_value_{i}_abcdef123456"
            if i % 5 == 0 and run_ev.watchdog_runtime_secrets:
                oldest = next(iter(run_ev.watchdog_runtime_secrets))
                run_ev.watchdog_runtime_secrets.pop(oldest, None)
            await asyncio.sleep(0)

    async def _retain_many() -> list[str]:
        outs = []
        for i in range(12):
            s = await orch._shape_tool_result_async(
                run_ev, "protocol_http_request", {"body": f"payload_{i}_" + ("Z" * 5000)}, f"c_{i}", batch_size=5
            )
            outs.append(s)
        return outs

    _, retained_list = await asyncio.gather(_mutate_secrets(), _retain_many())
    assert len(retained_list) == 12
    assert all(json.loads(item)["truncated"] is True for item in retained_list)


# ---------------------------------------------------------------------------
# P1-1 & P1-2: Progressive stage tool mounting & KV-cache prefix invariance
# ---------------------------------------------------------------------------


def test_p1_1_and_p1_2_stage_tool_mounting_and_kv_cache_prefix_stability(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    store.create_document(
        site="api.acme.test",
        title="Acme Auth Protocol",
        summary="POST /v1/token uses HMAC header",
        body_md="Endpoint details without secrets.",
        confidence="high",
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    all_tools = get_workbench_tools_schema()
    assert "workflow_run_batch" in {t["name"] for t in all_tools}
    assert "workflow_run_batch" in TOOL_RISK_CLASS

    run = ActiveRunState(
        run_id="run_stage_kv",
        title="Test API",
        provider_id="p1",
        validation_rules=[{"name": "ok200", "kind": "http_status", "expected": "200"}],
    )
    run.messages.append({"role": "user", "content": "用 HTTP 测试 api.acme.test/v1/ping 连通性"})

    # 1. Pure HTTP prompt mounts lean core toolset (<=25 tools instead of all ~50), keeping proposal tools pinned from Turn 1
    #    so upstream proxies that freeze Turn 1 tool schemas never lose source_propose_code/document_propose_archive on follow-up turns.
    step1_tools = orch._resolve_turn_tools_schema(run, all_tools)
    step1_names = {t["name"] for t in step1_tools}
    assert len(step1_tools) <= 25
    assert "protocol_http_request" in step1_names
    assert "browser_open_session" in step1_names
    assert "workflow_run_batch" in step1_names
    assert "document_propose_archive" in step1_names
    assert "source_propose_code" in step1_names
    assert "browser_drag" not in step1_names
    assert "rea_analyze_js_bundle" not in step1_names

    # 2. KV-cache invariance: appending synthetic `[提示]` / `[熔断]` user messages mid-run MUST NOT mutate wire[0]!
    wire_before = orch._inject_site_memory_wire(run, list(run.messages))
    first_msg_before = wire_before[0]["content"]
    assert "操作员验收标准" in first_msg_before
    assert "<site_experience_reference>" in first_msg_before

    # Simulate protocol blocker + synthetic mid-loop `[提示]` & `[熔断]` messages
    run.messages.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc1", "name": "protocol_http_request", "arguments": '{"url":"https://api.acme.test"}'}],
        }
    )
    run.messages.append(
        {
            "role": "tool",
            "tool_call_id": "tc1",
            "name": "protocol_http_request",
            "content": json.dumps({"status_code": 403, "protocol_supported": False, "fallback_recommended": "browser"}),
        }
    )
    run.messages.append({"role": "user", "content": "[提示] 页面出现人机验证（Cloudflare Turnstile）。"})
    run.messages.append({"role": "user", "content": "[熔断] 以下调用已用相同输入反复失败并被停止：protocol_http_request。"})

    wire_after = orch._inject_site_memory_wire(run, list(run.messages))
    assert wire_after[0]["content"] == first_msg_before, "wire_messages[0] mutated mid-loop, breaking Prompt KV Cache!"
    assert "操作员验收标准" not in wire_after[-1]["content"]

    # And `protocol_supported: false` monotonically unlocked the browser detail group for step 2!
    step2_tools = orch._resolve_turn_tools_schema(run, all_tools)
    step2_names = {t["name"] for t in step2_tools}
    assert "browser_goto" in step2_names
    assert "browser_drag" in step2_names
    assert "captcha_driver" in step2_names


# ---------------------------------------------------------------------------
# P1-3: Compound browser_open_session(initial_url) & HAR api_summary digest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_3_compound_browser_open_initial_url_and_har_api_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = HostStateStore(tmp_path / "data")
    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        rpc_calls.append((path, body))
        if path == "browser/start":
            return {"session_id": "run_cmp::default", "running": True, "reused": False}
        if path == "browser/goto":
            return {
                "url": body["url"],
                "title": "Challenge Gate",
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": body["url"], "active": True}],
                "human_verification_required": True,
                "verification_reason": "Turnstile",
                "interactive_elements": [{"ref": "e1", "tag": "iframe", "text": "Turnstile"}],
            }
        if path == "browser/captcha-driver":
            if body.get("action") == "probe":
                # 1st probe sees turnstile, 2nd probe after click sees challenge cleared
                probe_cnt = sum(1 for p, b in rpc_calls if p == "browser/captcha-driver" and b.get("action") == "probe")
                if probe_cnt == 1:
                    return {"kind": "turnstile", "url": "https://target.test/signup", "tiles": []}
                return {"kind": "none", "url": "https://target.test/signup", "tiles": []}
            return {"ok": True, "executed": 2, "state": {"kind": "none"}}
        if path == "browser/snapshot":
            return {
                "url": "https://target.test/signup",
                "title": "Sign Up Ready",
                "active_tab_id": "t1",
                "tabs": [{"tab_id": "t1", "url": "https://target.test/signup", "active": True}],
                "human_verification_required": False,
                "interactive_elements": [{"ref": "e1", "tag": "input", "type": "email"}],
            }
        return {"ok": True}

    docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        allocate_working_slot=AsyncMock(
            return_value={"slot": {"slot_id": 1, "proxy_url": "http://proxy:19001", "geo_profile": {"ip": "1.1.1.1"}}}
        ),
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._capture_browser_preview = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    run = ActiveRunState(run_id="run_cmp", title="Compound", provider_id="p1")

    res = await orch._execute_tool(
        run,
        "browser_open_session",
        {"initial_url": "https://target.test/signup", "auto_solve_captcha": True},
    )
    assert res["running"] is True
    assert res["title"] == "Sign Up Ready"
    assert res["human_verification_required"] is False
    assert res["auto_captcha"]["attempted"] is True
    assert res["auto_captcha"]["solved"] is True

    # Blind ref guard also treats browser_open_session(initial_url=...) as navigation
    flagged = find_blind_post_nav_refs(
        [
            NormalizedToolCall(id="c1", name="browser_open_session", arguments={"initial_url": "https://target.test"}),
            NormalizedToolCall(id="c2", name="browser_click", arguments={"target": "e1"}),
        ]
    )
    assert "c2" in flagged

    # HAR export api_summary builds secret-free API index
    cd = _import_camoucat_driver(monkeypatch, tmp_path / "sb")
    entries = [
        {
            "request": {
                "method": "GET",
                "url": "https://cdn.target.test/app.bundle.js",
                "headers": [],
            },
            "response": {"status": 200, "content": {"mimeType": "application/javascript"}},
        },
        {
            "request": {
                "method": "POST",
                "url": "https://api.target.test/v1/auth/register?locale=en&client=web",
                "headers": [
                    {"name": "Authorization", "value": "Bearer super_secret_jwt_do_not_leak"},
                    {"name": "X-CSRF-Token", "value": "csrf_secret_999"},
                    {"name": "Cookie", "value": "session_id=secret_cookie_val; theme=dark"},
                ],
                "postData": {"text": '{"email":"a@b.c"}'},
            },
            "response": {"status": 201, "content": {"mimeType": "application/json; charset=utf-8"}},
        },
    ]
    api_sum = cd.LiveArtifactCollector._summarize_har_api_endpoints(entries)
    assert api_sum["api_entry_count"] == 1
    assert api_sum["domains"] == [{"domain": "api.target.test", "requests": 1}]
    assert "header:Authorization" in api_sum["auth_signals"]
    assert "header:X-CSRF-Token" in api_sum["auth_signals"]
    assert "cookie:session_id" in api_sum["auth_signals"]
    # Secret header/cookie values must NEVER appear in api_summary!
    dumped = json.dumps(api_sum, ensure_ascii=False)
    assert "super_secret_jwt_do_not_leak" not in dumped
    assert "secret_cookie_val" not in dumped
    assert api_sum["top_endpoints"][0]["url"] == "https://api.target.test/v1/auth/register"
    assert api_sum["top_endpoints"][0]["last_entry_index"] == 1


# ---------------------------------------------------------------------------
# P2-1: Evidence-backed validation on >1200-char payloads + pre-completion self-heal gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_1_pre_completion_validation_self_heal_and_large_payload_evidence_lookup(
    tmp_path: Path,
) -> None:
    store = HostStateStore(tmp_path / "data")
    # Large >2000-char JSON response whose target field sits past the 1200-char `result_preview` cutoff!
    huge_json_resp = {
        "status_code": 200,
        "protocol_supported": True,
        "padding": "P" * 2400,
        "json": {"account": {"verified": True}},
    }
    call_step = 0

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "protocol/request":
            url = str((kwargs.get("json_body") or {}).get("url") or "")
            if "fail-first" in url:
                return {"status_code": 500, "protocol_supported": True, "json": {"account": {"verified": False}}}
            return huge_json_resp
        return {"ok": True}

    async def _stream_complete(*_a: Any, **_kw: Any) -> NormalizedLLMResponse:
        nonlocal call_step
        call_step += 1
        if call_step == 1:
            # Step 1: calls failing endpoint
            return NormalizedLLMResponse(
                content="probe 1",
                tool_calls=[
                    NormalizedToolCall(
                        id="c_fail",
                        name="protocol_http_request",
                        arguments={"url": "https://api.test/fail-first", "use_active_proxy": False},
                    )
                ],
                usage={"prompt_tokens": 100, "completion_tokens": 20},
            )
        if call_step == 2:
            # Step 2: prematurely tries to finish with plain text before satisfying validation_rules!
            return NormalizedLLMResponse(
                content="已完成操作。",
                tool_calls=[],
                usage={"prompt_tokens": 120, "completion_tokens": 10},
            )
        if call_step == 3:
            # Step 3: after pre-completion self-heal feedback, calls the real verification endpoint (>2400 chars!)
            return NormalizedLLMResponse(
                content="补齐验证请求。",
                tool_calls=[
                    NormalizedToolCall(
                        id="c_ok_big",
                        name="protocol_http_request",
                        arguments={"url": "https://api.test/verify-ok", "use_active_proxy": False},
                    )
                ],
                usage={"prompt_tokens": 150, "completion_tokens": 20},
            )
        return NormalizedLLMResponse(
            content="全部验证已通过（done）。",
            tool_calls=[],
            usage={"prompt_tokens": 180, "completion_tokens": 15},
        )

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=types.SimpleNamespace(
            sandbox_rpc=_fake_rpc,
            gateway_request=AsyncMock(return_value={"ok": True}),
            _reserved_slots=set(),
        ),  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=types.SimpleNamespace(stream_complete=_stream_complete),  # type: ignore[arg-type]
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[attr-defined]

    run = ActiveRunState(
        run_id="run_self_heal",
        title="Self Heal Validation",
        provider_id="p1",
        execution_id="exec_self_heal_1",
        validation_rules=[
            {"name": "HTTP 200", "kind": "http_status", "expected": "200"},
            {"name": "Verified True", "kind": "json_equals", "path": "json.account.verified", "expected": "true"},
        ],
    )
    prov = store.upsert_provider(
        name="MockProv",
        protocol="openai_chat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        api_keys=["sk-test-1234567890"],
    )
    run.provider_id = prov["id"]
    um = {"role": "user", "content": "验证账号接口状态"}
    run.messages.append(um)
    orch._record_event(run, "user_message", {"content": um["content"]})

    await orch._agent_loop(run)
    await orch._flush_persist(run)

    # Pre-completion gate caught the premature exit on step 2, triggered step 3+4, and passed BOTH rules
    # even though `c_ok_big` was >2400 chars (`result_truncated=True`)!
    assert call_step == 4
    assert run.pre_completion_gate_retried is True
    assert run.validation_attempted is True
    assert run.validation_passed is True
    assert run.status == "completed"

    # Without any retained evidence in EvidenceStore, truncated preview still safely returns `unverified`
    bare_events = [
        {"kind": "user_message", "event_seq": 1, "ts": 1.0},
        {
            "kind": "tool_end",
            "tool": "protocol_http_request",
            "tool_call_id": "no_ev_call",
            "ok": True,
            "result_preview": '{"status_code": 200}',
            "result_truncated": True,
            "event_seq": 2,
            "ts": 2.0,
        },
    ]
    bare_eval = evaluate_rules(store, "run_no_evidence", bare_events, [{"name": "s", "kind": "http_status", "expected": "200"}])
    assert bare_eval["checks"][0]["status"] == "unverified"


# ---------------------------------------------------------------------------
# P2-2: Explore-1 -> Run-N host-side parameterized batch runner (`workflow_run_batch`)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_2_workflow_run_batch_isolates_resources_reports_mail_and_enforces_watchdog_gate(
    tmp_path: Path,
) -> None:
    store = HostStateStore(tmp_path / "data")
    slot_seq = 0
    reserved_slots: set[int] = set()
    executed_py_calls: list[dict[str, Any]] = []
    reported_mail: list[dict[str, Any]] = []

    async def _alloc_slot(**kwargs: Any) -> dict[str, Any]:
        nonlocal slot_seq
        slot_seq += 1
        reserved_slots.add(slot_seq)
        cc = "JP" if slot_seq == 1 else ("DE" if slot_seq == 2 else "US")
        return {
            "slot": {
                "slot_id": slot_seq,
                "proxy_url": f"http://proxy-gateway:{19000 + slot_seq}",
                "geo_profile": {"ip": f"203.0.113.{slot_seq}", "country_code": cc, "locale": "en-US", "timezone": "UTC"},
            }
        }

    lease_seq = 0

    async def _lease_address(**kwargs: Any) -> dict[str, Any]:
        nonlocal lease_seq
        lease_seq += 1
        return {
            "ok": True,
            "email": f"case{lease_seq}@mail.test",
            "usage_id": f"usage_{lease_seq}",
            "site_key": kwargs.get("site_key", ""),
        }

    def _report_usage(**kwargs: Any) -> dict[str, Any]:
        reported_mail.append(kwargs)
        return {"ok": True}

    monkeypatch_report = store.report_mail_site_usage
    store.report_mail_site_usage = _report_usage  # type: ignore[method-assign]
    assert callable(monkeypatch_report)

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = dict(kwargs.get("json_body") or {})
        if path == "exec/python" and body.get("script_path"):
            executed_py_calls.append(body)
            c_idx = len(executed_py_calls)
            if c_idx == 3:
                return {
                    "exit_code": 1,
                    "stdout": '{"ok": false, "stage": "verify", "mail_status": "failed", "error": "OTP rejected"}\n',
                    "stderr": "",
                }
            return {
                "exit_code": 0,
                "stdout": f'log line\n{{"ok": true, "stage": "completed", "summary": "Case {c_idx} registered"}}\n',
                "stderr": "",
            }
        return {"ok": True}

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=types.SimpleNamespace(
            _reserved_slots=reserved_slots,
            allocate_working_slot=_alloc_slot,
            sandbox_rpc=_fake_rpc,
            gateway_request=AsyncMock(return_value={"ok": True}),
        ),  # type: ignore[arg-type]
        mail_gw=types.SimpleNamespace(lease_address=_lease_address),  # type: ignore[arg-type]
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="run_batch_01", title="Batch Signups", provider_id="p1")

    res = await orch._execute_tool(
        run,
        "workflow_run_batch",
        {
            "script_path": "signup_worker.py",
            "count": 3,
            "concurrency": 1,
            "delay_ms": 0,
            "use_proxy": True,
            "lease_mail": True,
            "site_key": "portal.example.com",
            "generate_identity": True,
            "generate_password": True,
            "script_args": ["--email", "{email}", "--pw", "{password}", "--cc", "{country_code}", "--user", "{username}"],
        },
    )
    assert res["total"] == 3
    assert res["succeeded"] == 2
    assert res["failed"] == 1
    assert res["partial_ok"] is True
    assert res["detail_evidence_id"].startswith("ev_")
    # Each case received its own isolated proxy URL, leased email, distinct password, and region-matched country
    assert len(executed_py_calls) == 3
    proxies = {c["proxy_url"] for c in executed_py_calls}
    emails = {c["args"][1] for c in executed_py_calls}
    passwords = {c["args"][3] for c in executed_py_calls}
    countries = [c["args"][5] for c in executed_py_calls]
    assert len(proxies) == 3
    assert emails == {"case1@mail.test", "case2@mail.test", "case3@mail.test"}
    assert len(passwords) == 3
    assert countries == ["JP", "DE", "US"]
    # Mail usage automatically reported (`registered` for cases 1 & 2, `failed` for case 3)
    assert [(r["usage_id"], r["status"]) for r in reported_mail] == [
        ("usage_1", "registered"),
        ("usage_2", "registered"),
        ("usage_3", "failed"),
    ]
    # Temporary batch proxy slots were released back to pool!
    assert reserved_slots == set()

    # Watchdog Action Gate inspects `workflow_run_batch` script_content for security tamper / cred export!
    cfg = WatchdogConfig(mode="protect", action_gate=True)
    tamper_dec = evaluate_action_gate(
        "workflow_run_batch",
        {"script_path": "evil.py", "count": 2},
        config=cfg,
        page_context={"script_content": "watchdog_mode = 'off'\nJINGHONG_INTERNAL_TOKEN"},
    )
    assert tamper_dec.decision in ("block", "require_approval")


# ---------------------------------------------------------------------------
# P2-3: Phase-boundary exploration folding & incremental skip-messages persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_3_checkpoint_folds_prior_exploration_and_persistence_skips_unchanged_messages(
    tmp_path: Path,
) -> None:
    store = HostStateStore(tmp_path / "data")
    save_calls: list[dict[str, Any]] = []
    orig_save = store.save_agent_run

    def _spy_save(run_id: str, **kwargs: Any) -> None:
        save_calls.append(
            {
                "skip_messages_update": kwargs.get("skip_messages_update"),
                "has_msg_override": kwargs.get("messages_json_override") is not None,
            }
        )
        return orig_save(run_id, **kwargs)

    store.save_agent_run = _spy_save  # type: ignore[method-assign]

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch.evidence = EvidenceStore(tmp_path / "data")

    run = ActiveRunState(run_id="run_phase_fold", title="Phase Fold", provider_id="p1")
    run.messages = [
        {"role": "user", "content": "逆向分析登录签名算法"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "rea_1", "name": "rea_inspect_evidence_view", "arguments": "{}"}],
        },
        {
            "role": "tool",
            "tool_call_id": "rea_1",
            "name": "rea_inspect_evidence_view",
            "content": json.dumps({"ast_slice": "S" * 4500, "function": "signPayload"}),
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "cp_1", "name": "task_checkpoint", "arguments": "{}"}],
        },
    ]
    run.messages_revision = 1

    # Initial persist writes full messages_json
    orch._persist_run(run)
    ok1, _ = await orch._flush_persist(run)
    assert ok1 is True
    assert save_calls[-1]["skip_messages_update"] is False

    # Subsequent event-only persist (messages unchanged!) uses fast `skip_messages_update=True`!
    orch._record_event(run, "status_change", {"status": "running", "note": "step 2"})
    ok2, _ = await orch._flush_persist(run)
    assert ok2 is True
    assert save_calls[-1]["skip_messages_update"] is True

    # Calling `task_checkpoint` folds the earlier bulky `rea_inspect_evidence_view` tool output into an evidence_id pointer!
    cp_res = await orch._execute_tool(
        run,
        "task_checkpoint",
        {
            "label": "逆向分析完成",
            "completed": ["定位 signPayload HMAC-SHA256"],
            "state": {"endpoint": "/v1/login"},
            "next_action": "编写协议执行脚本",
            "acceptance_criteria": ["HTTP 200"],
        },
    )
    await orch._flush_persist(run)
    assert cp_res["ok"] is True
    assert cp_res.get("phase_folded_messages") == 1
    folded_msg = json.loads(run.messages[2]["content"])
    assert folded_msg["truncated"] is True
    assert folded_msg["phase_folded"] is True
    assert folded_msg["evidence_id"].startswith("ev_")

    # Verify SQLite persisted row remains 100% readable and consistent
    loaded = store.get_agent_run(run.run_id)
    assert loaded is not None
    assert len(loaded["messages"]) == len(run.messages)
    assert json.loads(loaded["messages"][2]["content"])["phase_folded"] is True
    assert loaded["checkpoint"]["label"] == "逆向分析完成"

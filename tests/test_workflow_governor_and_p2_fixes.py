"""Regression tests for residual P2 audit fixes, WorkflowGovernor, and snapshot pruning."""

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
from host.docker_manager import DockerSandboxManager
from host.evidence_store import EvidenceStore
from host.failure_guard import RepeatFailureGuard, error_class
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.orchestrator_captcha import _BLOCKED_CALLBACK_NAMES as HOST_BLOCKED_CBS
from host.orchestrator_captcha import _callback_name_allowed
from host.watchdog.policy import WatchdogConfig, evaluate_action_gate
from host.workflow_governor import (
    WorkflowGovernor,
    compute_page_signature,
    find_blind_post_nav_refs,
)


@pytest.fixture()
def frame_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {
                "Browser": object,
                "BrowserContext": object,
                "Page": object,
                "Request": object,
                "Response": object,
                "Locator": object,
            },
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    from sandbox import path_guard

    root = tmp_path.resolve()
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    from sandbox import captcha_frame_driver

    return captcha_frame_driver


# ---------------------------------------------------------------------------
# P2-1: browser_drag end_target resolves its own element metadata
# ---------------------------------------------------------------------------


def test_p2_1_browser_drag_end_target_resolves_independently_of_primary_element(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._update_watchdog_page_context(
        "r_drag_end",
        "default",
        "browser_snapshot",
        {
            "url": "https://shop.example/cart",
            "title": "Cart",
            "interactive_elements": [
                {"ref": "e1", "tag": "div", "text": "商品卡片"},
                {"ref": "e9", "tag": "button", "type": "submit", "text": "立即支付"},
                {"ref": "e10", "tag": "button", "type": "button", "text": "删除账号"},
            ],
        },
    )
    # Production call sets `page_context["element"]` for `target="e1"`.
    ctx = orch._get_watchdog_page_context("r_drag_end", "default", target="e1")
    assert ctx["element"]["text"] == "商品卡片"

    cfg = WatchdogConfig(mode="protect", action_gate=True)
    pay_dec = evaluate_action_gate(
        "browser_drag",
        {"target": "e1", "end_target": "e9"},
        config=cfg,
        page_context=ctx,
    )
    assert pay_dec.decision == "require_approval"
    assert pay_dec.rule_id == "WD-GATE-PAYMENT"

    # Strict mode delete target via @ref syntax must also trigger approval.
    strict_cfg = WatchdogConfig(mode="strict", action_gate=True)
    del_dec = evaluate_action_gate(
        "browser_drag",
        {"target": "e1", "end_target": "@e10"},
        config=strict_cfg,
        page_context=ctx,
    )
    assert del_dec.decision == "require_approval"
    assert del_dec.rule_id == "WD-GATE-DELETE"


# ---------------------------------------------------------------------------
# P2-2: callback_name unified blocklist (all segments + DOM/network APIs)
# ---------------------------------------------------------------------------


def test_p2_2_callback_blocklist_unified_and_blocks_middle_segments_and_dom_apis(
    frame_driver: Any, tmp_path: Path
) -> None:
    assert HOST_BLOCKED_CBS == frame_driver._BLOCKED_CALLBACK_NAMES

    blocked_cases = (
        "eval",
        "window.eval",
        "window.eval.call",
        "window.setTimeout.bind",
        "document.write",
        "window.document.writeln",
        "fetch",
        "navigator.sendBeacon",
        "history.pushState",
        "localStorage.clear",
        "requestAnimationFrame",
        "queueMicrotask",
        "setImmediate",
        "foo.replace",
        "foo.constructor",
        "a.__proto__.b",
    )
    for bad in blocked_cases:
        assert not _callback_name_allowed(bad), f"Host allowed dangerous callback: {bad}"
        assert not frame_driver.is_safe_callback_name(bad), f"Sandbox allowed dangerous callback: {bad}"

    for good in ("onCaptchaSuccess", "app.handlers.onVerify", "$turnstileDone"):
        assert _callback_name_allowed(good), good
        assert frame_driver.is_safe_callback_name(good), good

    # Orchestrator rejects padded inject_token & distinguishes non-dict command items.
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
    )
    rpc = AsyncMock(return_value={"ok": True})
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=types.SimpleNamespace(sandbox_rpc=rpc),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="r_cb", title="t", provider_id="p1")
    r_pad = asyncio.run(
        orch._captcha_driver(
            run,
            "r_cb",
            {"action": "apply", "commands": [{"action": " inject_token ", "token": "abc"}]},
        )
    )
    assert r_pad["ok"] is False
    assert r_pad["reason"] == "token_injection_forbidden"

    r_bad = asyncio.run(
        orch._captcha_driver(
            run,
            "r_cb",
            {"action": "apply", "commands": ["not-a-dict"]},
        )
    )
    assert r_bad["ok"] is False
    assert r_bad["reason"] == "bad_commands"
    rpc.assert_not_awaited()


# ---------------------------------------------------------------------------
# P2-3: browser_drag rejects bool and non-finite numbers at orchestrator layer
# ---------------------------------------------------------------------------


def test_p2_3_orchestrator_browser_drag_rejects_bool_and_non_finite(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_provider=lambda *_a, **_k: None,
    )
    rpc = AsyncMock(return_value={"ok": True, "url": "https://example.com"})
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=types.SimpleNamespace(sandbox_rpc=rpc),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._capture_browser_preview = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    run = ActiveRunState(run_id="r_drag_val", title="t", provider_id="p1")

    for bad_args in (
        {"target": "e5", "delta_x": True},
        {"target": "e5", "delta_x": 100, "steps": True},
        {"target": "e5", "delta_x": 100, "duration_ms": False},
        {"target": "e5", "delta_x": float("nan")},
        {"target": "e5", "delta_y": float("inf")},
    ):
        res = asyncio.run(orch._execute_tool(run, "browser_drag", bad_args))
        assert res["ok"] is False
        assert res["error_kind"] == "fatal"
    rpc.assert_not_awaited()


# ---------------------------------------------------------------------------
# P2-4: docker_mgr health cache generation prevents stale in-flight writeback
# ---------------------------------------------------------------------------


def test_p2_4_docker_health_cache_generation_blocks_inflight_stale_writeback() -> None:
    async def _run() -> None:
        mgr = DockerSandboxManager.__new__(DockerSandboxManager)
        mgr._health_cache = None
        mgr._health_cache_gen = 0
        mgr._health_inflight = {}
        mgr.gateway_url = "http://gateway.local"
        mgr.internal_token = "tok"

        started = asyncio.Event()
        release = asyncio.Event()
        get_calls = 0

        class _Resp:
            def __init__(self, sessions: int) -> None:
                self.status_code = 200
                self.text = "{}"
                self._sessions = sessions

            def json(self) -> dict[str, Any]:
                return {"browser_sessions": self._sessions}

        class _Client:
            async def get(self, *_a: Any, **_kw: Any) -> _Resp:
                nonlocal get_calls
                get_calls += 1
                if get_calls == 1:
                    started.set()
                    await release.wait()
                    return _Resp(0)
                return _Resp(1)

            async def request(self, *_a: Any, **_kw: Any) -> _Resp:
                return _Resp(1)

            async def __aenter__(self) -> "_Client":
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

        mgr._acquire_http_client = lambda _t: _Client()  # type: ignore[attr-defined]

        # Start health fetch while 0 browsers exist.
        t1 = asyncio.create_task(mgr.health(max_age=2.0))
        await started.wait()
        # Mutating browser/start finishes and invalidates cache while t1 is still in flight.
        await mgr.sandbox_rpc("POST", "browser/start", json_body={"session_id": "s1"})
        release.set()
        await t1
        # Must NOT have cached the stale 0 from t1.
        fresh = await mgr.health(max_age=2.0)
        assert fresh["browser_sessions"] == 1
        assert get_calls == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Semantic failure detection in RepeatFailureGuard
# ---------------------------------------------------------------------------


def test_failure_guard_recognizes_semantic_tool_failures() -> None:
    assert error_class({"is_error": True, "tool": "analyze_javascript_application"}) == "rea_error"
    assert error_class({"timed_out": True, "exit_code": -9}) == "timeout"
    assert error_class({"exit_code": 1, "stderr": "Traceback"}) == "nonzero_exit"
    assert error_class({"exit_code": 0, "stdout": "ok"}) == ""
    assert error_class({"protocol_supported": False, "status_code": 403}) == "protocol_blocked"
    assert error_class({"protocol_supported": True, "status_code": 200}) == ""
    assert error_class({"found": False, "email": "a@example.com"}) == "mail_not_found"
    assert error_class({"found": True, "email": "a@example.com"}) == ""
    assert error_class({"solved": False, "reason": "max_rounds"}) == "max_rounds"

    guard = RepeatFailureGuard(threshold=2)
    args = {"code": "1/0"}
    assert not guard.observe("sandbox_run_python", args, {"exit_code": 1, "stderr": "ZeroDivisionError"}).tripped
    assert guard.observe("sandbox_run_python", args, {"exit_code": 1, "stderr": "ZeroDivisionError"}).tripped
    assert guard.is_suppressed("sandbox_run_python", args)


# ---------------------------------------------------------------------------
# WorkflowGovernor: protocol blocker, REA cache, page stagnation, mail loop
# ---------------------------------------------------------------------------


def test_workflow_governor_protocol_blocker_and_proxy_rotation_reset() -> None:
    gov = WorkflowGovernor(protocol_block_limit=2)
    req_args = {"url": "https://claude.ai/api/auth/send?attempt=1", "method": "POST"}
    blocked_res = {"status_code": 403, "protocol_supported": False, "protocol_blocked_reason": "cf-mitigated=challenge"}

    assert gov.preflight("protocol_http_request", req_args) is None
    d1 = gov.observe("protocol_http_request", req_args, blocked_res)
    assert d1 is not None and d1["code"] == "protocol_fallback_required"

    # Even with different query params on same host/path prefix, second hit trips threshold.
    req_args_2 = {"url": "https://claude.ai/api/auth/send?attempt=2", "method": "POST"}
    assert gov.preflight("protocol_http_request", req_args_2) is None
    gov.observe("protocol_http_request", req_args_2, blocked_res)

    short = gov.preflight("protocol_http_request", {"url": "https://claude.ai/api/auth/send?attempt=3"})
    assert short is not None
    assert short["ok"] is False
    assert short["error_kind"] == "workflow_protocol_blocked"

    # Rotating proxy slot grants a fresh epoch for that browser_id.
    gov.observe("proxy_allocate_slot", {"region": "us"}, {"ok": True, "slot_id": 2})
    assert gov.preflight("protocol_http_request", req_args) is None


def test_workflow_governor_rea_analysis_cache_and_invalidation() -> None:
    gov = WorkflowGovernor()
    args = {"input_path": "/sandbox/artifacts/web_bundle"}
    assert gov.preflight("rea_analyze_js_bundle", args) is None
    gov.observe(
        "rea_analyze_js_bundle",
        args,
        {"tool": "analyze_javascript_application", "is_error": False, "evidence_id": "ev_js1", "parent_evidence_id": "ev_parent1"},
    )

    # Identical call (even with relative path form) returns instant cached pointer.
    hit = gov.preflight("rea_analyze_js_bundle", {"input_path": "artifacts/web_bundle"})
    assert hit is not None
    assert hit["ok"] is True
    assert hit["cached_by_workflow"] is True
    assert hit["evidence_id"] == "ev_js1"
    assert hit["parent_evidence_id"] == "ev_parent1"

    # New export invalidates the analysis cache.
    gov.observe("browser_export_artifacts", {}, {"ok": True, "har": "/sandbox/artifacts/network.har"})
    assert gov.preflight("rea_analyze_js_bundle", args) is None


def test_workflow_governor_page_stagnation_interleaved_with_mail_poll_and_scroll_allowed() -> None:
    gov = WorkflowGovernor(no_progress_limit=2, redundant_snapshot_limit=2, mail_miss_limit=2)
    snap = {
        "session_id": "r1::default",
        "url": "https://claude.ai/login",
        "title": "Log in | Claude",
        "active_tab_id": "t1",
        "interactive_elements": [{"ref": "e1", "tag": "button", "text": "Try sending again"}],
        "text_preview": "Check your email. Not seeing the email in your inbox? Try sending again.",
    }
    assert compute_page_signature(snap) != ""

    # Initial page arrival sets baseline page_sig.
    gov.observe("browser_goto", {"url": "https://claude.ai/login"}, snap)

    click_args = {"target": "button:has-text('Try sending again')"}
    mail_args = {"email": "daisy@outlook.com"}

    # Cycle 1: click -> unchanged page; mail poll -> found=False.
    assert gov.preflight("browser_click", click_args) is None
    assert gov.observe("browser_click", click_args, snap) is None
    assert gov.preflight("mail_wait_verification", mail_args) is None
    assert gov.observe("mail_wait_verification", mail_args, {"found": False, "email": "daisy@outlook.com"}) is None

    # Cycle 2: same click -> still unchanged page (directive emitted); mail poll -> miss #2 (directive emitted).
    assert gov.preflight("browser_click", click_args) is None
    d_click = gov.observe("browser_click", click_args, snap)
    assert d_click is not None and d_click["code"] == "no_progress_action"
    assert gov.preflight("mail_wait_verification", mail_args) is None
    d_mail = gov.observe("mail_wait_verification", mail_args, {"found": False, "email": "daisy@outlook.com"})
    assert d_mail is not None and d_mail["code"] == "mail_verification_stalled"

    # Cycle 3: BOTH the no-progress click and the stalled mail poll are hard-blocked!
    blk_click = gov.preflight("browser_click", click_args)
    assert blk_click is not None and blk_click["error_kind"] == "workflow_no_progress"
    blk_mail = gov.preflight("mail_wait_verification", mail_args)
    assert blk_mail is not None and blk_mail["error_kind"] == "workflow_mail_stalled"

    # Scrolling a static page must NEVER be falsely blocked.
    for _ in range(4):
        assert gov.preflight("browser_scroll", {"delta_y": 500}) is None
        gov.observe("browser_scroll", {"delta_y": 500}, snap)

    # Human takeover clears both browser stagnation and mail stall counters.
    gov.observe("browser_wait_for_human", {"reason": "need otp"}, {"resumed_by_human": True, "action": "submit"})
    assert gov.preflight("browser_click", click_args) is None
    assert gov.preflight("mail_wait_verification", mail_args) is None


def test_workflow_governor_redundant_snapshot_and_hv_hint_dedup() -> None:
    gov = WorkflowGovernor(redundant_snapshot_limit=2)
    snap = {
        "url": "https://example.com/challenge",
        "title": "Just a moment...",
        "human_verification_required": True,
        "verification_reason": "Cloudflare Turnstile",
        "interactive_elements": [],
        "text_preview": "Verify you are human",
    }
    gov.observe("browser_goto", {"url": snap["url"]}, snap)
    assert gov.should_emit_hv_hint("default", snap["url"], snap["verification_reason"]) is True
    assert gov.should_emit_hv_hint("default", snap["url"], snap["verification_reason"]) is False

    # 2 unchanged snapshots trigger directive, 3rd is hard-skipped.
    assert gov.preflight("browser_snapshot", {}) is None
    gov.observe("browser_snapshot", {}, snap)
    assert gov.preflight("browser_snapshot", {}) is None
    d = gov.observe("browser_snapshot", {}, snap)
    assert d is not None and d["code"] == "redundant_snapshot"
    blk = gov.preflight("browser_snapshot", {})
    assert blk is not None and blk["error_kind"] == "workflow_no_progress"


def test_find_blind_post_nav_refs() -> None:
    calls = [
        NormalizedToolCall(id="c1", name="browser_goto", arguments={"url": "https://example.com"}),
        NormalizedToolCall(id="c2", name="browser_click", arguments={"target": "e3"}),
        NormalizedToolCall(id="c3", name="browser_type", arguments={"target": "input[name=email]", "text": "a@b.c"}),
        NormalizedToolCall(id="c4", name="browser_click", arguments={"target": "e1", "browser_id": "b2"}),
        NormalizedToolCall(id="c5", name="browser_drag", arguments={"target": "#slider", "end_target": "@e9"}),
    ]
    flagged = find_blind_post_nav_refs(calls)
    assert "c2" in flagged
    assert "c5" in flagged
    assert "c1" not in flagged
    assert "c3" not in flagged  # CSS selector is allowed
    assert "c4" not in flagged  # different browser_id is allowed

    # Reusing an existing browser without reset=True must NOT flag clicks.
    reuse_calls = [
        NormalizedToolCall(id="r1", name="browser_open_session", arguments={"reset": False}),
        NormalizedToolCall(id="r2", name="browser_click", arguments={"target": "e2"}),
    ]
    assert find_blind_post_nav_refs(reuse_calls) == {}


# ---------------------------------------------------------------------------
# Epoch-based superseded browser snapshot & HTTP body pruning
# ---------------------------------------------------------------------------


def test_prune_superseded_snapshots_and_http_bodies_retains_evidence(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch.evidence = EvidenceStore(tmp_path / "data")
    run = ActiveRunState(run_id="run_prune", title="t", provider_id="p1")

    def _big_snap(idx: int) -> str:
        return json.dumps(
            {
                "session_id": "run_prune::default",
                "url": f"https://example.com/step/{idx}",
                "title": f"Step {idx}",
                "active_tab_id": "t1",
                "tab_count": 1,
                "human_verification_required": False,
                "aria_snapshot": "A" * 2200,
                "interactive_elements": [{"ref": "e1", "tag": "button", "text": f"Btn {idx}"}],
                "_watchdog": {"source": "web_page", "trust_level": "untrusted_external", "data_only": True},
            },
            ensure_ascii=False,
        )

    # 4 snapshots (< 5 threshold) -> untouched (preserves KV cache).
    for i in range(4):
        run.messages.append({"role": "tool", "tool_call_id": f"tc_{i}", "name": "browser_goto", "content": _big_snap(i)})
    orch._prune_superseded_tool_results(run, 0)
    assert all('"_superseded_snapshot": true' not in m["content"] for m in run.messages)

    # Adding 5th snapshot folds oldest 3 (#0, #1, #2) and keeps newest 2 (#3, #4) verbatim!
    run.messages.append({"role": "tool", "tool_call_id": "tc_4", "name": "browser_click", "content": _big_snap(4)})
    orch._prune_superseded_tool_results(run, 0)

    for i in range(3):
        parsed = json.loads(run.messages[i]["content"])
        assert parsed["_superseded_snapshot"] is True
        assert parsed["url"] == f"https://example.com/step/{i}"
        assert parsed["elements_count"] == 1
        assert parsed["_watchdog"]["source"] == "web_page"
        assert parsed["evidence_id"].startswith("ev_")
        # Full original snapshot is still retrievable from evidence store!
        restored = orch.evidence.read(run.run_id, parsed["evidence_id"], path="url")
        assert f"https://example.com/step/{i}" in str(restored.get("content") or "")

    for i in (3, 4):
        parsed = json.loads(run.messages[i]["content"])
        assert "_superseded_snapshot" not in parsed
        assert len(parsed["aria_snapshot"]) == 2200


# ---------------------------------------------------------------------------
# End-to-end _agent_loop integration: blind post-nav ref blocked in real loop
# ---------------------------------------------------------------------------


def test_agent_loop_blocks_blind_post_nav_ref_and_deduplicates_hv_hint(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        sandbox_root=tmp_path / "sandbox",
        get_provider=lambda *_a, **_k: {"id": "p1", "model": "gpt-4o", "context_window": 128000},
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_run_analysis=lambda _rid: ("auto", []),
        get_vault_secret_pairs=lambda: [],
        get_provider_secret_pairs=lambda: [],
        find_site_memory_documents=lambda *_a, **_k: [],
        save_agent_run=lambda *_a, **_k: None,
        get_agent_run_meta=lambda *_a, **_k: None,
        get_watchdog_config=lambda: {"mode": "protect", "action_gate": True, "inbound_isolation": True},
        record_watchdog_event=lambda **_k: None,
    )
    snap = {
        "session_id": "run_e2e::default",
        "url": "https://example.com/login",
        "title": "Verify",
        "active_tab_id": "t1",
        "tab_count": 1,
        "tabs": [{"tab_id": "t1", "url": "https://example.com/login", "active": True}],
        "human_verification_required": True,
        "verification_reason": "Cloudflare Turnstile",
        "interactive_elements": [{"ref": "e3", "tag": "button", "text": "Continue"}],
        "text_preview": "Verify you are human",
    }
    rpc = AsyncMock(return_value=snap)
    llm_turns = [
        NormalizedLLMResponse(
            content="",
            tool_calls=[
                NormalizedToolCall(id="call_goto", name="browser_goto", arguments={"url": "https://example.com/login"}),
                NormalizedToolCall(id="call_blind", name="browser_click", arguments={"target": "e3"}),
            ],
            usage={"prompt_tokens": 100, "completion_tokens": 20},
        ),
        NormalizedLLMResponse(
            content="",
            tool_calls=[NormalizedToolCall(id="call_snap", name="browser_snapshot", arguments={})],
            usage={"prompt_tokens": 120, "completion_tokens": 10},
        ),
        NormalizedLLMResponse(
            content="已完成检查。",
            tool_calls=[],
            usage={"prompt_tokens": 140, "completion_tokens": 10},
        ),
    ]

    async def _stream_complete(*_a: Any, **_kw: Any) -> NormalizedLLMResponse:
        return llm_turns.pop(0)

    llm_gw = types.SimpleNamespace(stream_complete=_stream_complete)
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=types.SimpleNamespace(sandbox_rpc=rpc),
        mail_gw=AsyncMock(),
        llm_gw=llm_gw,  # type: ignore[arg-type]
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._capture_browser_preview = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    orch._cleanup_intermediate_files = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    orch._persist_run = lambda *_a, **_k: None  # type: ignore[method-assign]

    run = ActiveRunState(run_id="run_e2e", title="t", provider_id="p1")
    run.messages.append({"role": "user", "content": "打开登录页"})

    asyncio.run(orch._agent_loop(run))

    # Only `browser_goto` and `browser_snapshot` hit sandbox — `call_blind` was blocked pre-execution!
    called_paths = [c.args[1] for c in rpc.await_args_list]
    assert called_paths == ["browser/goto", "browser/snapshot"]

    blind_msg = next(m for m in run.messages if m.get("tool_call_id") == "call_blind")
    blind_payload = json.loads(blind_msg["content"])
    assert blind_payload["error_kind"] == "stale_ref_after_navigation"

    # Human verification `[提示]` was appended only ONCE despite 2 consecutive HV snapshots!
    hv_hints = [m for m in run.messages if m.get("role") == "user" and str(m.get("content") or "").startswith("[提示]")]
    assert len(hv_hints) == 1
    assert "captcha_driver" in hv_hints[0]["content"]


def test_workflow_governor_blocks_trivial_noop_python_spin_loop() -> None:
    """Consecutive print/pass-only inline sandbox_run_python calls trip workflow_noop_loop, while real scripts stay unblocked."""
    gov = WorkflowGovernor(noop_python_limit=3)

    # First 3 trivial no-op inline calls observe increasing streak (even with varied print strings)
    for idx, snippet in enumerate(('print("noop")\n', 'print("x")\n', 'pass\n'), start=1):
        assert gov.preflight("sandbox_run_python", {"code": snippet}) is None
        directive = gov.observe("sandbox_run_python", {"code": snippet}, {"exit_code": 0, "stdout": "noop\n"})
        if idx >= 2:
            assert directive is not None and directive["code"] == "noop_python_loop"

    # 4th consecutive trivial no-op is blocked pre-execution
    blocked = gov.preflight("sandbox_run_python", {"code": 'print("trying again")'})
    assert blocked is not None
    assert blocked["ok"] is False
    assert blocked["error_kind"] == "workflow_noop_loop"

    # Real Python code (imports / file I/O / computation) or script_path is NEVER blocked and resets the streak
    real_args = {"code": "import os\nprint(len(os.listdir('.')))"}
    assert gov.preflight("sandbox_run_python", real_args) is None
    gov.observe("sandbox_run_python", real_args, {"exit_code": 0, "stdout": "3\n"})
    assert gov.preflight("sandbox_run_python", {"code": 'print("after real work")'}) is None

    # Running a saved script_path is also never treated as a noop spin
    script_args = {"script_path": "adaptionlabs_register.py"}
    assert gov.preflight("sandbox_run_python", script_args) is None

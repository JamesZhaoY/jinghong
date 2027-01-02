"""End-to-end automated tests for the 9 workbench capability upgrades and the
128K model context window resolution / calibration / utility-routing fix.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import host.backup_manager as backup_manager
from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.backup_manager import (
    BACKUP_PREFIX,
    BackupRestoreError,
    export_encrypted_backup,
    import_encrypted_backup,
    seal_backup_payload,
    unseal_backup_payload,
)
from host.budget import calibrate_observed_context_window, resolve_context_window
from host.llm_gateway import UnifiedLLMGateway, _model_context_window
from host.remote_approval import RemoteApprovalManager
from host.source_params import inspect_source_parameters
from host.source_runner import ActiveSourceExecution, SourceExecutionRunner
from host.state_db import HostStateStore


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
    import sandbox.camoucat_driver as cd
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


def _make_store(tmp_path: Path, subdir: str = "s1") -> HostStateStore:
    root = tmp_path / subdir
    root.mkdir(parents=True, exist_ok=True)
    return HostStateStore(data_dir=root)


# ---------------------------------------------------------------------------
# 1. Context Window 128K Fix + Runtime Calibration + Utility Model + Live Budget
# ---------------------------------------------------------------------------


def test_context_window_resolution_tags_and_runtime_calibration() -> None:
    # Real user model names that previously fell back to ("deepseek", 128_000)
    win, est = resolve_context_window("deepseek-v4.1-flash-1214", 0)
    assert win == 1_000_000 and est is False

    win_r2, est_r2 = resolve_context_window("deepseek-r2-0528", 0)
    assert win_r2 == 256_000 and est_r2 is False

    # Explicit window suffix tags (-256k, -1m) must win, while parameter counts (135m, 7b) must NOT collide
    assert resolve_context_window("custom-model-256k-instruct", 0) == (256_000, False)
    assert resolve_context_window("vendor/foo-2m-preview", 0) == (2_000_000, False)
    smol_win, smol_est = resolve_context_window("smollm2-135m-instruct", 0)
    assert smol_win == 128_000 and smol_est is True

    # Explicit operator override always takes priority and is never overridden by calibration
    assert resolve_context_window("deepseek-v4.1-flash", 512_000) == (512_000, False)
    cal_explicit, est_explicit = calibrate_observed_context_window(
        600_000,
        512_000,
        explicit_window=512_000,
        current_estimated=False,
    )
    assert cal_explicit == 512_000 and est_explicit is False

    # When explicit_window == 0 and real prompt_tokens exceed heuristic (e.g. 285,404 > 128,000), promote tier
    cal_auto, est_auto = calibrate_observed_context_window(
        285_404,
        128_000,
        explicit_window=0,
        current_estimated=False,
    )
    assert cal_auto == 400_000
    assert est_auto is True


def test_llm_gateway_extracts_upstream_context_window() -> None:
    assert _model_context_window({"id": "m1", "context_length": 1_048_576}) == 1_048_576
    assert _model_context_window({"id": "m2", "max_model_len": 262_144}) == 262_144
    assert _model_context_window({"id": "m3", "inputTokenLimit": 2_000_000}) == 2_000_000
    assert _model_context_window({"id": "m4", "top_provider": {"context_length": 200_000}}) == 200_000
    assert _model_context_window({"id": "m5", "limits": {"context_window": "512000"}}) == 512_000
    assert _model_context_window({"id": "m6", "max_tokens": 8192}) is None  # max_tokens is output limit, not window!


def test_provider_utility_routing_and_live_run_budget_update(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    p_main = store.upsert_provider(
        name="Main Flagship",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="deepseek-v4.1-flash-1214",
        api_key="sk-main-123456",
        context_window=0,
        is_default=True,
    )
    assert p_main["resolved_context_window"] == 1_000_000
    assert p_main["context_window_estimated"] is False
    assert store.get_utility_provider() is None

    p_util = store.upsert_provider(
        name="Fast Utility",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        api_key="sk-util-123456",
        is_utility=True,
    )
    util_loaded = store.get_utility_provider(include_secret=True)
    assert util_loaded is not None
    assert util_loaded["id"] == p_util["id"]
    assert util_loaded["is_utility"] is True

    # Auto-backfill context_window only when operator left it 0
    assert store.update_provider_context_window(p_main["id"], 1_048_576) is True
    assert store.get_provider(p_main["id"])["context_window"] == 1_048_576

    # Live run budget update (persisted + active run)
    store.save_agent_run(
        "run_budget_1",
        title="Budget Test",
        status="stopped",
        provider_id=p_main["id"],
        messages=[{"role": "user", "content": "hi"}],
        events=[],
        usage={"prompt_tokens": 500, "completion_tokens": 100, "calls": 1},
    )
    updated_usage = store.update_agent_run_budget(
        "run_budget_1",
        max_steps=120,
        max_tokens=500_000,
        max_cost_usd=3.5,
    )
    assert updated_usage is not None
    assert updated_usage["budget_limits"] == {
        "max_steps": 120,
        "max_tokens": 500_000,
        "max_cost_usd": 3.5,
    }


# ---------------------------------------------------------------------------
# 2. Source Code Management Closed-Loop (Vault Bridge, Outputs, Revisions, Cron)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_revisions_inplace_proposal_vault_bridge_and_schedule(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    src = store.create_source_script(
        site="acme.example",
        title="ACME Runner",
        filename="acme_runner.py",
        language="python",
        description="v1 script",
        code="import jinghong_runtime as jh\nprint('v1')\n",
    )
    assert src["version"] == 1
    assert store.list_source_revisions(src["id"]) == []

    # Manual code update snapshots v1 into source_revisions and increments to v2
    updated = store.update_source_script(
        src["id"],
        {
            "code": (
                "import jinghong_runtime as jh\n"
                "sec = jh.get_vault_secret('v1')\n"
                "jh.save_credential(site='acme.example', account='u1', secret='s3cr3t_out_999')\n"
                "jh.emit_output({'email': 'u1@acme.example', 'ok': True})\n"
            ),
            "schedule_enabled": True,
            "schedule_interval_min": 30,
            "schedule_params": {"count": 2},
        },
    )
    assert updated is not None
    assert updated["version"] == 2
    assert updated["schedule_enabled"] is True
    assert updated["schedule_interval_min"] == 30
    assert updated["next_run_at"] > time.time()
    # Encrypted schedule_params must NOT leak in bulk list_source_scripts() summary rows,
    # and must be stored encrypted at rest in SQLite while roundtripping on get_source_script()!
    list_rows = store.list_source_scripts()
    assert "schedule_params" not in list_rows[0]
    with store._lock, store._connect() as conn:
        raw_sp = conn.execute("SELECT schedule_params_json FROM source_scripts WHERE id = ?", (src["id"],)).fetchone()[0]
    assert raw_sp.startswith("v1:") and "count" not in raw_sp
    assert store.get_source_script(src["id"])["schedule_params"] == {"count": 2}

    hints = inspect_source_parameters(updated["code"] or "")["runtime_hints"]
    assert hints["uses_vault_read"] is True
    assert hints["uses_vault_save"] is True
    assert hints["uses_output_emit"] is True

    revs = store.list_source_revisions(src["id"])
    assert len(revs) == 1
    assert revs[0]["version"] == 1
    full_rev = store.get_source_revision(src["id"], revs[0]["id"])
    assert full_rev is not None and "print('v1')" in full_rev["code"]

    # In-place AI proposal upgrade (`payload.source_id`) snapshots v2 and upgrades to v3,
    # preserving `source_id` across proposal edits and resolving exact diff baselines before & after approval!
    prop = store.create_proposal(
        kind="source_code",
        title="ACME Runner Fixed",
        site="acme.example",
        summary="Fix timeout retry",
        payload={
            "source_id": src["id"],
            "title": "ACME Runner",
            "filename": "acme_runner.py",
            "language": "python",
            "code": "import jinghong_runtime as jh\nprint('v3 draft')\n",
        },
    )
    pending_base = store.get_proposal_baseline(prop["id"])
    assert pending_base is not None and pending_base["id"] == src["id"] and pending_base["version"] == 2
    edited_prop = store.update_proposal(
        prop["id"],
        expected_hash=prop["content_hash"],
        payload={"code": "import jinghong_runtime as jh\nprint('v3 fixed')\n"},
    )
    assert edited_prop is not None
    decided = store.approve_proposal(prop["id"], expected_hash=edited_prop["content_hash"], note="LGTM")
    assert decided is not None
    approved_base = store.get_proposal_baseline(prop["id"])
    assert approved_base is not None and approved_base["version"] == 2
    upgraded = store.get_source_script(src["id"])
    assert upgraded is not None and upgraded["version"] == 3
    assert "v3 fixed" in (upgraded["code"] or "")
    assert len(store.list_source_revisions(src["id"])) == 2

    # Rollback to v1 snapshots v3 and restores v1 code as v4
    restored = store.restore_source_revision(src["id"], revs[0]["id"])
    assert restored is not None and restored["version"] == 4
    assert "print('v1')" in (restored["code"] or "")

    # Due schedule claiming is atomic and advances next_run_at
    with store._lock, store._connect() as conn:
        conn.execute("UPDATE source_scripts SET next_run_at = ? WHERE id = ?", (time.time() - 5, src["id"]))
    due = store.claim_due_scheduled_sources()
    assert [d["id"] for d in due] == [src["id"]]
    assert store.claim_due_scheduled_sources() == []  # Not claimed twice!

    # Test SourceExecutionRunner bridge: scoped vault/get, vault/save (proposal vs auto), output/emit, and log scrubbing
    v_allowed = store.create_vault_entry(
        site="acme.example",
        kind="api_key",
        label="Allowed Key",
        account="bot",
        secret="SUPER_SECRET_VAULT_KEY_8888",
    )
    v_denied = store.create_vault_entry(
        site="other.example",
        kind="api_key",
        label="Denied Key",
        account="other",
        secret="FORBIDDEN_VAULT_KEY_9999",
    )

    mock_docker = AsyncMock()
    runner = SourceExecutionRunner(
        store=store,
        docker_mgr=mock_docker,
        mail_gw=AsyncMock(),
        event_broadcaster=lambda _ev, _d: None,
    )
    sess = ActiveSourceExecution(
        exec_id="exec_bridge_test",
        source_id=src["id"],
        source_title="ACME Runner",
        filename="acme_runner.py",
        site="acme.example",
        exec_token="tok_secret_bridge_123",
        use_proxy=False,
        proxy_region="any",
        use_mail=False,
        mail_provider="any",
        mail_domain="",
        authorized_vault_ids=[v_allowed["id"]],
        auto_save_vault=True,
    )
    runner._active[sess.exec_id] = sess

    # Unauthorized vault ID is strictly rejected
    with pytest.raises(PermissionError):
        await runner.handle_bridge_action("vault/get", {"vault_id": v_denied["id"]}, exec_token=sess.exec_token)

    # Authorized vault ID returns secret and registers it in the live log scrubber
    got_v = await runner.handle_bridge_action("vault/get", {"vault_id": v_allowed["id"]}, exec_token=sess.exec_token)
    assert got_v["secret"] == "SUPER_SECRET_VAULT_KEY_8888"
    assert "SUPER_SECRET_VAULT_KEY_8888" not in runner._scrub_text(
        sess, f"leaked={got_v['secret']}"
    )

    # vault/save with auto_save_vault=True stores directly in vault and scrubs secret from logs
    saved_v = await runner.handle_bridge_action(
        "vault/save",
        {"site": "acme.example", "kind": "account", "account": "new@acme.example", "secret": "NEW_PASS_777777"},
        exec_token=sess.exec_token,
    )
    assert saved_v["mode"] == "vault"
    assert sess.saved_credentials_count == 1
    assert "NEW_PASS_777777" not in runner._scrub_text(sess, "created pass=NEW_PASS_777777")
    stored_v = store.get_vault_entry(saved_v["entry_id"], reveal=True)
    assert stored_v is not None
    assert stored_v["secret"] == "NEW_PASS_777777"
    assert stored_v["source"] == "source_exec"

    # kind alias normalization (api-key -> api_key) and failed totp write must NOT inflate saved_credentials_count
    saved_key = await runner.handle_bridge_action(
        "vault/save",
        {"site": "acme.example", "kind": "api-key", "account": "bot", "secret": "ak_live_99887766"},
        exec_token=sess.exec_token,
    )
    assert saved_key["mode"] == "vault"
    stored_k = store.get_vault_entry(saved_key["entry_id"], reveal=True)
    assert stored_k is not None and stored_k["kind"] == "api_key"
    assert sess.saved_credentials_count == 2

    with pytest.raises(ValueError):
        await runner.handle_bridge_action(
            "vault/save",
            {"site": "acme.example", "kind": "totp", "account": "bot", "secret": "not-valid-base32!!!"},
            exec_token=sess.exec_token,
        )
    assert sess.saved_credentials_count == 2

    # auto_save_vault=False routes to pending proposal instead of direct vault write
    sess.auto_save_vault = False
    saved_p = await runner.handle_bridge_action(
        "vault/save",
        {"site": "acme.example", "kind": "account", "account": "prop@acme.example", "secret": "PROP_PASS_666666"},
        exec_token=sess.exec_token,
    )
    assert saved_p["mode"] == "proposal"
    assert str(saved_p.get("proposal_id") or "").startswith("prop_")
    assert sess.saved_credentials_count == 3

    # output/emit records structured output and scrubs registered secrets
    emitted = await runner.handle_bridge_action(
        "output/emit",
        {"record": {"account": "new@acme.example", "debug": "NEW_PASS_777777"}},
        exec_token=sess.exec_token,
    )
    assert emitted["count"] == 1
    assert "NEW_PASS_777777" not in json.dumps(sess.outputs)


# ---------------------------------------------------------------------------
# 3. Encrypted Browser Profiles + Network Traffic Search & curl_cffi Extraction
# ---------------------------------------------------------------------------


def test_browser_profiles_encryption_and_network_protocol_extraction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    store = _make_store(tmp_path)
    state_payload = {
        "cookies": [
            {"name": "session_token", "value": "cookie_secret_xyz", "domain": ".acme.example", "path": "/"}
        ],
        "origins": [
            {"origin": "https://acme.example", "localStorage": [{"name": "jwt", "value": "eyJhbGciOi..."}]}
        ],
    }
    prof = store.upsert_browser_profile(
        name="ACME US Signed-In",
        site="https://acme.example/dashboard",
        proxy_region="us",
        storage_state=state_payload,
    )
    assert prof["site"] == "acme.example"
    assert prof["cookie_count"] == 1
    assert prof["origin_count"] == 1
    assert "storage_state" not in prof  # List/summary never leaks plaintext cookies

    loaded = store.get_browser_profile(prof["id"], include_state=True)
    assert loaded is not None
    assert loaded["storage_state"]["cookies"][0]["value"] == "cookie_secret_xyz"

    # Verify LiveArtifactCollector.search_network filters static noise, traces token origins, and emits curl_cffi
    collector = cd.LiveArtifactCollector("net_cap_test")
    collector.entries = [
        {
            "startedDateTime": "2026-12-18T10:00:00Z",
            "time": 12.0,
            "request": {"method": "GET", "url": "https://acme.example/static/logo.png", "headers": []},
            "response": {"status": 200, "headers": [], "content": {"mimeType": "image/png", "text": ""}},
        },
        {
            "startedDateTime": "2026-12-18T10:00:01Z",
            "time": 45.0,
            "request": {"method": "POST", "url": "https://acme.example/api/auth/csrf", "headers": []},
            "response": {
                "status": 200,
                "headers": [{"name": "Set-Cookie", "value": "csrf_tok=tok_upstream_987654321; Path=/; HttpOnly"}],
                "content": {
                    "mimeType": "application/json",
                    "text": json.dumps({"accessToken": "bearer_secret_abcdef123456"}),
                },
            },
        },
        {
            "startedDateTime": "2026-12-18T10:00:02Z",
            "time": 80.0,
            "request": {
                "method": "POST",
                "url": "https://acme.example/api/v1/register",
                "headers": [
                    {"name": "Content-Type", "value": "application/json"},
                    {"name": "Authorization", "value": "Bearer bearer_secret_abcdef123456"},
                    {"name": "Cookie", "value": "csrf_tok=tok_upstream_987654321"},
                ],
                "postData": {"text": json.dumps({"email": "u@acme.example"})},
            },
            "response": {
                "status": 201,
                "headers": [],
                "content": {"mimeType": "application/json", "text": json.dumps({"user_id": "u_42"})},
            },
        },
    ]

    res = collector.search_network(url_keyword="/api/v1/register")
    assert res["matched_count"] == 1
    hit = res["matches"][0]
    assert hit["entry_index"] == 2
    tpl = hit["templates"]
    assert tpl["protocol_http_request_args"]["method"] == "POST"
    assert tpl["protocol_http_request_args"]["json_body"] == {"email": "u@acme.example"}
    assert "curl_cffi" in tpl["curl_cffi_python"]
    # Upstream origin tracing must link Authorization -> entry #1 JSON body and Cookie -> entry #1 Set-Cookie!
    found_locations = {item["found_in"] for item in hit["token_origins"]}
    assert "response.body" in found_locations
    assert "response.set-cookie" in found_locations
    # Out-of-bounds entry_index must return 0 matches instead of falling back to wildcard dump
    oob_res = collector.search_network(entry_index=999)
    assert oob_res["matched_count"] == 0 and oob_res["matches"] == []


# ---------------------------------------------------------------------------
# 4. Site Memory Auto-Attachment + Site-Level Proxy / Mail Risk Profiling
# ---------------------------------------------------------------------------


def test_site_memory_matching_and_site_resource_cooldown_fallback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    doc = store.create_document(
        site="chat.together.ai",
        title="Turnstile & Clerk Sign-up Notes",
        summary="Clerk uses client_uat and rotating验证码",
        body_md="Use protocol session cookies; secret sk-1234567890abcdefghijklmnop should be scrubbed.",
        confidence="high",
    )
    matched = store.find_site_memory_documents("帮我分析 https://chat.together.ai/login 的接口")
    assert len(matched) == 1
    assert matched[0]["id"] == doc["id"]

    # Verify non-destructive wire injection + event emission
    events_emitted: list[tuple[str, dict[str, Any]]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda ev, data: events_emitted.append((ev, data)),
    )
    run = ActiveRunState(
        run_id="run_mem_1",
        title="Test",
        provider_id="p1",
        messages=[
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "测试 chat.together.ai 注册"},
        ],
    )
    orig_snapshot = json.dumps(run.messages, ensure_ascii=False)
    injected = orch._inject_site_memory_wire(run, list(run.messages))
    assert json.dumps(run.messages, ensure_ascii=False) == orig_snapshot  # Non-destructive!
    assert len(injected) == len(run.messages)
    assert "<site_experience_reference>" in injected[1]["content"]
    assert "sk-1234567890abcdefghijklmnop" not in injected[1]["content"]  # Redacted!
    assert any(d.get("kind") == "site_memory" for _, d in events_emitted)

    # Site-level proxy risk profiling & non-deadlocking fallback
    store.add_proxy_entries_bulk("1.1.1.1:1080\n2.2.2.2:1080", default_protocol="socks5h")
    proxies = store.list_proxies()
    p1_id, p2_id = proxies[0]["id"], proxies[1]["id"]
    store.update_proxy_health(p1_id, status="active", last_latency_ms=20.0, last_exit_ip="1.1.1.1", last_country="US")
    store.update_proxy_health(p2_id, status="active", last_latency_ms=50.0, last_exit_ip="2.2.2.2", last_country="US")

    # Block p1_id three times on target.example -> enters site cooldown, so pick_usable_proxy prefers p2_id!
    for _ in range(3):
        store.record_site_resource_outcome("proxy", p1_id, "target.example", ok=False, reason="http_403")
    picked = store.pick_usable_proxy("round_robin", site="target.example")
    assert picked[0] is not None and picked[0]["id"] == p2_id

    # If p2_id ALSO cools down on target.example, fallback still returns a usable proxy instead of deadlocking!
    for _ in range(3):
        store.record_site_resource_outcome("proxy", p2_id, "target.example", ok=False, reason="http_429")
    fallback_picked = store.pick_usable_proxy("round_robin", site="target.example")
    assert fallback_picked[0] is not None

    stats = store.list_site_resource_stats(site="target.example", kind="proxy")
    assert len(stats) == 2
    assert all(s["cooling"] is True for s in stats)


# ---------------------------------------------------------------------------
# 5. Mobile Remote Interactive Approval + Cross-Key Encrypted Backup & Restore
# ---------------------------------------------------------------------------


def test_remote_approval_security_single_use_and_xss_safety(tmp_path: Path) -> None:
    app = create_workbench_app(data_dir=tmp_path / "app_data")
    with TestClient(app) as client:
        remote_mgr: RemoteApprovalManager = app.state.remote_approval
        orch: AgentOrchestrator = app.state.orchestrator

        # Mount a simulated waiting_for_human run with an XSS payload in reason/title
        run = ActiveRunState(
            run_id="run_mobile_1",
            title="<script>alert(1)</script>Mobile OTP",
            provider_id="p1",
            status="waiting_for_human",
        )
        run.events.append(
            {
                "kind": "waiting_for_human",
                "reason": "请输入短信验证码 <img src=x onerror=alert(2)>",
                "input_mode": "code",
                "options": [{"value": "sms", "label": "短信 <b>SMS</b>"}],
            }
        )
        run.human_event = asyncio.Event()
        orch.active_runs[run.run_id] = run

        tok = remote_mgr.mint_token(event="waiting_for_human", run_id=run.run_id)
        assert tok

        # 1. GET preview is strictly side-effect-free (safe against Telegram/Feishu link preview bots),
        #    sets strict CSP + no-referrer, and HTML-escapes untrusted strings!
        r_get1 = client.get(f"/remote-action/{tok}")
        r_get2 = client.get(f"/remote-action/{tok}")
        assert r_get1.status_code == 200 and r_get2.status_code == 200
        assert r_get1.headers.get("referrer-policy") == "no-referrer"
        assert "default-src 'none'" in (r_get1.headers.get("content-security-policy") or "")
        assert "<script>alert(1)</script>" not in r_get1.text
        assert "<img src=x" not in r_get1.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_get1.text

        # 2. POST without X-Remote-Confirm: 1 is rejected with 400 and does NOT consume the token
        r_no_hdr = client.post(f"/api/public/remote-action/{tok}", json={"action": "submit", "note": "123456"})
        assert r_no_hdr.status_code == 400

        # 3. POST with X-Remote-Confirm: 1 succeeds, resumes the run, and atomically consumes the token
        r_ok = client.post(
            f"/api/public/remote-action/{tok}",
            headers={"X-Remote-Confirm": "1"},
            json={"action": "submit", "note": "654321", "selected": ["sms"]},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        assert "set-cookie" not in {k.lower() for k in r_ok.headers.keys()}

        # 4. Replay of the consumed token is rejected with 403
        r_replay = client.post(
            f"/api/public/remote-action/{tok}",
            headers={"X-Remote-Confirm": "1"},
            json={"action": "submit", "note": "654321"},
        )
        assert r_replay.status_code == 403

        # 5. Confused-deputy defense: a waiting_for_human token MUST NEVER approve a pending_reference (e.g. CVV),
        #    and reference_requested requires an explicit decision + matching request_id!
        tok_human_stale = remote_mgr.mint_token(event="waiting_for_human", run_id=run.run_id)
        run.status = "waiting_for_human"
        run.pending_reference = {
            "request_id": "refreq_cvv_1",
            "tool": "vault_card_cvv",
            "kind": "vault",
            "label": "Corp Visa",
            "resolved": False,
        }
        r_confused = client.post(
            f"/api/public/remote-action/{tok_human_stale}",
            headers={"X-Remote-Confirm": "1"},
            json={"action": "skip"},
        )
        assert r_confused.status_code == 400
        assert run.pending_reference["resolved"] is False

        tok_ref_bound = remote_mgr.mint_token(
            event="reference_requested", run_id=run.run_id, request_id="refreq_other"
        )
        r_wrong_req = client.post(
            f"/api/public/remote-action/{tok_ref_bound}",
            headers={"X-Remote-Confirm": "1"},
            json={"decision": "approve", "scope": "once"},
        )
        assert r_wrong_req.status_code == 400


def test_encrypted_backup_cross_vault_key_roundtrip_and_tamper_defense(tmp_path: Path) -> None:
    store_src = _make_store(tmp_path, "host_a")
    store_dst = _make_store(tmp_path, "host_b")
    # Ensure host_a and host_b have completely distinct vault.key files!
    assert (tmp_path / "host_a" / "vault.key").read_bytes() != (tmp_path / "host_b" / "vault.key").read_bytes()

    store_src.upsert_provider(
        name="MultiKey Provider",
        protocol="openai_chat",
        base_url="https://llm.example.com/v1",
        model="deepseek-v4.1-flash",
        api_key="sk-alpha-111",
        api_keys=["sk-alpha-111", "sk-beta-222"],
        context_window=1_000_000,
        is_default=True,
        is_utility=True,
    )
    store_src.create_vault_entry(
        site="github.com",
        kind="account",
        label="GH Main",
        account="octocat",
        secret="gh_pass_secret_9000",
    )
    store_src.create_vault_entry(
        site="stripe.com",
        kind="bank_card",
        label="Corp Visa",
        account="JINGHONG",
        card_number="4242424242424242",
        card_expiry="09/29",
        card_cvv="731",
    )
    store_src.create_document(
        site="github.com",
        title="SAML Flow",
        summary="SAML notes",
        body_md="## SAML\nDetails here.",
    )
    src_item = store_src.create_source_script(
        site="github.com",
        title="GH Checker",
        filename="gh_check.py",
        language="python",
        description="check",
        code="print('v1')\n",
    )
    store_src.update_source_script(
        src_item["id"],
        {"code": "print('v2')\n", "schedule_enabled": True, "schedule_interval_min": 60, "schedule_params": {"tok": "sec"}},
    )
    store_src.upsert_browser_profile(
        name="GH Cookie Profile",
        site="github.com",
        storage_state={"cookies": [{"name": "user_session", "value": "sess_abc", "domain": ".github.com", "path": "/"}], "origins": []},
    )
    store_src.add_proxy_entries_bulk("user1:pass1@198.51.100.7:1080", default_protocol="socks5h")

    exported = export_encrypted_backup(store_src, password="Correct-Horse-Battery-88!")
    bundle = exported["bundle"]
    assert bundle.startswith(BACKUP_PREFIX)
    # Plaintext secrets must NEVER appear anywhere in bundle
    assert "gh_pass_secret_9000" not in bundle
    assert "sk-beta-222" not in bundle

    # Wrong password rejected before decompression
    with pytest.raises(ValueError, match="密码错误|篡改"):
        import_encrypted_backup(store_dst, bundle=bundle, password="Wrong-Password-12345!")

    # Bit-flipped ciphertext rejected by Encrypt-then-MAC
    raw_bytes = bytearray(base64.b64decode(bundle[len(BACKUP_PREFIX) :]))
    raw_bytes[40] ^= 0xFF
    tampered = BACKUP_PREFIX + base64.b64encode(bytes(raw_bytes)).decode("ascii")
    with pytest.raises(ValueError, match="密码错误|篡改"):
        import_encrypted_backup(store_dst, bundle=tampered, password="Correct-Horse-Battery-88!")

    # Valid cross-machine import into store_dst (re-encrypts under host_b's vault.key!)
    res = import_encrypted_backup(store_dst, bundle=bundle, password="Correct-Horse-Battery-88!", mode="replace")
    assert res["ok"] is True
    assert res["restored"] == {
        "providers": 1,
        "vault_entries": 2,
        "documents": 1,
        "sources": 1,
        "browser_profiles": 1,
        "proxies": 1,
    }

    # Verify all re-encrypted secrets are readable on host_b!
    dst_provs = store_dst.list_providers()
    full_dst_p = store_dst.get_provider(dst_provs[0]["id"], include_secret=True)
    assert full_dst_p is not None
    assert full_dst_p["api_keys"] == ["sk-alpha-111", "sk-beta-222"]
    assert full_dst_p["is_utility"] is True

    dst_vault = store_dst.list_vault_entries()
    gh_entry = next(v for v in dst_vault if v["site"] == "github.com")
    revealed_gh = store_dst.get_vault_entry(gh_entry["id"], reveal=True)
    assert revealed_gh is not None and revealed_gh["secret"] == "gh_pass_secret_9000"

    card_entry = next(v for v in dst_vault if v["kind"] == "bank_card")
    revealed_card = store_dst.get_vault_entry(card_entry["id"], reveal=True)
    assert revealed_card is not None and revealed_card["card_secret"]["cvv"] == "731"

    dst_bp = store_dst.list_browser_profiles()[0]
    full_dst_bp = store_dst.get_browser_profile(dst_bp["id"], include_state=True)
    assert full_dst_bp is not None
    assert full_dst_bp["storage_state"]["cookies"][0]["value"] == "sess_abc"

    dst_src_summary = store_dst.list_source_scripts()[0]
    dst_src_full = store_dst.get_source_script(dst_src_summary["id"])
    assert dst_src_full is not None
    assert dst_src_full["version"] == 2
    assert dst_src_full["schedule_params"] == {"tok": "sec"}
    assert len(store_dst.list_source_revisions(dst_src_summary["id"])) == 1


def test_backup_replace_rollback_on_sqlite_and_validation_and_switch_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P1 #1 regression: replace-mode restore must be transactional; any SQLite write failure,
    malformed item, or atomic switch failure must abort and preserve 100% of original data + secrets.
    """
    store_live = _make_store(tmp_path, "live_rollback")
    store_new = _make_store(tmp_path, "incoming_rollback")

    orig_prov = store_live.upsert_provider(
        name="Original Provider",
        protocol="openai_chat",
        base_url="https://orig.example.com/v1",
        model="gpt-5.4",
        api_key="sk-orig-protected-key-111",
        is_default=True,
    )
    orig_vault = store_live.create_vault_entry(
        site="orig.example",
        kind="account",
        label="Orig Account",
        account="admin@orig.example",
        secret="orig_vault_secret_keep_safe",
    )
    orig_doc = store_live.create_document(
        site="orig.example",
        title="Original Architecture",
        summary="Must survive failed restore",
        body_md="## Critical Original Document\nNever lose this on failed replace.",
    )
    orig_src = store_live.create_source_script(
        site="orig.example",
        title="Original Script",
        filename="orig_worker.py",
        language="python",
        code="print('original worker')\n",
    )
    orig_bp = store_live.upsert_browser_profile(
        name="Orig Profile",
        site="orig.example",
        storage_state={"cookies": [{"name": "sid", "value": "orig_cookie", "domain": ".orig.example", "path": "/"}], "origins": []},
    )
    store_live.add_proxy_entries_bulk("u_orig:p_orig@198.51.100.10:1080", default_protocol="socks5h")

    # Build a distinct incoming backup bundle
    store_new.upsert_provider(
        name="Replacement Provider",
        protocol="openai_chat",
        base_url="https://new.example.com/v1",
        model="claude-opus-4-6",
        api_key="sk-new-incoming-999",
        is_default=True,
    )
    store_new.create_document(
        site="new.example",
        title="Incoming Doc",
        summary="Incoming summary",
        body_md="## Incoming\nBody text.",
    )
    exported = export_encrypted_backup(store_new, password="Strong-Backup-Pass-2026!")

    # 1. Simulate SQLite write failure during replace-mode document insertion via SQLite trigger
    conn = sqlite3.connect(str(store_live.db_path))
    try:
        conn.execute(
            """
            CREATE TRIGGER abort_doc_insert
            BEFORE INSERT ON research_documents
            BEGIN
                SELECT RAISE(ABORT, 'simulated disk I/O write failure');
            END;
            """
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(BackupRestoreError, match="写入失败|simulated disk I/O"):
        import_encrypted_backup(
            store_live,
            bundle=exported["bundle"],
            password="Strong-Backup-Pass-2026!",
            mode="replace",
        )

    # Remove simulated trigger and verify 100% of original data + secrets.json survived!
    conn = sqlite3.connect(str(store_live.db_path))
    try:
        conn.execute("DROP TRIGGER abort_doc_insert;")
        conn.commit()
    finally:
        conn.close()

    assert store_live.get_document(orig_doc["id"]) is not None
    assert "Never lose this" in (store_live.get_document(orig_doc["id"]) or {})["body_md"]
    rev_v = store_live.get_vault_entry(orig_vault["id"], reveal=True)
    assert rev_v is not None and rev_v["secret"] == "orig_vault_secret_keep_safe"
    rev_p = store_live.get_provider(orig_prov["id"], include_secret=True)
    assert rev_p is not None and rev_p["api_keys"] == ["sk-orig-protected-key-111"]
    assert store_live.get_source_script(orig_src["id"]) is not None
    assert store_live.get_browser_profile(orig_bp["id"], include_state=True) is not None
    assert len(store_live.list_proxies()) == 1
    snap_files = list((store_live.data_dir / "backup_snapshots").glob("pre_restore_*.db"))
    assert len(snap_files) >= 1

    # 2. Malformed second document in backup bundle aborts replace-mode without wiping live data
    bad_payload = unseal_backup_payload(exported["bundle"], "Strong-Backup-Pass-2026!")
    bad_payload["documents"].append({"id": "doc_bad_2", "site": "", "title": "Broken Site Doc", "body_md": "x"})
    bad_bundle = seal_backup_payload(bad_payload, "Strong-Backup-Pass-2026!")
    with pytest.raises(ValueError, match="站点无效"):
        import_encrypted_backup(store_live, bundle=bad_bundle, password="Strong-Backup-Pass-2026!", mode="replace")
    assert store_live.get_document(orig_doc["id"]) is not None
    assert len(store_live.list_documents()) == 1

    # 3. Simulated failure during final secrets.json atomic switch rolls back BOTH DB and secrets.json
    real_replace = os.replace

    def _fail_secrets_switch(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if ".secrets.restore_" in str(src):
            raise OSError("simulated secrets.json rename failure")
        real_replace(src, dst)

    monkeypatch.setattr(backup_manager.os, "replace", _fail_secrets_switch)
    with pytest.raises(BackupRestoreError, match="回滚至恢复前快照"):
        import_encrypted_backup(
            store_live,
            bundle=exported["bundle"],
            password="Strong-Backup-Pass-2026!",
            mode="replace",
        )
    monkeypatch.setattr(backup_manager.os, "replace", real_replace)
    assert store_live.get_document(orig_doc["id"]) is not None
    rev_p_after = store_live.get_provider(orig_prov["id"], include_secret=True)
    assert rev_p_after is not None and rev_p_after["api_keys"] == ["sk-orig-protected-key-111"]


def test_backup_merge_preserves_same_title_divergent_items_and_reports_conflicts(tmp_path: Path) -> None:
    """P1 #2 regression: merge mode must deduplicate by original ID + content hash,
    preserving distinct documents/sources/vault entries even when site & title match,
    and returning structured conflict details without leaking secrets.
    """
    store_src = _make_store(tmp_path, "merge_src")
    store_empty = _make_store(tmp_path, "merge_empty")

    d1 = store_src.create_document(
        site="acme.example",
        title="Auth Protocol",
        summary="Flow v1",
        body_md="## Variant A\nUses OAuth PKCE.",
    )
    d2 = store_src.create_document(
        site="acme.example",
        title="Auth Protocol",
        summary="Flow v1",
        body_md="## Variant B\nUses WebAuthn passkeys.",
    )
    s1 = store_src.create_source_script(
        site="acme.example",
        title="Register Runner",
        filename="register.py",
        language="python",
        code="print('runner variant 1')\n",
    )
    s2 = store_src.create_source_script(
        site="acme.example",
        title="Register Runner",
        filename="register.py",
        language="python",
        code="print('runner variant 2')\n",
    )
    v1 = store_src.create_vault_entry(
        site="acme.example",
        kind="api_key",
        label="Prod Key",
        account="svc",
        secret="SECRET_KEY_VARIANT_ONE_111",
    )
    v2 = store_src.create_vault_entry(
        site="acme.example",
        kind="api_key",
        label="Prod Key",
        account="svc",
        secret="SECRET_KEY_VARIANT_TWO_222",
    )

    exported = export_encrypted_backup(store_src, password="Merge-Test-Password-99!")
    res1 = import_encrypted_backup(
        store_empty,
        bundle=exported["bundle"],
        password="Merge-Test-Password-99!",
        mode="merge",
    )
    assert res1["ok"] is True
    assert res1["restored"]["documents"] == 2
    assert res1["restored"]["sources"] == 2
    assert res1["restored"]["vault_entries"] == 2
    assert store_empty.get_document(d1["id"]) is not None
    assert store_empty.get_document(d2["id"]) is not None
    assert store_empty.get_source_script(s1["id"]) is not None
    assert store_empty.get_source_script(s2["id"]) is not None
    assert store_empty.get_vault_entry(v1["id"]) is not None
    assert store_empty.get_vault_entry(v2["id"]) is not None

    # Structured conflicts returned, and secrets NEVER appear in conflict metadata
    conflict_kinds = {c["kind"] for c in res1["conflicts"]}
    assert {"document", "source", "vault_entry"}.issubset(conflict_kinds)
    conflicts_dump = json.dumps(res1["conflicts"], ensure_ascii=False)
    assert "SECRET_KEY_VARIANT" not in conflicts_dump

    # Re-importing the exact same bundle in merge mode is idempotent (0 duplicates added)
    res2 = import_encrypted_backup(
        store_empty,
        bundle=exported["bundle"],
        password="Merge-Test-Password-99!",
        mode="merge",
    )
    assert res2["restored"] == {
        "providers": 0,
        "vault_entries": 0,
        "documents": 0,
        "sources": 0,
        "browser_profiles": 0,
        "proxies": 0,
    }
    assert res2["skipped"]["documents"] == 2
    assert res2["skipped"]["sources"] == 2
    assert res2["skipped"]["vault_entries"] == 2

    # ID collision with locally diverged content preserves local record at original ID
    # and inserts incoming record under a new mapped ID (remapping its revisions too!)
    store_empty.update_document(d1["id"], {"body_md": "## Locally Edited Variant\nCustom local notes."})
    store_src.update_source_script(s1["id"], {"code": "print('runner variant 1 - remote v2')\n"})
    exported_v2 = export_encrypted_backup(store_src, password="Merge-Test-Password-99!")
    res3 = import_encrypted_backup(
        store_empty,
        bundle=exported_v2["bundle"],
        password="Merge-Test-Password-99!",
        mode="merge",
    )
    assert res3["restored"]["documents"] == 1
    assert res3["restored"]["sources"] == 1
    new_d1_id = res3["id_map"]["documents"][d1["id"]]
    new_s1_id = res3["id_map"]["sources"][s1["id"]]
    assert new_d1_id != d1["id"]
    assert new_s1_id != s1["id"]
    assert "Locally Edited Variant" in (store_empty.get_document(d1["id"]) or {})["body_md"]
    assert "Variant A" in (store_empty.get_document(new_d1_id) or {})["body_md"]
    assert "print('runner variant 1')" in (store_empty.get_source_script(s1["id"]) or {})["code"]
    assert "remote v2" in (store_empty.get_source_script(new_s1_id) or {})["code"]
    remapped_revs = store_empty.list_source_revisions(new_s1_id)
    assert len(remapped_revs) == 1 and remapped_revs[0]["source_id"] == new_s1_id

    # Re-importing the diverged bundle a second time MUST be 100% idempotent (0 duplicate proliferation!)
    res4 = import_encrypted_backup(
        store_empty,
        bundle=exported_v2["bundle"],
        password="Merge-Test-Password-99!",
        mode="merge",
    )
    assert res4["restored"] == {
        "providers": 0,
        "vault_entries": 0,
        "documents": 0,
        "sources": 0,
        "browser_profiles": 0,
        "proxies": 0,
    }
    assert res4["id_map"]["documents"][d1["id"]] == new_d1_id
    assert res4["id_map"]["sources"][s1["id"]] == new_s1_id


def test_backup_preserves_original_ids_and_synchronizes_historical_references(tmp_path: Path) -> None:
    """P1 #3 regression: replace mode preserves 100% of original IDs so historical chat references,
    proposals, and source executions stay valid; merge mode remaps dangling references via id_map.
    """
    store = _make_store(tmp_path, "ref_integrity")
    prov = store.upsert_provider(
        name="Ref Provider",
        protocol="openai_chat",
        base_url="https://llm.ref.example/v1",
        model="gpt-5.4",
        api_key="sk-ref-key-123",
        is_default=True,
    )
    doc = store.create_document(
        site="portal.example",
        title="Portal Spec",
        summary="API spec",
        body_md="## Endpoints\nPOST /v1/token",
    )
    vault = store.create_vault_entry(
        site="portal.example",
        kind="account",
        label="Portal Admin",
        account="root@portal.example",
        secret="portal_secret_8888",
    )
    src = store.create_source_script(
        site="portal.example",
        title="Portal Client",
        filename="portal_client.py",
        language="python",
        code="print('portal v1')\n",
    )
    store.create_source_execution(
        exec_id="exec_hist_1",
        source_id=src["id"],
        source_title=src["title"],
        filename=src["filename"],
        params={},
        extra_args=[],
        use_proxy=False,
        proxy_region="any",
        use_mail=False,
        mail_provider="any",
        mail_domain="",
    )

    # Record historical chat run referencing doc["id"], vault["id"], and prov["id"]
    run_id = "run_hist_ref_check"
    messages = [
        {
            "role": "user",
            "content": f"Use {{{{vault:{vault['id']}}}}}",
            "references": [
                {"id": doc["id"], "kind": "document", "label": doc["title"], "site": doc["site"]},
                {"id": vault["id"], "kind": "vault", "label": vault["label"], "site": vault["site"]},
            ],
        }
    ]
    events = [
        {
            "kind": "user_message",
            "references": [
                {"id": doc["id"], "kind": "document"},
                {"id": vault["id"], "kind": "vault"},
            ],
        }
    ]
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, messages_json, events_json)
            VALUES (?, 'Historical Task', ?, 'completed', ?, ?, ?, ?)
            """,
            (run_id, prov["id"], time.time(), time.time(), json.dumps(messages), json.dumps(events)),
        )

    exported = export_encrypted_backup(store, password="Ref-Integrity-Pass-77!")

    # Add temporary noise and run replace-mode restore
    store.create_document(site="noise.example", title="Noise", summary="tmp", body_md="noise")
    rep_res = import_encrypted_backup(
        store,
        bundle=exported["bundle"],
        password="Ref-Integrity-Pass-77!",
        mode="replace",
    )
    assert rep_res["ok"] is True
    # Original IDs MUST resolve 100% after replace restore!
    assert store.get_document(doc["id"]) is not None
    assert store.get_vault_entry(vault["id"], reveal=True)["secret"] == "portal_secret_8888"
    assert store.get_source_script(src["id"]) is not None
    assert store.get_provider(prov["id"]) is not None
    assert len(store.list_source_executions(src["id"])) == 1

    # Now verify merge-mode reference synchronization when target DB deduplicates old IDs -> existing local IDs
    store_target = _make_store(tmp_path, "ref_merge_target")
    local_doc = store_target.create_document(
        site="portal.example",
        title="Portal Spec",
        summary="API spec",
        body_md="## Endpoints\nPOST /v1/token",
    )
    local_vault = store_target.create_vault_entry(
        site="portal.example",
        kind="account",
        label="Portal Admin",
        account="root@portal.example",
        secret="portal_secret_8888",
    )
    local_src = store_target.create_source_script(
        site="portal.example",
        title="Portal Client",
        filename="portal_client.py",
        language="python",
        code="print('portal v1')\n",
    )
    assert local_doc["id"] != doc["id"] and local_vault["id"] != vault["id"] and local_src["id"] != src["id"]

    pending_prop = store_target.create_proposal(
        kind="source_code",
        title="Portal Client v2",
        site="portal.example",
        summary="Upgrade",
        payload={
            "source_id": src["id"],  # Dangling old ID before merge
            "title": "Portal Client",
            "filename": "portal_client.py",
            "language": "python",
            "code": "print('portal v2')\n",
        },
    )
    store_target.create_source_execution(
        exec_id="exec_dangling_1",
        source_id=src["id"],
        source_title="Portal Client",
        filename="portal_client.py",
        params={},
        extra_args=[],
        use_proxy=False,
        proxy_region="any",
        use_mail=False,
        mail_provider="any",
        mail_domain="",
    )
    with store_target._lock, store_target._connect() as conn:
        conn.execute(
            """
            INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, messages_json, events_json)
            VALUES (?, 'Imported Run', ?, 'completed', ?, ?, ?, ?)
            """,
            (run_id, prov["id"], time.time(), time.time(), json.dumps(messages), json.dumps(events)),
        )

    merge_res = import_encrypted_backup(
        store_target,
        bundle=exported["bundle"],
        password="Ref-Integrity-Pass-77!",
        mode="merge",
    )
    assert merge_res["id_map"]["documents"][doc["id"]] == local_doc["id"]
    assert merge_res["id_map"]["vault_entries"][vault["id"]] == local_vault["id"]
    assert merge_res["id_map"]["sources"][src["id"]] == local_src["id"]
    assert merge_res["updated_references"] >= 3

    # Verify agent_runs, pending proposal (including recalculated content_hash!), and source_executions now resolve!
    with store_target._lock, store_target._connect() as conn:
        run_row = conn.execute("SELECT messages_json, events_json FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
    updated_msgs = json.loads(run_row["messages_json"])
    assert updated_msgs[0]["content"] == f"Use {{{{vault:{local_vault['id']}}}}}"
    assert updated_msgs[0]["references"][0]["id"] == local_doc["id"]
    assert updated_msgs[0]["references"][1]["id"] == local_vault["id"]
    assert len(store_target.list_source_executions(local_src["id"])) == 1
    refreshed_prop = store_target.get_proposal(pending_prop["id"])
    assert refreshed_prop is not None and refreshed_prop["payload"]["source_id"] == local_src["id"]
    # Approving the remapped pending proposal succeeds with its updated content_hash and upgrades local_src in-place!
    store_target.approve_proposal(refreshed_prop["id"], expected_hash=refreshed_prop["content_hash"])
    assert (store_target.get_source_script(local_src["id"]) or {})["version"] == 2


def test_backup_export_import_size_limits_parity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """P2 regression: export sealing must enforce the exact same decompressed & encoded size caps as import."""
    sample_payload = {
        "schema": "jinghong_backup_v1",
        "exported_at": time.time(),
        "providers": [],
        "vault_entries": [],
        "documents": [{"id": "doc_big", "site": "a.example", "title": "Big", "body_md": "X" * 4096}],
        "sources": [],
        "browser_profiles": [],
        "proxies": [],
        "settings": {},
    }

    monkeypatch.setattr(backup_manager, "MAX_DECOMPRESSED_BYTES", 1024)
    with pytest.raises(ValueError, match="64MB 安全上限"):
        seal_backup_payload(sample_payload, "Valid-Password-1234!")

    monkeypatch.setattr(backup_manager, "MAX_DECOMPRESSED_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(backup_manager, "MAX_BUNDLE_BYTES", 120)
    with pytest.raises(ValueError, match="32MB 安全上限"):
        seal_backup_payload(sample_payload, "Valid-Password-1234!")


def test_backup_audit_edge_cases_passwordless_totp_card_handles_and_active_run_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Covers Round-1 audit edge cases:
    - Passwordless/SSO vault entries (secret='') roundtrip cleanly.
    - Equivalent TOTP seeds (spaced lowercase vs otpauth:// URI) deduplicate on merge.
    - Bank-card sub-handles ({{vault:<id>.card_number}} / .cvv) & tool JSON outputs remap cleanly
      without ever corrupting non-ID strings like role='user' or kind='document'.
    - Malformed scalar types raise ValueError (HTTP 400), and active runs block /api/system/backup/import (HTTP 409).
    """
    store_a = _make_store(tmp_path, "edge_a")
    store_b = _make_store(tmp_path, "edge_b")

    sso_v = store_a.create_vault_entry(
        site="sso.example",
        kind="account",
        label="SSO Passkey",
        account="passkey@sso.example",
        secret="",
    )
    totp_a = store_a.create_vault_entry(
        site="sso.example",
        kind="totp",
        label="2FA",
        account="passkey@sso.example",
        secret="otpauth://totp/SSO:passkey@sso.example?secret=JBSWY3DPEHPK3PXP",
    )
    card_a = store_a.create_vault_entry(
        site="pay.example",
        kind="bank_card",
        label="Corp Card",
        account="CORP",
        card_number="4242424242424242",
        card_expiry="11/29",
        card_cvv="852",
    )
    exp_a = export_encrypted_backup(store_a, password="Edge-Case-Password-11!")

    # Pre-populate store_b with formatted lowercase TOTP seed, identical card, and a doc colliding on id="user"
    store_b.create_vault_entry(
        site="sso.example",
        kind="totp",
        label="2FA",
        account="passkey@sso.example",
        secret="jbsw y3dp-ehpk 3pxp",
    )
    card_b = store_b.create_vault_entry(
        site="pay.example",
        kind="bank_card",
        label="Corp Card",
        account="CORP",
        card_number="4242424242424242",
        card_expiry="11/29",
        card_cvv="852",
    )
    local_user_doc = store_b.create_document(
        site="sso.example",
        title="SSO Guide",
        summary="Guide",
        body_md="## Guide\nText",
    )

    # Inject a doc into payload with id="user" (same content as local_user_doc -> deduplicated user -> doc_xxx!)
    raw_p = unseal_backup_payload(exp_a["bundle"], "Edge-Case-Password-11!")
    raw_p["documents"].append(
        {
            "id": "user",
            "site": "sso.example",
            "title": "SSO Guide",
            "summary": "Guide",
            "body_md": "## Guide\nText",
            "tags": [],
            "confidence": "medium",
        }
    )
    crafted_bundle = seal_backup_payload(raw_p, "Edge-Case-Password-11!")

    msgs = [
        {
            "role": "user",
            "content": f"Card={{{{vault:{card_a['id']}.card_number}}}} CVV={{{{vault:{card_a['id']}.cvv}}}}",
            "references": [{"id": "user", "kind": "document", "label": "SSO Guide"}],
        },
        {
            "role": "tool",
            "content": json.dumps({"ok": True, "entry_id": card_a["id"], "role": "user"}),
        },
    ]
    with store_b._lock, store_b._connect() as conn:
        conn.execute(
            """
            INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, messages_json, events_json)
            VALUES ('run_edge_1', 'Edge', '', 'completed', ?, ?, ?, '[]')
            """,
            (time.time(), time.time(), json.dumps(msgs)),
        )

    res_m = import_encrypted_backup(store_b, bundle=crafted_bundle, password="Edge-Case-Password-11!", mode="merge")
    assert res_m["restored"]["vault_entries"] == 1  # Only passwordless sso_v added; totp_a & card_a deduplicated!
    assert res_m["skipped"]["vault_entries"] == 2
    assert store_b.get_vault_entry(sso_v["id"], reveal=True)["secret"] == ""
    assert res_m["id_map"]["vault_entries"][totp_a["id"]] != totp_a["id"]

    with store_b._lock, store_b._connect() as conn:
        remapped_msgs = json.loads(
            conn.execute("SELECT messages_json FROM agent_runs WHERE id = 'run_edge_1'").fetchone()[0]
        )
    # role='user' MUST NOT be corrupted even though documents id_map mapped 'user' -> local_user_doc['id']!
    assert remapped_msgs[0]["role"] == "user"
    assert remapped_msgs[0]["references"][0]["id"] == local_user_doc["id"]
    assert remapped_msgs[0]["references"][0]["kind"] == "document"
    assert f"{{{{vault:{card_b['id']}.card_number}}}}" in remapped_msgs[0]["content"]
    assert f"{{{{vault:{card_b['id']}.cvv}}}}" in remapped_msgs[0]["content"]
    tool_out = json.loads(remapped_msgs[1]["content"])
    assert tool_out["entry_id"] == card_b["id"]
    assert tool_out["role"] == "user"

    # Malformed non-scalar field raises ValueError (400), not 500
    bad_scalar = copy.deepcopy(raw_p)
    bad_scalar["providers"] = [{"name": "P", "base_url": "https://x.example/v1", "model": "m", "max_tokens": []}]
    bad_scalar_bundle = seal_backup_payload(bad_scalar, "Edge-Case-Password-11!")
    with pytest.raises(ValueError, match="类型无效"):
        import_encrypted_backup(store_b, bundle=bad_scalar_bundle, password="Edge-Case-Password-11!", mode="merge")

    # HTTP 409 guard when an active agent run is executing during /api/system/backup/import
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "app_guard")
    with TestClient(app) as client:
        orch: AgentOrchestrator = app.state.orchestrator
        orch.active_runs["run_busy"] = ActiveRunState(
            run_id="run_busy",
            title="Busy",
            provider_id="p1",
            status="running",
        )
        r_conflict = client.post(
            "/api/system/backup/import",
            json={"bundle": exp_a["bundle"], "password": "Edge-Case-Password-11!", "mode": "merge"},
        )
        assert r_conflict.status_code == 409
        orch.active_runs["run_busy"].status = "completed"
        r_ok = client.post(
            "/api/system/backup/import",
            json={"bundle": exp_a["bundle"], "password": "Edge-Case-Password-11!", "mode": "merge"},
        )
        assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
        assert "run_busy" not in orch.active_runs

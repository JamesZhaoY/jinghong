"""End-to-end automated tests for the 9 workbench capability upgrades and the
128K model context window resolution / calibration / utility-routing fix.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.backup_manager import (
    BACKUP_PREFIX,
    export_encrypted_backup,
    import_encrypted_backup,
)
from host.budget import calibrate_observed_context_window, resolve_context_window
from host.llm_gateway import UnifiedLLMGateway, _model_context_window
from host.remote_approval import RemoteApprovalManager
from host.source_params import inspect_source_parameters
from host.source_runner import ActiveSourceExecution, SourceExecutionRunner
from host.state_db import HostStateStore


def _import_camoufox_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for mod_name, attrs in (
        ("camoufox", {}),
        ("camoufox.async_api", {"AsyncCamoufox": object}),
        ("camoufox.browser_pin", {"load_pin": lambda: None}),
        ("camoufox.pkgman", {"camoufox_path": lambda: ""}),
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
    import sandbox.camoufox_driver as cd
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
    cd = _import_camoufox_driver(monkeypatch, tmp_path)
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

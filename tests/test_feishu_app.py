"""Unit and integration tests for Feishu/Lark Self-Built App cards & callbacks."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host.app import create_workbench_app  # noqa: E402
from host.feishu_app import (  # noqa: E402
    FRAME_TYPE_CONTROL,
    FRAME_TYPE_DATA,
    HEADER_BIZ_RT,
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TYPE,
    MSG_TYPE_EVENT,
    MSG_TYPE_PING,
    FeishuAppClient,
    FeishuCallbackService,
    FeishuLongConnectionManager,
    Pbbp2Frame,
    build_notification_card,
    decode_frame,
    decrypt_feishu_event,
    encode_frame,
    feishu_api_base,
    normalize_feishu_allowed_open_ids,
    normalize_feishu_callback_mode,
    normalize_feishu_domain,
    normalize_feishu_mode,
    normalize_feishu_receive_id_type,
    validate_feishu_app_id,
    validate_feishu_receive_id,
    verify_feishu_callback_signature,
)
from host.notifications import NotificationDispatcher, NotificationError  # noqa: E402
from host.remote_approval import RemoteApprovalManager  # noqa: E402
from host.state_db import HostStateStore  # noqa: E402


class _FakeRun:
    def __init__(self, run_id: str, title: str = "测试任务") -> None:
        self.run_id = run_id
        self.title = title
        self.status = "waiting_for_human"
        self.pending_reference: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.seen_vault_secrets: dict[str, str] = {}
        self.vault_handles: dict[str, Any] = {}


class _FakeOrchestrator:
    def __init__(self, run: _FakeRun) -> None:
        self.active_runs = {run.run_id: run}
        self.ref_calls: list[dict[str, Any]] = []
        self.human_calls: list[dict[str, Any]] = []

    def resolve_reference_approval(
        self, run_id: str, decision: str, scope: str = "once", *, request_id: str = ""
    ) -> dict[str, Any]:
        run = self.active_runs[run_id]
        is_cvv = run.pending_reference.get("tool") == "vault_card_cvv"
        is_wd = run.pending_reference.get("kind") == "watchdog" or str(run.pending_reference.get("tool") or "").startswith("watchdog")
        eff_scope = "once" if (is_cvv or is_wd) else scope
        self.ref_calls.append({"run_id": run_id, "decision": decision, "scope": eff_scope, "request_id": request_id})
        run.pending_reference["resolved"] = True
        run.status = "running"
        return {"ok": True, "decision": decision, "scope": eff_scope}

    def resume_from_human(
        self,
        run_id: str,
        note: str = "",
        *,
        action: str = "submit",
        selected: list[str] | None = None,
        custom_text: str = "",
    ) -> dict[str, Any]:
        self.human_calls.append(
            {"run_id": run_id, "note": note, "action": action, "selected": selected or [], "custom_text": custom_text}
        )
        run = self.active_runs[run_id]
        run.status = "running"
        return {"run_id": run_id, "status": "running"}


class _FakeStore:
    def __init__(self) -> None:
        self.audits: list[tuple[str, str, dict[str, Any]]] = []

    def log_audit(self, category: str, action: str, detail: dict[str, Any]) -> None:
        self.audits.append((category, action, detail))


def _v2_card_event(
    *,
    app_id: str,
    open_id: str,
    value: dict[str, Any],
    token: str = "vtok_secret",
    form_value: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": "evt_1",
            "token": token,
            "event_type": "card.action.trigger",
            "app_id": app_id,
        },
        "event": {
            "operator": {"open_id": open_id},
            "token": "c-card-token",
            "action": {
                "tag": "button",
                "value": value,
                "form_value": form_value or {},
            },
        },
    }


def _sign_body(raw_body: bytes, timestamp: str, nonce: str, encrypt_key: str) -> str:
    return hashlib.sha256((timestamp + nonce + encrypt_key).encode("utf-8") + raw_body).hexdigest()


# ---------------------------------------------------------------------------
# Normalizers, validators, AES-256-CBC, Signature, pbbp2 codec
# ---------------------------------------------------------------------------


def test_validators_and_domain_mapping() -> None:
    assert normalize_feishu_mode("") == "webhook"
    assert normalize_feishu_mode("APP") == "app"
    assert normalize_feishu_domain("lark") == "lark"
    assert feishu_api_base("lark") == "https://open.larksuite.com"
    assert feishu_api_base("feishu") == "https://open.feishu.cn"
    assert normalize_feishu_callback_mode("") == "long_connection"
    assert normalize_feishu_receive_id_type("chat_id") == "chat_id"
    assert validate_feishu_app_id("cli_a1b2c3d4") == "cli_a1b2c3d4"
    assert validate_feishu_receive_id("oc_123456", "chat_id") == "oc_123456"
    assert validate_feishu_receive_id("ops@example.com", "email") == "ops@example.com"
    assert normalize_feishu_allowed_open_ids("ou_aaa, ou_bbb; ou_aaa\nou_ccc") == ["ou_aaa", "ou_bbb", "ou_ccc"]

    with pytest.raises(NotificationError):
        normalize_feishu_domain("evil.example")
    with pytest.raises(NotificationError):
        validate_feishu_app_id("bad id!")
    with pytest.raises(NotificationError):
        validate_feishu_receive_id("not-an-email", "email")
    with pytest.raises(NotificationError):
        normalize_feishu_allowed_open_ids(["bad open id"])


def test_aes256_cbc_decrypt_and_signature_verification() -> None:
    encrypt_key = "test-feishu-encrypt-key-2026"
    plaintext = json.dumps({"challenge": "abc123", "token": "vtok_xyz", "type": "url_verification"}).encode("utf-8")

    openssl_bin = shutil.which("openssl")
    if openssl_bin:
        key_hex = hashlib.sha256(encrypt_key.encode("utf-8")).hexdigest()
        iv_bytes = bytes(range(16))
        iv_hex = iv_bytes.hex()
        proc = subprocess.run(
            [openssl_bin, "enc", "-aes-256-cbc", "-K", key_hex, "-iv", iv_hex, "-nosalt"],
            input=plaintext,
            capture_output=True,
            check=True,
        )
        enc_b64 = base64.b64encode(iv_bytes + proc.stdout).decode("ascii")
        assert decrypt_feishu_event(enc_b64, encrypt_key) == plaintext
        with pytest.raises(ValueError):
            decrypt_feishu_event(enc_b64, "wrong-key")

    with pytest.raises(ValueError):
        decrypt_feishu_event("not-base64!!!", encrypt_key)
    with pytest.raises(ValueError):
        decrypt_feishu_event(base64.b64encode(b"short").decode("ascii"), encrypt_key)

    raw = b'{"encrypt":"xyz"}'
    sig = _sign_body(raw, "1700000000", "nonce1", encrypt_key)
    assert verify_feishu_callback_signature(
        raw_body=raw, timestamp="1700000000", nonce="nonce1", signature=sig, encrypt_key=encrypt_key
    )
    assert not verify_feishu_callback_signature(
        raw_body=raw, timestamp="1700000000", nonce="nonce1", signature=sig, encrypt_key="wrong"
    )


def test_pbbp2_frame_roundtrip_and_bounds() -> None:
    orig = Pbbp2Frame(
        seq_id=42,
        log_id=9876543210,
        service=123456,
        method=FRAME_TYPE_DATA,
        headers=[
            (HEADER_TYPE, MSG_TYPE_EVENT),
            (HEADER_MESSAGE_ID, "msg_1"),
            (HEADER_SUM, "1"),
            (HEADER_SEQ, "0"),
        ],
        payload_encoding="utf8",
        payload_type="json",
        payload=b'{"schema":"2.0","ok":true}',
        log_id_new="log_new_abc",
    )
    encoded = encode_frame(orig)
    decoded = decode_frame(encoded)
    assert decoded.seq_id == 42
    assert decoded.log_id == 9876543210
    assert decoded.service == 123456
    assert decoded.method == FRAME_TYPE_DATA
    assert decoded.header_value(HEADER_TYPE) == MSG_TYPE_EVENT
    assert decoded.header_value(HEADER_MESSAGE_ID) == "msg_1"
    assert decoded.payload_encoding == "utf8"
    assert decoded.payload_type == "json"
    assert decoded.payload == b'{"schema":"2.0","ok":true}'
    assert decoded.log_id_new == "log_new_abc"

    ping = Pbbp2Frame(service=99, method=FRAME_TYPE_CONTROL, headers=[(HEADER_TYPE, MSG_TYPE_PING)])
    ping_dec = decode_frame(encode_frame(ping))
    assert ping_dec.method == FRAME_TYPE_CONTROL
    assert ping_dec.header_value(HEADER_TYPE) == MSG_TYPE_PING

    with pytest.raises(ValueError):
        decode_frame(encoded[:5])
    with pytest.raises(ValueError):
        decode_frame(b"x" * (2 * 1024 * 1024 + 1))


# ---------------------------------------------------------------------------
# Card 2.0 builders & OpenAPI client
# ---------------------------------------------------------------------------


def test_build_notification_card_scopes_and_form_layout() -> None:
    vault_card = build_notification_card(
        event="reference_requested",
        title="登录测试",
        summary="申请引用保险库密钥",
        run_id="run_1",
        card_ctx={
            "token": "tok_vault",
            "mode": "reference",
            "request_id": "req_1",
            "ref_kind": "vault",
            "is_cvv": False,
            "is_watchdog": False,
            "allow_session_scope": True,
            "target_label": "GitHub 主账号",
            "site": "github.com",
        },
    )
    assert vault_card["schema"] == "2.0"
    raw_vault = json.dumps(vault_card, ensure_ascii=False)
    assert "仅本次允许（推荐）" in raw_vault
    assert "本会话内允许" in raw_vault
    assert "拒绝访问" in raw_vault

    for special in ({"is_cvv": True, "is_watchdog": False, "ref_kind": "vault"}, {"is_cvv": False, "is_watchdog": True, "ref_kind": "watchdog"}):
        c = build_notification_card(
            event="reference_requested",
            title="敏感确认",
            summary="",
            run_id="run_1",
            card_ctx={"token": "tok_sp", "mode": "reference", "request_id": "req_sp", "allow_session_scope": True, **special},
        )
        assert "本会话内允许" not in json.dumps(c, ensure_ascii=False)

    hitl_card = build_notification_card(
        event="waiting_for_human",
        title="需要验证码",
        summary="请输入 6 位验证码",
        run_id="run_2",
        card_ctx={
            "token": "tok_hitl",
            "mode": "human_wait",
            "message": "请输入验证码",
            "options": [{"value": "sms", "label": "短信验证"}],
        },
    )
    body_tags = [el["tag"] for el in hitl_card["body"]["elements"]]
    assert "form" in body_tags
    # Skip / cancel buttons sit in a column_set outside the form for universal client compatibility.
    form_el = next(el for el in hitl_card["body"]["elements"] if el["tag"] == "form")
    form_names = [el.get("name") for el in form_el["elements"]]
    assert "human_input" in form_names
    assert "jh_submit_btn" in form_names
    assert "jh_skip_btn" not in form_names
    assert "jh_cancel_btn" not in form_names
    assert "跳过此步" in json.dumps(hitl_card, ensure_ascii=False)


async def test_feishu_app_client_caches_token_and_invalidates_on_expiry() -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    token_seq = iter(["tat_first", "tat_second"])
    msg_attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal msg_attempt
        body = json.loads(request.content.decode("utf-8"))
        calls.append((str(request.url), request.headers.get("Authorization", ""), body))
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": next(token_seq), "expire": 7200})
        if request.url.path == "/open-apis/im/v1/messages":
            msg_attempt += 1
            if msg_attempt == 2:
                return httpx.Response(200, json={"code": 99991663, "msg": "token expired"})
            return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_123"}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = FeishuAppClient(client=http)
        card = build_notification_card(event="test", title="测试", summary="正文")
        r1 = await client.send_card(
            domain="lark", app_id="cli_1234", app_secret="sec_secret", receive_id_type="chat_id", receive_id="oc_1", card=card
        )
        assert r1["ok"] is True and r1["mode"] == "app"
        # Second send reuses cached token but hits 99991663 -> invalidates cache
        with pytest.raises(NotificationError) as exc_info:
            await client.send_card(
                domain="lark", app_id="cli_1234", app_secret="sec_secret", receive_id_type="chat_id", receive_id="oc_1", card=card
            )
        assert "sec_secret" not in str(exc_info.value)
        assert "tat_first" not in str(exc_info.value)
        # Third send fetches fresh token
        r3 = await client.send_card(
            domain="lark", app_id="cli_1234", app_secret="sec_secret", receive_id_type="chat_id", receive_id="oc_1", card=card
        )
        assert r3["ok"] is True

    auth_calls = [c for c in calls if "/tenant_access_token/" in c[0]]
    assert len(auth_calls) == 2
    assert calls[1][0] == "https://open.larksuite.com/open-apis/im/v1/messages?receive_id_type=chat_id"
    assert calls[1][1] == "Bearer tat_first"
    assert calls[-1][1] == "Bearer tat_second"


# ---------------------------------------------------------------------------
# Callback service (HTTP webhook & WS) + single-use + operator auth
# ---------------------------------------------------------------------------


async def test_callback_service_reference_single_use_operator_guard_and_hitl() -> None:
    run = _FakeRun("run_cb")
    run.pending_reference = {
        "request_id": "req_cb_1",
        "tool": "vault_get",
        "target": "vault_1",
        "label": "Stripe API",
        "kind": "vault",
        "resolved": False,
        "detail": {"site": "stripe.com"},
    }
    orch = _FakeOrchestrator(run)
    store = _FakeStore()
    remote = RemoteApprovalManager(signing_key=b"k" * 32, orchestrator=orch)
    svc = FeishuCallbackService(remote_approval=remote, store=store, orchestrator=orch)

    base_cfg: dict[str, Any] = {
        "enabled": True,
        "channel": "feishu",
        "feishu_mode": "app",
        "feishu_callback_mode": "webhook",
        "feishu_app_id": "cli_testapp",
        "feishu_receive_id_type": "open_id",
        "feishu_receive_id": "ou_owner",
        "feishu_verification_token": "vtok_secret",
        "feishu_encrypt_key": "",
        "feishu_allowed_open_ids": [],
    }

    # Fail-closed when neither token nor encrypt key is configured.
    st, _ = await svc.handle_http_callback(b"{}", {}, {**base_cfg, "feishu_verification_token": ""})
    assert st == 403

    # url_verification echoes challenge only with valid token.
    uv = json.dumps({"type": "url_verification", "token": "vtok_secret", "challenge": "ch_99"}).encode("utf-8")
    st, body = await svc.handle_http_callback(uv, {}, base_cfg)
    assert st == 200 and body == {"challenge": "ch_99"}
    uv_bad = json.dumps({"type": "url_verification", "token": "wrong", "challenge": "ch_99"}).encode("utf-8")
    st, _ = await svc.handle_http_callback(uv_bad, {}, base_cfg)
    assert st == 403

    ctx = remote.build_card_context("reference_requested", run.run_id, base_cfg)
    assert ctx["token"] and ctx["allow_session_scope"] is True
    click_val = {
        "jh_token": ctx["token"],
        "jh_mode": "reference",
        "jh_decision": "approve",
        "jh_scope": "once",
        "jh_request_id": "req_cb_1",
        "jh_title": run.title,
    }

    # Wrong operator on open_id DM is denied WITHOUT consuming the token.
    wrong_ev = json.dumps(_v2_card_event(app_id="cli_testapp", open_id="ou_attacker", value=click_val)).encode("utf-8")
    st, res = await svc.handle_http_callback(wrong_ev, {}, base_cfg)
    assert st == 200 and res["toast"]["type"] == "error"
    assert orch.ref_calls == []

    # Authorized click approves once and returns updated card.
    ok_ev = json.dumps(_v2_card_event(app_id="cli_testapp", open_id="ou_owner", value=click_val)).encode("utf-8")
    st, res = await svc.handle_http_callback(ok_ev, {}, base_cfg)
    assert st == 200
    assert res["toast"]["type"] == "success"
    assert res["card"]["type"] == "raw"
    assert res["card"]["data"]["schema"] == "2.0"
    assert orch.ref_calls == [{"run_id": "run_cb", "decision": "approve", "scope": "once", "request_id": "req_cb_1"}]

    # Second click (replay) is rejected gracefully.
    st, res2 = await svc.handle_http_callback(ok_ev, {}, base_cfg)
    assert st == 200 and res2["toast"]["type"] == "warning"
    assert len(orch.ref_calls) == 1

    # Watchdog reference never permits session scope even if forged.
    run.pending_reference = {
        "request_id": "req_wd_1",
        "tool": "watchdog_confirm",
        "target": "pay",
        "label": "提交支付",
        "kind": "watchdog",
        "resolved": False,
    }
    run.status = "waiting_for_human"
    wd_ctx = remote.build_card_context("reference_requested", run.run_id, base_cfg)
    assert wd_ctx["is_watchdog"] is True and wd_ctx["allow_session_scope"] is False
    wd_ev = _v2_card_event(
        app_id="cli_testapp",
        open_id="ou_owner",
        value={
            "jh_token": wd_ctx["token"],
            "jh_mode": "reference",
            "jh_decision": "approve",
            "jh_scope": "session",
            "jh_request_id": "req_wd_1",
        },
    )
    ws_res = await svc.handle_ws_event_payload(json.dumps(wd_ev).encode("utf-8"), base_cfg)
    assert ws_res["toast"]["type"] == "success"
    assert orch.ref_calls[-1]["scope"] == "once"

    # human_wait form_value.human_input submission over WS.
    run.pending_reference = {}
    run.status = "waiting_for_human"
    run.events = [{"kind": "waiting_for_human", "event_seq": 7, "reason": "请输入短信验证码"}]
    hw_ctx = remote.build_card_context("waiting_for_human", run.run_id, base_cfg)
    hw_ev = _v2_card_event(
        app_id="cli_testapp",
        open_id="ou_owner",
        value={"jh_token": hw_ctx["token"], "jh_mode": "human_wait", "jh_action": "submit"},
        form_value={"human_input": "482910"},
    )
    hw_res = await svc.handle_ws_event_payload(json.dumps(hw_ev).encode("utf-8"), base_cfg)
    assert hw_res["toast"]["type"] == "success"
    assert orch.human_calls[-1]["note"] == "482910"
    assert orch.human_calls[-1]["action"] == "submit"


async def test_ws_manager_chunk_reassembly_and_ack() -> None:
    run = _FakeRun("run_ws")
    run.pending_reference = {}
    run.events = [{"kind": "waiting_for_human", "event_seq": 3, "reason": "确认继续"}]
    orch = _FakeOrchestrator(run)
    remote = RemoteApprovalManager(signing_key=b"z" * 32, orchestrator=orch)
    svc = FeishuCallbackService(remote_approval=remote, orchestrator=orch)
    cfg = {
        "enabled": True,
        "channel": "feishu",
        "feishu_mode": "app",
        "feishu_callback_mode": "long_connection",
        "feishu_app_id": "cli_ws",
        "feishu_receive_id_type": "open_id",
        "feishu_receive_id": "ou_ws_user",
    }
    mgr = FeishuLongConnectionManager(config_loader=lambda: cfg, callback_service=svc)

    ctx = remote.build_card_context("waiting_for_human", run.run_id, cfg)
    raw_ev = json.dumps(
        _v2_card_event(
            app_id="cli_ws",
            open_id="ou_ws_user",
            value={"jh_token": ctx["token"], "jh_mode": "human_wait", "jh_action": "skip"},
        )
    ).encode("utf-8")
    mid = len(raw_ev) // 2
    sent: list[bytes] = []

    class _FakeConn:
        async def send(self, data: bytes) -> None:
            sent.append(data)

    conn = _FakeConn()
    f0 = Pbbp2Frame(
        seq_id=10,
        method=FRAME_TYPE_DATA,
        headers=[(HEADER_TYPE, MSG_TYPE_EVENT), (HEADER_MESSAGE_ID, "m1"), (HEADER_SUM, "2"), (HEADER_SEQ, "0")],
        payload=raw_ev[:mid],
    )
    f1 = Pbbp2Frame(
        seq_id=11,
        method=FRAME_TYPE_DATA,
        headers=[(HEADER_TYPE, MSG_TYPE_EVENT), (HEADER_MESSAGE_ID, "m1"), (HEADER_SUM, "2"), (HEADER_SEQ, "1")],
        payload=raw_ev[mid:],
    )
    await mgr._handle_raw_frame(conn, encode_frame(f0))
    assert sent == []
    await mgr._handle_raw_frame(conn, encode_frame(f1))
    assert len(sent) == 1
    ack = decode_frame(sent[0])
    assert ack.header_value(HEADER_BIZ_RT) != ""
    ack_json = json.loads(ack.payload.decode("utf-8"))
    assert ack_json["code"] == 200
    inner = json.loads(base64.b64decode(ack_json["data"]).decode("utf-8"))
    assert inner["toast"]["type"] == "info"
    assert orch.human_calls[-1]["action"] == "skip"


# ---------------------------------------------------------------------------
# StateStore secret isolation + Dispatcher test isolation + FastAPI route
# ---------------------------------------------------------------------------


async def test_dispatcher_send_test_does_not_leak_saved_feishu_secret() -> None:
    seen: list[dict[str, Any]] = []

    class _FakeAppSender:
        async def send_card(self, **kwargs: Any) -> dict[str, Any]:
            seen.append(kwargs)
            return {"ok": True, "channel": "feishu", "mode": "app"}

    saved = {
        "enabled": True,
        "channel": "feishu",
        "feishu_mode": "app",
        "feishu_domain": "lark",
        "feishu_app_id": "cli_saved",
        "feishu_app_secret": "super_saved_secret",
        "feishu_receive_id_type": "open_id",
        "feishu_receive_id": "ou_saved",
    }
    disp = NotificationDispatcher(lambda: saved, feishu_app_sender=_FakeAppSender())
    await disp.send_test({"channel": "feishu", "feishu_mode": "app", "feishu_app_id": "cli_other"})
    assert seen[-1]["app_id"] == "cli_other"
    assert seen[-1]["app_secret"] == ""


def test_store_and_fastapi_public_feishu_callback_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path / "app_data")
    with TestClient(app) as client:
        store: HostStateStore = app.state.store
        saved = store.update_notification_settings(
            {
                "enabled": True,
                "channel": "feishu",
                "feishu_mode": "app",
                "feishu_domain": "lark",
                "feishu_callback_mode": "webhook",
                "feishu_app_id": "cli_e2e",
                "feishu_app_secret": "sec_e2e_never_leak",
                "feishu_receive_id_type": "chat_id",
                "feishu_receive_id": "oc_group1",
                "feishu_verification_token": "vtok_e2e",
                "feishu_allowed_open_ids": "ou_admin1",
            }
        )
        assert saved["has_feishu_app_secret"] is True
        assert saved["has_feishu_verification_token"] is True
        assert "sec_e2e_never_leak" not in json.dumps(saved)
        assert "vtok_e2e" not in json.dumps(saved)

        # GET /api/system/notifications returns feishu_ws_status without secrets.
        res_get = client.get("/api/system/notifications")
        assert res_get.status_code == 200
        gjson = res_get.json()
        assert "feishu_ws_status" in gjson
        assert "sec_e2e_never_leak" not in res_get.text

        # Changing app_id clears previously stored app_secret so it cannot be reused.
        rotated = store.update_notification_settings({"enabled": False, "feishu_app_id": "cli_new_app"})
        assert rotated["has_feishu_app_secret"] is False

        # Restore original app_id + secret for end-to-end callback verification.
        store.update_notification_settings(
            {
                "enabled": True,
                "feishu_app_id": "cli_e2e",
                "feishu_app_secret": "sec_e2e_2",
                "feishu_verification_token": "vtok_e2e",
            }
        )

        # Inject a pending reference approval into the orchestrator.
        run = _FakeRun("run_e2e")
        run.pending_reference = {
            "request_id": "req_e2e",
            "tool": "vault_get",
            "target": "v1",
            "label": "OpenAI Key",
            "kind": "vault",
            "resolved": False,
        }
        orig_orch = app.state.orchestrator
        called: list[tuple[str, str, str]] = []
        orig_orch.active_runs[run.run_id] = run

        def _fake_resolve(rid: str, decision: str, scope: str = "once", *, request_id: str = "") -> dict[str, Any]:
            called.append((rid, decision, scope))
            run.pending_reference["resolved"] = True
            return {"ok": True}

        monkeypatch.setattr(orig_orch, "resolve_reference_approval", _fake_resolve)
        remote_mgr: RemoteApprovalManager = app.state.remote_approval
        ctx = remote_mgr.build_card_context("reference_requested", run.run_id)
        ev = _v2_card_event(
            app_id="cli_e2e",
            open_id="ou_admin1",
            token="vtok_e2e",
            value={
                "jh_token": ctx["token"],
                "jh_mode": "reference",
                "jh_decision": "approve",
                "jh_scope": "once",
                "jh_request_id": "req_e2e",
            },
        )
        cb_res = client.post("/api/public/feishu/callback", json=ev)
        assert cb_res.status_code == 200
        assert cb_res.json()["toast"]["type"] == "success"
        assert called == [("run_e2e", "approve", "once")]
        orig_orch.active_runs.pop(run.run_id, None)

        # Switching channel to generic wipes feishu secrets.
        switched = store.update_notification_settings({"enabled": False, "channel": "generic"})
        assert switched["has_feishu_app_secret"] is False
        assert switched["has_feishu_verification_token"] is False

    # Verify auth middleware exempts POST /api/public/feishu/callback even with auth ENABLED.
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "0")
    app2 = create_workbench_app(data_dir=tmp_path / "app_data_auth")
    with TestClient(app2) as client2:
        r_unauth = client2.post("/api/public/feishu/callback", json={"type": "url_verification", "token": "bad"})
        assert r_unauth.status_code == 403
        assert "未登录" not in r_unauth.text

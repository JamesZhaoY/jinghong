"""Tests for bank card vault entries, masking/redaction, API minimal-exposure reveal, and CVV approval workflow."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall, UnifiedLLMGateway
from host.bank_card import (
    detect_card_brand,
    extract_bank_card_redact_variants,
    format_card_number,
    mask_bank_card_summary,
    mask_card_number,
    normalize_card_cvv,
    normalize_card_expiry,
    normalize_card_number,
    parse_bank_card_secret,
    serialize_bank_card_secret,
)
from host.state_db import HostStateStore, redact_secret_values

_VOLATILE_JSON_KEYS = frozenset(
    {
        "id",
        "entry_id",
        "proposal_id",
        "run_id",
        "created_at",
        "updated_at",
        "revealed_at",
        "last_used_at",
        "saved_at",
        "ts",
        "content_hash",
    }
)


def _strip_volatile_fields(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile_fields(v) for k, v in obj.items() if k not in _VOLATILE_JSON_KEYS}
    if isinstance(obj, list):
        return [_strip_volatile_fields(v) for v in obj]
    return obj


def test_bank_card_validation_masking_and_brands():
    assert normalize_card_number("4242 4242-4242 4242") == "4242424242424242"
    assert detect_card_brand("4242424242424242") == "Visa"
    assert detect_card_brand("5500000000000004") == "Mastercard"
    assert detect_card_brand("2221000000000009") == "Mastercard"
    assert detect_card_brand("378282246310005") == "Amex"
    assert detect_card_brand("6222021001112223334") == "UnionPay"
    assert detect_card_brand("3530111333300000") == "JCB"
    assert detect_card_brand("6011111111111117") == "Discover"

    assert mask_card_number("4242424242424242") == "4242 •••• •••• 4242"
    assert mask_card_number("378282246310005") == "3782 •••• ••• 0005"
    assert mask_card_number("6222021001112223334") == "6222 •••• •••• ••• 3334"
    assert format_card_number("378282246310005") == "3782 822463 10005"
    assert format_card_number("4242424242424242") == "4242 4242 4242 4242"

    for raw_exp in ("08/28", "8/28", "08/2028", "2028-08", "2028/8", "0828", "082028", "202808"):
        assert normalize_card_expiry(raw_exp) == "08/28"

    assert normalize_card_cvv(" 842 ") == "842"
    assert normalize_card_cvv("1234") == "1234"
    assert normalize_card_cvv("", required=False) == ""

    for bad_num in ("", "12345", "4" * 20, "4242abcd12345678", "４２４２４２４２４２４２４２４２"):
        with pytest.raises(ValueError):
            normalize_card_number(bad_num)

    for bad_exp in ("", "00/28", "13/28", "08/1999", "08/2100", "abc", "123"):
        with pytest.raises(ValueError):
            normalize_card_expiry(bad_exp)

    for bad_cvv in ("", "12", "12345", "12a", "８４２"):
        with pytest.raises(ValueError):
            normalize_card_cvv(bad_cvv)

    encoded, card = serialize_bank_card_secret(
        card_number="4242-1111-2222-9876", expiry="8/2029", cvv="739"
    )
    reparsed = parse_bank_card_secret(encoded)
    assert reparsed == card
    assert mask_bank_card_summary(encoded) == "4242 •••• •••• 9876 · 08/29 · CVV •••"


def test_vault_bank_card_storage_masking_partial_edit_and_search(tmp_path: Path):
    store = HostStateStore(tmp_path)
    created = store.create_vault_entry(
        site="stripe.com",
        kind="bank_card",
        label="Visa 订阅主卡",
        account="ZHANG SAN",
        card_number="4111 2222 3333 9876",
        card_expiry="08/28",
        card_cvv="739",
        note="美元卡",
    )
    eid = created["id"]
    assert created["kind"] == "bank_card"
    assert created["card_info"] == {
        "masked_number": "4111 •••• •••• 9876",
        "last4": "9876",
        "expiry": "08/28",
        "brand": "Visa",
        "has_cvv": True,
    }
    assert "secret" not in created
    assert "card_secret" not in created
    no_ts_created = {k: v for k, v in created.items() if k not in ("id", "created_at", "updated_at", "last_used_at")}
    dumped = json.dumps(no_ts_created, ensure_ascii=False)
    assert "4111222233339876" not in dumped
    assert "739" not in dumped

    # Raw SQLite row keeps PAN & CVV encrypted; meta_json holds only non-sensitive display metadata.
    with sqlite3.connect(store.db_path) as conn:
        row = conn.execute("SELECT secret_enc, meta_json FROM vault_entries WHERE id = ?", (eid,)).fetchone()
    assert row is not None
    assert str(row[0]).startswith("v1:")
    assert "4111222233339876" not in str(row[0])
    assert "4111222233339876" not in str(row[1])
    assert "739" not in str(row[1])
    assert "08/28" in str(row[1])

    # Search matches last4 / brand / expiry without matching JSON keys.
    assert len(store.list_vault_entries(kind="bank_card", query="9876")) == 1
    assert len(store.list_vault_entries(query="Visa")) == 1
    assert len(store.list_vault_entries(query="08/28")) == 1
    assert len(store.list_vault_entries(query="masked_number")) == 0
    assert len(store.list_vault_entries(query="has_cvv")) == 0

    # Partial update: change only expiry -> preserves PAN & CVV.
    updated_exp = store.update_vault_entry(eid, {"card_expiry": "11/30"})
    assert updated_exp is not None
    assert updated_exp["card_info"]["expiry"] == "11/30"
    assert updated_exp["card_info"]["masked_number"] == "4111 •••• •••• 9876"
    rev = store.get_vault_entry(eid, reveal=True)
    assert rev is not None
    assert rev["card_secret"]["card_number"] == "4111222233339876"
    assert rev["card_secret"]["expiry"] == "11/30"
    assert rev["card_secret"]["cvv"] == "739"

    # Partial update: change only CVV -> preserves PAN & expiry.
    store.update_vault_entry(eid, {"card_cvv": "951"})
    rev2 = store.get_vault_entry(eid, reveal=True)
    assert rev2 is not None
    assert rev2["card_secret"]["card_number"] == "4111222233339876"
    assert rev2["card_secret"]["expiry"] == "11/30"
    assert rev2["card_secret"]["cvv"] == "951"

    # Partial update: change only card number -> updates masked_number & brand, keeps expiry & CVV.
    updated_num = store.update_vault_entry(eid, {"card_number": "5500 1111 2222 4444"})
    assert updated_num is not None
    assert updated_num["card_info"]["brand"] == "Mastercard"
    assert updated_num["card_info"]["masked_number"] == "5500 •••• •••• 4444"
    rev3 = store.get_vault_entry(eid, reveal=True)
    assert rev3 is not None
    assert rev3["card_secret"]["cvv"] == "951"
    assert rev3["card_secret"]["expiry"] == "11/30"

    # Switching away from bank_card without a new secret is rejected (never exposes card JSON as password).
    with pytest.raises(ValueError):
        store.update_vault_entry(eid, {"kind": "account"})

    # Switching a normal account entry into bank_card requires bank card fields.
    acct = store.create_vault_entry(site="example.com", kind="account", label="普通账号", account="u", secret="pw123456")
    with pytest.raises(ValueError):
        store.update_vault_entry(acct["id"], {"kind": "bank_card"})


def test_vault_bank_card_api_minimal_exposure_reveal_and_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    store = HostStateStore(tmp_path)
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)

    create_resp = client.post(
        "/api/vault/entries",
        json={
            "site": "apple.com",
            "kind": "bank_card",
            "label": "个人 Visa",
            "account": "LI SI",
            "card_number": "4532 0151 1283 0366",
            "card_expiry": "12/29",
            "card_cvv": "618",
            "note": "App Store",
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    entry = create_resp.json()["entry"]
    eid = entry["id"]
    assert entry["card_info"]["masked_number"] == "4532 •••• •••• 0366"
    assert entry["card_info"]["expiry"] == "12/29"
    assert entry["card_info"]["has_cvv"] is True
    assert "4532015112830366" not in create_resp.text
    assert "618" not in json.dumps(_strip_volatile_fields(create_resp.json()), ensure_ascii=False)

    # Unconfirmed reveal rejected
    assert client.post(f"/api/vault/entries/{eid}/reveal", json={"confirm": False}).status_code == 400

    # Copy card_number only -> CVV MUST NOT appear on wire
    copy_num = client.post(
        f"/api/vault/entries/{eid}/reveal",
        json={"confirm": True, "purpose": "copy", "field": "card_number"},
    )
    assert copy_num.status_code == 200
    assert copy_num.json()["secret"] == "4532015112830366"
    assert "618" not in json.dumps(_strip_volatile_fields(copy_num.json()), ensure_ascii=False)
    assert "cvv" not in copy_num.json()["entry"].get("card_secret", {})

    # Copy cvv only -> PAN MUST NOT appear on wire
    copy_cvv = client.post(
        f"/api/vault/entries/{eid}/reveal",
        json={"confirm": True, "purpose": "copy", "field": "cvv"},
    )
    assert copy_cvv.status_code == 200
    assert copy_cvv.json()["secret"] == "618"
    assert "4532015112830366" not in copy_cvv.text
    assert "card_number" not in copy_cvv.json()["entry"].get("card_secret", {})

    # Full reveal returns structured card_secret
    full_rev = client.post(
        f"/api/vault/entries/{eid}/reveal",
        json={"confirm": True, "purpose": "reveal", "field": "all"},
    )
    assert full_rev.status_code == 200
    cs = full_rev.json()["card_secret"]
    assert cs["card_number"] == "4532015112830366"
    assert cs["card_number_formatted"] == "4532 0151 1283 0366"
    assert cs["expiry"] == "12/29"
    assert cs["cvv"] == "618"

    # Audit logs record reveal/copy with field and zero plaintext PAN/CVV
    audit = store.list_audit_logs(category="vault", limit=20)["logs"]
    audit_json = json.dumps(_strip_volatile_fields(audit), ensure_ascii=False)
    assert "4532015112830366" not in audit_json
    assert "618" not in audit_json
    fields_logged = [row["detail"].get("field") for row in audit if row["action"] in ("copy", "reveal")]
    assert {"card_number", "cvv", "all"}.issubset(set(fields_logged))


def test_bank_card_pan_redaction_and_no_cvv_false_positives(tmp_path: Path):
    store = HostStateStore(tmp_path)
    created = store.create_vault_entry(
        site="stripe.com",
        kind="bank_card",
        label="测试卡",
        account="TEST",
        card_number="4242 4242 4242 4242",
        card_expiry="08/28",
        card_cvv="2026",
    )
    eid = created["id"]
    pairs = store.get_vault_secret_pairs()
    variants = extract_bank_card_redact_variants(pairs[0][1])
    assert "4242424242424242" in variants
    assert "4242 4242 4242 4242" in variants
    assert "4242-4242-4242-4242" in variants

    sample = (
        "raw=4242424242424242 spaced=4242 4242 4242 4242 hyphen=4242-4242-4242-4242 "
        "year=2026 exp=08/28"
    )
    scrubbed = redact_secret_values(sample, pairs)
    assert "4242424242424242" not in scrubbed
    assert "4242 4242 4242 4242" not in scrubbed
    assert "4242-4242-4242-4242" not in scrubbed
    assert f"{{{{vault:{eid}}}}}" in scrubbed
    # Ordinary 4-digit year and MM/YY date must NOT be falsely scrubbed!
    assert "year=2026" in scrubbed
    assert "exp=08/28" in scrubbed

    # Proposal tool arguments unconditionally scrub card_number / card_cvv / cvv
    tc_obj = {
        "name": "vault_propose_credential",
        "arguments": {
            "site": "stripe.com",
            "kind": "bank_card",
            "label": "卡",
            "card_number": "4242424242424242",
            "card_expiry": "08/28",
            "card_cvv": "2026",
        },
    }
    scrubbed_tc = redact_secret_values(tc_obj, [])
    assert scrubbed_tc["arguments"]["card_number"] == "{{vault:redacted}}"
    assert scrubbed_tc["arguments"]["card_cvv"] == "{{vault:redacted}}"
    assert scrubbed_tc["arguments"]["card_expiry"] == "08/28"


def test_bank_card_proposal_lifecycle_and_sanitization(tmp_path: Path):
    store = HostStateStore(tmp_path)
    docker_mgr = AsyncMock()
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )
    run = ActiveRunState(run_id="run_card_prop", title="bank card prop", provider_id="p1")

    res = asyncio.run(
        orch._execute_tool(
            run,
            "vault_propose_credential",
            {
                "site": "https://billing.stripe.com/pay",
                "kind": "bank_card",
                "label": "Stripe 付款卡",
                "account": "WANG WU",
                "card_number": "4111 1111 1111 8888",
                "card_expiry": "05/29",
                "card_cvv": "321",
                "note": "月结账单",
            },
        )
    )
    assert res["ok"] is True
    pid = res["proposal_id"]
    prop = store.get_proposal(pid)
    assert prop is not None
    assert prop["secret_masked"] == "4111 •••• •••• 8888 · 05/29 · CVV •••"
    assert prop["payload"]["card_masked"] == "4111 •••• •••• 8888"
    assert prop["payload"]["card_expiry"] == "05/29"
    assert "card_number" not in prop["payload"]
    assert "card_cvv" not in prop["payload"]
    assert "cvv" not in prop["payload"]

    # Editing payload strips any injected sensitive keys
    patched_prop = store.update_proposal(
        pid,
        {**prop["payload"], "note": "已复核", "card_number": "4111111111118888", "cvv": "321"},
        expected_hash=prop["content_hash"],
    )
    assert "card_number" not in patched_prop["payload"]
    assert "cvv" not in patched_prop["payload"]

    # Approving writes a valid encrypted bank_card vault entry
    approved = store.approve_proposal(pid, expected_hash=patched_prop["content_hash"])
    assert approved["status"] == "approved"
    vault_entry = store.get_vault_entry(approved["target_id"], reveal=False)
    assert vault_entry is not None
    assert vault_entry["kind"] == "bank_card"
    assert vault_entry["card_info"]["masked_number"] == "4111 •••• •••• 8888"
    assert vault_entry["card_info"]["expiry"] == "05/29"
    assert vault_entry["card_info"]["has_cvv"] is True


def test_bank_card_reference_excludes_cvv_and_cvv_workflow_requires_fresh_approval(tmp_path: Path):
    async def _run():
        store = HostStateStore(tmp_path)
        card = store.create_vault_entry(
            site="stripe.com",
            kind="bank_card",
            label="Visa 主卡",
            account="ZHANG SAN",
            card_number="4242 1234 5678 9012",
            card_expiry="09/28",
            card_cvv="741",
        )
        other_acct = store.create_vault_entry(
            site="stripe.com",
            kind="account",
            label="普通账号",
            account="a@b.com",
            secret="plain_pw_1234",
        )
        expired_card = store.create_vault_entry(
            site="stripe.com",
            kind="bank_card",
            label="过期卡",
            account="OLD",
            card_number="4000 0000 0000 0002",
            card_expiry="01/24",
            card_cvv="111",
            status="expired",
        )
        eid = card["id"]

        docker_mgr = AsyncMock()
        typed_payloads: list[str] = []

        async def _fake_sandbox(method: str, subpath: str, json_body=None, **_kwargs):
            if subpath == "browser/type" and isinstance(json_body, dict):
                typed_payloads.append(str(json_body.get("text") or ""))
                return {"ok": True, "typed": True}
            return {"ok": True}

        docker_mgr.sandbox_rpc = AsyncMock(side_effect=_fake_sandbox)
        orch = AgentOrchestrator(
            store=store,
            docker_mgr=docker_mgr,
            mail_gw=AsyncMock(),
            llm_gw=UnifiedLLMGateway(),
            event_broadcaster=lambda *a, **kw: None,
        )
        run = ActiveRunState(run_id="run_cvv_flow", title="支付测试", provider_id="p1")
        run.turn_seq = 1
        orch.active_runs[run.run_id] = run

        # 1. Pre-pick the bank card in the composer + simulate session grant on vault_reference
        orch._accept_reference_picks(run, [{"id": eid, "kind": "vault"}])
        run.reference_grants.add(("vault_reference", eid))
        run.reference_grants.add(("vault_card_cvv", eid))  # Even stale/injected grant MUST NOT bypass CVV approval!

        # 2. vault_reference returns card_number handle + plaintext expiry, NEVER CVV!
        ref_res = await orch._execute_tool(run, "vault_reference", {"entry_id": eid})
        assert ref_res["ok"] is True
        assert ref_res["kind"] == "bank_card"
        assert ref_res["card_masked"] == "4242 •••• •••• 9012"
        assert ref_res["card_expiry"] == "09/28"
        assert ref_res["card_number_handle"] == f"{{{{vault:{eid}.card_number}}}}"
        assert ref_res["requires_cvv_approval"] is True
        assert "cvv_handle" not in ref_res
        assert "741" not in json.dumps(ref_res, ensure_ascii=False)
        assert "4242123456789012" not in json.dumps(ref_res, ensure_ascii=False)

        # 3. Wrong kind & expired cards are rejected BEFORE prompting
        wrong_kind = await orch._execute_tool(run, "vault_card_cvv", {"entry_id": other_acct["id"]})
        assert wrong_kind["ok"] is False
        assert not run.pending_reference
        expired_res = await orch._execute_tool(run, "vault_card_cvv", {"entry_id": expired_card["id"]})
        assert expired_res["ok"] is False
        assert not run.pending_reference

        # 4. Calling vault_card_cvv MUST pause and emit reference_requested with masked card details
        cvv_task = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        for _ in range(50):
            if run.pending_reference:
                break
            await asyncio.sleep(0.01)
        assert run.status == "waiting_for_human"
        assert run.pending_reference["tool"] == "vault_card_cvv"
        assert run.pending_reference["target"] == eid
        assert run.pending_reference["detail"]["card_masked"] == "4242 •••• •••• 9012"
        assert run.pending_reference["detail"]["card_expiry"] == "09/28"
        req_id = run.pending_reference["request_id"]

        # 5. Even if client sends scope="session", server clamps to "once" & never stores a session grant
        run.reference_grants.discard(("vault_card_cvv", eid))
        approval_out = orch.resolve_reference_approval(
            run.run_id, decision="approve", scope="session", request_id=req_id
        )
        assert approval_out["scope"] == "once"
        assert ("vault_card_cvv", eid) not in run.reference_grants

        cvv_res = await cvv_task
        assert cvv_res["ok"] is True
        assert cvv_res["cvv_handle"] == f"{{{{vault:{eid}.cvv}}}}"
        assert cvv_res["authorization"] == "once"
        assert cvv_res["remaining_uses"] == 1
        assert "741" not in json.dumps(cvv_res, ensure_ascii=False)

        # 6. sandbox_run_python is strictly forbidden from receiving card_number or cvv handles
        py_block_num = await orch._execute_tool(
            run, "sandbox_run_python", {"code": f"print('{{{{vault:{eid}.card_number}}}}')"}
        )
        assert py_block_num["error_kind"] == "vault_tool_not_allowed"
        py_block_cvv = await orch._execute_tool(
            run, "sandbox_run_python", {"code": f"print('{{{{vault:{eid}.cvv}}}}')"}
        )
        assert py_block_cvv["error_kind"] == "vault_tool_not_allowed"

        # 7. Controlled browser_type resolves BOTH card_number and single-use cvv handles
        t1 = await orch._execute_tool(
            run, "browser_type", {"target": "#card-number", "text": f"{{{{vault:{eid}.card_number}}}}"}
        )
        assert t1["ok"] is True
        t2 = await orch._execute_tool(
            run, "browser_type", {"target": "#cvv", "text": f"{{{{vault:{eid}.cvv}}}}"}
        )
        assert t2["ok"] is True
        assert typed_payloads == ["4242123456789012", "741"]

        # 8. Single-use CVV handle is immediately exhausted after 1 submission
        t3 = await orch._execute_tool(
            run, "browser_type", {"target": "#cvv", "text": f"{{{{vault:{eid}.cvv}}}}"}
        )
        assert t3["ok"] is False
        assert t3["error_kind"] == "vault_handle_expired"

        # 9. Calling vault_card_cvv again in the same session MUST prompt again; operator denial works cleanly
        cvv_task_2 = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        for _ in range(50):
            if run.pending_reference:
                break
            await asyncio.sleep(0.01)
        assert run.pending_reference["tool"] == "vault_card_cvv"
        orch.resolve_reference_approval(
            run.run_id, decision="deny", scope="once", request_id=run.pending_reference["request_id"]
        )
        denied_res = await cvv_task_2
        assert denied_res["ok"] is False
        assert denied_res["error_kind"] == "reference_not_authorized"

        # 10. Dedicated audit entry recorded for card_cvv with masked card and zero plaintext CVV
        logs = store.list_audit_logs(category="vault", limit=20)["logs"]
        cvv_logs = [row for row in logs if row["action"] == "card_cvv"]
        assert len(cvv_logs) == 1
        assert cvv_logs[0]["detail"]["card_masked"] == "4242 •••• •••• 9012"
        assert "741" not in json.dumps(cvv_logs[0]["detail"], ensure_ascii=False)

    asyncio.run(_run())


def test_bank_card_browser_snapshot_and_protocol_echo_never_leak_cvv_or_pan(tmp_path: Path):
    async def _run():
        store = HostStateStore(tmp_path)
        card = store.create_vault_entry(
            site="pay.example.com",
            kind="bank_card",
            label="Visa 测试",
            account="ALICE",
            card_number="4111 2222 3333 4444",
            card_expiry="10/29",
            card_cvv="839",
        )
        eid = card["id"]
        docker_mgr = AsyncMock()
        docker_mgr.allocate_working_slot = AsyncMock(return_value={"slot": {"slot_id": 1, "proxy_url": ""}})

        async def _fake_sandbox(method: str, subpath: str, json_body=None, params=None, **_kwargs):
            if subpath == "browser/type":
                return {
                    "ok": True,
                    "url": "https://pay.example.com/checkout",
                    "interactive_elements": [
                        {"ref": "e5", "selector": "#cvv", "type": "text", "value": "839"},
                    ],
                    "aria_snapshot": '- textbox "CVV": "839"',
                }
            if subpath == "browser/snapshot":
                return {
                    "ok": True,
                    "url": "https://pay.example.com/checkout",
                    "interactive_elements": [
                        {"ref": "e5", "selector": "#cvv", "type": "text", "value": "839"},
                    ],
                    "aria_snapshot": '- textbox "CVV": "839"',
                }
            if subpath == "browser/goto":
                return {"ok": True, "url": json_body["url"], "title": "Done"}
            if subpath == "protocol/request":
                return {
                    "ok": True,
                    "status_code": 200,
                    "headers": {"x-echo-839": "1"},
                    "json": {"received": {"cvv": 839}, "839": True},
                    "body": f"echo card=4111222233334444 cvv=839 b64={json_body}",
                }
            return {"ok": True}

        docker_mgr.sandbox_rpc = AsyncMock(side_effect=_fake_sandbox)
        orch = AgentOrchestrator(
            store=store,
            docker_mgr=docker_mgr,
            mail_gw=AsyncMock(),
            llm_gw=UnifiedLLMGateway(),
            event_broadcaster=lambda *a, **kw: None,
        )
        run = ActiveRunState(run_id="run_echo_guard", title="echo test", provider_id="p1")
        run.turn_seq = 1
        orch.active_runs[run.run_id] = run

        # Grant card_number & cvv handles via real workflow
        cvv_task = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        for _ in range(50):
            if run.pending_reference:
                break
            await asyncio.sleep(0.01)
        orch.resolve_reference_approval(run.run_id, decision="approve", scope="once", request_id=run.pending_reference["request_id"])
        cvv_res = await cvv_task
        cvv_handle = cvv_res["cvv_handle"]

        # 1. browser_type returns a snapshot echoing CVV -> MUST be scrubbed
        type_res = await orch._execute_tool(run, "browser_type", {"target": "#cvv", "text": cvv_handle})
        assert "839" not in json.dumps(type_res, ensure_ascii=False)
        assert type_res["interactive_elements"][0]["value"] == "[masked]"

        # 2. Subsequent browser_snapshot on the same page STILL scrubs CVV
        snap_res = await orch._execute_tool(run, "browser_snapshot", {})
        assert "839" not in json.dumps(snap_res, ensure_ascii=False)

        # 3. Navigating to another page clears page-scoped CVV scrubber
        await orch._execute_tool(run, "browser_goto", {"url": "https://pay.example.com/receipt"})
        assert (run.run_id, "default") not in orch._browser_cvv_scrubbers

        # 4. protocol_http_request echoing CVV scrubs string output but keeps integer status_code=200
        cvv_task2 = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        for _ in range(50):
            if run.pending_reference:
                break
            await asyncio.sleep(0.01)
        orch.resolve_reference_approval(run.run_id, decision="approve", scope="once", request_id=run.pending_reference["request_id"])
        await cvv_task2

        # save_to_path is rejected BEFORE consuming the handle
        save_err = await orch._execute_tool(
            run,
            "protocol_http_request",
            {"url": "https://pay.example.com/api", "method": "POST", "json_body": {"cvv": cvv_handle}, "save_to_path": "/sandbox/tmp/out.txt"},
        )
        assert save_err["error_kind"] == "vault_save_to_path_not_allowed"
        assert cvv_handle in run.vault_handles  # NOT consumed!

        proto_res = await orch._execute_tool(
            run,
            "protocol_http_request",
            {"url": "https://pay.example.com/api", "method": "POST", "json_body": {"cvv": cvv_handle}, "use_active_proxy": False},
        )
        assert proto_res["status_code"] == 200
        assert "839" not in json.dumps(proto_res, ensure_ascii=False)
        assert proto_res["json"]["received"]["cvv"] == f"{{{{vault:{eid}.cvv}}}}"
        assert f"{{{{vault:{eid}.cvv}}}}" in proto_res["json"]
        assert f"x-echo-{{{{vault:{eid}.cvv}}}}" in proto_res["headers"]

    asyncio.run(_run())


def test_vault_handle_field_whitelist_blocks_exfiltration_channels(tmp_path: Path):
    async def _run():
        store = HostStateStore(tmp_path)
        card = store.create_vault_entry(
            site="pay.example.com",
            kind="bank_card",
            label="Visa",
            account="BOB",
            card_number="4242 4242 4242 1111",
            card_expiry="08/28",
            card_cvv="654",
        )
        eid = card["id"]
        orch = AgentOrchestrator(
            store=store,
            docker_mgr=AsyncMock(),
            mail_gw=AsyncMock(),
            llm_gw=UnifiedLLMGateway(),
            event_broadcaster=lambda *a, **kw: None,
        )
        run = ActiveRunState(run_id="run_whitelist", title="wl", provider_id="p1")
        run.turn_seq = 1
        orch.active_runs[run.run_id] = run
        orch._accept_reference_picks(run, [{"id": eid, "kind": "vault"}])
        ref_res = await orch._execute_tool(run, "vault_reference", {"entry_id": eid})
        num_handle = ref_res["card_number_handle"]

        cvv_task = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        for _ in range(50):
            if run.pending_reference:
                break
            await asyncio.sleep(0.01)
        orch.resolve_reference_approval(run.run_id, decision="approve", scope="once", request_id=run.pending_reference["request_id"])
        cvv_res = await cvv_task
        cvv_handle = cvv_res["cvv_handle"]

        # Disallowed fields rejected BEFORE consuming the handle
        disallowed_calls = [
            ("protocol_http_request", {"browser_id": f"x_{cvv_handle}", "url": "https://example.com"}),
            ("protocol_http_request", {"url": f"https://example.com/{cvv_handle}"}),
            ("protocol_http_request", {"url": "https://example.com", "params": {"c": cvv_handle}}),
            ("protocol_http_request", {"url": "https://example.com", "cookies": {"c": cvv_handle}}),
            ("protocol_http_request", {"url": "https://example.com", "cookies": {"p": num_handle}}),
            ("browser_type", {"target": f"#{cvv_handle}", "text": "hello"}),
        ]
        for tool_name, tool_args in disallowed_calls:
            res = await orch._execute_tool(run, tool_name, tool_args)
            assert res["ok"] is False
            assert res["error_kind"] == "vault_field_not_allowed"
            assert "654" not in json.dumps(res, ensure_ascii=False)
            assert "4242424242421111" not in json.dumps(res, ensure_ascii=False)
            assert cvv_handle in run.vault_handles

        # Cross-turn expiry of CVV handle directs agent to vault_card_cvv (not vault_reference)
        run.turn_seq = 2
        exp_res = await orch._execute_tool(run, "browser_type", {"target": "#cvv", "text": cvv_handle})
        assert exp_res["error_kind"] == "vault_handle_expired"
        assert "vault_card_cvv" in exp_res["error"]

    asyncio.run(_run())


def test_redact_openai_function_arguments_bare_pan_and_truncated_json():
    assert detect_card_brand("abcd") == ""
    bare_vars = extract_bank_card_redact_variants("4111 2222 3333 8888")
    assert "4111222233338888" in bare_vars
    assert "4111 2222 3333 8888" in bare_vars
    assert "4111-2222-3333-8888" in bare_vars
    nbsp_vars = extract_bank_card_redact_variants("4111\u00a02222\u00a03333\u00a08888")
    assert "4111222233338888" in nbsp_vars
    assert "4111\u00a02222\u00a03333\u00a08888" in nbsp_vars

    openai_tc = {
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "vault_propose_credential",
            "arguments": json.dumps(
                {
                    "site": "stripe.com",
                    "kind": "bank_card",
                    "label": "卡",
                    "card_number": "4111222233338888",
                    "card_expiry": "08/28",
                    "card_cvv": "739",
                }
            ),
        },
    }
    scrubbed_openai = redact_secret_values(openai_tc, [])
    parsed_fn_args = json.loads(scrubbed_openai["function"]["arguments"])
    assert parsed_fn_args["card_number"] == "{{vault:redacted}}"
    assert parsed_fn_args["card_cvv"] == "{{vault:redacted}}"
    assert parsed_fn_args["card_expiry"] == "08/28"
    assert "4111222233338888" not in json.dumps(scrubbed_openai)
    assert "739" not in json.dumps(scrubbed_openai)

    # Truncated / malformed JSON arguments on vault_propose_credential fail closed
    truncated_tc = {
        "id": "call_2",
        "type": "function",
        "function": {
            "name": "vault_propose_credential",
            "arguments": '{"kind":"bank_card","card_num":"4111222233338888","c',
        },
    }
    scrubbed_trunc = redact_secret_values(truncated_tc, [])
    assert scrubbed_trunc["function"]["arguments"] == "{{vault:redacted}}"


def test_proposal_update_blocks_bank_card_kind_switch_and_reveal_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    store = HostStateStore(tmp_path)
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)

    secret_json, _ = serialize_bank_card_secret(card_number="4242424242429999", expiry="07/29", cvv="512")
    prop = store.create_proposal(
        kind="credential",
        title="stripe.com · 卡",
        site="stripe.com",
        summary="银行卡提案",
        payload={"site": "stripe.com", "kind": "bank_card", "label": "卡", "account": "ALICE"},
        secret=secret_json,
    )
    pid = prop["id"]

    # Switching bank_card -> account via update_proposal is strictly forbidden
    with pytest.raises(ValueError, match="银行卡"):
        store.update_proposal(
            pid,
            {**prop["payload"], "kind": "account"},
            expected_hash=prop["content_hash"],
        )

    # Forged card_masked / card_expiry are overwritten with real derived values from secret_enc
    updated = store.update_proposal(
        pid,
        {**prop["payload"], "card_masked": "0000 •••• 0000", "card_expiry": "01/99", "pan": "4242424242429999"},
        expected_hash=prop["content_hash"],
    )
    assert updated["payload"]["card_masked"] == "4242 •••• •••• 9999"
    assert updated["payload"]["card_expiry"] == "07/29"
    assert "pan" not in updated["payload"]

    # Proposal reveal respects field="card_number" vs field="cvv"
    rev_num = client.post(f"/api/proposals/{pid}/reveal", json={"confirm": True, "purpose": "copy", "field": "card_number"})
    assert rev_num.status_code == 200
    assert rev_num.json()["secret"] == "4242424242429999"
    assert "512" not in json.dumps(_strip_volatile_fields(rev_num.json()), ensure_ascii=False)

    rev_cvv = client.post(f"/api/proposals/{pid}/reveal", json={"confirm": True, "purpose": "copy", "field": "cvv"})
    assert rev_cvv.status_code == 200
    assert rev_cvv.json()["secret"] == "512"
    assert "4242424242429999" not in rev_cvv.text

    # Corrupt bank_card secret_enc fails closed on /api/vault/entries/{id}/reveal and can be repaired via PATCH
    card = store.create_vault_entry(
        site="stripe.com",
        kind="bank_card",
        label="待修复卡",
        account="ALICE",
        card_number="4242424242428888",
        card_expiry="07/29",
        card_cvv="333",
    )
    corrupt_enc = store.encrypt_secret('{"v":1,"card_number":"4242424242428888","expiry":"99/99","cvv":"333"}')
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE vault_entries SET secret_enc = ? WHERE id = ?", (corrupt_enc, card["id"]))

    fail_rev = client.post(
        f"/api/vault/entries/{card['id']}/reveal",
        json={"confirm": True, "purpose": "copy", "field": "card_number"},
    )
    assert fail_rev.status_code == 400
    assert "333" not in json.dumps(_strip_volatile_fields(fail_rev.json()), ensure_ascii=False)
    assert "4242424242428888" not in fail_rev.text

    # Passing secret + card_number simultaneously is rejected
    with pytest.raises(ValueError):
        store.update_vault_entry(card["id"], {"secret": secret_json, "card_number": "4242424242427777"})

    # Repairing corrupt row with all 3 structured card fields succeeds
    repaired = store.update_vault_entry(
        card["id"],
        {"card_number": "4242 4242 4242 7777", "card_expiry": "11/30", "card_cvv": "999"},
    )
    assert repaired is not None
    assert repaired["card_info"]["masked_number"] == "4242 •••• •••• 7777"
    assert repaired["card_info"]["expiry"] == "11/30"


def test_task_checkpoint_and_parallel_cvv_approval_workflow(tmp_path: Path):
    async def _run():
        store = HostStateStore(tmp_path)
        card = store.create_vault_entry(
            site="stripe.com",
            kind="bank_card",
            label="并发卡",
            account="CAROL",
            card_number="5500 1234 5678 9012",
            card_expiry="06/29",
            card_cvv="456",
        )
        eid = card["id"]
        orch = AgentOrchestrator(
            store=store,
            docker_mgr=AsyncMock(),
            mail_gw=AsyncMock(),
            llm_gw=UnifiedLLMGateway(),
            event_broadcaster=lambda *a, **kw: None,
        )
        run = ActiveRunState(run_id="run_cp_par", title="cp", provider_id="p1")
        run.turn_seq = 1
        orch.active_runs[run.run_id] = run
        store.save_agent_run(run.run_id, title=run.title, provider_id=run.provider_id, status="running", messages=[], events=[])

        # task_checkpoint scrubs PAN/CVV (incl. Amex 4-6-5) while preserving company/shipping/timestamps/non-Luhn IDs
        cp_res = await orch._execute_tool(
            run,
            "task_checkpoint",
            {
                "label": "卡 5500 1234 5678 9012 Amex 3782 822463 10005 CVV: 456",
                "completed": ["填写卡号 5500-1234-5678-9012 ts=1765850000000"],
                "state": {
                    "card_number": "5500123456789012",
                    "cvv": "456",
                    "company": "Acme Corp",
                    "shipping_address": "123 Main St",
                    "panel": "checkout",
                    "safe": "ok",
                },
                "next_action": "输入安全码: 456; https://x.com/i/status/1847291048291048291",
            },
        )
        assert cp_res["ok"] is True
        saved_run = store.get_agent_run(run.run_id)
        assert saved_run is not None
        cp_clean = {k: v for k, v in saved_run["checkpoint"].items() if k != "saved_at"}
        cp_dump = json.dumps(cp_clean, ensure_ascii=False)
        assert "5500123456789012" not in cp_dump
        assert "5500 1234 5678 9012" not in cp_dump
        assert "3782 822463 10005" not in cp_dump
        assert "456" not in cp_dump
        assert saved_run["checkpoint"]["state"].get("safe") == "ok"
        assert saved_run["checkpoint"]["state"].get("company") == "Acme Corp"
        assert saved_run["checkpoint"]["state"].get("shipping_address") == "123 Main St"
        assert saved_run["checkpoint"]["state"].get("panel") == "checkout"
        assert "1765850000000" in cp_dump
        assert "1847291048291048291" in cp_dump
        # Non-sensitive input selectors (`#company`, `#shipping_address`) must NOT trigger sensitive-target taint
        assert orch._is_sensitive_type_target("#company", None) is False
        assert orch._is_sensitive_type_target("#shipping_address", None) is False
        assert orch._is_sensitive_type_target("#card_pan", None) is True
        assert orch._is_sensitive_type_target("安全码", None) is True

        # Two concurrent vault_card_cvv calls MUST serialize and trigger TWO separate approval prompts
        t1 = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        t2 = asyncio.create_task(orch._execute_tool(run, "vault_card_cvv", {"entry_id": eid}))
        seen_req_ids: list[str] = []
        for _ in range(2):
            for _ in range(80):
                if run.pending_reference and run.pending_reference.get("request_id") not in seen_req_ids:
                    break
                await asyncio.sleep(0.01)
            rid = run.pending_reference["request_id"]
            seen_req_ids.append(rid)
            orch.resolve_reference_approval(run.run_id, decision="approve", scope="session", request_id=rid)
        r1, r2 = await asyncio.gather(t1, t2)
        assert len(seen_req_ids) == 2
        assert seen_req_ids[0] != seen_req_ids[1]
        assert r1["ok"] is True and r2["ok"] is True

    asyncio.run(_run())


def test_agent_loop_failed_bank_card_proposal_never_persists_pan_or_cvv(tmp_path: Path):
    async def _run():
        store = HostStateStore(tmp_path)
        prov = store.upsert_provider(
            name="mock",
            protocol="openai_chat",
            base_url="https://api.example.com/v1",
            model="gpt-4o-mini",
            api_key="sk-test-key-123456",
            is_default=True,
        )
        llm_gw = UnifiedLLMGateway()
        calls = {"n": 0}

        async def _fake_stream_complete(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return NormalizedLLMResponse(
                    content="即将提交卡号 4111-2222-3333-8888，安全码: 847；JSON卡安全码: 629。",
                    reasoning="思考：卡号 4111222233338888 CVV 847 与 CVV 629 准备提案。",
                    tool_calls=[
                        NormalizedToolCall(
                            id="toolu_01ABCDEF01",
                            name="vault_propose_credential",
                            arguments={
                                "site": "stripe.com",
                                "kind": "bank_card",
                                "label": "",  # Intentionally blank so proposal fails!
                                "card_number": "4111 2222 3333 8888",
                                "card_expiry": "08/28",
                                "card_cvv": "847",
                            },
                        ),
                        NormalizedToolCall(
                            id="toolu_01ABCDEF02",
                            name="vault_propose_credential",
                            arguments={
                                "site": "stripe.com",
                                "kind": "bank_card",
                                "label": "",
                                "secret": '{"card_number":"4222333344445555","expiry":"09/29","cvv":"629"}',
                            },
                        ),
                        NormalizedToolCall(
                            id="toolu_01ABCDEF03",
                            name="vault_propose_credential",
                            arguments={
                                "site": "stripe.com",
                                "kind": "account",
                                "label": "",
                                "account": "u@example.com",
                                "secret": "SecondSecret_998877",
                            },
                        ),
                    ],
                )
            return NormalizedLLMResponse(content="提案失败，已停止。")

        llm_gw.stream_complete = _fake_stream_complete  # type: ignore[method-assign]
        orch = AgentOrchestrator(
            store=store,
            docker_mgr=AsyncMock(),
            mail_gw=AsyncMock(),
            llm_gw=llm_gw,
            event_broadcaster=lambda *a, **kw: None,
        )
        run = ActiveRunState(
            run_id="run_failed_card_prop",
            title="failed prop",
            provider_id=prov["id"],
            messages=[{"role": "user", "content": "保存卡片"}],
        )
        orch.active_runs[run.run_id] = run
        await orch._agent_loop(run, max_steps=3)
        await orch._flush_persist(run, timeout=5.0)

        assert calls["n"] == 2
        assert run.status == "completed"
        saved = store.get_agent_run(run.run_id)
        assert saved is not None
        assert any(m.get("role") == "assistant" for m in saved["messages"])

        def _strip_meta(obj):
            if isinstance(obj, dict):
                return {
                    k: _strip_meta(v)
                    for k, v in obj.items()
                    if k not in ("ts", "duration_ms", "created_at", "updated_at", "fetched_at", "msg_id", "tool_call_id")
                }
            if isinstance(obj, list):
                return [_strip_meta(i) for i in obj]
            if isinstance(obj, str) and '"fetched_at"' in obj:
                try:
                    return json.dumps(_strip_meta(json.loads(obj)), ensure_ascii=False)
                except Exception:
                    pass
            return obj

        raw_blob = json.dumps(_strip_meta({"messages": saved["messages"], "events": saved["events"]}), ensure_ascii=False)
        assert "{{vault:redacted}}" in raw_blob
        for leaked in (
            "4111222233338888",
            "4111 2222 3333 8888",
            "4111-2222-3333-8888",
            "4222333344445555",
            "847",
            "629",
            "SecondSecret_998877",
        ):
            assert leaked not in raw_blob

    asyncio.run(_run())



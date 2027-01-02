"""Tests for mailbox tags, atomic site usage deduplication, lifecycle state machine, API, and backup."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from host.backup_manager import export_encrypted_backup, import_encrypted_backup, seal_backup_payload
from host.mail_site_usage import (
    MailSiteUsageConflictError,
    normalize_purpose,
    normalize_site_key,
    normalize_tag_name,
    try_parse_legacy_scope_to_site_key,
)
from host.maildesk_bridge import MaildeskScopedGateway
from host.state_db import HostStateStore
from host.watchdog.policy import TOOL_RISK_CLASS, evaluate_action_gate, WatchdogConfig


def _seed_mailboxes(store: HostStateStore, emails: list[str], *, label: str = "备注信息") -> None:
    now = time.time()
    with store._lock, store._connect() as conn:
        for em in emails:
            conn.execute(
                """
                INSERT OR REPLACE INTO mail_accounts
                    (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
                VALUES (?, 'hotmail', 'microsoft', '', ?, 'ready', '', 1, ?)
                """,
                (em.lower(), label, now),
            )


# ---------------------------------------------------------------------------
# 1. Normalization & validation rules
# ---------------------------------------------------------------------------
def test_site_key_and_tag_name_normalization() -> None:
    assert normalize_site_key("Example.COM") == "example.com"
    assert normalize_site_key("www.Example.COM.") == "example.com"
    assert normalize_site_key("https://www.foo.co.uk/") == "foo.co.uk"
    assert normalize_site_key("app.example.com") == "app.example.com"

    for bad in (
        "",
        "   ",
        "localhost",
        "foo.localhost",
        "127.0.0.1",
        "192.168.1.1",
        "::1",
        "printer.local",
        "intranet",
        "co.uk",
        "https://example.com/signup",
        "https://example.com/?a=1",
        "https://user:pass@example.com",
        "ftp://example.com",
        "example.com:8443",
        "example.com/path",
        "测试注册任务",
    ):
        with pytest.raises(ValueError):
            normalize_site_key(bad)

    assert try_parse_legacy_scope_to_site_key("自然语言作用域") == ""
    assert try_parse_legacy_scope_to_site_key("general") == ""
    assert try_parse_legacy_scope_to_site_key("https://www.Demo.org") == "demo.org"

    norm, display = normalize_tag_name("  VIP   Batch  1 ")
    assert display == "VIP Batch 1"
    assert norm == "vip batch 1"
    assert normalize_purpose("Bind_Email") == "bind_email"
    with pytest.raises(ValueError):
        normalize_purpose("bad purpose!")


# ---------------------------------------------------------------------------
# 2. Tags CRUD, batch atomicity, label isolation, filtering & pagination
# ---------------------------------------------------------------------------
def test_tags_crud_batch_atomicity_and_filter(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    _seed_mailboxes(store, ["a@example.com", "b@example.com", "c@example.com"], label="原始备注")
    gw = MaildeskScopedGateway(store=store)

    t1 = store.create_mail_tag("  High   Quality ", color="emerald")
    assert t1["name"] == "High Quality"
    # Case-insensitive & collapsed-whitespace duplicate rejected.
    with pytest.raises(ValueError):
        store.create_mail_tag("high quality", color="blue")
    # Invalid color rejected.
    with pytest.raises(ValueError):
        store.create_mail_tag("BadColor", color="#ff0000")

    t2 = store.create_mail_tag("Tier2", color="amber")
    t1_upd = store.update_mail_tag(t1["id"], name="Tier1", color="blue")
    assert t1_upd["name"] == "Tier1"
    assert t1_upd["color"] == "blue"

    # Batch add succeeds atomically.
    res = store.batch_update_mail_account_tags(
        emails=["a@example.com", "b@example.com"],
        add_tag_ids=[t1["id"]],
    )
    assert res["updated_emails"] == 2
    assert res["added_links"] == 2

    # Batch with missing email MUST roll back completely (no partial write to c@example.com).
    with pytest.raises(KeyError):
        store.batch_update_mail_account_tags(
            emails=["c@example.com", "missing@example.com"],
            add_tag_ids=[t2["id"]],
        )
    assert store.get_mail_tags_map(["c@example.com"])["c@example.com"] == []

    # Filtering & pagination total remain consistent.
    filtered = gw.list_cached_accounts(tag_ids=[t1["id"]], limit=1, offset=0)
    assert filtered["total"] == 2
    assert len(filtered["accounts"]) == 1
    # `mail_accounts.label` remains untouched remark.
    assert filtered["accounts"][0]["label"] == "原始备注"
    assert [t["name"] for t in filtered["accounts"][0]["tags"]] == ["Tier1"]

    # Empty / unknown tag filter rejected loudly.
    with pytest.raises(ValueError):
        gw.list_cached_accounts(tag_ids=["nonexistent_tag"])
    with pytest.raises(ValueError):
        gw.list_cached_accounts(tag_ids=[""])

    # Deleting tag detaches links only; never deletes mailboxes.
    del_res = store.delete_mail_tag(t1["id"])
    assert del_res["deleted"] is True
    assert del_res["detached_count"] == 2
    assert gw.list_cached_accounts()["total"] == 3


def test_system_tag_priority_pause_overrides_prefer(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    _seed_mailboxes(store, ["a@example.com", "b@example.com", "c@example.com"])
    tags = {t["name"]: t["id"] for t in store.list_mail_tags()}
    assert "优先使用" in tags and "暂停使用" in tags

    # a has BOTH prefer & pause -> pause MUST win (excluded!).
    store.set_mail_account_tags("a@example.com", [tags["优先使用"], tags["暂停使用"]])
    # c has prefer -> MUST be picked before untagged b!
    store.set_mail_account_tags("c@example.com", [tags["优先使用"]])

    first = store.acquire_mail_lease_atomic(target_scope="example.com", site_key="example.com", run_id="r1")
    assert first["email"] == "c@example.com"
    second = store.acquire_mail_lease_atomic(target_scope="example.com", site_key="example.com", run_id="r2")
    assert second["email"] == "b@example.com"
    third = store.acquire_mail_lease_atomic(target_scope="example.com", site_key="example.com", run_id="r3")
    assert third["exhausted"] is True


# ---------------------------------------------------------------------------
# 3. Cross-connection concurrency, specific_email, auto-create race, lease release
# ---------------------------------------------------------------------------
def test_two_independent_db_connections_concurrent_lease(tmp_path: Path) -> None:
    store1 = HostStateStore(data_dir=tmp_path)
    store2 = HostStateStore(data_dir=tmp_path)
    _seed_mailboxes(store1, ["only1@example.com"])

    def _try_specific(s: HostStateStore, rid: str):
        try:
            return ("ok", s.acquire_mail_lease_atomic(
                target_scope="target.org",
                site_key="target.org",
                purpose="register",
                specific_email="only1@example.com",
                run_id=rid,
            ))
        except MailSiteUsageConflictError as exc:
            return ("conflict", str(exc))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_try_specific, store1, "run_A")
        f2 = pool.submit(_try_specific, store2, "run_B")
        results = [f1.result(), f2.result()]

    oks = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(oks) == 1
    assert len(conflicts) == 1

    # Pool exhaustion returns exhausted (never double-allocating same email).
    with pytest.raises(MailSiteUsageConflictError):
        store2.acquire_mail_lease_atomic(
            site_key="target.org",
            purpose="register",
            specific_email="only1@example.com",
            run_id="run_C",
        )


def test_auto_create_race_cleanup_and_temp_lease_release(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store=store)
    _seed_mailboxes(store, ["race@domain.test"])
    # Pre-occupy race@domain.test on target.test.
    r0 = store.acquire_mail_lease_atomic(site_key="target.test", specific_email="race@domain.test", run_id="r0")
    assert r0["usage_id"]

    # Releasing temp OTP lease MUST NOT release site usage!
    rel = store.release_mail_lease(r0["lease_id"])
    assert rel["released"] is True
    assert rel["active_site_usages_kept"] == 1
    with pytest.raises(MailSiteUsageConflictError):
        store.acquire_mail_lease_atomic(site_key="target.test", specific_email="race@domain.test", run_id="r1")

    # Different site or different purpose IS allowed.
    other_site = store.acquire_mail_lease_atomic(site_key="other.test", specific_email="race@domain.test", run_id="r2")
    assert other_site["usage_id"]
    other_purpose = store.acquire_mail_lease_atomic(
        site_key="target.test", purpose="bind", specific_email="race@domain.test", run_id="r3"
    )
    assert other_purpose["usage_id"]

    # Auto-created domain address losing a race triggers cleanup & raises conflict.
    fake_provider = {"id": "cf_1", "host": "domain.test", "base_url": "https://cf.test", "enabled": True, "auto_create_on_lease": True}
    with patch.object(gw, "_select_auto_create_cf_provider", return_value=fake_provider), patch.object(
        gw, "create_cf_email_address", new=AsyncMock(return_value={"email": "race@domain.test", "address_id": 99})
    ), patch.object(gw, "_cleanup_race_created_address", new=AsyncMock(return_value=True)) as mock_cleanup:
        with pytest.raises(MailSiteUsageConflictError):
            asyncio.run(gw.lease_address(provider="domain", site_key="target.test", purpose="register", run_id="r_race"))
        mock_cleanup.assert_awaited_once()


def test_domain_lease_prefers_idle_local_pool_before_auto_create(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store=store)
    now = time.time()
    with store._lock, store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts
                (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
            VALUES ('idle@pool.test', 'domain', 'cf_temp_email', 'pool.test', 'local', 'ready', '', 1, ?)
            """,
            (now,),
        )
    fake_provider = {
        "id": "cf_1",
        "host": "pool.test",
        "base_url": "https://cf.test",
        "enabled": True,
        "auto_create_on_lease": True,
    }
    with patch.object(gw, "_select_auto_create_cf_provider", return_value=fake_provider), patch.object(
        gw, "create_cf_email_address", new=AsyncMock(return_value={"email": "new@pool.test", "address_id": 100})
    ) as mock_create:
        first = asyncio.run(
            gw.lease_address(provider="domain", domain="pool.test", site_key="app.test", run_id="r_pool_1")
        )
        assert first["email"] == "idle@pool.test"
        assert first["auto_created"] is False
        mock_create.assert_not_awaited()

        # Once the local idle pool is exhausted, auto-create fires cleanly.
        second = asyncio.run(
            gw.lease_address(provider="domain", domain="pool.test", site_key="app.test", run_id="r_pool_2")
        )
        assert second["email"] == "new@pool.test"
        assert second["auto_created"] is True
        mock_create.assert_awaited_once()


# ---------------------------------------------------------------------------
# 4. State machine: reserved / registered / unknown / failed / resume / late report
# ---------------------------------------------------------------------------
def test_site_usage_state_machine_and_delete_reimport(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    _seed_mailboxes(store, ["u1@example.com"])

    # Legacy natural language scope keeps old lease behavior with site_dedup_enabled=False.
    legacy = store.acquire_mail_lease_atomic(target_scope="临时测试任务")
    assert legacy["site_dedup_enabled"] is False
    assert legacy["usage_id"] == ""

    # Structured site_key reserves email.
    alloc = store.acquire_mail_lease_atomic(
        target_scope="https://www.acme.co.uk",
        site_key="https://www.acme.co.uk",
        purpose="register",
        run_id="run_1",
    )
    assert alloc["site_key"] == "acme.co.uk"
    assert alloc["first_allocated"] is True
    assert alloc["reused"] is False
    uid = alloc["usage_id"]

    # Same-run resume returns exact same record.
    resume = store.acquire_mail_lease_atomic(
        site_key="acme.co.uk",
        purpose="register",
        run_id="run_1",
    )
    assert resume["reused"] is True
    assert resume["usage_id"] == uid

    # Unauthorized other task cannot report.
    with pytest.raises(PermissionError):
        store.report_mail_site_usage(usage_id=uid, status="registered", run_id="run_evil", actor="task")

    # Timeout/stop transitions `reserved` -> `unknown` (NEVER `failed`!).
    changed = store.mark_run_reserved_usages_unknown("run_1")
    assert changed == 1
    assert store.get_mail_site_usage(uid)["status"] == "unknown"
    # `unknown` still blocks cross-run reuse!
    with pytest.raises(MailSiteUsageConflictError):
        store.acquire_mail_lease_atomic(site_key="acme.co.uk", specific_email="u1@example.com", run_id="run_2")

    # Task `failed` without evidence rejected.
    with pytest.raises(ValueError):
        store.report_mail_site_usage(usage_id=uid, status="failed", run_id="run_1", actor="task")

    # Confirmed `failed` with evidence preserves history & allows retry creating NEW row.
    f_res = store.report_mail_site_usage(
        usage_id=uid, status="failed", run_id="run_1", actor="task", evidence="HTTP 422 email rejected before signup"
    )
    assert f_res["updated"] is True
    assert f_res["usage"]["status"] == "failed"

    retry = store.acquire_mail_lease_atomic(site_key="acme.co.uk", specific_email="u1@example.com", run_id="run_2")
    assert retry["usage_id"] != uid
    uid2 = retry["usage_id"]

    # Mark registered -> terminal state locked against late/same-task downgrades.
    reg = store.report_mail_site_usage(usage_id=uid2, status="registered", run_id="run_2", actor="task")
    assert reg["updated"] is True
    assert reg["usage"]["registered_at"] is not None

    for attempted in ("failed", "unknown", "reserved"):
        late = store.report_mail_site_usage(
            usage_id=uid2,
            status=attempted,
            run_id="run_2",
            actor="task",
            evidence="late timeout / model says failed",
        )
        assert late["updated"] is False
        assert late["reason"] == "terminal_state_locked"
        assert store.get_mail_site_usage(uid2)["status"] == "registered"

    # Empty `run_id` MUST be rejected for `actor="task"` (no permissive branch).
    with pytest.raises(PermissionError):
        store.report_mail_site_usage(usage_id=uid2, status="failed", run_id="", actor="task", evidence="x")

    # Failed row is also locked against task resurrection back to registered/unknown/reserved.
    for attempted in ("registered", "unknown", "reserved"):
        res_fail_lock = store.report_mail_site_usage(
            usage_id=uid, status=attempted, run_id="run_1", actor="task"
        )
        assert res_fail_lock["updated"] is False
        assert res_fail_lock["reason"] == "terminal_state_locked"
        assert store.get_mail_site_usage(uid)["status"] == "failed"

    # Operator override of `registered` requires explicit reason note/evidence.
    with pytest.raises(ValueError):
        store.report_mail_site_usage(
            usage_id=uid2, status="unknown", actor="operator", allow_manual_override=True
        )
    ov = store.report_mail_site_usage(
        usage_id=uid2,
        status="unknown",
        actor="operator",
        allow_manual_override=True,
        note="verified manually needs recheck",
    )
    assert ov["updated"] is True
    assert ov["usage"]["status"] == "unknown"
    # Task cannot regress `unknown` back to `reserved`.
    back_res = store.report_mail_site_usage(
        usage_id=uid2, status="reserved", run_id="run_2", actor="task"
    )
    assert back_res["updated"] is False
    assert back_res["reason"] == "invalid_backward_transition"
    # Re-lock as registered for remaining history checks.
    assert store.report_mail_site_usage(
        usage_id=uid2, status="registered", actor="operator", allow_manual_override=True
    )["updated"] is True

    # History retains BOTH failed and registered rows.
    hist = store.list_mail_site_usages(email="u1@example.com", site_key="acme.co.uk")
    assert hist["total"] == 2

    # Deleting mailbox preserves usage history so re-importing cannot silently double-register!
    del_rep = store.delete_mailbox_with_report("u1@example.com")
    assert del_rep["deleted"] is True
    assert del_rep["preserved_usage_count"] == 2
    _seed_mailboxes(store, ["u1@example.com"])
    with pytest.raises(MailSiteUsageConflictError):
        store.acquire_mail_lease_atomic(site_key="acme.co.uk", specific_email="u1@example.com", run_id="run_3")


def test_dirty_duplicate_active_rows_fail_loudly_on_unique_index(tmp_path: Path) -> None:
    db_file = tmp_path / "dirty.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE mail_site_usages (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            site_key TEXT NOT NULL,
            purpose TEXT NOT NULL DEFAULT 'register',
            status TEXT NOT NULL DEFAULT 'reserved'
        );
        INSERT INTO mail_site_usages VALUES ('u1', 'dup@example.com', 'x.com', 'register', 'reserved');
        INSERT INTO mail_site_usages VALUES ('u2', 'dup@example.com', 'x.com', 'register', 'registered');
        """
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            CREATE UNIQUE INDEX idx_mail_site_usages_active_unique
                ON mail_site_usages(email, site_key, purpose)
                WHERE status IN ('reserved', 'registered', 'unknown')
            """
        )
    conn.close()


# ---------------------------------------------------------------------------
# 5. API end-to-end, Backup/Restore compatibility, and Watchdog tool registration
# ---------------------------------------------------------------------------
def test_mail_tags_and_usage_api_and_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store: HostStateStore = app.state.store
    _seed_mailboxes(store, ["api1@example.com", "api2@example.com"])

    # Watchdog knows about `mail_report_usage`.
    assert TOOL_RISK_CLASS["mail_report_usage"] == "state_change"
    assert evaluate_action_gate("mail_report_usage", {"usage_id": "x", "status": "registered"}, config=WatchdogConfig()).decision != "block"

    with TestClient(app) as client:
        # Create, duplicate conflict, rename
        r_tag = client.post("/api/mail/tags", json={"name": "BatchA", "color": "blue"})
        assert r_tag.status_code == 200
        tag_id = r_tag.json()["tag"]["id"]
        assert client.post("/api/mail/tags", json={"name": "batcha", "color": "rose"}).status_code == 409

        # Batch attach
        r_batch = client.post(
            "/api/mail/accounts/tags/batch",
            json={"emails": ["api1@example.com"], "add_tag_ids": [tag_id]},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["added_links"] == 1

        # Filter accounts by tag
        r_list = client.get(f"/api/mail/accounts?tag_ids={tag_id}")
        assert r_list.status_code == 200
        assert r_list.json()["total"] == 1
        assert r_list.json()["accounts"][0]["email"] == "api1@example.com"

        # Lease with site_key & conflict on second attempt
        r_lease = client.post(
            "/api/mail/lease",
            json={"site_key": "https://www.service.test", "purpose": "register", "specific_email": "api1@example.com", "run_id": "r_api"},
        )
        assert r_lease.status_code == 200
        usage_id = r_lease.json()["usage_id"]
        lease_id = r_lease.json()["lease_id"]
        assert r_lease.json()["site_key"] == "service.test"

        # Release temporary lease -> still 409 Conflict for same site/purpose!
        assert client.post(f"/api/mail/leases/{lease_id}/release").status_code == 200
        r_dup = client.post(
            "/api/mail/lease",
            json={"site_key": "service.test", "purpose": "register", "specific_email": "api1@example.com", "run_id": "r_api_2"},
        )
        assert r_dup.status_code == 409

        # Operator reports registered via API
        r_rep = client.post(f"/api/mail/site-usages/{usage_id}/report", json={"status": "registered", "note": "manual ok"})
        assert r_rep.status_code == 200
        assert r_rep.json()["usage"]["status"] == "registered"

        # Backup export & restore into a brand new store (replace + merge + legacy backup compat!)
        exported = export_encrypted_backup(store, password="BackupPassword!123")
        restore_dir = tmp_path / "restored"
        restore_store = HostStateStore(data_dir=restore_dir)
        import_encrypted_backup(restore_store, bundle=exported["bundle"], password="BackupPassword!123", mode="replace")
        restored_tags = {t["name"]: t["id"] for t in restore_store.list_mail_tags()}
        assert "BatchA" in restored_tags
        restored_usages = restore_store.list_mail_site_usages(email="api1@example.com")
        assert restored_usages["total"] == 1
        assert restored_usages["usages"][0]["status"] == "registered"

        # Legacy backup lacking mail_tags / mail_site_usages MUST NOT wipe existing tags/usages!
        legacy_bundle = seal_backup_payload(
            {
                "schema": "jinghong_backup_v1",
                "exported_at": time.time(),
                "providers": [],
                "vault_entries": [],
                "documents": [],
                "sources": [],
                "browser_profiles": [],
                "proxies": [],
                "settings": {},
            },
            "BackupPassword!123",
        )
        import_encrypted_backup(restore_store, bundle=legacy_bundle, password="BackupPassword!123", mode="replace")
        assert restore_store.list_mail_site_usages(email="api1@example.com")["total"] == 1
        assert any(t["name"] == "BatchA" for t in restore_store.list_mail_tags())
        # Ensure backup payload does NOT embed raw mailbox credentials.
        assert "refresh_token" not in json.dumps(exported)


# ---------------------------------------------------------------------------
# 6. Agent local mailbox/tag tools, placeholder restoration, and quick references
# ---------------------------------------------------------------------------
def test_agent_mail_list_read_and_quick_references(tmp_path: Path) -> None:
    from unittest.mock import MagicMock
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
    from host.llm_gateway import UnifiedLLMGateway
    from host.orchestrator_tool_schema import get_workbench_tools_schema
    from host.watchdog import SystemWatchdog

    store = HostStateStore(data_dir=tmp_path)
    _seed_mailboxes(store, ["vip1@outlook.com", "bulk2@domain.test"], label="测试邮箱")
    with store._lock, store._connect() as conn:
        conn.execute(
            "UPDATE mail_accounts SET source='domain', kind='cf_worker', label='CF Bulk' WHERE email='bulk2@domain.test'"
        )
    t_vip = store.create_mail_tag(name="VIP", color="emerald")["id"]
    t_gh = store.create_mail_tag(name="GitHub", color="blue")["id"]
    store.batch_update_mail_account_tags(emails=["vip1@outlook.com"], add_tag_ids=[t_vip, t_gh])
    store.batch_update_mail_account_tags(emails=["bulk2@domain.test"], add_tag_ids=[t_gh])

    # 1) Tool schemas and Watchdog risk classification / action gate.
    tool_names = {t.get("name") or (t.get("function") or {}).get("name") for t in get_workbench_tools_schema()}
    assert "mail_list_accounts" in tool_names
    assert "mail_read_messages" in tool_names
    assert TOOL_RISK_CLASS["mail_list_accounts"] == "read_only"
    assert TOOL_RISK_CLASS["mail_read_messages"] == "read_only"
    for mode in ("protect", "strict"):
        cfg = WatchdogConfig(mode=mode, action_gate=True)
        assert evaluate_action_gate("mail_list_accounts", {}, config=cfg).decision == "allow"
        assert evaluate_action_gate("mail_read_messages", {"email": "[EMAIL_A]"}, config=cfg).decision == "allow"

    gw = MaildeskScopedGateway(store)
    wd = SystemWatchdog(store=store)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=MagicMock(),
        mail_gw=gw,
        llm_gw=UnifiedLLMGateway(watchdog=wd),
        event_broadcaster=lambda *a, **kw: None,
        watchdog=wd,
    )
    run = ActiveRunState(run_id="r_mail_tools", title="Mail Tools Test", provider_id="p_test")

    # 2) mail_list_accounts returns local accounts + all tags + counts without leaking secrets.
    listed = asyncio.run(orch._execute_tool(run, "mail_list_accounts", {"include_tags": [t_vip]}))
    assert listed["ok"] is True
    assert listed["total"] == 1
    assert listed["accounts"][0]["email"] == "vip1@outlook.com"
    assert {t["name"] for t in listed["accounts"][0]["tags"]} == {"VIP", "GitHub"}
    assert {t["name"] for t in listed["tags"]} >= {"VIP", "GitHub"}
    dumped = json.dumps(listed, ensure_ascii=False)
    assert "refresh_token" not in dumped
    assert "app_password" not in dumped
    assert "jwt_enc" not in dumped

    # 3) Watchdog redacts listed emails to [EMAIL_*] and restores them transparently into mail_read_messages & mail_lease_address.
    orch._record_runtime_watchdog_secrets(run, "mail_list_accounts", listed, tool_args={})
    scope = orch._prepare_watchdog_scope(run)
    vis_listed, _ = orch.watchdog.inspect_outbound(
        listed, scope=scope, target="tool_result:mail_list_accounts", source_trust="trusted_operator"
    )
    email_ph = vis_listed["accounts"][0]["email"]
    assert email_ph.startswith("[EMAIL_")
    assert "vip1@outlook.com" not in json.dumps(vis_listed, ensure_ascii=False)

    fake_msgs = [
        {"id": "m1", "subject": "Welcome", "primary_code": "", "primary_link": ""},
        {
            "id": "m2",
            "subject": "Login Link",
            "primary_code": "654321",
            "primary_link": "https://github.com/login/magic?token=gh_magic_1234567890",
        },
    ]
    with patch.object(gw, "fetch_messages", new=AsyncMock(return_value=fake_msgs)) as mock_fetch:
        read_res = asyncio.run(
            orch._execute_tool(run, "mail_read_messages", {"email": email_ph, "top": 5, "subject_keyword": "Login"})
        )
        assert read_res["ok"] is True
        assert read_res["email"] == "vip1@outlook.com"
        assert read_res["count"] == 2
        assert read_res["primary_code"] == "654321"
        assert read_res["primary_link"] == "https://github.com/login/magic?token=gh_magic_1234567890"
        mock_fetch.assert_awaited_once()
        assert mock_fetch.await_args.args[0] == "vip1@outlook.com"

    lease_res = asyncio.run(
        orch._execute_tool(
            run,
            "mail_lease_address",
            {"specific_email": email_ph, "site_key": "github.com", "target_scope": "github"},
        )
    )
    assert lease_res["email"] == "vip1@outlook.com"
    assert lease_res["site_key"] == "github.com"

    # 4) Operator quick references: mail & mail_tag resolution + pre-registration in WatchdogScope.
    run2 = ActiveRunState(run_id="r_mail_refs", title="Quick Ref Test", provider_id="p_test")
    picked = orch._accept_reference_picks(
        run2,
        [
            {"id": "vip1@outlook.com", "kind": "mail"},
            {"id": t_gh, "kind": "mail_tag"},
        ],
    )
    assert len(picked) == 2
    mail_ref = next(r for r in picked if r["kind"] == "mail")
    tag_ref = next(r for r in picked if r["kind"] == "mail_tag")
    assert mail_ref["id"] == "vip1@outlook.com"
    assert set(mail_ref.get("tags") or []) == {"VIP", "GitHub"}
    assert tag_ref["id"] == t_gh
    assert tag_ref["label"] == "GitHub"

    lines = orch._format_operator_ref_lines(picked, run2)
    joined_lines = "\n".join(lines)
    assert "vip1@outlook.com" in joined_lines
    assert "mail_read_messages" in joined_lines
    assert t_gh in joined_lines
    assert "mail_list_accounts" in joined_lines

    # Operator-picked mailbox is pre-registered in WatchdogScope so its placeholder immediately restores in mail_read_messages.
    vis_prompt, _ = orch.watchdog.inspect_outbound(
        {"content": joined_lines},
        scope=orch._prepare_watchdog_scope(run2),
        target="user_message",
        source_trust="trusted_operator",
    )
    assert "vip1@outlook.com" not in vis_prompt["content"]
    picked_ph = run2.watchdog_scope._value_to_placeholder["vip1@outlook.com"]
    restored_read_args = orch.watchdog.restore_tool_args(
        "mail_read_messages", {"email": picked_ph}, scope=run2.watchdog_scope, run_id=run2.run_id
    )
    assert restored_read_args["email"] == "vip1@outlook.com"

    # 5) Site-occupancy queries & filters: mail_list_accounts(site_key / unused_for_site / usage_status / include_site_usages) + mail_list_site_usages!
    assert "mail_list_site_usages" in tool_names
    assert TOOL_RISK_CLASS["mail_list_site_usages"] == "read_only"
    for mode in ("protect", "strict"):
        assert evaluate_action_gate("mail_list_site_usages", {"site_key": "github.com"}, config=WatchdogConfig(mode=mode, action_gate=True)).decision == "allow"

    # Seed 4 sites on vip1@outlook.com (more than recent_sites cap of 3) to test full site_usages retrieval.
    for site_dom, st in (
        ("openai.com", "registered"),
        ("stripe.com", "registered"),
        ("cloudflare.com", "unknown"),
        ("linear.app", "failed"),
    ):
        a_u = store.acquire_mail_lease_atomic(
            site_key=site_dom, specific_email="vip1@outlook.com", run_id=f"r_seed_{site_dom}"
        )
        if st == "registered":
            store.report_mail_site_usage(usage_id=a_u["usage_id"], status="registered", run_id=f"r_seed_{site_dom}", actor="task")
        elif st == "unknown":
            store.mark_run_reserved_usages_unknown(f"r_seed_{site_dom}")
        elif st == "failed":
            store.report_mail_site_usage(
                usage_id=a_u["usage_id"], status="failed", run_id=f"r_seed_{site_dom}", actor="task", evidence="422 rejected"
            )

    # Filter mailboxes occupied on github.com -> only vip1@outlook.com (from step 3 lease).
    by_site = asyncio.run(orch._execute_tool(run, "mail_list_accounts", {"site_key": "https://www.github.com/"}))
    assert by_site["total"] == 1
    assert by_site["accounts"][0]["email"] == "vip1@outlook.com"

    # Filter mailboxes UNUSED on github.com -> only bulk2@domain.test!
    unused_gh = asyncio.run(orch._execute_tool(run, "mail_list_accounts", {"unused_for_site": "github.com"}))
    assert unused_gh["total"] == 1
    assert unused_gh["accounts"][0]["email"] == "bulk2@domain.test"

    # Filter mailboxes UNUSED on linear.app -> BOTH (since vip1's linear.app row is `failed`, not active!).
    unused_lin = asyncio.run(orch._execute_tool(run, "mail_list_accounts", {"unused_for_site": "linear.app"}))
    assert unused_lin["total"] == 2

    # include_site_usages=True returns ALL 5 site usage rows (not truncated to 3).
    with_full = asyncio.run(
        orch._execute_tool(run, "mail_list_accounts", {"search": "vip1", "include_site_usages": True})
    )
    assert len(with_full["accounts"][0]["site_usages"]) == 5

    # mail_list_site_usages supports Watchdog [EMAIL_*] placeholder restoration AND status='active'.
    active_usages = asyncio.run(
        orch._execute_tool(run, "mail_list_site_usages", {"email": email_ph, "status": "active"})
    )
    assert active_usages["ok"] is True
    assert active_usages["total"] == 4  # github(reserved) + openai(registered) + stripe(registered) + cloudflare(unknown)
    assert all(u["status"] != "failed" for u in active_usages["usages"])

    # Query by site_key returns the matching mailbox and registers it in WatchdogScope for follow-up tool calls.
    by_openai = asyncio.run(orch._execute_tool(run2, "mail_list_site_usages", {"site_key": "openai.com"}))
    assert by_openai["total"] == 1
    assert by_openai["usages"][0]["email"] == "vip1@outlook.com"
    orch._record_runtime_watchdog_secrets(run2, "mail_list_site_usages", by_openai, tool_args={"site_key": "openai.com"})
    vis_openai, _ = orch.watchdog.inspect_outbound(
        by_openai, scope=orch._prepare_watchdog_scope(run2), target="tool_result:mail_list_site_usages", source_trust="trusted_operator"
    )
    assert vis_openai["usages"][0]["email"].startswith("[EMAIL_")

    # Operator quick reference for vip1@outlook.com now includes site-occupancy context immediately!
    picked_with_usage = orch._accept_reference_picks(run2, [{"id": "vip1@outlook.com", "kind": "mail"}])
    usage_ref_lines = "\n".join(orch._format_operator_ref_lines(picked_with_usage, run2))
    assert "站点占用:" in usage_ref_lines
    assert "共 4 个活跃占用" in usage_ref_lines

    # Operator mail reference unlocks `mail_ext` stage tools automatically on turn 1.
    all_schema = get_workbench_tools_schema()
    turn_names = {t["name"] for t in orch._resolve_turn_tools_schema(run2, all_schema)}
    assert {"mail_list_accounts", "mail_list_site_usages", "mail_read_messages", "mail_wait_verification", "mail_lease_address", "mail_report_usage"} <= turn_names


def test_large_mailbox_pool_indexes_and_fast_lease_selection(tmp_path: Path) -> None:
    """Verify covering indexes, single-transaction list_cached_accounts, and fast two-phase lease selection."""
    store = HostStateStore(tmp_path / "data")
    now = time.time()
    # Seed 2,500 accounts across sources + statuses
    rows = [
        (f"bulk{i:04d}@hotmail.com", "hotmail", "microsoft", "", "", "ready", "", 1, now - i)
        for i in range(2400)
    ] + [
        (f"bad{i:03d}@hotmail.com", "hotmail", "microsoft", "", "", "invalid", "err", 1, now - 3000 - i)
        for i in range(50)
    ] + [
        (f"dom{i:03d}@example.org", "domain", "cf_temp_email", "", "", "ready", "", 1, now - 4000 - i)
        for i in range(50)
    ]
    with store._connect() as conn:
        conn.executemany(
            "INSERT INTO mail_accounts (email, source, kind, master_email, label, status, last_error, has_token, synced_at) VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        idx_names = {
            r[1]
            for r in conn.execute("PRAGMA index_list(mail_accounts)").fetchall()
        }
        assert "idx_mail_accounts_source_status_token_synced" in idx_names
        assert "idx_mail_accounts_status_token_synced" in idx_names
        assert "idx_mail_accounts_kind" in idx_names

    # Tag one preferred account and one paused account
    tags = {t["id"]: t for t in store.list_mail_tags()}
    prefer_id = next(tid for tid, t in tags.items() if t["name"] == "优先使用")
    pause_id = next(tid for tid, t in tags.items() if t["name"] == "暂停使用")
    store.set_mail_account_tags("bulk1234@hotmail.com", [prefer_id])
    store.set_mail_account_tags("bulk0000@hotmail.com", [pause_id])

    gw = MaildeskScopedGateway(store)
    page_all = gw.list_cached_accounts(limit=25, offset=0)
    assert page_all["total"] == 2500
    assert page_all["counts"]["microsoft"] == 2450
    assert page_all["counts"]["domain"] == 50
    assert len(page_all["accounts"]) == 25

    page_ready = gw.list_cached_accounts(source="microsoft", status="ready", limit=25, offset=0)
    assert page_ready["total"] == 2400

    # Phase A picks preferred account first regardless of strategy
    l1 = store.acquire_mail_lease_atomic(target_scope="scale.example", strategy="random")
    assert l1["email"] == "bulk1234@hotmail.com"

    # Phase B skips paused account (`bulk0000@hotmail.com`) and picks via fast sequential/random index
    l2 = store.acquire_mail_lease_atomic(target_scope="scale.example", strategy="sequential")
    assert l2["email"] == "bulk0001@hotmail.com"

    l3 = store.acquire_mail_lease_atomic(target_scope="scale.example", strategy="random")
    assert l3["email"] not in ("bulk0000@hotmail.com", "bulk1234@hotmail.com", "bulk0001@hotmail.com")
    assert l3["email"].endswith(("@hotmail.com", "@example.org"))

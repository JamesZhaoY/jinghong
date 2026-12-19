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

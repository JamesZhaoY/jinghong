"""Tests for async route event-loop offloading, SQLite cache tuning, metrics, and compaction."""

from __future__ import annotations

import asyncio
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from host.app import create_workbench_app
from host.state_db import HostStateStore


_CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"


def _make_async_client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/",
        headers={"X-Requested-With": "jinghong"},
    )


def test_sqlite_cache_size_and_temp_store_pragmas(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    try:
        with store._connect() as conn:
            cache_size = int(conn.execute("PRAGMA cache_size;").fetchone()[0])
            temp_store = int(conn.execute("PRAGMA temp_store;").fetchone()[0])
        assert cache_size == -16000
        assert temp_store == 2  # MEMORY

        # Reopening after connection reset must re-apply the exact same PRAGMAs.
        store.reset_connections()
        with store._connect() as conn:
            assert int(conn.execute("PRAGMA cache_size;").fetchone()[0]) == -16000
            assert int(conn.execute("PRAGMA temp_store;").fetchone()[0]) == 2

        with store._connect_mail_vault() as vconn:
            assert int(vconn.execute("PRAGMA cache_size;").fetchone()[0]) == -4000
            assert int(vconn.execute("PRAGMA temp_store;").fetchone()[0]) == 2
    finally:
        store.reset_connections()


def test_get_db_metrics_reports_fragmentation_and_handles_missing_files(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    try:
        m0 = store.get_db_metrics()
        for key in (
            "db_size_bytes",
            "page_size",
            "page_count",
            "freelist_pages",
            "freelist_bytes",
            "mail_vault_size_bytes",
            "mail_vault_freelist_bytes",
        ):
            assert key in m0
            assert isinstance(m0[key], int)

        assert m0["db_size_bytes"] > 0
        assert m0["page_size"] > 0
        assert m0["page_count"] > 0
        assert m0["freelist_bytes"] == m0["freelist_pages"] * m0["page_size"]
        assert m0["mail_vault_size_bytes"] > 0

        # Calling get_db_metrics() must not inflate connection pool metrics.
        m0_again = store.get_db_metrics()
        assert m0_again["connections"] == m0["connections"]

        # Bulk insert + delete creates non-zero freelist pages reported live by get_db_metrics().
        big_payload = "x" * 4096
        with store._lock, store._connect() as conn:
            conn.executemany(
                "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                [(time.time(), "bench", "fill", f'{{"blob":"{big_payload}"}}') for _ in range(180)],
            )
            conn.execute("DELETE FROM audit_logs WHERE category = 'bench'")

        m_frag = store.get_db_metrics()
        assert m_frag["freelist_pages"] > 0
        assert m_frag["freelist_bytes"] == m_frag["freelist_pages"] * m_frag["page_size"]
        assert m_frag["freelist_bytes"] > 0
        assert m_frag["db_size_bytes"] >= m_frag["freelist_bytes"]

        # Missing mail_vault.db must be handled safely without raising or creating the file.
        store.reset_connections()
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{store.mail_vault_path}{suffix}")
            if p.exists():
                p.unlink()
        m_missing = store.get_db_metrics()
        assert m_missing["mail_vault_size_bytes"] == 0
        assert m_missing["mail_vault_freelist_bytes"] == 0
        assert not store.mail_vault_path.exists()
    finally:
        store.reset_connections()


def test_compact_database_reclaims_freelist_and_preserves_pooled_reads_writes(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    try:
        # Populate and delete large rows in both host_state.db and mail_vault.db.
        big_payload = "a" * 4096
        with store._lock, store._connect() as conn:
            conn.executemany(
                "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                [(time.time(), "compact_test", "insert", f'{{"pad":"{big_payload}"}}') for _ in range(220)],
            )
            conn.execute("DELETE FROM audit_logs WHERE category = 'compact_test'")

        big_cred = "k" * 4096
        with store._lock, store._connect_mail_vault() as vconn:
            vconn.executemany(
                "INSERT INTO mail_credentials (email, kind, cred_json, updated_at) VALUES (?, ?, ?, ?)",
                [(f"u{i}@example.com", "microsoft", f'{{"pad":"{big_cred}"}}', time.time()) for i in range(140)],
            )
            vconn.execute("DELETE FROM mail_credentials WHERE email LIKE 'u%@example.com'")

        # Establish a live thread-local pooled connection on a worker thread BEFORE compaction.
        worker_ready = threading.Event()
        worker_resume = threading.Event()
        worker_errors: list[BaseException] = []
        worker_post_ok: list[bool] = []

        def _worker() -> None:
            try:
                with store._connect() as wconn:
                    assert wconn.execute("SELECT 1").fetchone()[0] == 1
                with store._connect_mail_vault() as wvconn:
                    assert wvconn.execute("SELECT COUNT(*) FROM mail_credentials").fetchone()[0] == 0
                worker_ready.set()
                assert worker_resume.wait(timeout=5.0)
                # After compaction, the worker's stale pooled connection must transparently reopen.
                with store._connect() as wconn2:
                    assert int(wconn2.execute("PRAGMA cache_size;").fetchone()[0]) == -16000
                    wconn2.execute(
                        "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                        (time.time(), "post_compact", "worker_write", "{}"),
                    )
                with store._connect_mail_vault() as wvconn2:
                    wvconn2.execute(
                        "INSERT INTO mail_credentials (email, kind, cred_json, updated_at) VALUES (?, ?, ?, ?)",
                        ("after@example.com", "microsoft", '{"kind":"microsoft"}', time.time()),
                    )
                worker_post_ok.append(True)
            except BaseException as exc:
                worker_errors.append(exc)
                worker_ready.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert worker_ready.wait(timeout=5.0)
        assert not worker_errors

        before_metrics = store.get_db_metrics()
        assert before_metrics["freelist_pages"] > 0
        assert before_metrics["freelist_bytes"] > 0
        assert before_metrics["mail_vault_freelist_bytes"] > 0

        res = store.compact_database(include_mail_vault=True)
        assert res["ok"] is True
        assert res["before_freelist_pages"] > 0
        assert res["after_freelist_pages"] == 0
        assert res["before_freelist_bytes"] > 0
        assert res["after_freelist_bytes"] == 0
        assert res["reclaimed_bytes"] > 0
        assert res["after_size_bytes"] < res["before_size_bytes"]

        assert res["main"]["exists"] is True
        assert res["main"]["before_freelist_pages"] > 0
        assert res["main"]["after_freelist_pages"] == 0
        assert res["main"]["reclaimed_bytes"] > 0

        assert res["mail_vault"] is not None
        assert res["mail_vault"]["exists"] is True
        assert res["mail_vault"]["before_freelist_pages"] > 0
        assert res["mail_vault"]["after_freelist_pages"] == 0
        assert res["mail_vault"]["reclaimed_bytes"] > 0
        assert stat.S_IMODE(store.mail_vault_path.stat().st_mode) == 0o600

        after_metrics = store.get_db_metrics()
        assert after_metrics["freelist_pages"] == 0
        assert after_metrics["freelist_bytes"] == 0
        assert after_metrics["mail_vault_freelist_bytes"] == 0

        # Wake worker thread to verify cross-thread pooled connections recover cleanly.
        worker_resume.set()
        t.join(timeout=5.0)
        assert not worker_errors
        assert worker_post_ok == [True]

        # Main thread pooled read/write also works cleanly post-compaction.
        tag = store.create_mail_tag("post-compact-tag")
        assert tag["name"] == "post-compact-tag"
        assert any(row["name"] == "post-compact-tag" for row in store.list_mail_tags())
        with store._connect() as conn:
            assert int(conn.execute("PRAGMA cache_size;").fetchone()[0]) == -16000
            cnt = conn.execute("SELECT COUNT(*) FROM audit_logs WHERE category = 'post_compact'").fetchone()[0]
            assert cnt == 1

        # include_mail_vault=False skips mail vault cleanly.
        res_main_only = store.compact_database(include_mail_vault=False)
        assert res_main_only["ok"] is True
        assert res_main_only["mail_vault"] is None

        # Guard against calling compact_database() inside an active connection on the same thread.
        with store._connect():
            with pytest.raises(RuntimeError, match="VACUUM"):
                store.compact_database()
    finally:
        store.reset_connections()


@pytest.mark.asyncio
async def test_key_async_routes_offload_to_thread_and_preserve_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKBENCH_ENV", "development")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store: HostStateStore = app.state.store
    mail_gw = app.state.mail_gw

    loop_tid = threading.get_ident()
    orig_to_thread = asyncio.to_thread
    recorded_calls: list[tuple[str, int]] = []

    async def _spied_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        def _wrapped() -> Any:
            recorded_calls.append((getattr(func, "__name__", repr(func)), threading.get_ident()))
            return func(*args, **kwargs)

        return await orig_to_thread(_wrapped)

    monkeypatch.setattr(asyncio, "to_thread", _spied_to_thread)

    try:
        async with _make_async_client(app) as client:
            # 1. POST /api/mail/import (mail_import_accounts)
            recorded_calls.clear()
            csv_text = (
                "email,password,client_id,refresh_token,label\n"
                f"alice@outlook.com,Pass123,{_CLIENT_ID},rt_alpha,VIP\n"
                f"bob@outlook.com,Pass123,{_CLIENT_ID},rt_beta,Team\n"
            )
            r_imp = await client.post("mail/import", json={"raw_text": csv_text})
            assert r_imp.status_code == 200, r_imp.text
            imp_data = r_imp.json()
            assert imp_data["imported"] == 2
            assert len(recorded_calls) == 1
            assert recorded_calls[0][1] != loop_tid

            # Invalid mail import (>50 files) maps ValueError -> 400
            too_many_files = [{"filename": f"f{i}.csv", "content": "email\n"} for i in range(51)]
            r_imp_bad = await client.post("mail/import", json={"files": too_many_files})
            assert r_imp_bad.status_code == 400

            # 2. GET /api/mail/accounts (mail_list_accounts)
            recorded_calls.clear()
            r_list = await client.get("mail/accounts", params={"limit": 50})
            assert r_list.status_code == 200, r_list.text
            list_data = r_list.json()
            emails = {row["email"] for row in list_data["accounts"]}
            assert {"alice@outlook.com", "bob@outlook.com"} <= emails
            assert len(recorded_calls) == 1
            assert recorded_calls[0][1] != loop_tid

            # 3. POST /api/vault/entries + POST /api/vault/entries/batch-delete (vault_batch_delete)
            e1 = (
                await client.post(
                    "vault/entries",
                    json={"site": "example.com", "kind": "account", "label": "E1", "account": "u1", "secret": "sec1"},
                )
            ).json()["entry"]
            e2 = (
                await client.post(
                    "vault/entries",
                    json={"site": "example.com", "kind": "account", "label": "E2", "account": "u2", "secret": "sec2"},
                )
            ).json()["entry"]

            recorded_calls.clear()
            r_bdel = await client.post("vault/entries/batch-delete", json={"ids": [e1["id"], e2["id"], "missing"]})
            assert r_bdel.status_code == 200, r_bdel.text
            assert r_bdel.json() == {"deleted": 2, "requested": 3}
            assert len(recorded_calls) == 1  # grouped into a single thread hop
            assert recorded_calls[0][1] != loop_tid

            # 4. POST /api/providers + GET /api/providers (list_providers)
            recorded_calls.clear()
            r_pcreate = await client.post(
                "providers",
                json={
                    "name": "Offload Test",
                    "protocol": "openai_chat",
                    "base_url": "https://api.unit.invalid/v1",
                    "model": "gpt-test",
                    "api_key": "sk-test-offload-1234567890",
                },
            )
            assert r_pcreate.status_code == 200, r_pcreate.text
            assert len(recorded_calls) == 1  # upsert + list_provider_keys grouped into one hop
            assert recorded_calls[0][1] != loop_tid

            recorded_calls.clear()
            r_plist = await client.get("providers")
            assert r_plist.status_code == 200, r_plist.text
            provs = r_plist.json()["providers"]
            assert len(provs) == 1
            assert provs[0]["name"] == "Offload Test"
            assert len(provs[0]["key_items"]) == 1
            assert len(recorded_calls) == 1
            assert recorded_calls[0][1] != loop_tid

            # 5. GET /api/site-health (site_health_list)
            recorded_calls.clear()
            r_health = await client.get("site-health", params={"limit": 20})
            assert r_health.status_code == 200, r_health.text
            assert "stats" in r_health.json()
            assert isinstance(r_health.json()["stats"], list)
            assert len(recorded_calls) == 1
            assert recorded_calls[0][1] != loop_tid

            # 6. POST /api/system/db/compact (reclaims freelist + logs system/db_compact audit)
            big_blob = "z" * 4096
            with store._lock, store._connect() as conn:
                conn.executemany(
                    "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                    [(time.time(), "route_compact", "fill", f'{{"pad":"{big_blob}"}}') for _ in range(160)],
                )
                conn.execute("DELETE FROM audit_logs WHERE category = 'route_compact'")

            recorded_calls.clear()
            r_compact = await client.post("system/db/compact")
            assert r_compact.status_code == 200, r_compact.text
            cdata = r_compact.json()
            assert cdata["ok"] is True
            assert cdata["before_freelist_pages"] > 0
            assert cdata["after_freelist_pages"] == 0
            assert cdata["reclaimed_bytes"] > 0
            assert len(recorded_calls) == 1
            assert recorded_calls[0][1] != loop_tid

            audit = store.list_audit_logs(category="system", action="db_compact", limit=5)
            assert audit["total"] >= 1
            latest = audit["logs"][0]
            assert latest["category"] == "system"
            assert latest["action"] == "db_compact"
            assert latest["detail"]["reclaimed_bytes"] == cdata["reclaimed_bytes"]

            # 7. agent_sandbox.py 6 offloaded routes: browser profiles + agent folders
            recorded_calls.clear()
            r_bp_create = await client.post(
                "browser-profiles",
                json={"name": "US Shopper", "site": "example.com"},
            )
            assert r_bp_create.status_code == 200, r_bp_create.text
            bp_id = r_bp_create.json()["profile"]["id"]
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid

            recorded_calls.clear()
            r_bp_list = await client.get("browser-profiles")
            assert r_bp_list.status_code == 200
            assert any(p["id"] == bp_id for p in r_bp_list.json()["profiles"])
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid

            recorded_calls.clear()
            r_bp_del = await client.delete(f"browser-profiles/{bp_id}")
            assert r_bp_del.status_code == 200
            assert r_bp_del.json() == {"deleted": True, "id": bp_id}
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid
            assert (await client.delete(f"browser-profiles/{bp_id}")).status_code == 404

            recorded_calls.clear()
            r_fld_create = await client.post("agent/folders", json={"name": "Work"})
            assert r_fld_create.status_code == 200, r_fld_create.text
            fld_id = r_fld_create.json()["folder"]["id"]
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid

            recorded_calls.clear()
            r_fld_list = await client.get("agent/folders")
            assert r_fld_list.status_code == 200
            assert any(f["id"] == fld_id for f in r_fld_list.json()["folders"])
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid

            recorded_calls.clear()
            r_fld_del = await client.delete(f"agent/folders/{fld_id}")
            assert r_fld_del.status_code == 200
            assert r_fld_del.json() == {"deleted": True, "id": fld_id}
            assert len(recorded_calls) == 1 and recorded_calls[0][1] != loop_tid
            assert (await client.delete(f"agent/folders/{fld_id}")).status_code == 404

            # 8. Event loop stays responsive while a slow sync handler executes in worker thread.
            orig_list_cached = mail_gw.list_cached_accounts

            def _slow_list_cached(*args: Any, **kwargs: Any) -> dict[str, Any]:
                time.sleep(0.08)
                return orig_list_cached(*args, **kwargs)

            monkeypatch.setattr(mail_gw, "list_cached_accounts", _slow_list_cached)
            ticks = 0
            stop_ticks = False

            async def _ticker() -> None:
                nonlocal ticks
                while not stop_ticks:
                    ticks += 1
                    await asyncio.sleep(0.01)

            tick_task = asyncio.create_task(_ticker())
            try:
                r_slow = await client.get("mail/accounts")
                assert r_slow.status_code == 200
            finally:
                stop_ticks = True
                await tick_task
            assert ticks >= 3, f"Event loop appeared blocked during slow mail_list_accounts (ticks={ticks})"
    finally:
        store.reset_connections()


def test_suspend_connections_for_swap_recovers_pool_on_corrupt_mail_vault_and_reset_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any exception during pre-yield swap setup (e.g. corrupt mail_vault.db) must NEVER leave pool suspended."""
    store = HostStateStore(data_dir=tmp_path)
    store.update_settings({"humanize_default": "balanced"})
    store.reset_connections()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{store.mail_vault_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    store.mail_vault_path.write_bytes(b"definitely-not-a-sqlite-database" * 128)
    gen_before = store._conn_generation

    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        store.compact_database(include_mail_vault=True)

    assert store._pool_suspended is False
    assert store._swap_owner_tid is None
    assert store._conn_generation > gen_before

    # Another thread must immediately acquire a DB connection without hanging
    result: dict[str, Any] = {}
    done = threading.Event()

    def _probe_worker() -> None:
        try:
            with store._connect() as conn:
                result["ok"] = conn.execute("SELECT 1").fetchone()[0]
        except Exception as exc:  # pragma: no cover
            result["err"] = repr(exc)
        finally:
            done.set()

    t = threading.Thread(target=_probe_worker, daemon=True)
    t.start()
    assert done.wait(timeout=2.0), "subsequent thread deadlocked on _pool_suspended after compact failure"
    assert result == {"ok": 1}

    # Also verify recovery when reset_connections() itself raises before yield
    gen_before2 = store._conn_generation
    orig_reset = store.reset_connections

    def _boom_reset() -> None:
        raise RuntimeError("injected reset failure")

    monkeypatch.setattr(store, "reset_connections", _boom_reset)
    with pytest.raises(RuntimeError, match="injected reset failure"):
        with store.suspend_connections_for_swap():
            pass
    monkeypatch.setattr(store, "reset_connections", orig_reset)

    assert store._pool_suspended is False
    assert store._swap_owner_tid is None
    assert store._conn_generation > gen_before2
    with store._connect() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_task_policy_explicit_empty_clears_previous_overrides(tmp_path: Path) -> None:
    """Explicitly passing empty string ('Follow system default') clears previous humanize/chrome_os/browser_engine."""
    from host.task_policy import TaskOptions, resolve_options

    store = HostStateStore(data_dir=tmp_path)

    # 1. Explicit non-empty overrides stored
    r1, _ = resolve_options(
        store,
        TaskOptions.model_validate({"humanize": "off", "chrome_os": "linux", "browser_engine": "chrome"}),
        {},
        None,
    )
    assert r1["humanize"] == "off"
    assert r1["chrome_os"] == "linux"
    assert r1["browser_engine"] == "chrome"

    # 2. Omitted fields ({}) continue to inherit previous turn's overrides
    r2, _ = resolve_options(store, TaskOptions.model_validate({}), r1, None)
    assert r2["humanize"] == "off"
    assert r2["chrome_os"] == "linux"
    assert r2["browser_engine"] == "chrome"

    # 3. Explicit empty string for humanize clears ONLY humanize while preserving chrome_os & browser_engine
    r3, _ = resolve_options(store, TaskOptions.model_validate({"humanize": ""}), r2, None)
    assert r3["humanize"] == ""
    assert r3["chrome_os"] == "linux"
    assert r3["browser_engine"] == "chrome"

    # 4. Explicit empty strings for chrome_os and browser_engine clear them back to system default
    r4, _ = resolve_options(
        store,
        TaskOptions.model_validate({"chrome_os": "", "browser_engine": ""}),
        r3,
        None,
    )
    assert r4["humanize"] == ""
    assert r4["chrome_os"] == ""
    assert r4["browser_engine"] == ""

    # 5. Re-selecting an explicit value stores the new value cleanly
    r5, _ = resolve_options(store, TaskOptions.model_validate({"humanize": "balanced"}), r4, None)
    assert r5["humanize"] == "balanced"


@pytest.mark.asyncio
async def test_api_agent_start_clears_humanize_and_chrome_os_on_explicit_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end API flow: /api/agent/start with {'humanize': ''} clears prior 'off' back to system default."""
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    monkeypatch.setenv("WORKBENCH_ENV", "development")

    store = HostStateStore(data_dir=tmp_path)
    prov = store.upsert_provider(
        name="TaskPolicyMock",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        api_key="sk-test-policy-1234",
        model="gpt-4o-mini",
        is_default=True,
    )
    app = create_workbench_app(data_dir=tmp_path)
    orch = app.state.orchestrator

    async def _noop_loop(run: Any, *args: Any, **kwargs: Any) -> None:
        run.status = "completed"
        run.running_task = None
        orch._persist_run(run)

    monkeypatch.setattr(orch, "_agent_loop", _noop_loop)

    try:
        async with _make_async_client(app) as client:
            run_id = "run_policy_clear_test"
            for task_opts, exp_hz, exp_os in [
                ({"humanize": "off", "chrome_os": "linux"}, "off", "linux"),
                ({}, "off", "linux"),
                ({"humanize": ""}, "", "linux"),
                ({"chrome_os": ""}, "", ""),
                ({"humanize": "balanced"}, "balanced", ""),
            ]:
                resp = await client.post(
                    "agent/start",
                    json={
                        "run_id": run_id,
                        "prompt": "hello",
                        "provider_id": prov["id"],
                        "task_options": task_opts,
                    },
                )
                assert resp.status_code == 200, resp.text
                body = resp.json()
                assert body["task_policy"]["humanize"] == exp_hz
                assert body["task_policy"]["chrome_os"] == exp_os
                # Wait briefly for noop task to settle before next turn
                await asyncio.sleep(0.02)
    finally:
        store.reset_connections()

"""Unit and FastAPI integration tests for Visual Browser Profiles Manager."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from host.browser_profiles_service import (
    MAX_IMPORT_COOKIES,
    clone_profile,
    ensure_browser_profiles_extra_schema,
    export_cookies_format,
    get_enriched_profile,
    import_profile_cookies,
    list_enriched_profiles,
    mark_profile_used,
    parse_cookies_import,
    update_profile_meta,
)
from host.routes._ctx import AppContext
from host.routes.profiles import build_profiles_router
from host.state_db import HostStateStore


def _make_store(tmp_path: Path) -> HostStateStore:
    return HostStateStore(data_dir=tmp_path / "data")


def _make_test_app(
    store: HostStateStore,
    *,
    sandbox_rpc: AsyncMock | None = None,
    allocate_working_slot: AsyncMock | None = None,
    orchestrator: Any | None = None,
) -> tuple[FastAPI, AsyncMock, AsyncMock]:
    rpc_mock = sandbox_rpc or AsyncMock(return_value={"running": True, "session_id": "default"})
    alloc_mock = allocate_working_slot or AsyncMock(
        return_value={
            "slot": {
                "slot_id": 1,
                "mode": "custom_proxy",
                "proxy_url": "socks5h://proxy-gateway:10801",
                "geo_profile": {"ip": "203.0.113.10", "country_code": "US", "timezone": "America/New_York"},
            }
        }
    )
    docker_mgr = SimpleNamespace(
        sandbox_rpc=rpc_mock,
        allocate_working_slot=alloc_mock,
    )
    orch = orchestrator or SimpleNamespace(
        get_slot_id_for_session=lambda sid, run_id="": 1,
        register_session_slot=lambda *a, **kw: None,
        register_direct_browser=lambda *a, **kw: None,
        mark_browser_opened=lambda *a, **kw: None,
    )
    ctx = AppContext(
        store=store,
        cleanup_lock=asyncio.Lock(),
        hub=None,
        docker_mgr=docker_mgr,
        mail_gw=None,
        watchdog=None,
        llm_gw=None,
        remote_approval=None,
        orchestrator=orch,
        feishu_callback=None,
        feishu_ws=None,
        source_runner=None,
        rea_provisioner=None,
        rea_tools_provisioner=None,
        camoucat_provisioner=None,
        chrome_provisioner=None,
        app_updater=None,
        auth=None,
        web_dir=Path("."),
        image_exts={".png"},
        spawn_bg_task=lambda coro: asyncio.create_task(coro),
        get_novnc_http_client=lambda: None,
        resolve_sandbox_host_path=lambda *a, **kw: (Path("."), ""),
        format_hex_preview=lambda *a, **kw: "",
        clear_workspace=lambda *a, **kw: 0,
        build_zip_archive_bytes=lambda *a, **kw: (b"", {}),
        safe_archive_filename=lambda *a, **kw: "archive.zip",
    )
    app = FastAPI()
    app.include_router(build_profiles_router(ctx))
    return app, rpc_mock, alloc_mock


def test_schema_migration_idempotent(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    with store._connect() as conn:
        ensure_browser_profiles_extra_schema(conn)
        ensure_browser_profiles_extra_schema(conn)  # second run must be a no-op
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(browser_profiles)").fetchall()}
    for col in ("engine", "proxy_id", "vault_entry_id", "mail_email", "tags_json", "last_used_at"):
        assert col in cols


def test_enriched_list_filters_and_linked_non_secret_metadata(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    # Seed proxy, vault entry, mail account
    proxy_res = store.add_proxy_entries_bulk("socks5h://user:topsecretpass@198.51.100.5:1080 # US-Residential")
    assert proxy_res["added"] == 1
    proxy_id = store.list_proxies()[0]["id"]
    store.update_proxy_health(proxy_id, status="active", last_exit_ip="198.51.100.5", last_country="US", last_latency_ms=42.0)

    vault_entry = store.create_vault_entry(
        site="github.com",
        kind="account",
        label="GitHub Main",
        account="alice@example.com",
        secret="super-secret-password-999",
    )
    with store._connect(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
            VALUES (?, 'hotmail', 'microsoft', '', 'Work Mail', 'ready', '', 1, 1700000000.0)
            """,
            ("alice@outlook.com",),
        )

    p1 = store.upsert_browser_profile(
        name="GitHub US Chrome",
        site="github.com",
        proxy_region="us",
        locale="en-US",
        timezone="America/New_York",
        storage_state={
            "cookies": [{"name": "gh_sess", "value": "secret-cookie-val", "domain": ".github.com", "path": "/"}],
            "origins": [],
        },
        fingerprint={"os": "windows"},
    )
    p2 = store.upsert_browser_profile(
        name="X JP Camoucat",
        site="x.com",
        proxy_region="jp",
        locale="ja-JP",
        timezone="Asia/Tokyo",
    )

    updated1 = update_profile_meta(
        store,
        p1["id"],
        {
            "engine": "chrome",
            "proxy_id": proxy_id,
            "vault_entry_id": vault_entry["id"],
            "mail_email": "ALICE@OUTLOOK.COM",
            "tags": ["  Work  ", "VIP", "work"],
            "notes": "Main dev profile",
        },
    )
    assert updated1 is not None
    assert updated1["tags"] == ["Work", "VIP"]
    assert updated1["mail_email"] == "alice@outlook.com"
    assert updated1["linked_proxy"]["label"] == "US-Residential"
    assert updated1["linked_proxy"]["exit_ip"] == "198.51.100.5"
    assert updated1["linked_proxy"]["country"] == "US"
    assert updated1["linked_vault"]["label"] == "GitHub Main"
    assert updated1["linked_vault"]["account"] == "alice@example.com"
    assert updated1["linked_mail"]["status"] == "ready"
    assert updated1["linked_mail"]["label"] == "Work Mail"

    update_profile_meta(store, p2["id"], {"engine": "camoucat", "tags": ["Social"]})

    # List must never leak secrets or encrypted blobs
    all_items = list_enriched_profiles(store)
    assert len(all_items) == 2
    serialized = json.dumps(all_items)
    assert "storage_state_enc" not in serialized
    assert "secret_enc" not in serialized
    assert "topsecretpass" not in serialized
    assert "super-secret-password-999" not in serialized
    assert "secret-cookie-val" not in serialized

    # Filters: site, tag, query
    assert [p["id"] for p in list_enriched_profiles(store, site="github.com")] == [p1["id"]]
    assert [p["id"] for p in list_enriched_profiles(store, tag="vip")] == [p1["id"]]
    assert [p["id"] for p in list_enriched_profiles(store, query="US-Residential")] == [p1["id"]]
    assert [p["id"] for p in list_enriched_profiles(store, query="camoucat")] == [p2["id"]]

    # get_enriched_profile include_state=False vs True
    no_state = get_enriched_profile(store, p1["id"], include_state=False)
    assert no_state is not None and "storage_state" not in no_state
    with_state = get_enriched_profile(store, p1["id"], include_state=True)
    assert with_state is not None
    assert with_state["storage_state"]["cookies"][0]["value"] == "secret-cookie-val"


def test_update_validation_and_clone_with_and_without_cookies(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    base = store.upsert_browser_profile(
        name="Origin Profile",
        site="example.com",
        locale="en-GB",
        timezone="Europe/London",
        storage_state={
            "cookies": [
                {"name": "a", "value": "1", "domain": ".example.com", "path": "/"},
                {"name": "b", "value": "2", "domain": ".example.com", "path": "/"},
            ],
            "origins": [{"origin": "https://example.com", "localStorage": [{"name": "k", "value": "v"}]}],
        },
        fingerprint={"os": "macos", "canvas_noise": True},
    )
    update_profile_meta(
        store,
        base["id"],
        {"engine": "camoucat", "tags": [f"tag{i}" for i in range(20)]},
    )
    refreshed = get_enriched_profile(store, base["id"])
    assert refreshed is not None
    assert refreshed["engine"] == "camoucat"
    assert len(refreshed["tags"]) == 12

    with pytest.raises(ValueError):
        update_profile_meta(store, base["id"], {"engine": "safari"})
    with pytest.raises(ValueError):
        update_profile_meta(store, base["id"], {"name": "   "})
    with pytest.raises(ValueError):
        update_profile_meta(store, base["id"], {"fingerprint": {"os": "solaris"}})
    with pytest.raises(ValueError):
        update_profile_meta(store, base["id"], {"tags": "not-a-list"})  # type: ignore[dict-item]

    # Clone WITH cookies
    c_with = clone_profile(store, base["id"], new_name="Cloned With Cookies", include_cookies=True)
    assert c_with is not None
    assert c_with["id"].startswith("bprof_") and c_with["id"] != base["id"]
    assert c_with["engine"] == "camoucat"
    assert c_with["locale"] == "en-GB"
    assert c_with["timezone"] == "Europe/London"
    assert c_with["fingerprint"] == {"canvas_noise": True, "os": "macos"}
    assert c_with["cookie_count"] == 2
    assert c_with["origin_count"] == 1
    assert c_with["tags"] == refreshed["tags"]

    # Clone WITHOUT cookies
    c_without = clone_profile(store, base["id"], include_cookies=False)
    assert c_without is not None
    assert c_without["name"] == "Origin Profile (Copy)"
    assert c_without["cookie_count"] == 0
    assert c_without["origin_count"] == 0
    c_without_state = get_enriched_profile(store, c_without["id"], include_state=True)
    assert c_without_state is not None
    assert c_without_state["storage_state"] == {"cookies": [], "origins": []}

    # Verify audit logs recorded update and clone
    audits = store.list_audit_logs(category="browser_profile", limit=20)["logs"]
    actions = {a["action"] for a in audits}
    assert {"update", "clone"}.issubset(actions)


def test_parse_import_merge_and_export_cookies(tmp_path: Path) -> None:
    # 1) EditThisCookie JSON array
    etc_json = json.dumps(
        [
            {
                "name": "session",
                "value": "v1",
                "domain": ".example.com",
                "path": "/",
                "expirationDate": 1899999999,
                "httpOnly": True,
                "secure": True,
                "sameSite": "no_restriction",
            },
            {
                "name": "prefs",
                "value": "dark",
                "domain": "example.com",
                "path": "/app",
                "session": True,
                "sameSite": "strict",
            },
        ]
    )
    parsed_etc = parse_cookies_import(etc_json, fmt="auto")
    assert len(parsed_etc) == 2
    assert parsed_etc[0]["expires"] == 1899999999
    assert parsed_etc[0]["httpOnly"] is True
    assert parsed_etc[0]["sameSite"] == "None"
    assert parsed_etc[1]["expires"] == -1
    assert parsed_etc[1]["sameSite"] == "Strict"

    # 2) storage_state JSON object
    state_json = json.dumps(
        {"cookies": [{"name": "tok", "value": "abc", "domain": ".site.io", "path": "/"}], "origins": []}
    )
    parsed_state = parse_cookies_import(state_json, fmt="json")
    assert len(parsed_state) == 1 and parsed_state[0]["name"] == "tok"

    # 3) Netscape cookies.txt with comments & #HttpOnly_
    netscape_txt = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "# Regular comment ignored",
            "",
            "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1899999999\tsession\tv2_updated",
            "example.com\tFALSE\t/dash\tFALSE\t0\tcsrf\txyz=123",
        ]
    )
    parsed_net = parse_cookies_import(netscape_txt, fmt="auto")
    assert len(parsed_net) == 2
    assert parsed_net[0]["httpOnly"] is True
    assert parsed_net[0]["domain"] == ".example.com"
    assert parsed_net[0]["secure"] is True
    assert parsed_net[0]["value"] == "v2_updated"
    assert parsed_net[1]["httpOnly"] is False
    assert parsed_net[1]["expires"] == -1
    assert parsed_net[1]["value"] == "xyz=123"

    # 4) Invalid / empty inputs rejected
    for bad in ("", "   \n  ", "not-valid-cookies", "{}", '{"cookies": []}', "[]", "only\ttwo"):
        with pytest.raises(ValueError):
            parse_cookies_import(bad)

    # 5) Cap at MAX_IMPORT_COOKIES (5000)
    huge = json.dumps(
        [{"name": f"c{i}", "value": "x", "domain": ".cap.test", "path": "/"} for i in range(MAX_IMPORT_COOKIES + 50)]
    )
    capped = parse_cookies_import(huge, fmt="json")
    assert len(capped) == MAX_IMPORT_COOKIES

    # 6) Merge dedup + replace in store
    store = _make_store(tmp_path)
    prof = store.upsert_browser_profile(name="Cookie Test", site="example.com")
    res1 = import_profile_cookies(store, prof["id"], etc_json, fmt="auto", merge=True)
    assert res1 is not None
    assert res1["imported_count"] == 2
    assert res1["profile"]["cookie_count"] == 2

    # Merge netscape: session on (.example.com, /, session) overwrites v1 -> v2_updated; csrf added -> total 3
    res2 = import_profile_cookies(store, prof["id"], netscape_txt, fmt="netscape", merge=True)
    assert res2 is not None
    assert res2["imported_count"] == 2
    assert res2["profile"]["cookie_count"] == 3
    full = get_enriched_profile(store, prof["id"], include_state=True)
    assert full is not None
    by_name = {c["name"]: c for c in full["storage_state"]["cookies"]}
    assert by_name["session"]["value"] == "v2_updated"
    assert by_name["prefs"]["value"] == "dark"
    assert by_name["csrf"]["value"] == "xyz=123"

    # Export formats & round-trip
    json_out, mt1 = export_cookies_format(full["storage_state"], fmt="json")
    assert mt1 == "application/json" and len(json.loads(json_out)["cookies"]) == 3
    arr_out, mt2 = export_cookies_format(full["storage_state"], fmt="cookies_json")
    assert mt2 == "application/json" and len(json.loads(arr_out)) == 3
    net_out, mt3 = export_cookies_format(full["storage_state"], fmt="netscape")
    assert "text/plain" in mt3
    assert "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t1899999999\tsession\tv2_updated" in net_out
    roundtrip = parse_cookies_import(net_out, fmt="netscape")
    assert len(roundtrip) == 3

    with pytest.raises(ValueError):
        export_cookies_format(full["storage_state"], fmt="xml")

    # Replace mode replaces all existing cookies
    res3 = import_profile_cookies(store, prof["id"], state_json, fmt="json", merge=False)
    assert res3 is not None
    assert res3["profile"]["cookie_count"] == 1

    audits = store.list_audit_logs(category="browser_profile", limit=20)["logs"]
    assert any(a["action"] == "import_cookies" for a in audits)


def test_fastapi_profiles_routes_integration(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    proxy_res = store.add_proxy_entries_bulk("socks5h://u:p@198.51.100.9:1080 # JP-Node")
    assert proxy_res["added"] == 1
    proxy_id = store.list_proxies()[0]["id"]

    prof = store.upsert_browser_profile(
        name="Route Test Profile",
        site="github.com",
        locale="en-US",
        timezone="UTC",
        fingerprint={"os": "windows"},
    )
    pid = prof["id"]

    rpc_mock = AsyncMock()

    async def _fake_rpc(method: str, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        if path == "browser/storage-state":
            return {
                "storage_state": {
                    "cookies": [{"name": "live_sid", "value": "xyz", "domain": ".github.com", "path": "/"}],
                    "origins": [],
                },
                "fingerprint": {"os": "macos"},
                "locale": "en-GB",
                "timezone_id": "Europe/London",
                "current_url": "https://github.com/settings",
            }
        if path == "browser/start":
            return {"running": True, "session_id": (json_body or {}).get("session_id") or "default"}
        return {}

    rpc_mock.side_effect = _fake_rpc
    app, rpc_mock, alloc_mock = _make_test_app(store, sandbox_rpc=rpc_mock)
    client = TestClient(app)

    # 1) GET enriched list & GET single
    r_list = client.get("/api/browser-profiles/enriched")
    assert r_list.status_code == 200
    body = r_list.json()
    assert len(body["profiles"]) == 1
    assert body["sites"] == ["github.com"]
    assert body["tags"] == []

    assert client.get(f"/api/browser-profiles/{pid}").status_code == 200
    assert client.get("/api/browser-profiles/bprof_missing").status_code == 404

    # 2) PATCH metadata
    r_patch = client.patch(
        f"/api/browser-profiles/{pid}",
        json={"engine": "camoucat", "tags": ["Core", "Prod"], "proxy_id": proxy_id},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["profile"]["engine"] == "camoucat"
    assert r_patch.json()["profile"]["tags"] == ["Core", "Prod"]
    assert r_patch.json()["profile"]["linked_proxy"]["label"] == "JP-Node"

    r_bad_patch = client.patch(f"/api/browser-profiles/{pid}", json={"engine": "opera"})
    assert r_bad_patch.status_code == 400

    # 3) Capture from live browser session (preserves extra columns like engine & tags!)
    r_cap = client.post(f"/api/browser-profiles/{pid}/capture", json={"session_id": "default"})
    assert r_cap.status_code == 200
    cap_prof = r_cap.json()["profile"]
    assert cap_prof["cookie_count"] == 1
    assert cap_prof["engine"] == "camoucat"
    assert cap_prof["tags"] == ["Core", "Prod"]
    assert cap_prof["locale"] == "en-GB"
    assert cap_prof["timezone"] == "Europe/London"
    assert cap_prof["fingerprint"]["os"] == "macos"

    # 4) Cookies import & export (export must carry Cache-Control: no-store & audit log)
    r_imp = client.post(
        f"/api/browser-profiles/{pid}/cookies/import",
        json={
            "content": "#HttpOnly_.github.com\tTRUE\t/\tTRUE\t1899999999\tgh_tok\tsecret99\n",
            "format": "netscape",
            "merge": True,
        },
    )
    assert r_imp.status_code == 200
    assert r_imp.json()["imported_count"] == 1
    assert r_imp.json()["profile"]["cookie_count"] == 2

    r_exp = client.post(f"/api/browser-profiles/{pid}/cookies/export", json={"format": "netscape"})
    assert r_exp.status_code == 200
    assert r_exp.headers.get("cache-control") == "no-store"
    exp_body = r_exp.json()
    assert exp_body["format"] == "netscape"
    assert exp_body["cookie_count"] == 2
    assert exp_body["filename"].endswith(".txt")
    assert "#HttpOnly_.github.com" in exp_body["content"]

    # 5) Launch with bound proxy_id
    r_launch = client.post(f"/api/browser-profiles/{pid}/launch", json={})
    assert r_launch.status_code == 200
    launch_body = r_launch.json()
    assert launch_body["launched"] is True
    assert launch_body["profile_id"] == pid
    assert launch_body["engine"] == "camoucat"
    assert alloc_mock.await_count == 1
    assert alloc_mock.await_args.kwargs["proxy_id"] == proxy_id

    # Check sandbox_rpc browser/start payload
    start_calls = [c for c in rpc_mock.await_args_list if c.args[1] == "browser/start"]
    assert len(start_calls) == 1
    start_body = start_calls[0].kwargs["json_body"]
    assert start_body["browser_engine"] == "camoucat"
    assert start_body["profile_id"] == pid
    assert start_body["proxy_url"] == "socks5h://proxy-gateway:10801"
    assert len(start_body["storage_state"]["cookies"]) == 2

    # last_used_at should be updated after launch
    after_launch = get_enriched_profile(store, pid)
    assert after_launch is not None and after_launch["last_used_at"] > 0

    # 6) Clone via route and launch without proxy (falls back cleanly without calling allocate_working_slot)
    r_clone = client.post(f"/api/browser-profiles/{pid}/clone", json={"name": "Direct Clone", "include_cookies": False})
    assert r_clone.status_code == 200
    cloned_id = r_clone.json()["profile"]["id"]
    client.patch(f"/api/browser-profiles/{cloned_id}", json={"proxy_id": "", "proxy_region": "any"})
    r_direct = client.post(f"/api/browser-profiles/{cloned_id}/launch", json={})
    assert r_direct.status_code == 200
    assert alloc_mock.await_count == 1  # not called again for direct profile

    # 7) Audit log verification
    audits = store.list_audit_logs(category="browser_profile", limit=50)["logs"]
    actions = {a["action"] for a in audits}
    assert {"update", "capture", "import_cookies", "export_cookies", "launch", "clone"}.issubset(actions)


def test_mark_profile_used_returns_false_for_missing(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    assert mark_profile_used(store, "bprof_nonexistent") is False

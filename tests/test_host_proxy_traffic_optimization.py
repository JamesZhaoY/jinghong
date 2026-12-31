"""Tests for Host Orchestrator, Settings, Backup, Gateway Sync, and API Proxy Traffic Optimizations."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import (
    ActiveRunState,
    AgentOrchestrator,
    _should_route_protocol_direct,
    make_browser_session_key,
)
from host.app import create_workbench_app
from host.backup_manager import SAFE_SETTING_KEYS, export_encrypted_backup, import_encrypted_backup
from host.docker_manager import DockerSandboxManager
from host.orchestrator_prompt import SUBAGENT_SYSTEM_PROMPT, SYSTEM_PROMPT
from host.orchestrator_tool_schema import get_workbench_tools_schema
from host.state_db import HostStateStore
from host.state_providers import normalize_proxy_direct_domains


def _make_orch(
    tmp_path: Path,
    *,
    direct_egress_url: str = "http://proxy-gateway:19000",
    allocate_return: dict[str, Any] | None = None,
    sandbox_rpc: Any = None,
    gateway_request: Any = None,
) -> tuple[HostStateStore, AgentOrchestrator, Any]:
    store = HostStateStore(tmp_path / "data")
    default_slot = allocate_return or {
        "slot": {
            "slot_id": 1,
            "mode": "custom_proxy",
            "proxy_url": "http://proxy-gateway:19001",
            "key_id": "px_1",
            "geo_profile": {},
        }
    }
    docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        get_direct_egress_url=lambda: direct_egress_url,
        allocate_working_slot=AsyncMock(return_value=default_slot),
        sandbox_rpc=sandbox_rpc or AsyncMock(return_value={"ok": True, "status_code": 200}),
        gateway_request=gateway_request
        or AsyncMock(
            return_value={
                "ok": True,
                "geo_profile": {
                    "ip": "203.0.113.55",
                    "country_code": "JP",
                    "timezone": "Asia/Tokyo",
                    "locale": "ja-JP",
                },
            }
        ),
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,  # type: ignore[arg-type]
        mail_gw=types.SimpleNamespace(),  # type: ignore[arg-type]
        llm_gw=types.SimpleNamespace(),  # type: ignore[arg-type]
        event_broadcaster=lambda *_a, **_k: None,
    )
    return store, orch, docker_mgr


# ---------------------------------------------------------------------------
# 1. Settings, Domain Normalization, and Encrypted Backup Roundtrip
# ---------------------------------------------------------------------------


def test_settings_defaults_and_boolean_validation(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    st = store.get_settings()
    assert st["proxy_direct_downloads"] is True
    assert st["proxy_direct_static_cdns"] is True
    assert st["proxy_direct_domains"] == []
    assert st["proxy_block_trackers"] is False
    assert st["block_heavy_media_default"] is False

    # Valid bool & 0/1 updates
    updated = store.update_settings(
        {
            "proxy_direct_downloads": False,
            "proxy_direct_static_cdns": 0,
            "proxy_block_trackers": 1,
            "proxy_direct_domains": "https://CDN.Example.COM/assets/app.js, *.static.site.org",
        }
    )
    assert updated["proxy_direct_downloads"] is False
    assert updated["proxy_direct_static_cdns"] is False
    assert updated["proxy_block_trackers"] is True
    assert updated["proxy_direct_domains"] == ["cdn.example.com", "static.site.org"]

    # Invalid booleans must raise ValueError
    for key in ("proxy_direct_downloads", "proxy_direct_static_cdns", "proxy_block_trackers"):
        for bad_val in ("true", "yes", 2, -1, 1.5, None, []):
            with pytest.raises(ValueError):
                store.update_settings({key: bad_val})


def test_normalize_proxy_direct_domains() -> None:
    # Stripping URLs, wildcards, ports, paths, deduplication, and ordering
    res = normalize_proxy_direct_domains(
        [
            "https://CDN.Example.COM:443/path/to/app.js?v=1",
            "*.Assets.Example.ORG",
            ".sub.domain.net/a/b",
            "cdn.example.com",
            "static.foo.io:8443",
        ]
    )
    assert res == ["cdn.example.com", "assets.example.org", "sub.domain.net", "static.foo.io"]

    # Comma / newline string input
    res2 = normalize_proxy_direct_domains("a.example.com, b.example.com\nc.example.com; a.example.com")
    assert res2 == ["a.example.com", "b.example.com", "c.example.com"]

    # Caps at 64 entries
    many = [f"d{i}.example.com" for i in range(80)]
    capped = normalize_proxy_direct_domains(many)
    assert len(capped) == 64
    assert capped[0] == "d0.example.com"
    assert capped[-1] == "d63.example.com"

    # Rejects internal / localhost / Docker / IP / malformed hostnames
    for bad in (
        "localhost",
        "http://localhost:8080/a",
        "sandbox",
        "proxy-gateway",
        "host.docker.internal",
        "service.internal",
        "printer.local",
        "foo.localhost",
        "127.0.0.1",
        "10.0.0.5",
        "singlelabel",
        "bad host.com",
        "-bad.example.com",
    ):
        with pytest.raises(ValueError, match=r".+"):
            normalize_proxy_direct_domains([bad])


def test_encrypted_backup_roundtrip_traffic_optimization_settings(tmp_path: Path) -> None:
    for key in (
        "proxy_direct_downloads",
        "proxy_direct_static_cdns",
        "proxy_direct_domains",
        "proxy_block_trackers",
    ):
        assert key in SAFE_SETTING_KEYS

    src_store = HostStateStore(tmp_path / "src")
    src_store.update_settings(
        {
            "proxy_direct_downloads": False,
            "proxy_direct_static_cdns": False,
            "proxy_direct_domains": ["cdn.alpha.example", "dl.beta.example"],
            "proxy_block_trackers": False,
            "block_heavy_media_default": True,
        }
    )

    exported = export_encrypted_backup(src_store, password="StrongPassword123!")
    assert exported["bundle"].startswith("jhbak1:")

    dst_store = HostStateStore(tmp_path / "dst")
    res = import_encrypted_backup(
        dst_store,
        bundle=exported["bundle"],
        password="StrongPassword123!",
        mode="replace",
    )
    assert res["ok"] is True

    restored = dst_store.get_settings()
    assert restored["proxy_direct_downloads"] is False
    assert restored["proxy_direct_static_cdns"] is False
    assert restored["proxy_direct_domains"] == ["cdn.alpha.example", "dl.beta.example"]
    assert restored["proxy_block_trackers"] is False
    assert restored["block_heavy_media_default"] is True


# ---------------------------------------------------------------------------
# 2. DockerSandboxManager Direct Egress URL, Traffic Policy Sync, and Routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_docker_manager_direct_egress_url_and_policy_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HostStateStore(tmp_path / "dm")
    for env_key in (
        "PROXY_DIRECT_EGRESS_URL",
        "WORKBENCH_IN_DOCKER",
        "PROXY_DIRECT_EGRESS_PORT",
        "PROXY_SLOT_BASE_PORT",
        "PROXY_SLOT_ADVERTISE_HOST",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # Bare-metal loopback gateway -> empty string (sandbox dials directly)
    dm_bare = DockerSandboxManager(store=store, gateway_url="http://127.0.0.1:10001")
    assert dm_bare.get_direct_egress_url() == ""

    # Explicit container gateway host -> derived default port 19000
    dm_gw = DockerSandboxManager(store=store, gateway_url="http://proxy-gateway:10001")
    assert dm_gw.get_direct_egress_url() == "http://proxy-gateway:19000"

    # WORKBENCH_IN_DOCKER=1 with custom base port & advertise host
    monkeypatch.setenv("WORKBENCH_IN_DOCKER", "1")
    monkeypatch.setenv("PROXY_SLOT_BASE_PORT", "20001")
    monkeypatch.setenv("PROXY_SLOT_ADVERTISE_HOST", "gw-custom")
    dm_docker = DockerSandboxManager(store=store, gateway_url="http://127.0.0.1:10001")
    assert dm_docker.get_direct_egress_url() == "http://gw-custom:20000"

    # Explicit PROXY_DIRECT_EGRESS_URL always wins
    monkeypatch.setenv("PROXY_DIRECT_EGRESS_URL", "http://explicit-egress:19555")
    assert dm_docker.get_direct_egress_url() == "http://explicit-egress:19555"

    # sync_gateway_traffic_policy sends settings and tolerates unreachable gateway
    store.update_settings(
        {
            "proxy_direct_static_cdns": False,
            "proxy_direct_domains": ["cdn.example.com"],
            "proxy_block_trackers": True,
            "proxy_chain_mode": "always",
            "proxy_chain_url": "http://127.0.0.1:7897",
        }
    )
    gw_mock = AsyncMock(return_value={"ok": True})
    dm_gw.gateway_request = gw_mock  # type: ignore[method-assign]
    sync_res = await dm_gw.sync_gateway_traffic_policy()
    assert sync_res == {"ok": True}
    gw_mock.assert_awaited_once()
    args, kwargs = gw_mock.call_args
    assert args == ("POST", "traffic-policy")
    body = kwargs["json_body"]
    assert body["direct_static_cdns"] is False
    assert body["direct_domains"] == ["cdn.example.com"]
    assert body["block_trackers"] is True
    assert body["proxy_block_trackers"] is True
    assert body["via_proxy_mode"] == "always"
    assert body["via_proxy_url"] == "http://host.docker.internal:7897"

    # Best-effort when gateway is unreachable
    dm_gw.gateway_request = AsyncMock(side_effect=RuntimeError("connection refused"))  # type: ignore[method-assign]
    assert await dm_gw.sync_gateway_traffic_policy() == {}

    # allocate_working_slot passes probe_geoip flag (defaults True)
    store.add_proxy_entries_bulk("socks5h://1.2.3.4:1080")
    alloc_gw = AsyncMock(return_value={"slot": {"slot_id": 2, "proxy_url": "http://proxy-gateway:19002", "geo_profile": {}}})
    dm_gw.gateway_request = alloc_gw  # type: ignore[method-assign]
    await dm_gw.allocate_working_slot(slot_id=2)
    assert alloc_gw.call_args.kwargs["json_body"]["probe_geoip"] is True

    await dm_gw.allocate_working_slot(slot_id=2, probe_geoip=False)
    assert alloc_gw.call_args.kwargs["json_body"]["probe_geoip"] is False


def test_api_settings_sync_and_proxies_direct_egress_forwarding(tmp_path: Path) -> None:
    app = create_workbench_app(data_dir=tmp_path / "api_data")
    sync_mock = AsyncMock(return_value={"ok": True})
    app.state.docker_mgr.sync_gateway_traffic_policy = sync_mock  # type: ignore[method-assign]
    app.state.docker_mgr.gateway_request = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "slots": [{"slot_id": 1, "exit_ip": "1.2.3.4", "bytes_saved_direct": 123456}],
            "direct_egress": {
                "enabled": True,
                "port": 19000,
                "total_requests": 42,
                "saved_proxy_bytes": 9876543,
            },
        }
    )

    with TestClient(app) as client:
        assert client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"}).status_code == 200
        # Startup lifespan called sync_gateway_traffic_policy once
        assert sync_mock.await_count == 1

        # PUT /api/system/settings updating traffic policy keys triggers sync
        resp = client.put(
            "/api/system/settings",
            json={"proxy_direct_static_cdns": False, "proxy_direct_domains": "cdn.test.org"},
        )
        assert resp.status_code == 200
        assert resp.json()["settings"]["proxy_direct_static_cdns"] is False
        assert resp.json()["settings"]["proxy_direct_domains"] == ["cdn.test.org"]
        assert sync_mock.await_count == 2

        # Updating proxy_block_trackers also triggers sync_gateway_traffic_policy
        resp_bt = client.put("/api/system/settings", json={"proxy_block_trackers": True})
        assert resp_bt.status_code == 200
        assert resp_bt.json()["settings"]["proxy_block_trackers"] is True
        assert sync_mock.await_count == 3

        # POST /api/browser/start forwards block_trackers & block_heavy_media from settings and honors overrides
        rpc_calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_sandbox_rpc(_method: str, subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            rpc_calls.append((subpath, dict(json_body)))
            return {"ok": True, "running": True, "session_id": json_body.get("session_id") or "default::default"}

        app.state.docker_mgr.sandbox_rpc = _fake_sandbox_rpc  # type: ignore[method-assign]
        client.put("/api/system/settings", json={"proxy_block_trackers": False, "block_heavy_media_default": True})
        r_start1 = client.post("/api/browser/start", json={"use_proxy": False})
        assert r_start1.status_code == 200
        assert rpc_calls[-1][0] == "browser/start"
        assert rpc_calls[-1][1]["block_trackers"] is False
        assert rpc_calls[-1][1]["block_heavy_media"] is True

        r_start2 = client.post(
            "/api/browser/start",
            json={"use_proxy": False, "block_trackers": True, "block_heavy_media": False},
        )
        assert r_start2.status_code == 200
        assert rpc_calls[-1][1]["block_trackers"] is True
        assert rpc_calls[-1][1]["block_heavy_media"] is False

        # Invalid internal domain returns 400
        bad_resp = client.put("/api/system/settings", json={"proxy_direct_domains": ["localhost"]})
        assert bad_resp.status_code == 400

        # GET /api/proxies forwards direct_egress & settings
        px_resp = client.get("/api/proxies")
        assert px_resp.status_code == 200
        payload = px_resp.json()
        assert payload["direct_egress"]["saved_proxy_bytes"] == 9876543
        assert payload["direct_egress"]["total_requests"] == 42
        assert payload["slots"][0]["bytes_saved_direct"] == 123456
        assert payload["settings"]["proxy_direct_domains"] == ["cdn.test.org"]


# ---------------------------------------------------------------------------
# 3. protocol_http_request Smart Direct Routing + Automatic Proxy Fallback
# ---------------------------------------------------------------------------


def test_should_route_protocol_direct_heuristics() -> None:
    default_settings = {"proxy_direct_downloads": True}
    assert _should_route_protocol_direct({"url": "https://site.com/a", "save_to_path": "artifacts/a.bin"}, default_settings) == (
        True,
        "file_download",
    )
    assert _should_route_protocol_direct({"url": "https://cdn.site.com/app.bundle.js?v=9"}, default_settings) == (
        True,
        "static_asset",
    )
    # Authenticated static asset must NOT auto-bypass proxy
    assert _should_route_protocol_direct(
        {"url": "https://cdn.site.com/app.bundle.js", "headers": {"Authorization": "Bearer secret"}},
        default_settings,
    ) == (False, "default_proxy")
    assert _should_route_protocol_direct(
        {"url": "https://cdn.site.com/app.bundle.js", "cookies": {"sid": "xyz"}},
        default_settings,
    ) == (False, "default_proxy")
    # Explicit overrides always win
    assert _should_route_protocol_direct(
        {"url": "https://cdn.site.com/app.zip", "save_to_path": "artifacts/app.zip", "use_active_proxy": True},
        default_settings,
    ) == (False, "explicit_proxy")
    assert _should_route_protocol_direct(
        {"url": "https://api.site.com/v1/login", "method": "POST", "use_active_proxy": False},
        default_settings,
    ) == (True, "explicit_direct")
    # Normal API POST uses proxy
    assert _should_route_protocol_direct(
        {"url": "https://api.site.com/v1/login", "method": "POST", "json_body": {"u": "a"}},
        default_settings,
    ) == (False, "default_proxy")
    # Disabled setting forces proxy by default
    assert _should_route_protocol_direct(
        {"url": "https://cdn.site.com/app.zip", "save_to_path": "artifacts/app.zip"},
        {"proxy_direct_downloads": False},
    ) == (False, "default_proxy")


@pytest.mark.asyncio
async def test_protocol_http_request_direct_download_and_static_asset(tmp_path: Path) -> None:
    rpc_calls: list[dict[str, Any]] = []

    async def _fake_rpc(_method: str, _subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append(json_body)
        return {"ok": True, "status_code": 200, "saved_to": json_body.get("save_to_path", "")}

    _, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    run = ActiveRunState(run_id="run_direct_1", title="direct", provider_id="p1")
    orch.active_runs[run.run_id] = run

    # 1. save_to_path omitting use_active_proxy -> routes via direct_egress_url with 0 proxy slot allocation
    res_dl = await orch._execute_tool(
        run,
        "protocol_http_request",
        {"url": "https://cdn.site.com/release/pkg.tar.gz", "save_to_path": "/sandbox/artifacts/pkg.tar.gz"},
    )
    assert res_dl["egress"] == "direct_host"
    assert res_dl["egress_reason"] == "file_download"
    assert rpc_calls[-1]["proxy_url"] == "http://proxy-gateway:19000"
    assert not dm.allocate_working_slot.called

    # 2. Public static asset URL (no auth/cookies) -> routes via direct_egress_url with 0 proxy slot allocation
    res_js = await orch._execute_tool(
        run,
        "protocol_http_request",
        {"url": "https://cdn.site.com/app.bundle.js"},
    )
    assert res_js["egress"] == "direct_host"
    assert res_js["egress_reason"] == "static_asset"
    assert rpc_calls[-1]["proxy_url"] == "http://proxy-gateway:19000"
    assert not dm.allocate_working_slot.called


@pytest.mark.asyncio
async def test_protocol_http_request_auto_fallback_and_explicit_overrides(tmp_path: Path) -> None:
    rpc_calls: list[dict[str, Any]] = []

    async def _fake_rpc(_method: str, _subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append(json_body)
        if json_body["proxy_url"] == "http://proxy-gateway:19000":
            return {"ok": True, "status_code": 403, "body_preview": "geo blocked"}
        return {"ok": True, "status_code": 200, "saved_to": json_body.get("save_to_path", "")}

    store, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    store.add_proxy_entries_bulk("socks5h://1.2.3.4:1080")
    run = ActiveRunState(run_id="run_fb_1", title="fb", provider_id="p1")
    orch.active_runs[run.run_id] = run

    # 1. save_to_path hitting 403 on direct egress -> retries ONCE via paid proxy (probe_geoip=False)
    res_fb = await orch._execute_tool(
        run,
        "protocol_http_request",
        {"url": "https://geo.site.com/private/app.js", "save_to_path": "/sandbox/artifacts/app.js"},
    )
    assert res_fb["status_code"] == 200
    assert res_fb["egress"] == "proxy_fallback"
    assert res_fb["egress_reason"] == "file_download_fallback"
    assert len(rpc_calls) == 2
    assert rpc_calls[0]["proxy_url"] == "http://proxy-gateway:19000"
    assert rpc_calls[1]["proxy_url"] == "http://proxy-gateway:19001"
    dm.allocate_working_slot.assert_awaited_once_with(
        slot_id=1,
        probe_geoip=False,
        owner_run_id="run_fb_1",
        session_key="run_fb_1::default",
    )

    # 2. Explicit use_active_proxy=True + save_to_path -> skips direct and uses paid proxy immediately
    rpc_calls.clear()
    res_exp_px = await orch._execute_tool(
        run,
        "protocol_http_request",
        {
            "url": "https://geo.site.com/private/v2.js",
            "save_to_path": "/sandbox/artifacts/v2.js",
            "use_active_proxy": True,
        },
    )
    assert res_exp_px["egress"] == "proxy"
    assert len(rpc_calls) == 1
    assert rpc_calls[0]["proxy_url"] == "http://proxy-gateway:19001"

    # 3. Explicit use_active_proxy=False -> uses direct_egress_url and does NOT fall back even on 403
    rpc_calls.clear()
    res_exp_dir = await orch._execute_tool(
        run,
        "protocol_http_request",
        {
            "url": "https://geo.site.com/private/v3.js",
            "save_to_path": "/sandbox/artifacts/v3.js",
            "use_active_proxy": False,
        },
    )
    assert res_exp_dir["status_code"] == 403
    assert res_exp_dir["egress"] == "direct_host"
    assert res_exp_dir["egress_reason"] == "explicit_direct"
    assert len(rpc_calls) == 1
    assert rpc_calls[0]["proxy_url"] == "http://proxy-gateway:19000"


@pytest.mark.asyncio
async def test_protocol_http_request_direct_rpc_exception_falls_back_to_proxy(tmp_path: Path) -> None:
    rpc_calls: list[dict[str, Any]] = []

    async def _fake_rpc(_method: str, _subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append(json_body)
        if json_body["proxy_url"] == "http://proxy-gateway:19000":
            raise RuntimeError("Gateway/Sandbox error (502): direct connection timed out")
        return {"ok": True, "status_code": 200, "body_preview": "console.log(1)"}

    store, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    store.add_proxy_entries_bulk("socks5h://1.2.3.4:1080")
    run = ActiveRunState(run_id="run_fb_exc", title="fb_exc", provider_id="p1")
    orch.active_runs[run.run_id] = run

    res = await orch._execute_tool(
        run,
        "protocol_http_request",
        {"url": "https://cdn.site.com/chunk.js"},
    )
    assert res["status_code"] == 200
    assert res["egress"] == "proxy_fallback"
    assert res["egress_reason"] == "static_asset_fallback"
    assert len(rpc_calls) == 2
    assert rpc_calls[0]["proxy_url"] == "http://proxy-gateway:19000"
    assert rpc_calls[1]["proxy_url"] == "http://proxy-gateway:19001"
    dm.allocate_working_slot.assert_awaited_once_with(
        slot_id=1,
        probe_geoip=False,
        owner_run_id="run_fb_exc",
        session_key="run_fb_exc::default",
    )


@pytest.mark.asyncio
async def test_protocol_http_request_normal_api_post_uses_proxy(tmp_path: Path) -> None:
    rpc_calls: list[dict[str, Any]] = []

    async def _fake_rpc(_method: str, _subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append(json_body)
        return {"ok": True, "status_code": 200, "json": {"token": "ok"}}

    _, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    run = ActiveRunState(run_id="run_api_1", title="api", provider_id="p1")
    orch.active_runs[run.run_id] = run

    res = await orch._execute_tool(
        run,
        "protocol_http_request",
        {"method": "POST", "url": "https://api.site.com/v1/login", "json_body": {"user": "alice"}},
    )
    assert res["egress"] == "proxy"
    assert len(rpc_calls) == 1
    assert rpc_calls[0]["proxy_url"] == "http://proxy-gateway:19001"
    dm.allocate_working_slot.assert_awaited_once_with(
        slot_id=1,
        probe_geoip=False,
        owner_run_id="run_api_1",
        session_key="run_api_1::default",
    )


# ---------------------------------------------------------------------------
# 4. sandbox_run_python Direct Egress & Subagent Air-Gap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sandbox_run_python_lead_and_subagent_egress(tmp_path: Path) -> None:
    rpc_calls: list[dict[str, Any]] = []

    async def _fake_rpc(_method: str, _subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append(json_body)
        return {"exit_code": 0, "stdout": "ok"}

    _, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    lead = ActiveRunState(run_id="run_py_lead", title="py", provider_id="p1")
    orch.active_runs[lead.run_id] = lead

    # 1. Lead with use_direct_egress=True -> passes direct_egress_url as proxy_url, 0 proxy slot used
    res_dir = await orch._execute_tool(
        lead,
        "sandbox_run_python",
        {"code": "print(1)", "use_direct_egress": True},
    )
    assert res_dir["exit_code"] == 0
    assert rpc_calls[-1]["proxy_url"] == "http://proxy-gateway:19000"
    assert rpc_calls[-1]["direct_proxy_url"] == "http://proxy-gateway:19000"
    assert not dm.allocate_working_slot.called

    # 2. Lead with use_active_proxy=True -> passes paid proxy_url AND direct_proxy_url (JINGHONG_DIRECT_PROXY)
    sid = make_browser_session_key(lead.run_id, "default")
    lead.proxy_slots[sid] = {"slot_id": 1, "proxy_url": "http://proxy-gateway:19001"}
    res_px = await orch._execute_tool(
        lead,
        "sandbox_run_python",
        {"code": "print(2)", "use_active_proxy": True},
    )
    assert res_px["exit_code"] == 0
    assert rpc_calls[-1]["proxy_url"] == "http://proxy-gateway:19001"
    assert rpc_calls[-1]["direct_proxy_url"] == "http://proxy-gateway:19000"

    # 3. Subagent with use_direct_egress=True is strictly denied (policy_denied)
    child = ActiveRunState(
        run_id="run_py_sub",
        title="sub",
        provider_id="p1",
        is_subagent=True,
        parent_run_id=lead.run_id,
        subagent_name="analyst",
    )
    rpc_calls.clear()
    denied_direct = await orch._execute_tool(
        child,
        "sandbox_run_python",
        {"code": "print(3)", "use_direct_egress": True},
    )
    assert denied_direct["ok"] is False
    assert denied_direct["error_kind"] == "policy_denied"
    assert len(rpc_calls) == 0

    denied_proxy = await orch._execute_tool(
        child,
        "sandbox_run_python",
        {"code": "print(4)", "use_active_proxy": True},
    )
    assert denied_proxy["ok"] is False
    assert denied_proxy["error_kind"] == "policy_denied"
    assert len(rpc_calls) == 0

    # Offline subagent python run strictly forces empty proxy_url and direct_proxy_url
    ok_sub = await orch._execute_tool(child, "sandbox_run_python", {"code": "print(5)"})
    assert ok_sub["exit_code"] == 0
    assert rpc_calls[-1]["proxy_url"] == ""
    assert rpc_calls[-1]["direct_proxy_url"] == ""


# ---------------------------------------------------------------------------
# 5. browser_open_session Lazy GeoIP Probe, block_trackers, and direct_egress_url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_browser_open_session_lazy_geoip_probe_and_traffic_flags(tmp_path: Path) -> None:
    rpc_calls: list[tuple[str, dict[str, Any]]] = []

    async def _fake_rpc(_method: str, subpath: str, *, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        rpc_calls.append((subpath, json_body))
        if subpath == "browser/start":
            return {"ok": True, "running": True, "reused": False, "session_id": json_body["session_id"]}
        return {"ok": True}

    store, orch, dm = _make_orch(tmp_path, sandbox_rpc=_fake_rpc)
    run = ActiveRunState(run_id="run_br_lazy", title="lazy", provider_id="p1")
    orch.active_runs[run.run_id] = run

    # Step 1: protocol_http_request allocates slot 1 lazily with probe_geoip=False (empty geo_profile)
    await orch._execute_tool(
        run,
        "protocol_http_request",
        {"method": "POST", "url": "https://api.site.com/v1/bootstrap", "json_body": {}},
    )
    dm.allocate_working_slot.assert_awaited_once_with(
        slot_id=1,
        probe_geoip=False,
        owner_run_id="run_br_lazy",
        session_key="run_br_lazy::default",
    )
    assert dm.gateway_request.await_count == 0

    # Step 2: browser_open_session reuses slot 1, sees missing geo_profile.ip, and probes slots/1/probe ONCE!
    await orch._execute_tool(run, "browser_open_session", {})
    dm.gateway_request.assert_awaited_once_with("POST", "slots/1/probe", timeout=20.0)
    assert dm.allocate_working_slot.await_count == 1  # Still reused slot 1!

    start_bodies = [body for sub, body in rpc_calls if sub == "browser/start"]
    assert len(start_bodies) == 1
    assert start_bodies[0]["geo_profile"]["ip"] == "203.0.113.55"
    assert start_bodies[0]["geo_profile"]["timezone"] == "Asia/Tokyo"
    assert start_bodies[0]["block_trackers"] is False
    assert start_bodies[0]["direct_egress_url"] == "http://proxy-gateway:19000"

    # Step 3: Calling browser_open_session again does NOT re-probe GeoIP because ip is now populated
    await orch._execute_tool(run, "browser_open_session", {"block_trackers": True})
    assert dm.gateway_request.await_count == 1
    start_bodies = [body for sub, body in rpc_calls if sub == "browser/start"]
    assert start_bodies[-1]["block_trackers"] is True

    # Step 4: Disabling proxy_direct_downloads & enabling proxy_block_trackers in settings is reflected
    store.update_settings({"proxy_direct_downloads": False, "proxy_block_trackers": True})
    await orch._execute_tool(run, "browser_open_session", {})
    start_bodies = [body for sub, body in rpc_calls if sub == "browser/start"]
    assert start_bodies[-1]["block_trackers"] is True
    assert "direct_egress_url" not in start_bodies[-1]


# ---------------------------------------------------------------------------
# 6. Tool Schemas & System Prompts
# ---------------------------------------------------------------------------


def test_tool_schema_and_prompt_updates() -> None:
    tools = {t["name"]: t for t in get_workbench_tools_schema()}
    assert "block_trackers" in tools["browser_open_session"]["parameters"]["properties"]
    assert "use_direct_egress" in tools["sandbox_run_python"]["parameters"]["properties"]
    proto_desc = tools["protocol_http_request"]["description"]
    assert "host direct egress" in proto_desc
    assert "use_direct_egress=True" in SYSTEM_PROMPT
    assert "block_heavy_media=true" in SYSTEM_PROMPT
    assert "use_direct_egress=true" in SUBAGENT_SYSTEM_PROMPT

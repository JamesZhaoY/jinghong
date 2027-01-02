"""Regression tests for browser fingerprint environment consistency, stability, and diagnostics."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.backup_manager import export_encrypted_backup, import_encrypted_backup
from host.state_db import HostStateStore
from sandbox import path_guard
from sandbox.browser_fingerprint import (
    check_fonts_for_os,
    derive_profile_noise_seed,
    evaluate_fingerprint_diagnostics,
    extract_pinnable_fingerprint,
    normalize_geolocation_origins,
    resolve_locale_and_timezone,
)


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

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


class _MockPage:
    def __init__(self, observed_probe: dict[str, Any] | None = None) -> None:
        self.url = "about:blank"
        self._closed = False
        self._observed_probe = observed_probe

    def set_default_timeout(self, ms: int) -> None:
        pass

    def is_closed(self) -> bool:
        return self._closed

    def on(self, event: str, cb: Any) -> None:
        pass

    async def title(self) -> str:
        return "Blank"

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        return self._observed_probe

    async def close(self) -> None:
        self._closed = True


class _MockContext:
    def __init__(self, observed_probe: dict[str, Any] | None = None) -> None:
        self.pages: list[_MockPage] = []
        self.granted_permissions: list[tuple[list[str], str]] = []
        self.cleared_permissions: int = 0
        self._observed_probe = observed_probe

    def on(self, event: str, cb: Any) -> None:
        pass

    async def grant_permissions(self, permissions: list[str], *, origin: str = "") -> None:
        self.granted_permissions.append((list(permissions), origin))

    async def clear_permissions(self) -> None:
        self.cleared_permissions += 1

    async def new_page(self) -> _MockPage:
        p = _MockPage(self._observed_probe)
        self.pages.append(p)
        return p

    async def storage_state(self) -> dict[str, Any]:
        return {"cookies": [{"name": "sid", "value": "v1", "domain": ".example.com", "path": "/"}], "origins": []}

    async def close(self) -> None:
        for p in list(self.pages):
            await p.close()


class _MockBrowser:
    def __init__(self, observed_probe: dict[str, Any] | None = None) -> None:
        self.ctx_kwargs: list[dict[str, Any]] = []
        self.contexts: list[_MockContext] = []
        self._observed_probe = observed_probe

    async def new_context(self, **kwargs: Any) -> _MockContext:
        self.ctx_kwargs.append(dict(kwargs))
        ctx = _MockContext(self._observed_probe)
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        pass


def test_resolve_locale_and_timezone_priority_and_unaligned_fallback() -> None:
    # 1. No GeoIP, no host env -> stable UTC fallback marked unaligned (never hardcoded America/New_York)
    r_fb = resolve_locale_and_timezone({}, {}, has_proxy=True, env={})
    assert r_fb["locale"] == "en-US"
    assert r_fb["timezone_id"] == "UTC"
    assert r_fb["geo_source"] == "default_fallback"
    assert r_fb["geo_aligned"] is False
    assert "geo_alignment" in r_fb["mismatch_fields"]
    assert r_fb["warnings"]

    # 2. Host env used when no GeoIP; aligned in direct mode, marked unaligned behind proxy
    r_env_direct = resolve_locale_and_timezone(
        {}, {}, has_proxy=False, env={"JINGHONG_DEFAULT_LOCALE": "zh_CN.UTF-8", "JINGHONG_DEFAULT_TIMEZONE": "Asia/Shanghai"}
    )
    assert r_env_direct["locale"] == "zh-CN"
    assert r_env_direct["timezone_id"] == "Asia/Shanghai"
    assert r_env_direct["geo_source"] == "host_env"
    assert r_env_direct["geo_aligned"] is True
    assert r_env_direct["mismatch_fields"] == []

    r_env_proxy = resolve_locale_and_timezone(
        {}, {}, has_proxy=True, env={"LANG": "ja_JP.UTF-8", "TZ": "Asia/Tokyo"}
    )
    assert r_env_proxy["locale"] == "ja-JP"
    assert r_env_proxy["timezone_id"] == "Asia/Tokyo"
    assert r_env_proxy["geo_source"] == "host_env"
    assert r_env_proxy["geo_aligned"] is False
    assert "geo_alignment" in r_env_proxy["mismatch_fields"]

    # 3. Live GeoIP strictly takes priority over host env
    r_geo = resolve_locale_and_timezone(
        {},
        {"ip": "203.0.113.10", "locale": "de-DE", "timezone": "Europe/Berlin"},
        has_proxy=True,
        env={"LANG": "en_US.UTF-8", "TZ": "UTC"},
    )
    assert r_geo["locale"] == "de-DE"
    assert r_geo["timezone_id"] == "Europe/Berlin"
    assert r_geo["geo_source"] == "geoip"
    assert r_geo["geo_aligned"] is True
    assert r_geo["mismatch_fields"] == []

    # 4. Saved profile locale/tz without live GeoIP behind proxy is marked unaligned
    r_prof = resolve_locale_and_timezone(
        {}, {"locale": "fr-FR", "timezone": "Europe/Paris", "source": "profile"}, has_proxy=True, env={}
    )
    assert r_prof["geo_source"] == "profile"
    assert r_prof["geo_aligned"] is False
    assert "geo_alignment" in r_prof["mismatch_fields"]

    # 5. Explicit override conflicting with live GeoIP warns & marks geo_alignment mismatch
    r_exp = resolve_locale_and_timezone(
        {"locale": "ja-JP", "timezone": "Asia/Tokyo"},
        {"ip": "198.51.100.5", "locale": "en-US", "timezone": "America/New_York"},
        has_proxy=True,
        env={},
    )
    assert r_exp["geo_source"] == "explicit"
    assert r_exp["locale"] == "ja-JP"
    assert r_exp["timezone_id"] == "Asia/Tokyo"
    assert r_exp["geo_aligned"] is False
    assert "geo_alignment" in r_exp["mismatch_fields"]

    r_exp_no_geo = resolve_locale_and_timezone(
        {"locale": "ja-JP", "timezone": "Asia/Tokyo"}, {}, has_proxy=True, env={}
    )
    assert r_exp_no_geo["geo_aligned"] is False
    assert "geo_alignment" in r_exp_no_geo["mismatch_fields"]


def test_font_os_whitelist_and_installed_verification(tmp_path: Path) -> None:
    install_dir = tmp_path / "camou"
    (install_dir / "fontconfig" / "fonts" / "windows").mkdir(parents=True)

    # Matching Windows fonts present in installed set -> no warnings
    w_ok, m_ok = check_fonts_for_os(
        "windows",
        ["Arial", "Segoe UI"],
        install_path=str(install_dir),
        installed_fonts=frozenset({"arial", "segoe ui", "verdana"}),
    )
    assert w_ok == []
    assert m_ok == []

    # Off-OS font (macOS font requested on Windows) + missing font -> flagged
    w_bad, m_bad = check_fonts_for_os(
        "windows",
        ["PingFang SC", "Consolas"],
        install_path=str(install_dir),
        installed_fonts=frozenset({"arial", "segoe ui"}),
    )
    assert "fonts" in m_bad
    assert any("白名单" in msg for msg in w_bad)
    assert any("未检测到安装" in msg for msg in w_bad)

    # macOS font directory missing in trimmed Camoucat install -> warned
    w_os, m_os = check_fonts_for_os("macos", None, install_path=str(install_dir), installed_fonts=frozenset())
    assert "fonts" in m_os
    assert any("非 Windows" in msg for msg in w_os)


def test_evaluate_fingerprint_diagnostics_aligned_and_mismatches() -> None:
    # Fully aligned observation -> status == 'aligned', zero mismatches
    ok_obs = {
        "language": "ja-JP",
        "timezone": "Asia/Tokyo",
        "screen_width": 1440,
        "screen_height": 900,
        "outer_width": 1440,
        "outer_height": 900,
        "device_pixel_ratio": 1.0,
        "hardware_concurrency": 8,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0",
        "platform": "Win32",
        "ua_data_platform": "Windows",
        "ua_data_brands": [{"brand": "Firefox", "version": "159"}],
        "webgl_vendor": "NVIDIA Corporation",
        "webgl_renderer": "ANGLE (NVIDIA, GeForce RTX 3060)",
        "webrtc_leaked_ips": [],
    }
    diag_ok = evaluate_fingerprint_diagnostics(
        ok_obs,
        expected_os="windows",
        expected_window=(1440, 900),
        expected_screen=(1440, 900),
        expected_dpr=1.0,
        expected_locale="ja-JP",
        expected_timezone="Asia/Tokyo",
        expected_hardware_concurrency=8,
        expected_webgl=("NVIDIA Corporation", "GeForce RTX 3060"),
        has_proxy=True,
        geo_source="geoip",
        profile_id="prof_1",
        proxy_authority="camoucat_launch",
    )
    assert diag_ok["fingerprint_status"] == "aligned"
    assert diag_ok["mismatch_fields"] == []
    assert diag_ok["warnings"] == []
    assert diag_ok["geo_source"] == "geoip"
    assert diag_ok["profile_id"] == "prof_1"
    assert diag_ok["proxy_authority"] == "camoucat_launch"

    # Mismatched observation -> status == 'partial' with every conflicting field reported
    bad_obs = {
        "language": "en-US",
        "timezone": "America/New_York",
        "screen_width": 1920,
        "screen_height": 1080,
        "outer_width": 1200,
        "outer_height": 800,
        "device_pixel_ratio": 2.0,
        "hardware_concurrency": 4,
        "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:159.0) Gecko/20100101 Firefox/159.0",
        "platform": "MacIntel",
        "ua_data_platform": "macOS",
        "ua_data_brands": [{"brand": "Firefox", "version": "140"}],
        "webgl_vendor": "Intel Inc.",
        "webgl_renderer": "Intel Iris OpenGL Engine",
        "webrtc_leaked_ips": ["192.168.1.42"],
    }
    diag_bad = evaluate_fingerprint_diagnostics(
        bad_obs,
        expected_os="windows",
        expected_window=(1440, 900),
        expected_screen=(1440, 900),
        expected_dpr=1.0,
        expected_locale="ja-JP",
        expected_timezone="Asia/Tokyo",
        expected_hardware_concurrency=8,
        expected_webgl=("NVIDIA Corporation", "GeForce RTX 3060"),
        has_proxy=True,
        geo_source="geoip",
        manual_ua_override="Mozilla/5.0 (X11; Linux x86_64) Firefox/159.0",
    )
    assert diag_bad["fingerprint_status"] == "partial"
    expected_mismatches = {
        "locale",
        "timezone",
        "screen",
        "window",
        "device_pixel_ratio",
        "hardware_concurrency",
        "webgl",
        "ua_platform",
        "navigator_platform",
        "client_hints_platform",
        "client_hints_version",
        "webrtc_leak",
    }
    assert expected_mismatches.issubset(set(diag_bad["mismatch_fields"]))

    diag_public_only = evaluate_fingerprint_diagnostics(
        {"webrtc_leaked_ips": ["203.0.113.9"]},
        has_proxy=True,
        expected_exit_ip="203.0.113.9",
    )
    assert "webrtc_leak" not in diag_public_only["mismatch_fields"]

    diag_private = evaluate_fingerprint_diagnostics(
        {"webrtc_leaked_ips": ["192.168.1.2"]},
        has_proxy=True,
        expected_exit_ip="203.0.113.9",
    )
    assert "webrtc_leak" in diag_private["mismatch_fields"]

    # Missing probe -> unknown (when no prior mismatches)
    diag_unk = evaluate_fingerprint_diagnostics(None, geo_source="geoip")
    assert diag_unk["fingerprint_status"] == "unknown"


def test_geolocation_origins_validation_and_deterministic_profile_seed() -> None:
    assert normalize_geolocation_origins(["https://Example.COM/path", "https://example.com"]) == ["https://example.com"]
    assert normalize_geolocation_origins(["http://localhost:8080/a"]) == ["http://localhost:8080"]
    with pytest.raises(ValueError):
        normalize_geolocation_origins(["javascript:alert(1)"])

    s1 = derive_profile_noise_seed("prof_alpha", "sess_1")
    s2 = derive_profile_noise_seed("prof_alpha", "sess_2")
    s3 = derive_profile_noise_seed("prof_beta", "sess_1")
    assert s1 == s2
    assert s1["seed"] != s3["seed"]


def test_camoucat_driver_screen_geo_proxy_authority_permissions_and_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    monkeypatch.setenv("SCREEN_RES", "1366x768x24")
    monkeypatch.delenv("JINGHONG_DEFAULT_LOCALE", raising=False)
    monkeypatch.delenv("JINGHONG_DEFAULT_TIMEZONE", raising=False)
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("TZ", raising=False)

    captured_launches: list[dict[str, Any]] = []
    launched_browsers: list[_MockBrowser] = []
    probe_holder: dict[str, Any] = {
        "probe": {
            "language": "de-DE",
            "timezone": "Europe/Berlin",
            "screen_width": 1200,
            "screen_height": 800,
            "outer_width": 1200,
            "outer_height": 800,
            "device_pixel_ratio": 1.0,
            "hardware_concurrency": 8,
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) Gecko/20100101 Firefox/159.0",
            "platform": "Win32",
            "ua_data_platform": "",
            "ua_data_brands": [],
            "webgl_vendor": "",
            "webgl_renderer": "",
            "webrtc_leaked_ips": [],
        }
    }

    class _FakeCM:
        def __init__(self, **kwargs: Any) -> None:
            captured_launches.append(kwargs)
            self.browser = _MockBrowser(probe_holder["probe"])
            launched_browsers.append(self.browser)

        async def __aenter__(self) -> _MockBrowser:
            return self.browser

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _FakeCM)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True, "path": str(tmp_path), "version": "159"})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    async def _noop_ensure_shared(self, **_kw):
        return None

    monkeypatch.setattr(cd._SessionDisplay, "_ensure_shared_display_started", _noop_ensure_shared)
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", lambda display_str: 0)

    mgr = cd.CamoucatManager("run_diag::default")

    async def _run() -> None:
        # 1. Non-standard window [1200, 800] + live GeoIP + geolocation_origins + proxy
        res = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={
                "ip": "203.0.113.55",
                "locale": "de-DE",
                "timezone": "Europe/Berlin",
                "latitude": 52.52,
                "longitude": 13.405,
            },
            task_id="run_diag",
            profile_id="prof_eu_1",
            fingerprint={
                "window": [1200, 800],
                "geolocation_origins": ["https://maps.example.com/test"],
            },
        )
        lk = captured_launches[-1]
        # Single authoritative proxy source: set on launch_kwargs only, NOT duplicated on context kwargs
        assert lk["proxy"] == {"server": "http://proxy-gateway:19001"}
        assert "proxy" not in launched_browsers[-1].ctx_kwargs[-1]
        # Non-standard window pins screen.* in config and omits restrictive _CamouScreen
        assert lk["config"]["screen.width"] == 1200
        assert lk["config"]["screen.height"] == 800
        assert "screen" not in lk
        # Canvas noise defaults to False; Camoucat native `myuri` humanize stays False because
        # `sandbox/human_input.py` provides the single unified humanization layer across engines.
        assert lk["canvas_noise"] is False
        assert lk["humanize"] is False
        assert res["humanize"] == 1
        # Geolocation permission granted ONLY for explicitly requested origin
        ctx = launched_browsers[-1].contexts[-1]
        assert ctx.granted_permissions == [(["geolocation"], "https://maps.example.com")]
        # Diagnostics cleanly aligned & exposed on status
        assert res["fingerprint_status"] == "aligned"
        assert res["mismatch_fields"] == []
        assert res["geo_source"] == "geoip"
        assert res["profile_id"] == "prof_eu_1"
        assert res["window_size"] == [1200, 800]
        assert res["screen_size"] == [1200, 800]
        assert res["fingerprint_diagnostics"]["proxy_authority"] == "camoucat_launch"

        # Export storage state preserves pinnable fingerprint (without proxy/network fields)
        exported = await mgr.export_storage_state()
        assert exported["fingerprint"] == {"os": "windows", "window": [1200, 800]}
        assert "geolocation_origins" not in exported["fingerprint"]

        # 2. Region change on proxy restarts full context and clears old geolocation permissions
        probe_holder["probe"] = {
            **probe_holder["probe"],
            "language": "ja-JP",
            "timezone": "Asia/Tokyo",
            "screen_width": 1366,
            "screen_height": 768,
            "outer_width": 1366,
            "outer_height": 768,
        }
        res2 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={"ip": "198.51.100.88", "locale": "ja-JP", "timezone": "Asia/Tokyo"},
            task_id="run_diag",
            profile_id="prof_eu_1",
        )
        assert res2["reused"] is False
        assert ctx.cleared_permissions == 1
        # Default window picked up actual SCREEN_RES (1366x768)
        assert res2["window_size"] == [1366, 768]
        assert res2["screen_size"] == [1366, 768]
        assert res2["fingerprint_status"] == "aligned"

        await mgr.close()
        assert launched_browsers[-1].contexts[-1].cleared_permissions == 1

    asyncio.run(_run())


def test_profile_pinned_fingerprint_end_to_end_and_backup_roundtrip(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "src")
    rpc_bodies: list[dict[str, Any]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/storage-state":
            return {
                "current_url": "https://portal.example.com/dashboard",
                "locale": "ja-JP",
                "timezone_id": "Asia/Tokyo",
                "storage_state": {"cookies": [{"name": "tok", "value": "xyz", "domain": ".example.com", "path": "/"}], "origins": []},
                "fingerprint": {"os": "macos", "window": [1440, 900], "cpu": {"arch": "arm", "manufacturer": "apple"}},
            }
        if path == "browser/start":
            rpc_bodies.append(dict(kwargs.get("json_body") or {}))
            return {"session_id": "run_pin::default", "running": True, "reused": False}
        return {"ok": True}

    docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        allocate_working_slot=AsyncMock(
            return_value={
                "slot": {
                    "slot_id": 2,
                    "region": "jp",
                    "proxy_url": "http://proxy-gateway:19002",
                    "geo_profile": {"ip": "203.0.113.77", "locale": "en-GB", "timezone": "Europe/London"},
                }
            }
        ),
        sandbox_rpc=_fake_rpc,
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=types.SimpleNamespace(),
        llm_gw=types.SimpleNamespace(),
        event_broadcaster=lambda *_args, **_kwargs: None,
    )
    run = ActiveRunState(run_id="run_pin", title="pin test", provider_id="p1")
    orch.active_runs[run.run_id] = run

    async def _run() -> None:
        saved = await orch._execute_tool(run, "browser_save_profile", {"name": "Mac ARM Profile"})
        assert saved["ok"] is True
        prof = saved["profile"]
        assert prof["fingerprint"] == {"os": "macos", "window": [1440, 900], "cpu": {"arch": "arm", "manufacturer": "apple"}}

        # Re-open with profile_id: pinned hardware fingerprint forwarded while live GeoIP overrides network locale/tz
        await orch._execute_tool(run, "browser_open_session", {"profile_id": prof["id"]})
        body = rpc_bodies[-1]
        assert body["profile_id"] == prof["id"]
        assert body["fingerprint"] == {"os": "macos", "window": [1440, 900], "cpu": {"arch": "arm", "manufacturer": "apple"}}
        assert body["geo_profile"]["locale"] == "en-GB"
        assert body["geo_profile"]["timezone"] == "Europe/London"

        # Direct mode (no proxy) with profile_id marks geo_profile source='profile'
        await orch._execute_tool(run, "browser_open_session", {"profile_id": prof["id"], "use_active_proxy": False})
        body_direct = rpc_bodies[-1]
        assert body_direct["geo_profile"]["source"] == "profile"
        assert body_direct["geo_profile"]["locale"] == "ja-JP"
        assert body_direct["geo_profile"]["timezone"] == "Asia/Tokyo"

    asyncio.run(_run())

    # Backup export + cross-instance import preserves pinned profile fingerprint intact
    exported_bak = export_encrypted_backup(store, password="Strong-Backup-Password-99!")
    dst_store = HostStateStore(tmp_path / "dst")
    imp = import_encrypted_backup(
        dst_store, bundle=exported_bak["bundle"], password="Strong-Backup-Password-99!", mode="replace"
    )
    assert imp["ok"] is True
    dst_profiles = dst_store.list_browser_profiles()
    assert len(dst_profiles) == 1
    assert dst_profiles[0]["fingerprint"] == {
        "os": "macos",
        "window": [1440, 900],
        "cpu": {"arch": "arm", "manufacturer": "apple"},
    }
    assert extract_pinnable_fingerprint({"os": "windows", "window": [1440, 900], "fingerprint": {"locale": "ja-JP", "block_webrtc": True}}) == {
        "os": "windows",
        "window": [1440, 900],
        "block_webrtc": True,
    }

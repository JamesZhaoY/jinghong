from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from host.chrome_provisioner import ChromeProvisioner, DEFAULT_CHROME_VERSION
from host.task_policy import TaskOptions, resolve_options
for _m, _attrs in (
    ("playwright", {}),
    ("playwright.async_api", {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object, "Locator": object}),
    ("camoucat", {}),
    ("camoucat.async_api", {"AsyncCamoucat": object}),
    ("camoucat.browser_pin", {"load_pin": lambda: None}),
    ("camoucat.pkgman", {"camoucat_path": lambda download_if_missing=False: ""}),
):
    if _m not in sys.modules:
        _mod = types.ModuleType(_m)
        for _k, _v in _attrs.items():
            setattr(_mod, _k, _v)
        sys.modules[_m] = _mod

from sandbox.browser_fingerprint import evaluate_fingerprint_diagnostics
from sandbox.chrome_driver import (
    CHROME_ENGINE,
    DEFAULT_CHROME_OS,
    FIREFOX_ENGINE,
    BrowserSessionPool,
    ChromeManager,
    _build_chrome_accept_language,
    _build_chrome_ua_metadata,
    _build_chrome_ua_override_payload,
    _build_chrome_user_agent,
    _chrome_navigator_platform,
    _derive_chrome_hardware_concurrency,
    _prepare_chrome_fontconfig,
    _write_chrome_default_preferences,
    normalize_browser_engine,
    normalize_chrome_os,
)


def test_normalize_browser_engine_aliases_and_default() -> None:
    assert normalize_browser_engine("chrome") == CHROME_ENGINE
    assert normalize_browser_engine("Google-Chrome") == CHROME_ENGINE
    assert normalize_browser_engine("firefox") == FIREFOX_ENGINE
    assert normalize_browser_engine("camoucat") == FIREFOX_ENGINE
    assert normalize_browser_engine("") in (CHROME_ENGINE, FIREFOX_ENGINE)
    with pytest.raises(ValueError):
        normalize_browser_engine("safari")


def test_normalize_chrome_os_default_windows_and_aliases() -> None:
    assert DEFAULT_CHROME_OS == "windows"
    assert normalize_chrome_os("") == "windows"
    assert normalize_chrome_os(None) == "windows"
    assert normalize_chrome_os("Win64") == "windows"
    assert normalize_chrome_os("linux") == "linux"
    assert normalize_chrome_os("Darwin") == "macos"
    with pytest.raises(ValueError):
        normalize_chrome_os("android")


def test_task_options_browser_engine_and_chrome_os_persist() -> None:
    opts = TaskOptions(browser_engine="chrome", chrome_os="linux")
    resolved, _ = resolve_options(None, opts, {}, None)  # type: ignore[arg-type]
    assert resolved["browser_engine"] == "chrome"
    assert resolved["chrome_os"] == "linux"
    inherited, _ = resolve_options(None, TaskOptions(), resolved, None)  # type: ignore[arg-type]
    assert inherited["browser_engine"] == "chrome"
    assert inherited["chrome_os"] == "linux"
    with pytest.raises(Exception):
        TaskOptions(browser_engine="webkit")  # type: ignore[arg-type]
    with pytest.raises(Exception):
        TaskOptions(chrome_os="freebsd")  # type: ignore[arg-type]


def test_chrome_user_agent_metadata_and_platform_consistency() -> None:
    win_ua = _build_chrome_user_agent("windows", "159.0.8154.112")
    assert "Windows NT 10.0; Win64; x64" in win_ua and "Chrome/159.0.0.0" in win_ua
    win_payload = _build_chrome_ua_override_payload("windows", "159.0.8154.112", win_ua, "en-US,en")
    assert win_payload["platform"] == "Win32"
    win_meta = win_payload["userAgentMetadata"]
    assert win_meta["platform"] == "Windows"
    assert win_meta["platformVersion"] == "15.0.0"
    assert win_meta["architecture"] == "x86"
    assert win_meta["bitness"] == "64"
    assert win_meta["wow64"] is False
    assert win_meta["formFactors"] == ["Desktop"]
    assert "Google Chrome" in [b["brand"] for b in win_meta["brands"]]
    assert win_meta["fullVersion"] == "159.0.8154.112"

    # Linux UA must stay frozen to X11; Linux x86_64 (never aarch64) and match x86 architecture.
    lin_ua = _build_chrome_user_agent("linux", "159.0.8154.112")
    assert "X11; Linux x86_64" in lin_ua and "aarch64" not in lin_ua
    lin_meta = _build_chrome_ua_metadata("linux", "159.0.8154.112", lin_ua)
    assert lin_meta["platform"] == "Linux"
    assert lin_meta["architecture"] == "x86"
    assert lin_meta["bitness"] == "64"
    assert _chrome_navigator_platform("linux") == "Linux x86_64"

    mac_ua = _build_chrome_user_agent("macos", "160.0.1000.1")
    assert "Macintosh; Intel Mac OS X 10_15_7" in mac_ua and "Chrome/160.0.0.0" in mac_ua
    mac_meta = _build_chrome_ua_metadata("macos", "160.0.1000.1", mac_ua)
    assert mac_meta["platform"] == "macOS"
    assert mac_meta["architecture"] == "arm"
    assert _chrome_navigator_platform("macos") == "MacIntel"

    # Deterministic realistic desktop hardwareConcurrency
    hc = _derive_chrome_hardware_concurrency(42)
    assert hc in (4, 8, 12, 16)
    assert _derive_chrome_hardware_concurrency(42) == hc


def test_prepare_chrome_fontconfig_reuses_camoucat_windows_pack(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    (bundle / "fonts" / "W").mkdir(parents=True)
    (bundle / "fonts" / "LMW").mkdir(parents=True)
    (bundle / "fonts" / "groups.json").write_text(
        '{"readBy": {"win": ["LMW", "W"], "mac": ["LMW", "M"]}}', encoding="utf-8"
    )
    (bundle / "fontconfig" / "windows").mkdir(parents=True)
    (bundle / "fontconfig" / "windows" / "fonts.conf").write_text(
        '<?xml version="1.0"?><fontconfig><dir prefix="cwd">fonts</dir></fontconfig>',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()

    fc_file, src, warns = _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    assert src == "camoucat_windows_pack"
    assert warns == []
    assert fc_file and Path(fc_file).is_file()
    xml = Path(fc_file).read_text(encoding="utf-8")
    assert str(bundle / "fonts" / "W") in xml
    assert str(bundle / "fonts" / "LMW") in xml
    assert "<cachedir>" in xml

    # Linux with system fonts.conf builds a curated profile-seeded fontconfig XML
    # that preserves all 97 core Linux families, excludes obscure server fonts, and varies by seed.
    fake_sys_fc = tmp_path / "sys_fonts.conf"
    fake_sys_fc.write_text("<fontconfig></fontconfig>", encoding="utf-8")
    work_lin_a = tmp_path / "work_lin_a"
    work_lin_b = tmp_path / "work_lin_b"
    work_lin_a.mkdir()
    work_lin_b.mkdir()
    fc_a, src_a, warns_a = _prepare_chrome_fontconfig(
        "linux",
        work_lin_a,
        camoucat_dir=bundle,
        seed=1001,
        extra_fonts=["Custom & Co\x00"],
        system_fonts_conf=fake_sys_fc,
    )
    fc_b, src_b, warns_b = _prepare_chrome_fontconfig(
        "linux",
        work_lin_b,
        camoucat_dir=bundle,
        seed=2002,
        extra_fonts=["Custom & Co"],
        system_fonts_conf=fake_sys_fc,
    )
    assert src_a == "linux_curated_profile" and warns_a == [] and Path(fc_a).is_file()
    assert src_b == "linux_curated_profile" and warns_b == [] and Path(fc_b).is_file()
    xml_a = Path(fc_a).read_text(encoding="utf-8")
    xml_b = Path(fc_b).read_text(encoding="utf-8")
    assert "<rejectfont>" in xml_a and "<pattern/>" in xml_a
    assert "<string>Ubuntu</string>" in xml_a and "<string>Sarai</string>" in xml_a
    assert "<string>Custom &amp; Co</string>" in xml_a and "\x00" not in xml_a
    assert "<string>aakar</string>" not in xml_a
    assert xml_a != xml_b
    # Deterministic for the same seed
    work_lin_a2 = tmp_path / "work_lin_a2"
    work_lin_a2.mkdir()
    fc_a2, _, _ = _prepare_chrome_fontconfig(
        "linux",
        work_lin_a2,
        camoucat_dir=bundle,
        seed=1001,
        extra_fonts=["Custom & Co"],
        system_fonts_conf=fake_sys_fc,
    )
    assert Path(fc_a2).read_text(encoding="utf-8") == xml_a

    # OS_FONT_WHITELIST["linux"] must cover every curated Linux font (core + optional)
    from sandbox.browser_fingerprint import OS_FONT_WHITELIST
    from sandbox.camoucat_driver import _validate_fingerprint_options
    from sandbox.chrome_driver import _LINUX_CORE_FONTS, _LINUX_OPTIONAL_DESKTOP_FONTS

    missing_wl = {
        f.lower() for f in (*_LINUX_CORE_FONTS, *_LINUX_OPTIONAL_DESKTOP_FONTS)
    } - OS_FONT_WHITELIST["linux"]
    assert missing_wl == set()
    with pytest.raises(ValueError):
        _validate_fingerprint_options({"fonts": ["Ubuntu\x00"]})

    # Linux falls back cleanly when system fonts.conf is unavailable
    fc_lin_fb, src_lin_fb, warns_lin_fb = _prepare_chrome_fontconfig(
        "linux",
        work,
        camoucat_dir=bundle,
        system_fonts_conf=tmp_path / "missing.conf",
    )
    assert fc_lin_fb == "" and src_lin_fb == "system_fontconfig" and warns_lin_fb == []

    # macOS without M font group falls back cleanly with an explanatory warning.
    fc_mac, src_mac, warns_mac = _prepare_chrome_fontconfig("macos", work, camoucat_dir=bundle)
    assert fc_mac == "" and src_mac == "system_fontconfig" and len(warns_mac) == 1


def test_fingerprint_diagnostics_checks_webgl_and_ch_arch() -> None:
    diag_bad = evaluate_fingerprint_diagnostics(
        {
            "language": "en-US",
            "timezone": "America/New_York",
            "screen_width": 1440,
            "screen_height": 900,
            "outer_width": 1440,
            "outer_height": 900,
            "inner_width": 1440,
            "inner_height": 813,
            "device_pixel_ratio": 1.0,
            "hardware_concurrency": 8,
            "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36",
            "platform": "Linux x86_64",
            "ua_data_platform": "Linux",
            "ua_data_architecture": "arm",
            "webgl_available": False,
        },
        expected_os="linux",
        expected_window=(1440, 900),
        expected_locale="en-US",
        expected_timezone="America/New_York",
        expected_hardware_concurrency=8,
        expect_webgl_available=True,
        geo_source="geoip",
    )
    assert "webgl_unavailable" in diag_bad["mismatch_fields"]
    assert "client_hints_arch" in diag_bad["mismatch_fields"]
    assert diag_bad["fingerprint_status"] == "partial"

    diag_ok = evaluate_fingerprint_diagnostics(
        {
            "language": "en-US",
            "timezone": "America/New_York",
            "screen_width": 1440,
            "screen_height": 900,
            "outer_width": 1440,
            "outer_height": 900,
            "inner_width": 1440,
            "inner_height": 813,
            "device_pixel_ratio": 1.0,
            "hardware_concurrency": 8,
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36",
            "platform": "Win32",
            "ua_data_platform": "Windows",
            "ua_data_architecture": "x86",
            "ua_data_bitness": "64",
            "ua_data_brands": [{"brand": "Google Chrome", "version": "159"}],
            "webgl_available": True,
            "webgl2_available": True,
        },
        expected_os="windows",
        expected_window=(1440, 900),
        expected_locale="en-US",
        expected_timezone="America/New_York",
        expected_hardware_concurrency=8,
        expect_webgl_available=True,
        geo_source="geoip",
    )
    assert diag_ok["mismatch_fields"] == []
    assert diag_ok["fingerprint_status"] == "aligned"


def test_default_chrome_os_setting_defaults_to_windows_and_validates(tmp_path: Path) -> None:
    from host.state_db import HostStateStore

    store = HostStateStore(tmp_path / "data")
    assert store.get_settings()["default_chrome_os"] == "windows"
    updated = store.update_settings({"default_chrome_os": "linux"})
    assert updated["default_chrome_os"] == "linux"
    assert store.get_settings()["default_chrome_os"] == "linux"
    updated_mac = store.update_settings({"default_chrome_os": "macos"})
    assert updated_mac["default_chrome_os"] == "macos"
    with pytest.raises(ValueError):
        store.update_settings({"default_chrome_os": "bsd"})


def test_chrome_provisioner_inspect_and_install_validation(tmp_path: Path) -> None:
    prov = ChromeProvisioner(tmp_path / "data")
    assert prov._inspect_installed_sync()["installed"] is False
    with pytest.raises(ValueError):
        prov.start_install(version_tag="bad;version")
    assert DEFAULT_CHROME_VERSION.startswith("159.")


@pytest.mark.asyncio
async def test_session_pool_engine_switch_closes_previous(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = BrowserSessionPool(max_sessions=4)
    created: list[str] = []

    class _FakeMgr:
        def __init__(self, tag: str, display):
            self.tag = tag
            self.display = display
            self.last_active_at = 1.0
            self.run_id = "r1"
            self.browser_id = "default"
            self.closed = False

        def touch(self) -> None:
            pass

        async def close(self, stop_display: bool = False, **kw):
            self.closed = True
            return {}

    monkeypatch.setattr(pool, "_allocate_display_for", lambda sid: type("D", (), {"managed": False})())
    monkeypatch.setattr("sandbox.chrome_driver.ChromeManager", lambda **kw: _FakeMgr("chrome", kw["display"]))
    monkeypatch.setattr("sandbox.chrome_driver.CamoucatManager", lambda **kw: _FakeMgr("firefox", kw["display"]))

    m1 = await pool.get_or_create("run_abc::default", run_id="run_abc", browser_engine="chrome")
    assert isinstance(m1, _FakeMgr) and m1.tag == "chrome"
    created.append(m1.tag)
    assert pool.get_existing("run_abc::default") is m1

    m2 = await pool.get_or_create("run_abc::default", run_id="run_abc", browser_engine="firefox")
    assert m1.closed is True
    assert m2.tag == "firefox"
    assert pool.engine_of("run_abc::default") == FIREFOX_ENGINE
    created.append(m2.tag)
    assert created == ["chrome", "firefox"]


def test_prepare_chrome_fontconfig_filters_to_pure_win11_base_fonts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess as sp
    import xml.etree.ElementTree as ET

    # Include '&' in path to verify XML escaping
    bundle = tmp_path / "bundle&159"
    (bundle / "fonts" / "W").mkdir(parents=True)
    (bundle / "fonts" / "LW").mkdir(parents=True)
    (bundle / "fonts" / "groups.json").write_text(
        '{"readBy": {"win": ["LW", "W"]}}', encoding="utf-8"
    )
    (bundle / "fontconfig" / "windows").mkdir(parents=True)
    (bundle / "fontconfig" / "windows" / "fonts.conf").write_text(
        '<?xml version="1.0"?><fontconfig><dir prefix="cwd">fonts</dir><cachedir prefix="xdg">fontconfig</cachedir></fontconfig>',
        encoding="utf-8",
    )

    f_arial = bundle / "fonts" / "W" / "arial.ttf"
    f_segoe = bundle / "fonts" / "W" / "segoeui.ttf"
    f_holo = bundle / "fonts" / "W" / "holomdl2.ttf"
    f_dejavu = bundle / "fonts" / "LW" / "DejaVuSans.ttf"
    f_opensym = bundle / "fonts" / "LW" / "opens__.ttf"
    f_gentium = bundle / "fonts" / "LW" / "GenBkBasR.ttf"
    for fp in (f_arial, f_segoe, f_holo, f_dejavu, f_opensym, f_gentium):
        fp.write_bytes(b"fake-ttf")

    fake_out = "\n".join(
        [
            f"{f_arial.resolve()}\tArial",
            f"{f_segoe.resolve()}\tSegoe UI",
            f"{f_holo.resolve()}\tHoloLens MDL2 Assets",
            f"{f_dejavu.resolve()}\tDejaVu Sans",
            f"{f_opensym.resolve()}\tOpenSymbol",
            f"{f_gentium.resolve()}\tGentium Book Basic",
        ]
    )

    fc_calls = [0]

    def _fake_run(*a, **kw):
        fc_calls[0] += 1
        return sp.CompletedProcess(a[0], 0, stdout=fake_out, stderr="")

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg&cache"))
    monkeypatch.setattr("sandbox.chrome_driver.shutil.which", lambda name: "/usr/bin/fc-query" if name == "fc-query" else None)
    monkeypatch.setattr("sandbox.chrome_driver.subprocess.run", _fake_run)

    work = tmp_path / "work&1"
    work.mkdir()
    fc_file, src, warns = _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    assert src == "camoucat_windows_clean"
    assert warns == []
    assert fc_calls[0] == 1
    xml = Path(fc_file).read_text(encoding="utf-8")
    # Must be valid XML even with '&' in paths, and template's xdg cachedir must be stripped
    root = ET.fromstring(xml)
    dirs = [el.text for el in root.findall("dir") if el.text]
    cachedirs = [el.text for el in root.findall("cachedir") if el.text]
    assert len(dirs) == 1
    assert len(cachedirs) == 1 and "fontconfig-chrome-windows" in cachedirs[0]
    clean_dir = Path(dirs[0])
    linked_names = sorted(p.name for p in clean_dir.iterdir() if p.suffix == ".ttf")
    assert linked_names == ["arial.ttf", "segoeui.ttf"]
    assert all(p.is_file() for p in clean_dir.iterdir() if p.suffix == ".ttf")

    # 2nd call hits cache without invoking fc-query again
    fc_file2, src2, _ = _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    assert src2 == "camoucat_windows_clean" and fc_calls[0] == 1 and Path(fc_file2).is_file()

    # Dangling symlink invalidates cache and triggers rebuild
    (clean_dir / "arial.ttf").unlink()
    (clean_dir / "arial.ttf").symlink_to(tmp_path / "does-not-exist.ttf")
    _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    assert fc_calls[0] == 2
    assert (clean_dir / "arial.ttf").is_file()

    # Non-zero fc-query exit falls back safely without caching partial output
    monkeypatch.setattr(
        "sandbox.chrome_driver.subprocess.run",
        lambda *a, **kw: sp.CompletedProcess(a[0], 1, stdout="", stderr="err"),
    )
    f_arial.write_bytes(b"changed-mtime-content")
    _, src_fail, _ = _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    assert src_fail == "camoucat_windows_pack"

    # Empty XDG_CACHE_HOME must not produce relative paths in XML
    monkeypatch.setenv("XDG_CACHE_HOME", "")
    fc_empty_env, _, _ = _prepare_chrome_fontconfig("windows", work, camoucat_dir=bundle)
    root_empty = ET.fromstring(Path(fc_empty_env).read_text(encoding="utf-8"))
    for el in root_empty.findall("cachedir"):
        assert el.text and Path(el.text).is_absolute()


def test_chrome_accept_language_and_default_preferences(tmp_path: Path) -> None:
    import json

    assert _build_chrome_accept_language("en-US") == "en-US,en"
    assert _build_chrome_accept_language("en-GB") == "en-GB,en"
    assert _build_chrome_accept_language("en_GB") == "en-GB,en"
    assert _build_chrome_accept_language("en") == "en-US,en"
    assert _build_chrome_accept_language("fr") == "fr,en-US,en"
    assert _build_chrome_accept_language("de-DE") == "de-DE,de,en-US,en"
    assert _build_chrome_accept_language("vi-VN") == "vi-VN,vi,en-US,en"
    assert _build_chrome_accept_language("ar-AE") == "ar-AE,ar,en-US,en"

    _write_chrome_default_preferences(tmp_path, accept_lang="pt-BR,pt,en-US,en")
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert "notifications" not in (prefs.get("profile") or {}).get("default_content_setting_values", {})
    assert "webrtc" not in prefs
    assert prefs["intl"]["accept_languages"] == "pt-BR,pt,en-US,en"
    assert prefs["intl"]["selected_languages"] == "pt-BR,pt,en-US,en"

    # Corrupt existing Preferences is recovered cleanly and writes webrtc.ip_handling_policy when requested
    (tmp_path / "Default" / "Preferences").write_text("{corrupt", encoding="utf-8")
    _write_chrome_default_preferences(
        tmp_path,
        accept_lang="ja-JP,ja,en-US,en",
        disable_non_proxied_udp=True,
    )
    prefs2 = json.loads((tmp_path / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert "notifications" not in (prefs2.get("profile") or {}).get("default_content_setting_values", {})
    assert prefs2["intl"]["accept_languages"] == "ja-JP,ja,en-US,en"
    assert prefs2["webrtc"]["ip_handling_policy"] == "disable_non_proxied_udp"

    # Non-dict existing Preferences fields (`null` / string) are replaced cleanly
    (tmp_path / "Default" / "Preferences").write_text(
        json.dumps({"intl": None, "webrtc": "invalid"}), encoding="utf-8"
    )
    _write_chrome_default_preferences(
        tmp_path,
        accept_lang="de-DE,de,en-US,en",
        disable_non_proxied_udp=True,
    )
    prefs3 = json.loads((tmp_path / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert prefs3["intl"]["accept_languages"] == "de-DE,de,en-US,en"
    assert prefs3["webrtc"]["ip_handling_policy"] == "disable_non_proxied_udp"

    # OS taskbar insets match desktop conventions and work_area does not trip window_screen_mismatch
    from sandbox.chrome_driver import _chrome_taskbar_insets

    assert _chrome_taskbar_insets("windows") == (0, 40)
    assert _chrome_taskbar_insets("linux") == (27, 0)
    assert _chrome_taskbar_insets("macos") == (25, 0)

    diag_wa = evaluate_fingerprint_diagnostics(
        {
            "language": "en-US",
            "timezone": "America/New_York",
            "screen_width": 1440,
            "screen_height": 900,
            "outer_width": 1440,
            "outer_height": 860,
            "inner_width": 1440,
            "inner_height": 773,
            "device_pixel_ratio": 1.0,
            "hardware_concurrency": 8,
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36",
            "platform": "Win32",
            "ua_data_platform": "Windows",
            "ua_data_architecture": "x86",
            "webgl_available": True,
        },
        expected_os="windows",
        expected_window=(1440, 860),
        expected_screen=(1440, 900),
        expected_work_area=(0, 0, 1440, 860),
        expected_locale="en-US",
        expected_timezone="America/New_York",
        expected_hardware_concurrency=8,
        expect_webgl_available=True,
        geo_source="geoip",
    )
    assert diag_wa["fingerprint_status"] == "aligned"
    assert "window_screen_mismatch" not in diag_wa["mismatch_fields"]


@pytest.mark.asyncio
async def test_chrome_browser_worker_cdp_overrides_shared_and_service_workers() -> None:
    import asyncio
    import json

    class _FakeCdp:
        def __init__(self, *, auto_ack: bool = False) -> None:
            self.calls: list[tuple[str, dict]] = []
            self.handlers: dict[str, list] = {}
            self.auto_ack = auto_ack
            self.detached = False

        def on(self, event: str, fn) -> None:
            self.handlers.setdefault(event, []).append(fn)

        async def send(self, method: str, params: dict | None = None) -> dict:
            p = dict(params or {})
            self.calls.append((method, p))
            if method == "Target.attachToTarget":
                return {"sessionId": f"nf-{p['targetId']}"}
            if method == "Target.sendMessageToTarget" and self.auto_ack:
                msg = json.loads(p["message"])
                for fn in self.handlers.get("Target.receivedMessageFromTarget", []):
                    fn({"sessionId": p["sessionId"], "message": json.dumps({"id": msg["id"], "result": {}})})
            return {}

        async def detach(self) -> None:
            self.detached = True

    mgr = ChromeManager(session_id="test_worker_cdp")
    watch = _FakeCdp()
    ctrl = _FakeCdp(auto_ack=True)
    mgr._browser_cdp_watch = watch
    mgr._browser_cdp_ctrl = ctrl
    ctrl.on("Target.receivedMessageFromTarget", mgr._handle_ctrl_target_message)
    mgr._ua_override_payload = _build_chrome_ua_override_payload(
        "windows", "159.0.8154.112", _build_chrome_user_agent("windows", "159.0.8154.112"), "vi-VN,vi,en-US,en"
    )
    mgr._locale_override = "vi-VN"
    mgr._timezone_override = "Asia/Ho_Chi_Minh"
    mgr._hardware_concurrency = 8

    # Concurrent duplicate attach for T_SW must only attach once via ctrl
    await asyncio.gather(
        mgr._handle_browser_worker_attached(
            {
                "sessionId": "flat-T_SW-1",
                "waitingForDebugger": True,
                "targetInfo": {"type": "shared_worker", "targetId": "T_SW", "url": "https://example.com/sw.js"},
            }
        ),
        mgr._handle_browser_worker_attached(
            {
                "sessionId": "flat-T_SW-2",
                "waitingForDebugger": True,
                "targetInfo": {"type": "shared_worker", "targetId": "T_SW", "url": "https://example.com/sw.js"},
            }
        ),
        mgr._handle_browser_worker_attached(
            {
                "sessionId": "flat-T_SVC",
                "waitingForDebugger": True,
                "targetInfo": {"type": "service_worker", "targetId": "T_SVC", "url": "https://example.com/svc.js"},
            }
        ),
        # Internal chrome-extension worker must be skipped for ctrl attach, but still detached on watch
        mgr._handle_browser_worker_attached(
            {
                "sessionId": "flat-EXT",
                "waitingForDebugger": True,
                "targetInfo": {
                    "type": "service_worker",
                    "targetId": "T_EXT",
                    "url": "chrome-extension://abcdef/bg.js",
                },
            }
        ),
    )

    assert mgr._worker_cdp_sessions == {"T_SW": "nf-T_SW", "T_SVC": "nf-T_SVC"}
    assert "T_EXT" not in mgr._worker_cdp_sessions
    assert mgr._cdp_pending_acks == {}
    sent_methods = [
        json.loads(p["message"])["method"]
        for m, p in ctrl.calls
        if m == "Target.sendMessageToTarget"
    ]
    for expected in (
        "Emulation.setUserAgentOverride",
        "Network.setUserAgentOverride",
        "Emulation.setLocaleOverride",
        "Emulation.setTimezoneOverride",
        "Emulation.setHardwareConcurrencyOverride",
    ):
        assert sent_methods.count(expected) == 2

    # All flat watcher sessions (including duplicate and internal extension) must be detached to resume
    detached = sorted(p["sessionId"] for m, p in watch.calls if m == "Target.detachFromTarget")
    assert detached == ["flat-EXT", "flat-T_SVC", "flat-T_SW-1", "flat-T_SW-2"]

    # Page-level child handler must skip service_worker/shared_worker when browser ctrl is active,
    # while still resuming waitingForDebugger.
    page_cdp = _FakeCdp()
    await mgr._handle_child_target_attached(
        page_cdp,
        {
            "sessionId": "p-sw",
            "waitingForDebugger": True,
            "targetInfo": {"type": "service_worker", "url": "https://example.com/svc.js"},
        },
    )
    page_methods = [json.loads(p["message"])["method"] for _, p in page_cdp.calls]
    assert page_methods == ["Runtime.runIfWaitingForDebugger"]

    # Stale sessionId detach must not evict an active session for the same targetId
    mgr._handle_browser_worker_detached({"targetId": "T_SW", "sessionId": "stale-sid"})
    assert mgr._worker_cdp_sessions.get("T_SW") == "nf-T_SW"
    mgr._handle_browser_worker_detached({"targetId": "T_SW", "sessionId": "nf-T_SW"})
    assert "T_SW" not in mgr._worker_cdp_sessions
    # sessionId-only detach cleans up matching entry
    mgr._handle_browser_worker_detached({"sessionId": "nf-T_SVC"})
    assert "T_SVC" not in mgr._worker_cdp_sessions


@pytest.mark.asyncio
async def test_chrome_setup_browser_cdp_cleans_up_on_partial_failure() -> None:
    created: list[object] = []

    class _DetachTracker:
        def __init__(self) -> None:
            self.detached = False

        async def detach(self) -> None:
            self.detached = True

    class _FlakyBrowser:
        async def new_browser_cdp_session(self):
            if not created:
                s = _DetachTracker()
                created.append(s)
                return s
            raise RuntimeError("ctrl create failed")

    mgr = ChromeManager(session_id="test_partial_cdp")
    mgr._context = type("Ctx", (), {"browser": _FlakyBrowser()})()
    mgr._ua_override_payload = {"userAgent": "x"}
    await mgr._setup_browser_cdp_worker_overrides()
    assert mgr._browser_cdp_watch is None
    assert mgr._browser_cdp_ctrl is None
    assert len(created) == 1 and getattr(created[0], "detached") is True


def test_gateway_geo_locale_and_canonical_timezone_normalization() -> None:
    import zoneinfo
    from gateway.proxy_pool_server import (
        LocalProxyPoolServer,
        _SINGLE_TZ_COUNTRY_MAP,
        _TIMEZONE_ALIAS_MAP,
        _infer_locale,
        _normalize_geo_timezone,
    )

    avail_tz = zoneinfo.available_timezones()
    for cc, tz in _SINGLE_TZ_COUNTRY_MAP.items():
        assert tz in avail_tz, f"invalid IANA tz {tz!r} for {cc}"
    for alias, canon in _TIMEZONE_ALIAS_MAP.items():
        assert canon in avail_tz, f"invalid canonical IANA tz {canon!r} for alias {alias!r}"

    assert _infer_locale("VN") == "vi-VN"
    assert _infer_locale("  vn ") == "vi-VN"
    assert _infer_locale("AE") == "ar-AE"
    assert _infer_locale("BR") == "pt-BR"
    assert _infer_locale("DE") == "de-DE"
    assert _infer_locale("TH") == "th-TH"
    assert _infer_locale("ZZ") == "en-US"  # never fabricates invalid "en-ZZ"
    assert _infer_locale(None) == "en-US"

    # Single-timezone country neighbor drift fixed (ipwho.is VN -> Asia/Bangkok)
    assert _normalize_geo_timezone("VN", "Asia/Bangkok") == "Asia/Ho_Chi_Minh"
    assert _normalize_geo_timezone("VN", "Asia/Saigon") == "Asia/Ho_Chi_Minh"
    assert _normalize_geo_timezone("UA", "Europe/Kiev") == "Europe/Kyiv"
    # Distinct-offset zones inside UA and CN are preserved
    assert _normalize_geo_timezone("UA", "Europe/Simferopol") == "Europe/Simferopol"
    assert _normalize_geo_timezone("CN", "Asia/Urumqi") == "Asia/Urumqi"
    assert _normalize_geo_timezone("CN", "Asia/Chongqing") == "Asia/Shanghai"
    assert _normalize_geo_timezone("IN", "Asia/Calcutta") == "Asia/Kolkata"
    assert _normalize_geo_timezone("AE", "") == "Asia/Dubai"
    assert _normalize_geo_timezone("MT", "") == "Europe/Malta"
    # Multi-timezone countries preserve exact city timezone and never fabricate America/New_York
    assert _normalize_geo_timezone("US", "America/Los_Angeles") == "America/Los_Angeles"
    assert _normalize_geo_timezone("US", "US/Pacific") == "America/Los_Angeles"
    assert _normalize_geo_timezone("BR", "America/Manaus") == "America/Manaus"
    assert _normalize_geo_timezone("AU", "") == ""
    assert _normalize_geo_timezone("ES", None) == ""

    vn_geo = LocalProxyPoolServer._normalize_geo_payload(
        "ipwhois",
        {
            "success": True,
            "ip": "113.190.1.1",
            "country": "Vietnam",
            "country_code": "  vn ",
            "city": "Hanoi",
            "timezone": {"id": "Asia/Bangkok"},
            "latitude": 21.02,
            "longitude": 105.85,
        },
        42.0,
    )
    assert vn_geo["country_code"] == "VN"
    assert vn_geo["locale"] == "vi-VN"
    assert vn_geo["timezone"] == "Asia/Ho_Chi_Minh"

    au_missing_tz = LocalProxyPoolServer._normalize_geo_payload(
        "ipinfo",
        {"ip": "1.1.1.1", "country": "au", "city": "Sydney"},
        18.0,
    )
    assert au_missing_tz["country_code"] == "AU"
    assert au_missing_tz["locale"] == "en-AU"
    assert au_missing_tz["timezone"] == ""

    blank_cc = LocalProxyPoolServer._normalize_geo_payload(
        "ipwhois",
        {"success": True, "ip": "8.8.8.8", "country_code": "   "},
        12.0,
    )
    assert blank_cc["country_code"] == ""
    assert blank_cc["locale"] == ""
    assert blank_cc["timezone"] == ""


@pytest.mark.asyncio
async def test_chrome_start_launch_kwargs_reuse_and_close_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import types as _types

    launch_calls: list[dict] = []

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        def on(self, *_a, **_kw) -> None:
            pass

        async def evaluate(self, *_a, **_kw) -> dict:
            return {
                "language": "de-DE",
                "languages": ["de-DE", "de", "en-US", "en"],
                "timezone": "Europe/Berlin",
                "screen_width": 1440,
                "screen_height": 900,
                "outer_width": 1440,
                "outer_height": 900,
                "inner_width": 1440,
                "inner_height": 813,
                "device_pixel_ratio": 1.0,
                "hardware_concurrency": 8,
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/159.0.0.0 Safari/537.36",
                "platform": "Win32",
                "ua_data_platform": "Windows",
                "ua_data_architecture": "x86",
                "ua_data_bitness": "64",
                "webgl_available": True,
                "webgl2_available": True,
            }

        async def close(self) -> None:
            self._closed = True

    class _FakeCdp:
        def __init__(self) -> None:
            self.detached = False

        def on(self, *_a, **_kw) -> None:
            pass

        async def send(self, *_a, **_kw) -> dict:
            return {}

        async def detach(self) -> None:
            self.detached = True

    class _FakeBrowser:
        version = "159.0.8154.112"

        def __init__(self) -> None:
            self.sessions: list[_FakeCdp] = []

        async def new_browser_cdp_session(self) -> _FakeCdp:
            s = _FakeCdp()
            self.sessions.append(s)
            return s

    class _FakeContext:
        def __init__(self) -> None:
            self.browser = _FakeBrowser()
            self.pages = [_FakePage()]
            self.cdp_sessions: list[_FakeCdp] = []

        def on(self, *_a, **_kw) -> None:
            pass

        async def new_cdp_session(self, _page) -> _FakeCdp:
            s = _FakeCdp()
            self.cdp_sessions.append(s)
            return s

        async def close(self) -> None:
            for p in self.pages:
                p._closed = True

    class _FakeChromium:
        async def launch_persistent_context(self, udd: str, **kwargs):
            launch_calls.append({"udd": udd, "kwargs": kwargs})
            return _FakeContext()

    class _FakePwCm:
        async def __aenter__(self):
            return type("PW", (), {"chromium": _FakeChromium()})()

        async def __aexit__(self, *_a):
            return False

    fake_patchright = _types.ModuleType("patchright")
    fake_patchright_async = _types.ModuleType("patchright.async_api")
    setattr(fake_patchright_async, "async_playwright", lambda: _FakePwCm())
    monkeypatch.setitem(sys.modules, "patchright", fake_patchright)
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_patchright_async)
    monkeypatch.setattr("sandbox.path_guard.SANDBOX_ROOT", tmp_path)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("LANGUAGE", "zh_CN")
    monkeypatch.setattr(
        "sandbox.chrome_driver.get_chrome_runtime_info",
        lambda: {"installed": True, "path": "/opt/chrome/chrome", "version": "159.0.8154.112"},
    )
    monkeypatch.setattr("sandbox.chrome_driver._prepare_chrome_fontconfig", lambda *_a, **_kw: ("", "system_fontconfig", []))
    monkeypatch.setattr("sandbox.chrome_driver._snap_browser_window_to_display", lambda *_a, **_kw: True)
    monkeypatch.setattr("sandbox.chrome_driver._query_display_resolution", lambda *_a, **_kw: (1440, 900))
    monkeypatch.setattr("sandbox.chrome_driver._clean_chrome_temp_profiles", lambda *_a, **_kw: (0, 0))

    disp = type("Disp", (), {"managed": False, "display_str": ":99", "display_num": 99, "vnc_port": 5900, "_screen_width": 1440, "_screen_height": 900})()

    async def _ensure_started(**_kw):
        return None

    disp.ensure_started = _ensure_started

    mgr = ChromeManager(session_id="launch_test", display=disp)
    monkeypatch.setattr(mgr, "_snapshot_chrome_pids", lambda *_a: set())
    monkeypatch.setattr(mgr, "_snapshot_udd_pids", lambda *_a: set())

    async def _stub_start_strut(*, target_os: str, width: int, height: int):
        return (0, 0, width, height)

    async def _stub_stop_strut():
        return None

    monkeypatch.setattr(mgr, "_start_taskbar_strut", _stub_start_strut)
    monkeypatch.setattr(mgr, "_stop_taskbar_strut", _stub_stop_strut)

    # 1. Cold start without exit_ip, chromeless=False
    st1 = await mgr.start_or_reset_session(
        geo_profile={"locale": "de-DE", "timezone": "Europe/Berlin"},
        chromeless=False,
    )
    assert st1["reused"] is False
    assert len(launch_calls) == 1
    kw1 = launch_calls[0]["kwargs"]
    assert "locale" not in kw1
    assert "user_agent" not in kw1
    assert "LC_ALL" not in kw1["env"]
    assert "LANGUAGE" not in kw1["env"]
    assert kw1["env"]["LANG"] == "de_DE.UTF-8"
    assert kw1["env"]["TZ"] == "Europe/Berlin"
    assert any(a.startswith("--user-agent=") for a in kw1["args"])
    assert "--use-fake-device-for-media-stream" not in kw1["args"]
    assert not any(a.startswith("--accept-lang=") for a in kw1["args"])
    assert "--lang=de" in kw1["args"]
    for ignored in ("--enable-automation", "--disable-field-trial-config"):
        assert ignored in kw1["ignore_default_args"]
    assert "--disable-blink-features=AutomationControlled" not in kw1["ignore_default_args"]
    assert "--use-fake-ui-for-media-stream" not in kw1["args"]
    assert not any(a.startswith("--force-webrtc-ip-handling-policy") for a in kw1["args"])

    # 2. Reuse with chromeless=None must NOT kill the chromeless=False session
    st2 = await mgr.start_or_reset_session(
        geo_profile={"locale": "de-DE", "timezone": "Europe/Berlin"},
        chromeless=None,
    )
    assert st2["reused"] is True
    assert len(launch_calls) == 1

    # 3. Cold-to-warm exit_ip transition ("" -> "1.2.3.4") must restart instead of reusing
    st3 = await mgr.start_or_reset_session(
        geo_profile={"ip": "1.2.3.4", "locale": "de-DE", "timezone": "Europe/Berlin"},
        chromeless=None,
    )
    assert st3["reused"] is False
    assert len(launch_calls) == 2

    # 3b. humanize: Chrome start accepts the kwarg; same level reuses, a different
    # level must restart instead of silently keeping the old pointer profile.
    launches_before = len(launch_calls)
    st_same = await mgr.start_or_reset_session(
        geo_profile={"ip": "1.2.3.4", "locale": "de-DE", "timezone": "Europe/Berlin"},
        chromeless=None,
        humanize="balanced",
    )
    assert st_same["reused"] is True
    assert len(launch_calls) == launches_before
    assert mgr._humanize_level == 1
    assert mgr._current_config["humanize"] == 1
    st_off = await mgr.start_or_reset_session(
        geo_profile={"ip": "1.2.3.4", "locale": "de-DE", "timezone": "Europe/Berlin"},
        chromeless=None,
        humanize="off",
    )
    assert st_off["reused"] is False
    assert len(launch_calls) == launches_before + 1
    assert mgr._humanize_level == 0
    assert mgr._current_config["humanize"] == 0

    # 4. Close cancels in-flight CDP tasks, clears pending acks, and detaches browser/page CDP sessions
    stuck = mgr._schedule_cdp_task(asyncio.sleep(30))
    pending_ack = asyncio.get_running_loop().create_future()
    mgr._cdp_pending_acks[9999] = pending_ack
    ctx = mgr._context
    await mgr._close_unlocked(flush_artifacts=False, clean_run_captcha_tmp=False)
    assert stuck is not None and stuck.cancelled()
    assert pending_ack.cancelled()
    assert mgr._ua_override_payload is None
    assert mgr._cdp_tasks == set()
    assert mgr._cdp_pending_acks == {}
    assert all(s.detached for s in ctx.browser.sessions)
    assert all(s.detached for s in ctx.cdp_sessions)


@pytest.mark.asyncio
async def test_chrome_provisioner_validates_every_redirect_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    prov = ChromeProvisioner(tmp_path / "data")
    validated_urls: list[str] = []

    async def _fake_validate(raw_url: str, *, label: str = "Camoucat") -> str:
        assert label == "Chrome"
        validated_urls.append(raw_url)
        if "169.254.169.254" in raw_url or raw_url.startswith("http://"):
            raise RuntimeError(f"blocked redirect target: {raw_url}")
        return raw_url

    monkeypatch.setattr("host.chrome_provisioner._validate_download_url_dns", _fake_validate)

    # Case 1: Redirect to cloud metadata IP is blocked immediately without retrying
    seen_reqs: list[str] = []

    def _ssrf_handler(request: httpx.Request) -> httpx.Response:
        seen_reqs.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest/meta-data"})

    orig_client = httpx.AsyncClient

    def _mock_client(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False
        kwargs["transport"] = httpx.MockTransport(_ssrf_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("host.chrome_provisioner.httpx.AsyncClient", _mock_client)
    part_dest = tmp_path / "chrome.zip.part"
    with pytest.raises(RuntimeError, match="blocked redirect target"):
        await prov._download_archive("https://storage.googleapis.com/cft/chrome.zip", part_dest, max_attempts=3)
    assert len(seen_reqs) == 1  # aborted on first attempt, never retried SSRF
    assert "https://169.254.169.254/latest/meta-data" in validated_urls

    # Case 2: Valid HTTPS redirect hop succeeds and validates both initial URL and redirect target
    validated_urls.clear()
    payload_bytes = b"PK\x03\x04fake-chrome-zip"

    def _ok_redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "storage.googleapis.com":
            return httpx.Response(302, headers={"Location": "https://cdn.example.com/chrome.zip"})
        return httpx.Response(
            200,
            content=payload_bytes,
            headers={"Content-Length": str(len(payload_bytes))},
        )

    def _mock_ok_client(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False
        kwargs["transport"] = httpx.MockTransport(_ok_redirect_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("host.chrome_provisioner.httpx.AsyncClient", _mock_ok_client)
    got_len = await prov._download_archive("https://storage.googleapis.com/cft/chrome.zip", part_dest, max_attempts=2)
    assert got_len == len(payload_bytes)
    assert part_dest.read_bytes() == payload_bytes
    assert "https://cdn.example.com/chrome.zip" in validated_urls

    # Case 3: Excessive redirect hops and missing Location fail cleanly
    def _loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://storage.googleapis.com/cft/loop"})

    def _mock_loop_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_loop_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("host.chrome_provisioner.httpx.AsyncClient", _mock_loop_client)
    part_dest2 = tmp_path / "chrome2.zip.part"
    with pytest.raises(RuntimeError, match="重定向次数过多"):
        await prov._download_archive("https://storage.googleapis.com/cft/chrome.zip", part_dest2, max_attempts=1)

    # Case 4: HTTP 416 with mismatched Content-Range is NOT falsely treated as complete
    part_bad = tmp_path / "chrome_bad416.zip.part"
    part_bad.write_bytes(b"stale-oversized-bytes")
    calls_416 = [0]

    def _handler_416(request: httpx.Request) -> httpx.Response:
        calls_416[0] += 1
        if calls_416[0] == 1:
            return httpx.Response(416, headers={"Content-Range": "bytes */5"})
        return httpx.Response(200, content=b"fresh", headers={"Content-Length": "5", "ETag": '"v2"'})

    def _mock_416_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler_416)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr("host.chrome_provisioner.httpx.AsyncClient", _mock_416_client)
    got_416 = await prov._download_archive("https://storage.googleapis.com/cft/chrome.zip", part_bad, max_attempts=2)
    assert got_416 == 5
    assert part_bad.read_bytes() == b"fresh"

    # Case 5: check_update_async rejects unsafe redirect target & surfaces Chrome error label
    def _check_ssrf_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://metadata.google.internal/v1"})

    def _mock_check_client(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False
        kwargs["transport"] = httpx.MockTransport(_check_ssrf_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.undo()  # restore real _validate_download_url_dns!
    monkeypatch.setattr("host.chrome_provisioner.httpx.AsyncClient", _mock_check_client)
    st_check = await prov.check_update_async()
    assert "Chrome" in st_check["check_error"] and "Camoucat" not in st_check["check_error"]


@pytest.mark.asyncio
async def test_validate_download_url_blocks_idna_unicode_dots_and_single_label_hosts() -> None:
    from host.camoucat_provisioner import _validate_download_url, _validate_download_url_dns

    for bad in (
        "https://metadata\u3002google\u3002internal/computeMetadata",
        "https://host\uff0edocker\uff0einternal/x",
        "https://169\u3002254\u3002169\u3002254/latest",
        "https://127\u30020\u30020\u30021/secret",
        "https://sandbox\u3002/x",
        "https://caddy/admin",
        "https://2852039166/x",
        "https://0xa9fea9fe/x",
        "https://user:pass@storage.googleapis.com/file.zip",
    ):
        with pytest.raises(RuntimeError) as exc_info:
            _validate_download_url(bad, label="Chrome")
        assert "Chrome" in str(exc_info.value) and "Camoucat" not in str(exc_info.value)
        with pytest.raises(RuntimeError):
            await _validate_download_url_dns(bad, label="Chrome")


@pytest.mark.asyncio
async def test_system_status_runtimes_counts_include_chrome(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from host.routes.auth_system import build_auth_system_router
    from host.state_db import HostStateStore

    store = HostStateStore(tmp_path / "data")
    store.update_settings({"default_browser_engine": "firefox"})

    class _StubDocker:
        async def health(self) -> dict:
            return {"online": True, "gateway": "ok", "sandbox": {"online": True, "status": "ok"}}

    class _StubAppUpdater:
        def status(self) -> dict:
            return {"current_version": "1.8.15", "update_available": False}

    class _StubMail:
        def count_by_kind(self) -> dict:
            return {"total": 0}

    class _StubProv:
        def __init__(self, installed: bool, update: bool, version: str = "") -> None:
            self._installed = installed
            self._update = update
            self._version = version

        async def status_async(self, **_kw) -> dict:
            return {
                "installed": self._installed,
                "update_available": self._update,
                "version": self._version,
            }

    ctx = SimpleNamespace(
        store=store,
        auth=object(),
        docker_mgr=_StubDocker(),
        mail_gw=_StubMail(),
        llm_gw=object(),
        orchestrator=object(),
        source_runner=object(),
        watchdog=object(),
        remote_approval=object(),
        feishu_callback=object(),
        feishu_ws=object(),
        app_updater=_StubAppUpdater(),
        camoucat_provisioner=_StubProv(False, False),
        chrome_provisioner=_StubProv(True, True, "159.0.8154.112"),
        rea_provisioner=_StubProv(True, False),
        rea_tools_provisioner=_StubProv(False, False),
    )
    app = FastAPI()
    app.include_router(build_auth_system_router(ctx))  # type: ignore[arg-type]
    client = TestClient(app)
    resp = client.get("/api/system/status")
    assert resp.status_code == 200
    rt = resp.json()["runtimes"]
    assert rt["camoucat_installed"] is False
    assert rt["chrome_installed"] is True
    assert rt["rea_installed"] is True
    assert rt["total_count"] == 3
    assert rt["ready_count"] == 2
    assert rt["updates_count"] == 1


def _build_fake_chrome_deb(dest: Path, files: dict[str, bytes] | None = None) -> bytes:
    """Create a minimal valid Debian `.deb` archive (`ar` + `data.tar.xz`)."""
    import io
    import tarfile

    payload_files = files if files is not None else {"./opt/google/chrome/chrome": b"#!/bin/sh\necho chrome\n"}
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:xz") as tf:
        for name, content in payload_files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o755 if name.endswith("/chrome") else 0o644
            tf.addfile(info, io.BytesIO(content))
    data_tar_xz = tar_buf.getvalue()

    def _ar_entry(member_name: str, data: bytes) -> bytes:
        hdr = f"{member_name:<16}0           0     0     100644  {len(data):<10}`\n".encode("ascii")
        pad = b"\n" if (len(data) % 2) else b""
        return hdr + data + pad

    raw = b"!<arch>\n" + _ar_entry("debian-binary", b"2.0\n") + _ar_entry("data.tar.xz", data_tar_xz)
    dest.write_bytes(raw)
    return raw


@pytest.mark.asyncio
async def test_chrome_provisioner_install_status_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import hashlib
    import json

    # --- Part A: Cold-start update preserves installed=True & existing version before first poll ---
    data_dir = tmp_path / "cold_update"
    cache_root = data_dir / "chrome_cache"
    old_bin = cache_root / "chrome" / "159.0.8154.110-aaa111" / "google-chrome" / "chrome"
    old_bin.parent.mkdir(parents=True, exist_ok=True)
    old_bin.write_bytes(b"#!/bin/sh\necho old\n")
    (cache_root / "active.json").write_text(
        json.dumps(
            {
                "version": "159.0.8154.110",
                "binary_rel": "chrome/159.0.8154.110-aaa111/google-chrome/chrome",
                "deb_arch": "amd64",
                "channel": "stable",
                "distribution": "google-chrome-stable",
                "folder_name": "google-chrome",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("host.chrome_provisioner._platform_spec", lambda: ("amd64", "google-chrome"))
    dl_gate = asyncio.Event()
    dl_entered = asyncio.Event()
    sample_deb_bytes = _build_fake_chrome_deb(tmp_path / "_sample_new.deb", {"./opt/google/chrome/chrome": b"#!/bin/sh\necho new\n"})
    sample_sha256 = hashlib.sha256(sample_deb_bytes).hexdigest()

    async def _fake_resolve(_self, req_ver: str, deb_arch: str, *, explicit_version: bool = False):
        return (req_ver, f"https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_{req_ver}-1_{deb_arch}.deb", sample_sha256)

    async def _fake_download_deb(_self, _url: str, part_dest: Path, **_kw) -> int:
        dl_entered.set()
        await dl_gate.wait()
        part_dest.write_bytes(sample_deb_bytes)
        return len(sample_deb_bytes)

    async def _fake_probe_ok(_self, *, version: str = "", **_kw) -> tuple[bool, str]:
        return True, f"Google Chrome {version} ok"

    monkeypatch.setattr(ChromeProvisioner, "_resolve_download_target", _fake_resolve)
    monkeypatch.setattr(ChromeProvisioner, "_download_archive", _fake_download_deb)
    monkeypatch.setattr(ChromeProvisioner, "_probe_launch", _fake_probe_ok)

    prov = ChromeProvisioner(data_dir)
    # Invoke start_install immediately without calling status_async first
    snap = prov.start_install(version_tag="159.0.8154.112", mode="install")
    assert snap["installed"] is True
    assert snap["version"] == "159.0.8154.110"
    assert snap["running"] is True
    assert snap["installing"] is True
    assert snap["mode"] == "update"
    assert snap["installing_version"] == "159.0.8154.112"
    assert snap["update_available"] is False
    assert snap["host_home"]

    await asyncio.wait_for(dl_entered.wait(), timeout=2.0)
    mid = await prov.status_async()
    assert mid["installed"] is True
    assert mid["version"] == "159.0.8154.110"
    assert mid["running"] is True
    assert mid["installing"] is True
    assert mid["mode"] == "update"
    assert mid["installing_version"] == "159.0.8154.112"
    assert mid["update_available"] is False

    dl_gate.set()
    assert prov._task is not None
    await prov._task
    done = await prov.status_async()
    assert done["installed"] is True
    assert done["version"] == "159.0.8154.112"
    assert done["running"] is False
    assert done["installing"] is False
    assert done["phase"] == "ready"
    assert done["distribution"] == "google-chrome-stable"

    # --- Part B: First-time install transitions installing -> verifying (installed=True) -> error preserved ---
    fresh_dir = tmp_path / "fresh_install"
    dl_gate2 = asyncio.Event()
    dl_entered2 = asyncio.Event()
    probe_gate = asyncio.Event()
    probe_entered = asyncio.Event()
    fresh_deb_bytes = _build_fake_chrome_deb(tmp_path / "_sample_fresh.deb", {"./opt/google/chrome/chrome": b"#!/bin/sh\necho fresh\n"})
    fresh_sha256 = hashlib.sha256(fresh_deb_bytes).hexdigest()

    async def _fake_resolve2(_self, req_ver: str, deb_arch: str, *, explicit_version: bool = False):
        return (req_ver, f"https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_{req_ver}-1_{deb_arch}.deb", fresh_sha256)

    async def _fake_download_deb2(_self, _url: str, part_dest: Path, **_kw) -> int:
        dl_entered2.set()
        await dl_gate2.wait()
        part_dest.write_bytes(fresh_deb_bytes)
        return len(fresh_deb_bytes)

    async def _fake_probe_fail(_self, *, version: str = "", **_kw) -> tuple[bool, str]:
        probe_entered.set()
        await probe_gate.wait()
        return False, "probe failed"

    monkeypatch.setattr(ChromeProvisioner, "_resolve_download_target", _fake_resolve2)
    monkeypatch.setattr(ChromeProvisioner, "_download_archive", _fake_download_deb2)
    monkeypatch.setattr(ChromeProvisioner, "_probe_launch", _fake_probe_fail)

    prov2 = ChromeProvisioner(fresh_dir)
    # Even if caller passes mode="update" when nothing is installed on disk, it coerces to "install"
    snap2 = prov2.start_install(version_tag="159.0.8154.112", mode="update")
    assert snap2["installed"] is False
    assert snap2["running"] is True
    assert snap2["installing"] is True
    assert snap2["mode"] == "install"
    assert snap2["phase"] == "installing"
    assert snap2["installing_version"] == "159.0.8154.112"

    await asyncio.wait_for(dl_entered2.wait(), timeout=2.0)
    st_dl = await prov2.status_async()
    assert st_dl["installed"] is False
    assert st_dl["phase"] == "installing"
    assert st_dl["installing_version"] == "159.0.8154.112"

    dl_gate2.set()
    await asyncio.wait_for(probe_entered.wait(), timeout=2.0)
    st_verify = await prov2.status_async()
    assert st_verify["installed"] is True
    assert st_verify["version"] == "159.0.8154.112"
    assert st_verify["phase"] == "verifying"
    assert st_verify["running"] is True
    assert st_verify["mode"] == "install"

    probe_gate.set()
    assert prov2._task is not None
    await prov2._task
    st_err = await prov2.status_async()
    assert st_err["installed"] is True
    assert st_err["running"] is False
    assert st_err["phase"] == "error"
    assert "probe failed" in st_err["check_error"]

    # --- Part C: repair_async persists error phase + check_error when launch probe fails ---
    async def _fake_repair_probe_fail(_self, *, version: str = "", **_kw) -> tuple[bool, str]:
        return False, "repair probe failed"

    monkeypatch.setattr(ChromeProvisioner, "_probe_launch", _fake_repair_probe_fail)
    prov.phase = "ready"
    prov.check_error = ""
    rep = await prov.repair_async()
    assert rep["ok"] is True
    assert rep["launch_ok"] is False
    assert rep["phase"] == "error"
    assert "repair probe failed" in rep["check_error"]
    post_rep = await prov.status_async()
    assert post_rep["phase"] == "error"
    assert "repair probe failed" in post_rep["check_error"]


@pytest.mark.asyncio
async def test_chrome_download_bounded_206_and_404_fail_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    prov = ChromeProvisioner(tmp_path / "data")

    async def _fake_validate(raw_url: str, *, label: str = "Camoucat") -> str:
        return raw_url

    monkeypatch.setattr("host.chrome_provisioner._validate_download_url_dns", _fake_validate)
    orig_client = httpx.AsyncClient

    # 1. Permanent 404 fails fast on attempt 1 (no 6x retry loop)
    calls_404 = [0]

    def _handler_404(_request: httpx.Request) -> httpx.Response:
        calls_404[0] += 1
        return httpx.Response(404)

    monkeypatch.setattr(
        "host.chrome_provisioner.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_handler_404)}),
    )
    with pytest.raises(RuntimeError, match="HTTP 404"):
        await prov._download_archive("https://storage.googleapis.com/cft/missing.zip", tmp_path / "m.part", max_attempts=4)
    assert calls_404[0] == 1

    # 2. Bounded 206 slice keeps Content-Range total (does not clobber with slice Content-Length) and completes on next resume
    part = tmp_path / "bounded.part"
    part.write_bytes(b"0123")
    req_ranges: list[str] = []

    def _handler_bounded(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range", "")
        req_ranges.append(rng)
        if rng == "bytes=4-":
            return httpx.Response(
                206,
                content=b"456",
                headers={"Content-Range": "bytes 4-6/10", "Content-Length": "3", "ETag": '"v1"'},
            )
        if rng == "bytes=7-":
            return httpx.Response(
                206,
                content=b"789",
                headers={"Content-Range": "bytes 7-9/10", "Content-Length": "3", "ETag": '"v1"'},
            )
        return httpx.Response(500)

    monkeypatch.setattr(
        "host.chrome_provisioner.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_handler_bounded)}),
    )
    async def _no_sleep(_sec: float) -> None:
        return None
    monkeypatch.setattr("host.chrome_provisioner.asyncio.sleep", _no_sleep)
    got = await prov._download_archive("https://storage.googleapis.com/cft/ok.zip", part, max_attempts=3)
    assert got == 10
    assert part.read_bytes() == b"0123456789"
    assert req_ranges == ["bytes=4-", "bytes=7-"]


@pytest.mark.asyncio
async def test_system_settings_rejects_uninstalled_default_browser_engine(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from host.routes.auth_system import build_auth_system_router
    from host.state_db import HostStateStore

    store = HostStateStore(tmp_path / "data")
    store.update_settings({"default_browser_engine": "firefox"})

    class _MutableProv:
        def __init__(self, installed: bool, running: bool = False, mode: str = "") -> None:
            self.installed = installed
            self.running = running
            self.mode = mode

        async def status_async(self, **_kw) -> dict:
            return {
                "installed": self.installed,
                "running": self.running,
                "mode": self.mode,
                "update_available": False,
                "version": "159.0.8154.112" if self.installed else "",
            }

    camoucat_prov = _MutableProv(installed=False)
    chrome_prov = _MutableProv(installed=False)

    ctx = SimpleNamespace(
        store=store,
        auth=object(),
        docker_mgr=object(),
        mail_gw=object(),
        llm_gw=object(),
        orchestrator=object(),
        source_runner=object(),
        watchdog=object(),
        remote_approval=object(),
        feishu_callback=object(),
        feishu_ws=object(),
        app_updater=object(),
        camoucat_provisioner=camoucat_prov,
        chrome_provisioner=chrome_prov,
        rea_provisioner=_MutableProv(installed=False),
        rea_tools_provisioner=_MutableProv(installed=False),
    )
    app = FastAPI()
    app.include_router(build_auth_system_router(ctx))  # type: ignore[arg-type]
    client = TestClient(app)

    # 1. Switching to uninstalled Chrome is rejected with 400
    r1 = client.put("/api/system/settings", json={"default_browser_engine": "chrome"})
    assert r1.status_code == 400
    assert "尚未安装" in r1.json()["detail"]
    assert store.get_settings()["default_browser_engine"] == "firefox"

    # 2. Switching to Chrome still finishing first-time install self-check is also rejected with 400
    chrome_prov.installed = True
    chrome_prov.running = True
    chrome_prov.mode = "install"
    r2 = client.put("/api/system/settings", json={"default_browser_engine": "chrome"})
    assert r2.status_code == 400
    assert "尚未安装完成" in r2.json()["detail"]
    assert store.get_settings()["default_browser_engine"] == "firefox"

    # 3. Once Chrome is installed and idle (or updating), switching succeeds
    chrome_prov.running = False
    chrome_prov.mode = ""
    r3 = client.put("/api/system/settings", json={"default_browser_engine": "chrome"})
    assert r3.status_code == 200
    assert store.get_settings()["default_browser_engine"] == "chrome"

    # 4. Idempotent save & unrelated settings still succeed even though Firefox is uninstalled
    r4 = client.put(
        "/api/system/settings",
        json={"default_browser_engine": "chrome", "default_chrome_os": "linux"},
    )
    assert r4.status_code == 200
    assert store.get_settings()["default_chrome_os"] == "linux"

    # 5. Switching back to uninstalled Firefox is rejected with 400
    r5 = client.put("/api/system/settings", json={"default_browser_engine": "firefox"})
    assert r5.status_code == 400
    assert "Camoucat" in r5.json()["detail"]
    assert store.get_settings()["default_browser_engine"] == "chrome"

    # 6. Invalid Chrome version tag in POST /api/system/chrome/install returns HTTP 400 (not 500)
    real_chrome_prov = ChromeProvisioner(tmp_path / "chrome_api_data")
    ctx.chrome_provisioner = real_chrome_prov
    app2 = FastAPI()
    app2.include_router(build_auth_system_router(ctx))  # type: ignore[arg-type]
    client2 = TestClient(app2)
    for bad_ver in ("159..1", "159.", "bad;ver", "159.0.8154.112.9"):
        r_bad = client2.post("/api/system/chrome/install", json={"version": bad_ver})
        assert r_bad.status_code == 400, f"expected 400 for {bad_ver!r}, got {r_bad.status_code}"


@pytest.mark.asyncio
async def test_chrome_taskbar_strut_stops_on_launch_failure_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types as _types

    stopped_calls: list[bool] = []

    class _FailChromium:
        async def launch_persistent_context(self, _udd: str, **_kw):
            raise RuntimeError("boom launch")

    class _FakePwCm:
        async def __aenter__(self):
            return type("PW", (), {"chromium": _FailChromium()})()

        async def __aexit__(self, *_a):
            return False

    fake_patchright = _types.ModuleType("patchright")
    fake_patchright_async = _types.ModuleType("patchright.async_api")
    setattr(fake_patchright_async, "async_playwright", lambda: _FakePwCm())
    monkeypatch.setitem(sys.modules, "patchright", fake_patchright)
    monkeypatch.setitem(sys.modules, "patchright.async_api", fake_patchright_async)
    monkeypatch.setattr("sandbox.path_guard.SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(
        "sandbox.chrome_driver.get_chrome_runtime_info",
        lambda: {"installed": True, "path": "/opt/chrome/chrome", "version": "159.0.8154.112"},
    )
    monkeypatch.setattr("sandbox.chrome_driver._prepare_chrome_fontconfig", lambda *_a, **_kw: ("", "system_fontconfig", []))
    monkeypatch.setattr("sandbox.chrome_driver._query_display_resolution", lambda *_a, **_kw: (1440, 900))

    disp = type("Disp", (), {"managed": False, "display_str": ":99", "display_num": 99, "vnc_port": 5900, "_screen_width": 1440, "_screen_height": 900})()

    async def _ensure_started(**_kw):
        return None

    disp.ensure_started = _ensure_started

    mgr = ChromeManager(session_id="strut_fail_test", display=disp)
    monkeypatch.setattr(mgr, "_snapshot_chrome_pids", lambda *_a: set())

    async def _fake_start_strut(*, target_os: str, width: int, height: int):
        assert target_os == "windows"
        return (0, 0, width, height - 40)

    async def _fake_stop_strut():
        stopped_calls.append(True)

    monkeypatch.setattr(mgr, "_start_taskbar_strut", _fake_start_strut)
    monkeypatch.setattr(mgr, "_stop_taskbar_strut", _fake_stop_strut)

    with pytest.raises(RuntimeError, match="boom launch"):
        await mgr.start_or_reset_session(fingerprint={"os": "windows"})
    # Called both during _close_unlocked before launch and in launch failure rollback
    assert len(stopped_calls) >= 2

    # Post-launch failure (e.g. during _setup_browser_cdp_worker_overrides) also tears down strut cleanly
    class _OkPage:
        url = "about:blank"
        def is_closed(self) -> bool:
            return False
        def on(self, *_a, **_kw) -> None:
            pass
        async def close(self) -> None:
            pass

    class _OkContext:
        def __init__(self) -> None:
            self.browser = type("B", (), {"version": "159.0.8154.112"})()
            self.pages = [_OkPage()]
            self.closed = False
        def on(self, *_a, **_kw) -> None:
            pass
        async def close(self) -> None:
            self.closed = True

    ok_ctx = _OkContext()

    class _OkChromium:
        async def launch_persistent_context(self, _udd: str, **_kw):
            return ok_ctx

    class _OkPwCm:
        async def __aenter__(self):
            return type("PW", (), {"chromium": _OkChromium()})()
        async def __aexit__(self, *_a):
            return False

    setattr(fake_patchright_async, "async_playwright", lambda: _OkPwCm())
    stopped_before = len(stopped_calls)

    async def _boom_post_launch():
        raise RuntimeError("boom post-launch")

    monkeypatch.setattr(mgr, "_setup_browser_cdp_worker_overrides", _boom_post_launch)
    with pytest.raises(RuntimeError, match="boom post-launch"):
        await mgr.start_or_reset_session(fingerprint={"os": "windows"})
    assert ok_ctx.closed is True
    assert len(stopped_calls) > stopped_before

    # Explicit close() always stops strut
    stopped_before_close = len(stopped_calls)
    await mgr.close()
    assert len(stopped_calls) > stopped_before_close


@pytest.mark.asyncio
async def test_browser_preview_propagates_engine_metadata(tmp_path: Path) -> None:
    import base64
    from host.agent_orchestrator import AgentOrchestrator
    from host.state_db import HostStateStore

    store = HostStateStore(tmp_path / "data")
    events: list[tuple[str, dict]] = []

    class _StubDocker:
        async def health(self, **_kw):
            return {
                "online": True,
                "sandbox_reachable": True,
                "browser_sessions": {
                    "run_eng::b1": {
                        "running": True,
                        "run_id": "run_eng",
                        "browser_id": "b1",
                        "engine": "chrome",
                        "current_url": "https://pixelscan.net/fingerprint-check",
                    }
                },
            }

        async def sandbox_rpc(self, method: str, path: str, **_kw):
            assert path == "browser/screenshot"
            fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
            return {
                "image_b64": base64.b64encode(fake_jpeg).decode("ascii"),
                "url": "https://pixelscan.net/fingerprint-check",
                "title": "Pixelscan",
            }

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=_StubDocker(),
        mail_gw=object(),
        llm_gw=object(),
        event_broadcaster=lambda kind, payload: events.append((kind, payload)),
    )
    orch.mark_browser_opened("run_eng", "b1", session_id="run_eng::b1", engine="chrome")
    meta = await orch.refresh_browser_preview("run_eng", browser_id="b1")
    assert meta is not None
    assert meta["engine"] == "chrome"
    assert orch.get_browser_preview_meta("run_eng", "b1")["engine"] == "chrome"
    frame_events = [p for _, p in events if p.get("kind") == "browser_frame"]
    assert frame_events and frame_events[-1]["engine"] == "chrome"

    # Switching engine on the same browser_id must not be dropped by dedupe
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
    meta_ff = orch._store_browser_frame(
        "run_eng",
        "b1",
        raw_bytes=fake_jpeg,
        url="https://pixelscan.net/fingerprint-check",
        title="Pixelscan",
        action="已刷新实时画面",
        active=True,
        dedupe=True,
        engine="firefox",
    )
    assert meta_ff["engine"] == "firefox"
    assert orch.get_browser_preview_meta("run_eng", "b1")["engine"] == "firefox"

    # P1-3: get_browser_preview_meta prefers live _browser_engines over stale frame entry engine
    orch.mark_browser_opened("run_eng", "b1", session_id="run_eng::b1", engine="chrome")
    assert orch.get_browser_preview_meta("run_eng", "b1")["engine"] == "chrome"

    # P1-4: closing via not-live-sid clears prev["engine"] so stale engine cannot resurrect
    class _EmptyDocker:
        async def health(self, **_kw):
            return {"online": True, "sandbox_reachable": True, "browser_sessions": {}}

    orch.docker_mgr = _EmptyDocker()
    closed_meta = await orch.refresh_browser_preview("run_eng", browser_id="b1")
    assert closed_meta is not None and closed_meta["active"] is False and closed_meta["engine"] == ""
    reopened_no_eng = orch._store_browser_frame(
        "run_eng",
        "b1",
        raw_bytes=fake_jpeg,
        url="https://example.com",
        title="Example",
        action="opened",
        active=True,
    )
    assert reopened_no_eng["engine"] == ""

    # P2-1: full-run clear removes engine-only entries too
    orch.mark_browser_opened("run_eng", "orphan_b2", engine="chrome")
    assert ("run_eng", "orphan_b2") in orch._browser_engines
    orch._clear_browser_frames("run_eng")
    assert ("run_eng", "b1") not in orch._browser_engines
    assert ("run_eng", "orphan_b2") not in orch._browser_engines


def test_official_google_chrome_deb_parsing_extraction_and_cft_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from host.chrome_provisioner import _extract_chrome_deb_sync, _parse_deb_packages_index
    from sandbox import chrome_driver as cd

    sample_packages = """Package: google-chrome-beta
Version: 161.0.8219.4-1
Architecture: arm64
Filename: pool/main/g/google-chrome-beta/google-chrome-beta_161.0.8219.4-1_arm64.deb
Size: 143268048
SHA256: 1a31735f6e6bcaaeb19b6bfd19ff13ce30a07afcc5fa94ffde073b7b90ac4cd0

Package: google-chrome-stable
Version: 159.0.8154.112-1
Architecture: arm64
Filename: pool/main/g/google-chrome-stable/google-chrome-stable_159.0.8154.112-1_arm64.deb
Size: 141972020
SHA256: 532edb79c34742f2c1a474581ac519c0bcb9fa0a9428e69aa581334e52646d5b
"""
    parsed = _parse_deb_packages_index(sample_packages, arch="arm64")
    assert parsed is not None
    assert parsed["version"] == "159.0.8154.112"
    assert parsed["deb_version"] == "159.0.8154.112-1"
    assert parsed["filename"].endswith("_arm64.deb")
    assert parsed["sha256"] == "532edb79c34742f2c1a474581ac519c0bcb9fa0a9428e69aa581334e52646d5b"
    assert _parse_deb_packages_index(sample_packages, arch="amd64") is None

    # Valid .deb extraction only extracts opt/google/chrome/* and ignores /usr/*
    good_deb = tmp_path / "good.deb"
    _build_fake_chrome_deb(
        good_deb,
        {
            "./opt/google/chrome/chrome": b"#!/bin/sh\necho real-chrome\n",
            "./opt/google/chrome/locales/en-US.pak": b"pak",
            "./usr/bin/google-chrome-stable": b"ignored",
        },
    )
    out_dir = tmp_path / "extracted"
    _extract_chrome_deb_sync(good_deb, out_dir)
    assert (out_dir / "chrome").is_file()
    assert (out_dir / "locales" / "en-US.pak").is_file()
    assert not (out_dir / "usr").exists()

    # Path traversal inside opt/google/chrome/* is rejected
    bad_deb = tmp_path / "bad.deb"
    _build_fake_chrome_deb(bad_deb, {"./opt/google/chrome/../../evil": b"bad"})
    with pytest.raises(RuntimeError, match="非法路径"):
        _extract_chrome_deb_sync(bad_deb, tmp_path / "bad_out")

    # SHA-256 mismatch is rejected before extraction
    prov = ChromeProvisioner(tmp_path / "sha_data")
    with pytest.raises(RuntimeError, match="SHA-256"):
        prov._install_extract_sync(good_deb, "159.0.8154.112", "google-chrome", "arm64", expected_sha256="0" * 64)

    # Reject legacy Chrome for Testing (chrome-linux-arm64 / chrome-linux64) in both host & sandbox
    cache_root = tmp_path / "cft_only" / "chrome_cache"
    cft_bin = cache_root / "chrome" / "159.0.8154.112-old" / "chrome-linux-arm64" / "chrome"
    cft_bin.parent.mkdir(parents=True, exist_ok=True)
    cft_bin.write_bytes(b"#!/bin/sh\n")
    (cache_root / "active.json").write_text(
        json.dumps(
            {
                "version": "159.0.8154.112",
                "binary_rel": "chrome/159.0.8154.112-old/chrome-linux-arm64/chrome",
                "folder_name": "chrome-linux-arm64",
            }
        ),
        encoding="utf-8",
    )
    prov_cft = ChromeProvisioner(tmp_path / "cft_only")
    assert prov_cft._inspect_installed_sync()["installed"] is False
    monkeypatch.setattr(cd, "SANDBOX_CHROME_CACHE", str(cache_root))
    assert cd.get_chrome_runtime_info()["installed"] is False


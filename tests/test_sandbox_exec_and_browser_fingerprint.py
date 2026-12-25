"""Regression tests for sandbox Landlock staging (/dev/null + fakeowner) and Camoucat fingerprint overrides."""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.api_models import BrowserStartPayload
from host.orchestrator_tool_schema import get_workbench_tools_schema
from host.state_db import HostStateStore
from sandbox import code_runner, path_guard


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


def test_stage_and_sync_back_workdir_handles_create_modify_delete_and_symlinks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox_root = tmp_path / "sandbox"
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "SANDBOX_ROOT", sandbox_root)

    work_dir = path_guard.session_tmp_dir("run_stage01")
    exec_dir = tmp_path / "local_exec"
    exec_dir.mkdir(mode=0o700)

    (work_dir / "keep.txt").write_text("aaaa", encoding="utf-8")
    (work_dir / "modify_same_len.txt").write_text("1234", encoding="utf-8")
    (work_dir / "delete_me.txt").write_text("gone", encoding="utf-8")
    (work_dir / "concurrent.txt").write_text("v1", encoding="utf-8")
    cache_dir = work_dir / ".cache"
    cache_dir.mkdir()
    (cache_dir / "ignored.bin").write_bytes(b"cache")

    work_manifest, exec_manifest = code_runner._stage_in_workdir(work_dir, exec_dir)
    assert (exec_dir / "keep.txt").read_text(encoding="utf-8") == "aaaa"
    assert not (exec_dir / ".cache").exists()

    # Simulate script mutations inside exec_dir
    (exec_dir / "created.json").write_text('{"ok":true}', encoding="utf-8")
    (exec_dir / "sub").mkdir()
    (exec_dir / "sub" / "nested.txt").write_text("nested", encoding="utf-8")
    # Same byte length overwrite (tests content digest comparison even if mtime tick collides)
    same_len = exec_dir / "modify_same_len.txt"
    orig_st = os.lstat(same_len)
    same_len.write_text("9876", encoding="utf-8")
    os.utime(same_len, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    (exec_dir / "delete_me.txt").unlink()
    # Delete concurrent.txt in exec_dir, while work_dir gets a newer concurrent edit -> must NOT be deleted
    (exec_dir / "concurrent.txt").unlink()
    (work_dir / "concurrent.txt").write_text("v2_from_outside", encoding="utf-8")

    # Malicious symlink inside exec_dir must NEVER be synced back
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("SECRET", encoding="utf-8")
    os.symlink(outside_secret, exec_dir / "evil_link.txt")

    stats = code_runner._sync_back_workdir(exec_dir, work_dir, work_manifest, exec_manifest)
    assert stats["written"] == 3
    assert stats["deleted"] == 1
    assert (work_dir / "created.json").read_text(encoding="utf-8") == '{"ok":true}'
    assert (work_dir / "sub" / "nested.txt").read_text(encoding="utf-8") == "nested"
    assert (work_dir / "modify_same_len.txt").read_text(encoding="utf-8") == "9876"
    assert not (work_dir / "delete_me.txt").exists()
    assert (work_dir / "concurrent.txt").read_text(encoding="utf-8") == "v2_from_outside"
    assert not (work_dir / "evil_link.txt").exists()


def test_run_python_script_stages_to_local_dir_when_landlock_write_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sandbox_root = tmp_path / "sandbox"
    py_exec_root = tmp_path / "py_exec_root"
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(path_guard, "PYTHON_EXEC_ROOT", py_exec_root)
    monkeypatch.setattr(code_runner, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "_supports_landlock_write_in_dir", AsyncMock(return_value=False))

    work_dir = path_guard.session_tmp_dir("run_stage02")
    (work_dir / "input.txt").write_text("hello", encoding="utf-8")
    (work_dir / "worker.py").write_text(
        'from pathlib import Path\n'
        'data = Path("input.txt").read_text(encoding="utf-8")\n'
        'Path("output.txt").write_text(data + "_written", encoding="utf-8")\n'
        'print("OK:" + data)\n',
        encoding="utf-8",
    )

    captured_calls: list[dict[str, Any]] = []
    real_exec = asyncio.create_subprocess_exec

    async def _bypass_landlock_launcher(*cmd: str, **kwargs: Any):
        # Record the exact cwd & env passed by run_python_script, then execute the staged
        # script directly with sys.executable so this unit test runs cleanly on macOS & Linux.
        captured_calls.append({"cmd": list(cmd), "cwd": kwargs.get("cwd"), "env": dict(kwargs.get("env") or {})})
        script_arg = cmd[4]
        return await real_exec(sys.executable, script_arg, *cmd[5:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _bypass_landlock_launcher)

    res = asyncio.run(
        code_runner.run_python_script(
            script_path="worker.py",
            session_id="run_stage02",
            task_id="run_stage02",
        )
    )
    assert res["exit_code"] == 0
    assert "OK:hello" in res["stdout"]
    assert res["work_dir"] == str(work_dir)
    assert (work_dir / "output.txt").read_text(encoding="utf-8") == "hello_written"
    assert len(captured_calls) == 1
    staged_cwd = Path(captured_calls[0]["cwd"])
    assert staged_cwd.parent == py_exec_root.resolve()
    assert captured_calls[0]["env"]["TMPDIR"] == str(staged_cwd)
    assert captured_calls[0]["env"]["HOME"] == str(staged_cwd)
    # Ephemeral staging directory must be cleaned up after sync-back
    assert not staged_cwd.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock runtime test requires Linux")
def test_scratch_exec_allows_cwd_and_devnull_while_blocking_outside(tmp_path: Path) -> None:
    launcher = Path(__file__).resolve().parents[1] / "sandbox" / "scratch_exec.py"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    outside = tmp_path / "outside_blocked.txt"
    script = run_dir / "check.py"
    script.write_text(
        f"""
import os, subprocess
with open("local.txt", "w") as f:
    f.write("ok")
with open("/dev/null", "w") as f:
    f.write("discard")
r = subprocess.run(["/bin/true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
assert r.returncode == 0
blocked = False
try:
    with open({str(outside)!r}, "w") as f:
        f.write("nope")
except PermissionError:
    blocked = True
assert blocked, "outside write should be blocked by Landlock"
print("LANDLOCK_ALL_OK")
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(launcher), str(script)],
        cwd=str(run_dir),
        capture_output=True,
        text=True,
    )
    if "无法启用沙箱临时目录写入限制" in proc.stderr:
        pytest.skip(f"Landlock unavailable in test kernel: {proc.stderr.strip()}")
    assert proc.returncode == 0, proc.stderr
    assert "LANDLOCK_ALL_OK" in proc.stdout
    assert (run_dir / "local.txt").read_text(encoding="utf-8") == "ok"
    assert not outside.exists()


def test_normalize_browser_launch_overrides_validation_and_security_blocklist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_camoucat_driver(monkeypatch, tmp_path)

    valid = cd.normalize_browser_launch_overrides(
        firefox_user_prefs={
            "privacy.resistFingerprinting": False,
            "dom.battery.enabled": False,
            "layout.css.devPixelsPerPx": "1.25",
            "media.peerconnection.enabled": True,
        },
        camou_config={
            "navigator.hardwareConcurrency": 8,
            "canvas:aaOffset": 2,
            "headers.Accept-Language": "en-US,en;q=0.9",
            "navigator.languages": ["en-US", "en"],
        },
        fingerprint={
            "os": "WINDOWS",
            "window": [1920, 1080],
            "locale": "ja-JP",
            "timezone": "Asia/Tokyo",
            "webgl_config": ["NVIDIA Corporation", "ANGLE (NVIDIA, GeForce RTX 3060)"],
            "cpu": {"arch": "X86", "manufacturer": "Intel"},
            "fonts": ["Segoe UI", "Meiryo"],
            "block_webrtc": True,
            "disable_coop": True,
            "canvas_noise": True,
            "enable_cache": True,
            "humanize": False,
            "fingerprint_preset": True,
            "proxy_dns": "exit",
        },
    )
    assert valid["has_overrides"] is True
    assert valid["signature"]
    assert valid["fingerprint"]["os"] == "windows"
    assert valid["fingerprint"]["window"] == [1920, 1080]
    assert valid["fingerprint"]["cpu"] == {"arch": "x86", "manufacturer": "intel"}
    assert valid["firefox_user_prefs"]["dom.battery.enabled"] is False

    # Security-critical prefs must always be rejected
    for blocked_key in (
        "network.proxy.type",
        "network.proxy.http",
        "network.trr.mode",
        "security.sandbox.content.level",
        "browser.shell.checkDefaultBrowser",
        "network.protocol-handler.app.http",
        "xpinstall.enabled",
        "extensions.install.requireBuiltInCerts",
        "general.config.filename",
        "marionette.port",
        "devtools.debugger.remote-enabled",
        "remote.enabled",
    ):
        with pytest.raises(ValueError, match="安全策略禁止"):
            cd.normalize_browser_launch_overrides(firefox_user_prefs={blocked_key: 0})

    # Invalid ranges / unknown keys / unsafe values rejected
    with pytest.raises(ValueError, match="不支持的 fingerprint 参数"):
        cd.normalize_browser_launch_overrides(fingerprint={"unknown_knob": True})
    with pytest.raises(ValueError, match="window"):
        cd.normalize_browser_launch_overrides(fingerprint={"window": [100, 100]})
    with pytest.raises(ValueError, match="os"):
        cd.normalize_browser_launch_overrides(fingerprint={"os": "android"})
    with pytest.raises(ValueError, match="camou_config"):
        cd.normalize_browser_launch_overrides(camou_config={"navigator.ua": {"nested": "bad"}})
    with pytest.raises(ValueError, match="firefox_user_prefs"):
        cd.normalize_browser_launch_overrides(firefox_user_prefs={"x.val": math.nan})


def test_camoucat_manager_applies_fingerprint_prefs_and_restarts_on_override_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_camoucat_driver(monkeypatch, tmp_path)

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self._closed = False

        def set_default_timeout(self, ms: int) -> None:
            pass

        def is_closed(self) -> bool:
            return self._closed

        def on(self, event: str, cb: Any) -> None:
            pass

        async def title(self) -> str:
            return "Blank"

        async def close(self) -> None:
            self._closed = True

    class _FakeContext:
        def __init__(self) -> None:
            self.pages: list[_FakePage] = []

        def on(self, event: str, cb: Any) -> None:
            pass

        async def new_page(self) -> _FakePage:
            p = _FakePage()
            self.pages.append(p)
            return p

        async def close(self) -> None:
            for p in list(self.pages):
                await p.close()

    class _FakeBrowser:
        def __init__(self) -> None:
            self.ctx_kwargs: list[dict[str, Any]] = []

        async def new_context(self, **kwargs: Any) -> _FakeContext:
            self.ctx_kwargs.append(kwargs)
            return _FakeContext()

        async def close(self) -> None:
            pass

    captured_launches: list[dict[str, Any]] = []
    display_calls: list[tuple[int, int]] = []

    class _FakeCamoucatCM:
        def __init__(self, **kwargs: Any) -> None:
            captured_launches.append(kwargs)
            self.browser = _FakeBrowser()

        async def __aenter__(self) -> _FakeBrowser:
            return self.browser

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _FakeCamoucatCM)
    monkeypatch.setattr(
        cd,
        "get_camoucat_runtime_info",
        lambda: {"installed": True, "path": str(tmp_path / "camou"), "version": "159"},
    )
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())

    mgr = cd.CamoucatManager("run_fp::default")

    async def _fake_ensure_started(*, width: int = 0, height: int = 0) -> None:
        display_calls.append((width, height))

    monkeypatch.setattr(mgr.display, "ensure_started", _fake_ensure_started)

    async def _run() -> None:
        # 1. Launch with explicit fingerprint, firefox_user_prefs, and camou_config
        r1 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={"ip": "1.2.3.4", "locale": "en-US", "timezone": "America/New_York"},
            task_id="run_fp",
            firefox_user_prefs={"dom.battery.enabled": False, "privacy.resistFingerprinting": False},
            camou_config={"navigator.hardwareConcurrency": 8, "canvas:aaOffset": 3},
            fingerprint={
                "window": [1920, 1080],
                "locale": "ja-JP",
                "timezone": "Asia/Tokyo",
                "disable_coop": True,
                "canvas_noise": True,
                "enable_cache": True,
                "fingerprint_preset": True,
            },
        )
        assert r1["reused"] is False
        assert r1["screen_resolution"] == "1920x1080"
        assert display_calls[-1] == (1920, 1080)
        lk = captured_launches[-1]
        assert lk["os"] == "windows"
        assert lk["window"] == (1920, 1080)
        assert lk["locale"] == "ja-JP"
        assert lk["disable_coop"] is True
        assert lk["canvas_noise"] is True
        assert lk["enable_cache"] is True
        assert lk["fingerprint_preset"] is True
        assert lk["firefox_user_prefs"]["dom.battery.enabled"] is False
        assert "browser.cache.disk.enable" not in lk["firefox_user_prefs"]
        assert lk["config"]["timezone"] == "Asia/Tokyo"
        assert lk["config"]["navigator.hardwareConcurrency"] == 8

        # 2. Calling again WITHOUT overrides reuses the running browser cleanly
        r2 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={"ip": "1.2.3.4"},
            task_id="run_fp",
        )
        assert r2["reused"] is True
        assert len(captured_launches) == 1

        # 3. Calling with IDENTICAL overrides reuses cleanly
        r3 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={"ip": "1.2.3.4", "locale": "en-US", "timezone": "America/New_York"},
            task_id="run_fp",
            firefox_user_prefs={"privacy.resistFingerprinting": False, "dom.battery.enabled": False},
            camou_config={"canvas:aaOffset": 3, "navigator.hardwareConcurrency": 8},
            fingerprint={
                "window": [1920, 1080],
                "locale": "ja-JP",
                "timezone": "Asia/Tokyo",
                "disable_coop": True,
                "canvas_noise": True,
                "enable_cache": True,
                "fingerprint_preset": True,
            },
        )
        assert r3["reused"] is True
        assert len(captured_launches) == 1

        # 4. Blocked pref raises ValueError WITHOUT closing the running browser
        with pytest.raises(ValueError, match="安全策略禁止"):
            await mgr.start_or_reset_session(
                proxy_url="http://proxy-gateway:19001",
                task_id="run_fp",
                firefox_user_prefs={"network.proxy.type": 0},
            )
        assert mgr.status()["running"] is True

        # 5. Different pref/fingerprint automatically restarts even with reset=False
        r4 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile={"ip": "1.2.3.4", "locale": "en-US", "timezone": "America/New_York"},
            task_id="run_fp",
            firefox_user_prefs={"dom.battery.enabled": True},
        )
        assert r4["reused"] is False
        assert len(captured_launches) == 2
        assert captured_launches[-1]["firefox_user_prefs"]["dom.battery.enabled"] is True

    asyncio.run(_run())


def test_host_browser_open_session_schema_and_forwarding(tmp_path: Path) -> None:
    schema = next(t for t in get_workbench_tools_schema() if t["name"] == "browser_open_session")
    props = schema["parameters"]["properties"]
    assert "fingerprint" in props
    assert "firefox_user_prefs" in props
    assert "camou_config" in props

    payload = BrowserStartPayload(
        session_id="run_x::default",
        firefox_user_prefs={"dom.battery.enabled": False},
        camou_config={"navigator.hardwareConcurrency": 4},
        fingerprint={"window": [1280, 720], "disable_coop": True},
    )
    assert payload.fingerprint["window"] == [1280, 720]

    store = HostStateStore(tmp_path)
    rpc_bodies: list[dict[str, Any]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/start":
            rpc_bodies.append(dict(kwargs.get("json_body") or {}))
            return {"session_id": "run_fp_host::default", "running": True, "reused": False}
        return {"ok": True}

    docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        allocate_working_slot=AsyncMock(
            return_value={
                "slot": {
                    "slot_id": 1,
                    "proxy_url": "http://proxy-gateway:19001",
                    "geo_profile": {"ip": "1.1.1.1", "locale": "en-US", "timezone": "America/New_York"},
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
    run = ActiveRunState(run_id="run_fp_host", title="fp test", provider_id="p1")
    orch.active_runs[run.run_id] = run

    async def _run() -> None:
        # 1. Default call omits optional override keys
        await orch._execute_tool(run, "browser_open_session", {})
        assert "firefox_user_prefs" not in rpc_bodies[-1]
        assert "camou_config" not in rpc_bodies[-1]
        assert "fingerprint" not in rpc_bodies[-1]

        # 2. Explicit overrides (including `config` alias) are forwarded cleanly
        await orch._execute_tool(
            run,
            "browser_open_session",
            {
                "firefox_user_prefs": {"privacy.resistFingerprinting": False},
                "config": {"navigator.hardwareConcurrency": 8},
                "fingerprint": {"window": [1366, 768], "disable_coop": True},
            },
        )
        assert rpc_bodies[-1]["firefox_user_prefs"] == {"privacy.resistFingerprinting": False}
        assert rpc_bodies[-1]["camou_config"] == {"navigator.hardwareConcurrency": 8}
        assert rpc_bodies[-1]["fingerprint"] == {"window": [1366, 768], "disable_coop": True}

        # 3. Non-dict override returns clean error without hitting sandbox
        err = await orch._execute_tool(run, "browser_open_session", {"firefox_user_prefs": "bad"})
        assert "error" in err

    asyncio.run(_run())


def test_desktop_fluxbox_rule_replaces_legacy_fullscreen_and_default_dpr_pins_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sandbox.desktop import _BROWSER_RULE, _LEGACY_BROWSER_RULE, configure_browser_desktop

    apps = tmp_path / "apps"
    apps.write_text(_LEGACY_BROWSER_RULE + "[app] (name=.*)\n  [Maximized] {yes}\n[end]\n", encoding="utf-8")
    configure_browser_desktop(apps)
    updated = apps.read_text(encoding="utf-8")
    assert "[Fullscreen]" not in updated
    assert _BROWSER_RULE in updated
    assert "Camou" in updated or "[Cc]amou(cat|fox)" in updated

    # Verify default launch sets layout.css.devPixelsPerPx="1", while explicit DPR override disables the pin
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    captured_launches: list[dict[str, Any]] = []

    class _P:
        url = "about:blank"
        def set_default_timeout(self, ms: int) -> None: pass
        def is_closed(self) -> bool: return False
        def on(self, e: str, cb: Any) -> None: pass
        async def title(self) -> str: return ""
        async def close(self) -> None: pass

    class _C:
        def __init__(self) -> None: self.pages: list[_P] = []
        def on(self, e: str, cb: Any) -> None: pass
        async def new_page(self) -> _P:
            p = _P(); self.pages.append(p); return p
        async def close(self) -> None: pass

    class _B:
        async def new_context(self, **kw: Any) -> _C: return _C()
        async def close(self) -> None: pass

    class _CM:
        def __init__(self, **kw: Any) -> None:
            captured_launches.append(kw)
        async def __aenter__(self) -> _B: return _B()
        async def __aexit__(self, *a: Any) -> None: pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _CM)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True, "path": str(tmp_path), "version": "159"})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", lambda display_str: 0)
    mgr = cd.CamoucatManager("run_dpr_pin::default")

    async def _run() -> None:
        await mgr.start_or_reset_session(task_id="run_dpr_pin", reset=True)
        assert captured_launches[-1]["firefox_user_prefs"].get("layout.css.devPixelsPerPx") == "1"

        await mgr.start_or_reset_session(
            task_id="run_dpr_pin",
            reset=True,
            camou_config={"window.devicePixelRatio": 1.5},
        )
        assert "layout.css.devPixelsPerPx" not in captured_launches[-1]["firefox_user_prefs"]

    asyncio.run(_run())

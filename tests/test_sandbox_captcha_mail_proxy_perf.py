"""Focused unit & regression tests for Workstream 3 performance & reliability optimizations:
- Captcha frame driver (0ms absent probe, single-RPC tile boxes, optional shot, smart waits, op_lock, /health cache, /screenshot-raw ETag)
- Camoucat driver (first-nav fingerprint guard, warning dedup, HAR byte cap & requestfailed cleanup, lazy x11vnc, window snap skip, drag sleep)
- ReaMcpClient continuous stderr draining & bounded ring buffer
- iCloud IMAP header-only batch fetch, narrow SINCE, seen_nonmatching_uids, Maildesk/CfTempEmail pooling, MS concurrent folders, terminal fast-fail
- Proxy gateway GeoIP 24h LRU cache, 60s provider cooldown, per-attempt latency, pre-parsed auth, test_slot, network_health singleflight, docker_manager batch total & /test fallback
- Code runner staging hash dedup & unchanged sync-back skip, ProtocolHttpSessionPool pooling, SourceRunner regex cache & jinghong_runtime keep-alive bridge
"""

from __future__ import annotations

import asyncio
import http.server
import imaplib
import json
import os
import re
import socket
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest


def _ensure_browser_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda download_if_missing=False: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {
                "Browser": object,
                "BrowserContext": object,
                "Page": object,
                "Request": object,
                "Response": object,
                "Locator": object,
            },
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)


# ============================================================================
# 1. Captcha Frame Driver & Sandbox Server
# ============================================================================


def test_captcha_probe_fast_no_wait_when_absent_and_single_rpc_tile_boxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import captcha_frame_driver, path_guard

    root = tmp_path.resolve()
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    wait_for_calls: list[int] = []
    screenshot_calls = 0

    class _AbsentLocator:
        def __init__(self) -> None:
            self.first = self

        def nth(self, _i: int) -> "_AbsentLocator":
            return self

        async def count(self) -> int:
            return 0

        async def is_visible(self) -> bool:
            return False

        async def wait_for(self, **kw: Any) -> None:
            wait_for_calls.append(int(kw.get("timeout", 0)))
            raise TimeoutError("should never wait on absent selector")

    class _EmptyPage:
        url = "https://example.com/form"

        def __init__(self) -> None:
            self.main_frame = types.SimpleNamespace(url="https://example.com/form")
            self.frames = [self.main_frame]

        def locator(self, _sel: str) -> _AbsentLocator:
            return _AbsentLocator()

        def frame_locator(self, _sel: str) -> _AbsentLocator:
            return _AbsentLocator()

        async def screenshot(self, **_kw: Any) -> bytes:
            nonlocal screenshot_calls
            screenshot_calls += 1
            return b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x64\x00\x64\xff\xd9"

    state = asyncio.run(captcha_frame_driver.probe(_EmptyPage(), "run_absent"))  # type: ignore[arg-type]
    assert state["kind"] == "none"
    assert state["shot"] is None
    assert wait_for_calls == []
    assert screenshot_calls == 0

    # Single-RPC _tile_boxes() with frame offset translation
    eval_all_calls = 0
    per_tile_bbox_calls = 0

    class _TileLocator:
        async def evaluate_all(self, _js: str) -> list[dict[str, Any]]:
            nonlocal eval_all_calls
            eval_all_calls += 1
            return [
                {
                    "index": i,
                    "x": (i % 3) * 100.0,
                    "y": (i // 3) * 100.0,
                    "w": 96.0,
                    "h": 96.0,
                    "selected": i in (1, 4),
                    "loading": i == 7,
                }
                for i in range(9)
            ]

        def nth(self, _i: int) -> Any:
            nonlocal per_tile_bbox_calls
            per_tile_bbox_calls += 1
            raise AssertionError("should not call per-tile nth/bounding_box when evaluate_all is available")

    class _FakeBFrame:
        def locator(self, sel: str) -> Any:
            if sel == ".rc-imageselect-tile":
                return _TileLocator()
            return _AbsentLocator()

    boxes = asyncio.run(
        captcha_frame_driver._tile_boxes(
            _FakeBFrame(), frame_box={"x": 120.0, "y": 80.0, "width": 320.0, "height": 420.0}
        )
    )
    assert eval_all_calls == 1
    assert per_tile_bbox_calls == 0
    assert len(boxes) == 9
    assert boxes[0]["x"] == 120 and boxes[0]["y"] == 80 and boxes[0]["row"] == 0 and boxes[0]["col"] == 0
    assert boxes[4]["x"] == 220 and boxes[4]["y"] == 180 and boxes[4]["selected"] is True
    assert boxes[7]["loading"] is True and boxes[7]["row"] == 2 and boxes[7]["col"] == 1


def test_captcha_include_shot_result_json_strips_b64_and_smart_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import captcha_frame_driver, path_guard

    root = tmp_path.resolve()
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    fake_jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x64\x00\x64\xff\xd9"
    shot_calls = 0
    response_token = {"value": ""}

    class _GridTileLoc:
        async def evaluate_all(self, _js: str) -> list[dict[str, Any]]:
            return [
                {"index": i, "x": (i % 3) * 100, "y": (i // 3) * 100, "w": 96, "h": 96, "selected": False, "loading": False}
                for i in range(9)
            ]

        async def count(self) -> int:
            return 9

    class _SimpleLoc:
        def __init__(self, *, cnt: int = 0, vis: bool = False, text: str = "", attrs: dict[str, str] | None = None, val: str = "") -> None:
            self._cnt = cnt
            self._vis = vis
            self._text = text
            self._attrs = attrs or {}
            self._val = val
            self.first = self

        def nth(self, _i: int) -> "_SimpleLoc":
            return self

        async def count(self) -> int:
            return self._cnt

        async def is_visible(self) -> bool:
            return self._vis

        async def inner_text(self) -> str:
            return self._text

        async def bounding_box(self) -> dict[str, float]:
            return {"x": 10.0, "y": 20.0, "width": 320.0, "height": 420.0}

        async def get_attribute(self, name: str) -> str | None:
            return self._attrs.get(name)

        async def input_value(self, **_kw: Any) -> str:
            return self._val

        async def click(self, **_kw: Any) -> None:
            return None

        def locator(self, sel: str) -> Any:
            if sel == ".rc-imageselect-tile":
                return _GridTileLoc()
            if sel == ".rc-imageselect-desc":
                return _SimpleLoc(cnt=1, vis=True, text="Select all crosswalks")
            return _SimpleLoc(cnt=0, vis=False)

    class _GridPage:
        url = "https://example.com/challenge"

        def __init__(self) -> None:
            self.main_frame = types.SimpleNamespace(url=self.url)
            self.frames = [self.main_frame, types.SimpleNamespace(url="https://www.google.com/recaptcha/api2/bframe?k=K1")]

        def locator(self, sel: str) -> _SimpleLoc:
            if sel == captcha_frame_driver.BFRAME_SELECTOR:
                return _SimpleLoc(cnt=1, vis=True, attrs={"src": "https://www.google.com/recaptcha/api2/bframe?k=K1"})
            if "g-recaptcha-response" in sel:
                return _SimpleLoc(cnt=1, vis=False, val=response_token["value"])
            return _SimpleLoc(cnt=0, vis=False)

        def frame_locator(self, _sel: str) -> _SimpleLoc:
            return _SimpleLoc(cnt=1, vis=True)

        async def screenshot(self, **_kw: Any) -> bytes:
            nonlocal shot_calls
            shot_calls += 1
            return fake_jpeg

    page = _GridPage()

    # 1. include_shot=False skips screenshot even on recaptcha_grid
    st_noshot = asyncio.run(captcha_frame_driver.probe(page, "run_grid", include_shot=False))  # type: ignore[arg-type]
    assert st_noshot["kind"] == "recaptcha_grid"
    assert st_noshot["shot"] is None
    assert shot_calls == 0

    # 2. include_shot=True captures shot for recaptcha_grid, and apply() omits image_b64 in result.json
    async def _run_apply() -> dict[str, Any]:
        # Make response token become filled after 200ms so smart wait exits well before 3000ms
        async def _fill_soon() -> None:
            await asyncio.sleep(0.2)
            response_token["value"] = "solved-token-xyz"

        filler = asyncio.create_task(_fill_soon())
        t0 = time.monotonic()
        res = await captcha_frame_driver.apply(page, "run_grid", [{"action": "wait", "ms": 3000}], include_shot=True)  # type: ignore[arg-type]
        elapsed = time.monotonic() - t0
        await filler
        assert elapsed < 1.2, f"smart wait should exit early once response is filled, took {elapsed:.2f}s"
        return res

    applied = asyncio.run(_run_apply())
    assert applied["ok"] is True
    assert applied["shot"] is not None and applied["shot"]["image_b64"]
    assert shot_calls == 1

    persisted = json.loads((root / "tmp" / "run_grid" / "captcha" / "result.json").read_text(encoding="utf-8"))
    assert persisted["shot"] is not None
    assert "image_b64" not in persisted["shot"]
    assert persisted["shot"]["width"] == 100


@pytest.mark.asyncio
async def test_sandbox_server_captcha_op_lock_health_cache_and_screenshot_raw_etag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import captcha_frame_driver, path_guard, server as sbx_server

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)

    # 1. /health 5-second TTL cache
    cf_calls = 0
    rea_calls = 0

    def _fake_cf_info() -> dict[str, Any]:
        nonlocal cf_calls
        cf_calls += 1
        return {"installed": True, "path": "/opt/camoucat", "pin": {"version": "159"}, "engine": "camoucat"}

    def _fake_rea_bin() -> str:
        nonlocal rea_calls
        rea_calls += 1
        return "/opt/rea/bin/rea"

    monkeypatch.setattr(sbx_server, "get_camoucat_runtime_info", _fake_cf_info)
    monkeypatch.setattr(sbx_server, "resolve_rea_bin", _fake_rea_bin)
    sbx_server.invalidate_health_runtime_cache()

    h1 = await sbx_server.health()
    h2 = await sbx_server.health()
    assert h1["camoucat_installed"] is True and h2["rea_installed"] is True
    assert cf_calls == 1 and rea_calls == 1

    sbx_server.invalidate_health_runtime_cache()
    await sbx_server.health()
    assert cf_calls == 2 and rea_calls == 2

    # 2. Captcha driver acquires mgr._op_lock & /browser/screenshot-raw returns ETag + 304
    fake_jpeg = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x64\x00\x64\xff\xd9"
    lock_held_during_probe: list[bool] = []

    class _FakeMgr:
        def __init__(self) -> None:
            self._op_lock = asyncio.Lock()

        async def _require_page(self) -> Any:
            return object()

        async def screenshot_raw(self, **_kw: Any) -> dict[str, Any]:
            return {
                "raw": fake_jpeg,
                "etag": "deadbeef12345678",
                "image_mime": "image/jpeg",
                "width": 100,
                "height": 100,
                "active_tab_id": "t1",
            }

    fake_mgr = _FakeMgr()

    async def _fake_get_or_create(_sid: str, **_kw: Any) -> _FakeMgr:
        return fake_mgr

    async def _fake_probe(_page: Any, _sid: str, *, level: int = 1, include_shot: bool = True, force_shot: bool = False) -> dict[str, Any]:
        lock_held_during_probe.append(fake_mgr._op_lock.locked())
        return {"ok": True, "kind": "none", "include_shot_seen": include_shot, "level": level}

    monkeypatch.setattr(sbx_server.camoucat_pool, "get_or_create", _fake_get_or_create)
    monkeypatch.setattr(captcha_frame_driver, "probe", _fake_probe)

    probe_res = await sbx_server.captcha_probe(
        sbx_server.CaptchaProbeRequest(session_id="run_lock", level=2, include_shot=False)
    )
    assert lock_held_during_probe == [True]
    assert probe_res["include_shot_seen"] is False

    r200 = await sbx_server.browser_screenshot_raw(session_id="run_lock", if_none_match="")
    assert r200.status_code == 200
    assert r200.body == fake_jpeg
    etag = r200.headers["etag"]
    assert "deadbeef12345678" in etag

    r304 = await sbx_server.browser_screenshot_raw(session_id="run_lock", if_none_match=etag)
    assert r304.status_code == 304
    assert r304.body == b""


# ============================================================================
# 2. Camoucat Driver: First-Nav Guard, HAR Cap, Lazy x11vnc, Window Snap, Drag
# ============================================================================


@pytest.mark.asyncio
async def test_fingerprint_first_nav_guard_and_warning_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd, path_guard
    from sandbox.browser_fingerprint import evaluate_fingerprint_diagnostics

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    # Deduplication preserves order
    diag = evaluate_fingerprint_diagnostics(
        {"language": "fr-FR", "timezone": "UTC"},
        expected_locale="en-US",
        expected_timezone="UTC",
        prior_warnings=["static_warn_1", "static_warn_1", "static_warn_2"],
    )
    assert diag["warnings"].count("static_warn_1") == 1
    assert diag["warnings"][0] == "static_warn_1"
    assert diag["warnings"][1] == "static_warn_2"

    # First-nav guard: skips about:blank, runs once on first https:// nav, never re-runs on 2nd nav
    eval_count = 0

    class _NavPage:
        def __init__(self, url: str) -> None:
            self.url = url

        async def evaluate(self, _script: str, _arg: Any = None) -> dict[str, Any]:
            nonlocal eval_count
            eval_count += 1
            return {"language": "fr-FR", "timezone": "UTC", "screen_width": 1440, "screen_height": 900}

    mgr = cd.CamoucatManager("run_fp::default")
    mgr._current_config = {
        "os": "windows",
        "window": [1440, 900],
        "screen_size": [1440, 900],
        "expected_dpr": 1.0,
        "locale": "en-US",
        "timezone_id": "UTC",
        "proxy_url": "",
        "geo_source": "default_fallback",
        "profile_id": "",
        "proxy_authority": "direct",
    }
    mgr._static_fp_warnings = ["static_launch_warning"]
    mgr._static_fp_mismatches = ["geo_alignment"]

    # Non-http URL does not trigger check
    await mgr._refresh_fingerprint_diagnostics(_NavPage("about:blank"))  # type: ignore[arg-type]
    assert eval_count == 0
    assert mgr._post_nav_fp_checked is False

    # First https:// navigation runs check once
    await mgr._refresh_fingerprint_diagnostics(_NavPage("https://example.com/a"))  # type: ignore[arg-type]
    assert eval_count == 1
    assert mgr._post_nav_fp_checked is True
    first_warnings = list(mgr._current_config["fingerprint_diagnostics"]["warnings"])
    assert first_warnings.count("static_launch_warning") == 1

    # Second https:// navigation is skipped by guard
    await mgr._refresh_fingerprint_diagnostics(_NavPage("https://example.com/b"))  # type: ignore[arg-type]
    assert eval_count == 1
    assert mgr._current_config["fingerprint_diagnostics"]["warnings"] == first_warnings


@pytest.mark.asyncio
async def test_har_collector_byte_budget_css_js_omission_requestfailed_and_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd, path_guard

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    collector = cd.LiveArtifactCollector("cap_perf", "run_har", max_body_bytes=128)

    # 1. requestfailed removes req from _req_start (no leak)
    aborted_req = types.SimpleNamespace(url="https://example.com/aborted", method="GET", headers={}, post_data=None)
    collector._on_request(aborted_req)  # type: ignore[arg-type]
    assert id(aborted_req) in collector._req_start
    collector._on_request_failed(aborted_req)  # type: ignore[arg-type]
    assert id(aborted_req) not in collector._req_start

    def _make_resp(url: str, ctype: str, body: bytes, status: int = 200) -> Any:
        req = types.SimpleNamespace(
            url=url,
            method="GET",
            headers={"accept": "*/*"},
            post_data=None,
            all_headers=AsyncMock(return_value={"accept": "*/*"}),
        )
        return types.SimpleNamespace(
            request=req,
            status=status,
            status_text="OK",
            headers={"content-type": ctype, "content-length": str(len(body))},
            all_headers=AsyncMock(return_value={"content-type": ctype, "content-length": str(len(body))}),
            body=AsyncMock(return_value=body),
        )

    # 2. CSS omits inline text completely
    await collector._capture_response(_make_resp("https://example.com/app.css", "text/css", b"body{color:red}"))
    assert "text" not in collector.entries[-1]["response"]["content"]
    assert collector._body_bytes_used == 0

    # 3. Static JS persisted to web_bundle/ omits duplicate inline text in HAR
    await collector._capture_response(
        _make_resp("https://example.com/main.js", "application/javascript", b"console.log('bundle');")
    )
    assert len(collector.saved_assets) == 1
    assert "text" not in collector.entries[-1]["response"]["content"]
    assert collector._body_bytes_used == 0

    # 4. API JSON within budget stores inline text; subsequent oversized response omits inline text but keeps entry
    await collector._capture_response(
        _make_resp("https://example.com/api/me", "application/json", b'{"user":"alice"}')
    )
    assert collector.entries[-1]["response"]["content"].get("text") == '{"user":"alice"}'
    assert collector._body_bytes_used == 16

    await collector._capture_response(
        _make_resp("https://example.com/api/big", "application/json", b'{"x":"' + b"a" * 200 + b'"}')
    )
    assert "text" not in collector.entries[-1]["response"]["content"]
    assert collector._body_bytes_used == 16
    assert collector.entries[-1]["request"]["url"] == "https://example.com/api/big"

    # 5. Streaming flush writes valid HAR & manifest with api_summary intact
    manifest = await collector.flush_to_disk()
    assert manifest["entry_count"] == 4
    assert manifest["asset_count"] == 1
    assert manifest["api_summary"]["api_entry_count"] == 2
    har_doc = json.loads(collector.har_path.read_text(encoding="utf-8"))
    assert len(har_doc["log"]["entries"]) == 4


@pytest.mark.asyncio
async def test_lazy_x11vnc_starts_on_demand_and_drag_avoids_wait_for_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd

    spawned_cmds: list[tuple[str, ...]] = []

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

    async def _fake_exec(*cmd: Any, **_kw: Any) -> _FakeProc:
        spawned_cmds.append(tuple(str(c) for c in cmd))
        return _FakeProc(1000 + len(spawned_cmds))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    # Pretend Xvfb socket exists immediately and VNC port accepts connection
    orig_exists = Path.exists

    def _fake_exists(self: Path) -> bool:
        if str(self) == "/tmp/.X11-unix/X109":
            return True
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _fake_exists)

    class _DummyWriter:
        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(None, _DummyWriter())))

    disp = cd._SessionDisplay(109, 5910, managed=True)
    await disp.ensure_started(width=1280, height=720)
    assert [c[0] for c in spawned_cmds] == ["Xvfb", "fluxbox"]
    assert disp.is_ready is True
    assert disp.vnc_ready is False

    port = await disp.ensure_vnc_started()
    assert port == 5910
    assert [c[0] for c in spawned_cmds] == ["Xvfb", "fluxbox", "x11vnc"]
    assert disp.vnc_ready is True

    # Calling ensure_vnc_started again does not spawn a second x11vnc
    assert await disp.ensure_vnc_started() == 5910
    assert len(spawned_cmds) == 3

    # Verify drag() never calls page.wait_for_timeout (uses asyncio.sleep)
    mgr = cd.CamoucatManager.__new__(cd.CamoucatManager)
    mgr._op_lock = asyncio.Lock()
    mgr._element_refs = {}
    mgr._current_config = {}
    wft_called = False

    class _Mouse:
        async def move(self, _x: float, _y: float) -> None:
            pass

        async def down(self) -> None:
            pass

        async def up(self) -> None:
            pass

    class _DragPage:
        mouse = _Mouse()
        viewport_size = {"width": 1440, "height": 900}

        async def evaluate(self, _s: str) -> list[int]:
            return [1440, 900]

        async def wait_for_timeout(self, _ms: float) -> None:
            nonlocal wft_called
            wft_called = True

    mgr._require_page = AsyncMock(return_value=_DragPage())  # type: ignore[attr-defined]
    mgr._snapshot_unlocked = AsyncMock(return_value={"url": "https://example.com"})  # type: ignore[attr-defined]

    snap = await mgr.drag(start_x=10, start_y=10, delta_x=50, steps=6, duration_ms=150)
    assert snap["drag"]["steps"] == 6
    assert wft_called is False

    # Verify js_probe caches el.innerText once
    driver_src = (Path(__file__).resolve().parents[1] / "sandbox" / "camoucat_driver.py").read_text(encoding="utf-8")
    assert "const txt = (el.innerText || '');" in driver_src


@pytest.mark.asyncio
async def test_window_snap_skips_second_call_when_first_aligned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd, path_guard

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    snap_calls = 0

    def _fake_snap(_disp: str) -> int:
        nonlocal snap_calls
        snap_calls += 1
        return 1

    class _Page:
        url = "about:blank"

        def set_default_timeout(self, _ms: int) -> None:
            pass

        def is_closed(self) -> bool:
            return False

        def on(self, _ev: str, _cb: Any) -> None:
            pass

        async def evaluate(self, _s: str, _a: Any = None) -> dict[str, Any]:
            return {}

        async def close(self) -> None:
            pass

    class _Ctx:
        pages: list[Any] = []

        def on(self, _ev: str, _cb: Any) -> None:
            pass

        async def new_page(self) -> _Page:
            return _Page()

        async def close(self) -> None:
            pass

    class _CM:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> _Ctx:
            return _Ctx()

        async def __aexit__(self, *_a: Any) -> None:
            pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _CM)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True, "path": str(tmp_path), "pin": {}})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    async def _noop_ensure_shared(self, **_kw):
        return None

    monkeypatch.setattr(cd._SessionDisplay, "_ensure_shared_display_started", _noop_ensure_shared)
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", _fake_snap)

    mgr = cd.CamoucatManager("run_snap::default")
    await mgr.start_or_reset_session(task_id="run_snap")
    assert snap_calls == 1
    await mgr.close()


# ============================================================================
# 3. ReaMcpClient stderr Pipe Deadlock Fix
# ============================================================================


@pytest.mark.asyncio
async def test_rea_mcp_client_drains_large_stderr_and_surfaces_tail_on_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import path_guard, rea_client

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(rea_client, "SANDBOX_ROOT", tmp_path)

    fake_rea = tmp_path / "fake_rea.py"
    fake_rea.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "# Emit >256KB to stderr (>4x OS pipe buffer) before responding\n"
        "for i in range(300):\n"
        "    sys.stderr.write(f'noisy-stderr-line-{i:03d}-' + ('x' * 900) + '\\n')\n"
        "sys.stderr.flush()\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    method = msg.get('method')\n"
        "    rid = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {}}), flush=True)\n"
        "    elif method == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [{'name': 'ping', 'description': 'p', 'inputSchema': {}}]}}), flush=True)\n"
        "    elif method == 'tools/call':\n"
        "        sys.stderr.write('FATAL_REA_CRASH_MARKER_42\\n')\n"
        "        sys.stderr.flush()\n"
        "        sys.exit(2)\n",
        encoding="utf-8",
    )
    os.chmod(fake_rea, 0o755)
    monkeypatch.setattr(rea_client, "resolve_rea_bin", lambda: str(fake_rea))

    client = rea_client.ReaMcpClient()
    try:
        tools = await asyncio.wait_for(client.list_tools(), timeout=10.0)
        assert [t["name"] for t in tools] == ["ping"]
        assert len(client._stderr_lines) == 200  # bounded ring buffer

        with pytest.raises(RuntimeError, match="FATAL_REA_CRASH_MARKER_42"):
            await client.call_tool("ping", {})
    finally:
        await client.stop()
        assert client._stderr_task is None


# ============================================================================
# 4. iCloud IMAP Header-Only Batch Fetch, Maildesk & CfTempEmail Pooling
# ============================================================================


def test_imap_header_only_batch_fetch_narrow_since_and_seen_nonmatching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from host.maildesk_bridge import MaildeskScopedGateway

    target_alias = "target_alias@icloud.com"
    now = time.time()
    recent_date = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(now - 30))
    old_date = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(now - 3600))

    headers_by_uid = {
        b"101": f"To: other1@icloud.com\r\nDate: {recent_date}\r\nSubject: Other1\r\nFrom: a@x.com\r\n\r\n".encode(),
        b"102": f"To: other2@icloud.com\r\nDate: {recent_date}\r\nSubject: Other2\r\nFrom: b@x.com\r\n\r\n".encode(),
        b"103": f"X-iCloud-HME: p={target_alias}\r\nDate: {old_date}\r\nSubject: Old\r\nFrom: c@x.com\r\n\r\n".encode(),
        b"104": f"X-iCloud-HME: p={target_alias}\r\nDate: {recent_date}\r\nSubject: Verify Code\r\nFrom: noreply@site.com\r\n\r\n".encode(),
    }
    full_104 = headers_by_uid[b"104"] + b"Your verification code is 654321.\r\n"

    fetch_log: list[tuple[bytes, str]] = []
    search_args_seen: list[tuple[Any, ...]] = []

    class _BatchIMAP:
        def __init__(self, _h: str, _p: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, _u: str, _p: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mbox.strip('"')
            return "OK", [b"4"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                search_args_seen.append(args)
                if self.folder == "INBOX" and "OR" not in args:
                    return "OK", [b"101 102 103 104"]
                return "OK", [b""]
            if cmd == "FETCH":
                uid_spec = args[0]
                item_spec = str(args[1])
                fetch_log.append((uid_spec, item_spec))
                if "HEADER.FIELDS" in item_spec:
                    parts: list[Any] = []
                    for u in uid_spec.split(b","):
                        if u in headers_by_uid:
                            parts.append((b"1 (UID " + u + b" BODY[HEADER.FIELDS] {100})", headers_by_uid[u]))
                    return "OK", parts
                if uid_spec == b"104":
                    return "OK", [(b"4 (UID 104 BODY[] {200})", full_104), b")"]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _BatchIMAP)

    seen_nonmatching: set[tuple[str, str, str]] = set()
    since_epoch = now - 600  # 10 min ago

    msgs = MaildeskScopedGateway._imap_fetch_sync(
        target_email=target_alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        since_epoch=since_epoch,
        seen_nonmatching_uids=seen_nonmatching,
    )
    assert len(msgs) == 1
    assert msgs[0]["primary_code"] == "654321"
    # Phase 1: ONE batch header fetch; Phase 2: ONLY uid 104 downloaded for BODY.PEEK[]
    header_fetches = [entry for entry in fetch_log if "HEADER.FIELDS" in entry[1]]
    body_fetches = [entry for entry in fetch_log if "BODY.PEEK[]" in entry[1]]
    assert len(header_fetches) == 1
    assert body_fetches == [(b"104", "(BODY.PEEK[])")]
    # Non-matching (101, 102) and too-old (103) were recorded in seen_nonmatching with UIDVALIDITY tuple
    assert ("INBOX", "", "101") in seen_nonmatching
    assert ("INBOX", "", "102") in seen_nonmatching
    assert ("INBOX", "", "103") in seen_nonmatching
    assert ("INBOX", "", "104") not in seen_nonmatching

    # Narrow SINCE is ~1 day before since_epoch (not 14 days)
    expected_since_day = time.strftime("%d-", time.gmtime(since_epoch - 86400))
    assert any(expected_since_day in " ".join(str(a) for a in sa) for sa in search_args_seen)

    # Second poll skips already-rejected UIDs (101, 102, 103) completely!
    fetch_log.clear()
    MaildeskScopedGateway._imap_fetch_sync(
        target_email=target_alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        since_epoch=since_epoch,
        seen_nonmatching_uids=seen_nonmatching,
    )
    header_fetches_2 = [entry for entry in fetch_log if "HEADER.FIELDS" in entry[1]]
    assert header_fetches_2 == [(b"104", header_fetches_2[0][1])]


@pytest.mark.asyncio
async def test_maildesk_wait_terminal_fast_fail_status_dedup_ms_concurrent_and_cf_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host.cf_temp_email import CfTempEmailClient, CfTempEmailError
    from host.maildesk_bridge import MaildeskScopedGateway, build_graph_folder_url
    from host.state_db import HostStateStore

    # 1. Graph URL appends $filter=receivedDateTime ge ... when since_epoch > 0
    g_url = build_graph_folder_url("inbox", top=10, since_epoch=1700000000.0)
    assert "%24filter=receivedDateTime+ge+" in g_url

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)

    # 2. _update_mailbox_status_if_changed skips unchanged writes
    status_writes: list[tuple[str, str, str]] = []
    orig_update = store.update_mailbox_status

    def _spy_update(email: str, *, status: str, last_error: str = "") -> None:
        status_writes.append((email, status, last_error))
        orig_update(email, status=status, last_error=last_error)

    monkeypatch.setattr(store, "update_mailbox_status", _spy_update)
    gw._update_mailbox_status_if_changed("a@example.com", status="active", last_error="")
    gw._update_mailbox_status_if_changed("a@example.com", status="active", last_error="")
    gw._update_mailbox_status_if_changed("a@example.com", status="error", last_error="net")
    assert len(status_writes) == 2

    # 3. wait_for_verification fast-fails terminal auth errors in 1 attempt
    attempts = 0

    async def _fail_terminal(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("域名邮箱取件失败: 邮箱 JWT 凭证无效") from CfTempEmailError("bad jwt", code="JWT_INVALID")

    monkeypatch.setattr(gw, "fetch_messages", _fail_terminal)
    t0 = time.monotonic()
    res = await gw.wait_for_verification("dead@example.com", timeout_sec=60.0, poll_interval_sec=4.0)
    assert res["found"] is False
    assert res.get("terminal_error") is True
    assert attempts == 1
    assert (time.monotonic() - t0) < 1.0

    # 4. Microsoft native queries inbox & junkemail concurrently
    in_flight = 0
    max_concurrent = 0

    async def _fake_ms_get(self: Any, url: str, **_kw: Any) -> httpx.Response:
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return httpx.Response(200, json={"value": []})

    monkeypatch.setattr(gw, "_get_microsoft_access_token", AsyncMock(return_value="tok_ok"))
    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_ms_get)
    await gw._fetch_microsoft_native(
        "ms@outlook.com",
        {"client_id": "cid", "refresh_token": "rt"},
        folders=("inbox", "junkemail"),
        top=5,
        include_sanitized_body=False,
        since_epoch=1700000000.0,
    )
    assert max_concurrent == 2

    # 5. CfTempEmailClient reuses pooled AsyncClient on the same loop
    def _cf_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"domains": ["mail.example.com"], "defaultDomains": ["mail.example.com"]})

    cf = CfTempEmailClient(transport=httpx.MockTransport(_cf_handler))
    async with cf._acquire_client() as c1:
        pass
    async with cf._acquire_client() as c2:
        pass
    assert c1 is c2
    await cf.aclose()
    assert c1.is_closed
    await gw.aclose()


# ============================================================================
# 5. Proxy Gateway GeoIP Cache, Provider Cooldown, test_slot, Singleflight & DockerManager
# ============================================================================


@pytest.mark.asyncio
async def test_gateway_geoip_lru_cache_cooldown_per_attempt_latency_and_test_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gateway.proxy_pool_server as broker

    pool = broker.LocalProxyPoolServer(slot_count=2)
    slot = pool.configure_slot(
        1,
        mode="custom_proxy",
        upstream_url="http://user1:pass1@proxy.example.com:8080",
    )
    # Pre-parsed upstream & Base64 Proxy-Authorization cached once in configure_slot
    assert slot._parsed_upstream is not None
    assert slot._parsed_upstream.basic_auth_header.startswith("Proxy-Authorization: Basic ")

    calls: list[str] = []

    async def _fake_get(self: Any, url: str, **_kw: Any) -> httpx.Response:
        calls.append(url)
        if "ipwho.is" in url:
            await asyncio.sleep(0.08)  # slow failure should not inflate ipinfo's per-attempt latency_ms
            return httpx.Response(429)
        if "ipinfo.io" in url:
            return httpx.Response(
                200,
                json={"ip": "8.8.8.8", "country": "US", "city": "Mountain View", "timezone": "America/Los_Angeles"},
            )
        return httpx.Response(200, json={"ip": "8.8.8.8"})

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    prof1 = await pool.probe_slot_geoip(1)
    assert prof1["ip"] == "8.8.8.8"
    assert prof1["country_code"] == "US"
    # Per-attempt latency for fast ipinfo must be well under ipwho.is's 80ms delay
    assert prof1["latency_ms"] < 60.0
    assert calls == ["https://ipwho.is/", "https://ipinfo.io/json"]

    # Next probe skips cooled-down ipwho.is and hits ipinfo.io directly!
    calls.clear()
    prof2 = await pool.probe_slot_geoip(1)
    assert calls == ["https://ipinfo.io/json"]
    assert prof2["country_code"] == "US"

    # Now both ipwho.is and ipinfo.io return 429, ipify returns cached IP -> enriched from 24h LRU cache!
    async def _ipify_only(self: Any, url: str, **_kw: Any) -> httpx.Response:
        if "ipify.org" in url:
            return httpx.Response(200, json={"ip": "8.8.8.8"})
        return httpx.Response(429)

    monkeypatch.setattr(httpx.AsyncClient, "get", _ipify_only)
    prof3 = await pool.probe_slot_geoip(1)
    assert prof3["ip"] == "8.8.8.8"
    assert prof3["country_code"] == "US"
    assert prof3["timezone"] == "America/Los_Angeles"
    assert prof3.get("geo_cache_hit") is True

    # test_slot combines configure + probe + release in 1 call
    res = await pool.test_slot(
        2,
        mode="custom_proxy",
        upstream_url="http://user1:pass1@proxy.example.com:8080",
    )
    assert res["ok"] is True
    assert res["geo_profile"]["ip"] == "8.8.8.8"
    assert pool.slots[2].mode == "disabled"  # released automatically


@pytest.mark.asyncio
async def test_network_health_singleflight_coalesces_concurrent_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gateway import network_health as nh

    nh.invalidate_health_cache()
    monkeypatch.setenv("HOST_PROXY_PORT", "7897")

    dns_calls = 0
    tcp_calls = 0

    async def _slow_dns(*_a: Any, **_kw: Any) -> list[Any]:
        nonlocal dns_calls
        dns_calls += 1
        await asyncio.sleep(0.05)
        return [(socket.AF_INET, 1, 6, "", ("198.18.0.10", 443))]

    class _Writer:
        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass

    async def _slow_tcp(*_a: Any, **_kw: Any) -> tuple[None, _Writer]:
        nonlocal tcp_calls
        tcp_calls += 1
        await asyncio.sleep(0.05)
        return None, _Writer()

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _slow_dns)
    monkeypatch.setattr(asyncio, "open_connection", _slow_tcp)

    results = await asyncio.gather(*(nh.network_health(use_cache=True) for _ in range(6)))
    assert all(r["dns"] == "fake_ip" and r["host_tcp"] == "reachable" for r in results)
    assert dns_calls == 1
    assert tcp_calls == 1


@pytest.mark.asyncio
async def test_docker_manager_batch_total_before_workers_and_test_rpc_with_404_fallback(
    tmp_path: Path,
) -> None:
    from host.docker_manager import DockerSandboxManager
    from host.state_db import HostStateStore

    store = HostStateStore(data_dir=tmp_path)
    store.add_proxy_entries_bulk("http://u:p@p1.example:8080\nhttp://u:p@p2.example:8080")
    rows = store.list_proxies()
    mgr = DockerSandboxManager(store)

    # 1. Single-RPC POST slots/{id}/test succeeds in 1 call (no configure/probe/release)
    rpc_paths: list[str] = []

    async def _gw_single_rpc(method: str, path: str, **_kw: Any) -> dict[str, Any]:
        rpc_paths.append(f"{method} {path}")
        return {"ok": True, "geo_profile": {"ip": "1.2.3.4", "country_code": "SG", "latency_ms": 15.0}, "slot": {"chained": False}}

    mgr.gateway_request = _gw_single_rpc  # type: ignore[method-assign]
    r1 = await mgr._check_on_slot(rows[0]["id"], 16)
    assert r1["ok"] is True
    assert rpc_paths == ["POST slots/16/test"]

    # 2. 404 Not Found falls back gracefully to legacy 3-step and remembers unsupported
    rpc_paths.clear()
    mgr._slot_test_rpc_supported = None

    async def _gw_404_fallback(method: str, path: str, **_kw: Any) -> dict[str, Any]:
        rpc_paths.append(f"{method} {path}")
        if path.endswith("/test"):
            raise RuntimeError("Gateway/Sandbox error (404): Not Found")
        if path.endswith("/probe"):
            return {"geo_profile": {"ip": "5.6.7.8", "country_code": "JP", "latency_ms": 22.0}, "slot": {}}
        return {}

    mgr.gateway_request = _gw_404_fallback  # type: ignore[method-assign]
    r2 = await mgr._check_on_slot(rows[1]["id"], 15)
    assert r2["ok"] is True
    assert rpc_paths == [
        "POST slots/15/test",
        "POST slots/15/configure",
        "POST slots/15/probe",
        "POST slots/15/release",
    ]
    assert mgr._slot_test_rpc_supported is False

    # 3. check_proxies_batch sets _probe_job["total"] BEFORE workers run
    observed_totals_during_work: list[int] = []

    async def _spy_check(proxy_id: str, slot_id: int | None = None) -> dict[str, Any]:
        observed_totals_during_work.append(int(mgr._probe_job.get("total") or 0))
        return {"ok": True}

    mgr._health_check_slots = AsyncMock(return_value=[16, 15])  # type: ignore[method-assign]
    mgr.check_proxy_entry = _spy_check  # type: ignore[method-assign]
    mgr._probe_job = {"running": True, "total": 0}
    batch_res = await mgr.check_proxies_batch(concurrency=2)
    assert batch_res["total"] == 2
    assert observed_totals_during_work == [2, 2]
    await mgr.aclose()


# ============================================================================
# 6. Code Runner Staging Hash Dedup, Protocol Client Pooling & Source Runner Cache
# ============================================================================


def test_code_runner_stage_reuses_src_hash_and_sync_back_skips_unchanged_rehash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import code_runner, path_guard

    sandbox_root = tmp_path / "sandbox"
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "SANDBOX_ROOT", sandbox_root)

    work_dir = path_guard.session_tmp_dir("run_hash_perf")
    exec_dir = tmp_path / "exec_perf"
    exec_dir.mkdir(mode=0o700)

    # Large (>64KiB) aged (>2s) untouched files skip re-hashing; small/fresh files always re-hash.
    old_ts = time.time() - 10.0
    for name, ch in (("a.bin", b"A"), ("b.bin", b"B"), ("c.bin", b"C")):
        p = work_dir / name
        p.write_bytes(ch * 70_000)
        os.utime(p, (old_ts, old_ts))

    hash_calls: list[str] = []
    orig_sig = code_runner._file_signature

    def _spy_sig(p: Path, st: os.stat_result) -> tuple[int, int, str]:
        hash_calls.append(p.name)
        return orig_sig(p, st)

    monkeypatch.setattr(code_runner, "_file_signature", _spy_sig)

    work_manifest, exec_manifest, exec_stat_meta = code_runner._stage_in_workdir(
        work_dir, exec_dir, return_stat_meta=True
    )
    # 3 files -> hashed ONCE each (src only, reused for dst — not 6!)
    assert len(hash_calls) == 3
    assert work_manifest["a.bin"][2] == exec_manifest["a.bin"][2]

    # Modify only c.bin; leave a.bin & b.bin untouched (large & >2s old)
    hash_calls.clear()
    (exec_dir / "c.bin").write_bytes(b"C_UPDATED" * 8000)
    stats = code_runner._sync_back_workdir(
        exec_dir, work_dir, work_manifest, exec_manifest, exec_stat_meta=exec_stat_meta
    )
    assert stats["written"] == 1
    assert "a.bin" not in hash_calls
    assert "b.bin" not in hash_calls


@pytest.mark.asyncio
async def test_protocol_client_pools_per_session_proxy_and_closes_on_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import path_guard, protocol_client

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)

    pool = protocol_client.ProtocolHttpSessionPool()
    seen_clients: list[httpx.AsyncClient] = []

    async def _fake_request(self: httpx.AsyncClient, method: str, url: str, **_kw: Any) -> httpx.Response:
        seen_clients.append(self)
        return httpx.Response(200, text="hello-world", headers={"content-type": "text/plain"}, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", _fake_request)

    r1 = await pool.request(session_id="run_p::b1", url="https://example.com/1", save_to_path="out.txt")
    r2 = await pool.request(session_id="run_p::b1", url="https://example.com/2")
    r3 = await pool.request(session_id="run_p::b2", url="https://example.com/3")

    assert seen_clients[0] is seen_clients[1]
    assert seen_clients[0] is not seen_clients[2]
    assert Path(r1["saved_path"]).read_text(encoding="utf-8") == "hello-world"
    assert r2["status_code"] == 200 and r3["status_code"] == 200

    cleared = pool.clear_session("run_p::b1")
    assert cleared == ["run_p::b1"]
    await asyncio.sleep(0.05)
    assert seen_clients[0].is_closed
    assert not seen_clients[2].is_closed
    await pool.aclose_all()
    assert seen_clients[2].is_closed


def test_source_runner_regex_cache_and_runtime_bridge_keepalive_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host.source_params import JINGHONG_RUNTIME_MODULE_SOURCE
    from host.source_runner import ActiveSourceExecution, SourceExecutionRunner
    from host.state_db import HostStateStore

    store = HostStateStore(data_dir=tmp_path)
    runner = SourceExecutionRunner(
        store=store,
        docker_mgr=Mock(),
        mail_gw=Mock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    sess = ActiveSourceExecution(
        exec_id="exec_cache_1",
        source_id="src_1",
        source_title="Demo",
        filename="demo.py",
        site="example.com",
        exec_token="tok_super_secret_1234",
        use_proxy=False,
        proxy_region="any",
        use_mail=False,
        mail_provider="any",
        mail_domain="",
        secret_values=["my_secret_pass_999"],
    )

    compile_calls = 0
    orig_compile = re.compile

    def _spy_compile(pattern: Any, flags: int = 0) -> Any:
        nonlocal compile_calls
        compile_calls += 1
        return orig_compile(pattern, flags)

    monkeypatch.setattr("host.source_runner.re.compile", _spy_compile)

    for i in range(20):
        runner._append_log(sess, "stdout", f"line {i}: my_secret_pass_999\n")
    assert compile_calls == 1

    # _get_full_scrubbed_log skips re-running regex when secret_version unchanged
    spec_pat = sess._scrub_cache[1]  # type: ignore[index]
    assert spec_pat is not None
    full1 = runner._get_full_scrubbed_log(sess)
    assert "my_secret_pass_999" not in full1
    assert "***" in full1

    # Adding a new secret bumps secret_version, recompiles once, and retroactively scrubs existing logs
    runner._append_log(sess, "stdout", "leaked_later_secret_777\n")
    runner._register_secret(sess, "leaked_later_secret_777")
    full2 = runner._get_full_scrubbed_log(sess)
    assert compile_calls == 2
    assert "leaked_later_secret_777" not in full2

    # Execute jinghong_runtime._bridge_call against a keep-alive HTTP/1.1 server
    ns: dict[str, Any] = {}
    exec(compile(JINGHONG_RUNTIME_MODULE_SOURCE, "jinghong_runtime.py", "exec"), ns)
    ns["_set_exec_token"]("exec_tok_keepalive")

    accepted_sockets = 0
    drop_after_n = {"count": 0, "drop_on": 2}

    class _KeepAliveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            drop_after_n["count"] += 1
            body = json.dumps({"ok": True, "n": drop_after_n["count"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            if drop_after_n["count"] == drop_after_n["drop_on"]:
                # Simulate idle server closing socket behind client's back
                self.close_connection = True

    class _CountingServer(http.server.ThreadingHTTPServer):
        def get_request(self):
            nonlocal accepted_sockets
            accepted_sockets += 1
            return super().get_request()

    srv = _CountingServer(("127.0.0.1", 0), _KeepAliveHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("JINGHONG_BRIDGE_URL", f"http://127.0.0.1:{port}/internal/exec-bridge")
        r1 = ns["_bridge_call"]("proxy/info", {})
        r2 = ns["_bridge_call"]("proxy/info", {})
        assert r1["n"] == 1 and r2["n"] == 2
        assert accepted_sockets == 1  # persistent HTTP/1.1 connection reused!

        # Wait briefly for server to finish closing socket after response #2, then call #3 auto-reconnects
        time.sleep(0.05)
        r3 = ns["_bridge_call"]("proxy/info", {})
        assert r3["n"] == 3
        assert accepted_sockets == 2
    finally:
        ns["_close_bridge_conn"]()
        srv.shutdown()
        srv.server_close()


# ============================================================================
# 7. Stream B Adversarial Review Regression Tests (P1-4, P1-6, P1-7, P1-8, P1-9, P2)
# ============================================================================


@pytest.mark.asyncio
async def test_p1_4_protocol_client_reset_explicit_cookies_conflict_and_in_use_refcount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import path_guard, protocol_client

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    pool = protocol_client.ProtocolHttpSessionPool(max_clients=4)
    observed_cookies: list[list[tuple[str, str, str, str]]] = []
    seen_clients: list[httpx.AsyncClient] = []

    async def _fake_request(self: httpx.AsyncClient, method: str, url: str, **_kw: Any) -> httpx.Response:
        seen_clients.append(self)
        observed_cookies.append([(c.name, c.value, c.domain, c.path) for c in self.cookies.jar])
        if "set-a" in url:
            self.cookies.set("session", "val_a", domain="a.example", path="/app")
        elif "set-b" in url:
            self.cookies.set("session", "val_b", domain="b.example", path="/")
        return httpx.Response(200, text="ok", request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", _fake_request)

    # 1. Two domains set same cookie name "session" -> MUST NOT raise CookieConflict & preserves domain/path!
    await pool.request(session_id="run_c::b1", url="https://a.example/set-a")
    await pool.request(session_id="run_c::b1", url="https://b.example/set-b")
    await pool.request(session_id="run_c::b1", url="https://a.example/check")
    third_jar = observed_cookies[-1]
    assert ("session", "val_a", "a.example", "/app") in third_jar
    assert ("session", "val_b", "b.example", "/") in third_jar

    # 2. Switch proxy -> evicts sibling proxy1 client; then reset_cookies=True with explicit cookies
    #    clears old cookies AND keeps caller's explicit cookies, and switching back does not resurrect old cookies!
    await pool.request(session_id="run_c::b1", url="https://a.example/p1", proxy_url="http://127.0.0.1:19001")
    proxy1_client = seen_clients[-1]
    await pool.request(
        session_id="run_c::b1",
        url="https://a.example/p2",
        proxy_url="http://127.0.0.1:19002",
        reset_cookies=True,
        cookies={"fresh": "tok_new"},
    )
    assert proxy1_client.is_closed
    assert observed_cookies[-1] == [("fresh", "tok_new", "", "/")]

    # Reset on SAME (sid, proxy) with explicit cookies ALSO clears prior cookies and preserves explicit cookies!
    await pool.request(
        session_id="run_c::b1",
        url="https://a.example/p2-reset",
        proxy_url="http://127.0.0.1:19002",
        reset_cookies=True,
        cookies={"explicit_only": "yes"},
    )
    assert observed_cookies[-1] == [("explicit_only", "yes", "", "/")]

    # 3. In-flight refcount: clear_session/eviction defers aclose() until in-flight request completes!
    gate = asyncio.Event()
    started = asyncio.Event()
    in_flight_client_holder: list[httpx.AsyncClient] = []
    closed_mid_flight = False

    async def _slow_request(self: httpx.AsyncClient, method: str, url: str, **_kw: Any) -> httpx.Response:
        nonlocal closed_mid_flight
        in_flight_client_holder.append(self)
        started.set()
        await gate.wait()
        closed_mid_flight = self.is_closed
        return httpx.Response(200, text="slow-ok", request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.AsyncClient, "request", _slow_request)
    inflight_task = asyncio.create_task(pool.request(session_id="run_inflight::b1", url="https://slow.example/1"))
    await started.wait()
    # Trigger clear_session while request is in flight
    pool.clear_session("run_inflight::b1")
    await asyncio.sleep(0.02)
    assert not in_flight_client_holder[0].is_closed
    gate.set()
    res_slow = await inflight_task
    assert res_slow["status_code"] == 200
    assert closed_mid_flight is False
    assert in_flight_client_holder[0].is_closed
    await pool.aclose_all()


@pytest.mark.asyncio
async def test_p1_6_gateway_post_slots_test_route_409_busy_gen_guard_and_relay_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gateway.app as gw_app
    import gateway.proxy_pool_server as broker

    pool = broker.LocalProxyPoolServer(slot_count=3)
    monkeypatch.setattr(gw_app, "proxy_pool", pool)
    monkeypatch.setattr(gw_app, "INTERNAL_TOKEN", "tok_gw_test")

    resolved_via_calls: list[dict[str, Any]] = []

    async def _fake_resolve_via(*, mode: str, custom_url: str, upstream_url: str) -> str:
        resolved_via_calls.append({"mode": mode, "custom_url": custom_url, "upstream_url": upstream_url})
        return "http://127.0.0.1:7897" if mode == "always" else ""

    monkeypatch.setattr(gw_app, "resolve_chain_via_url", _fake_resolve_via)

    async def _fake_probe(slot_id: int, *, timeout: float | None = None) -> dict[str, Any]:
        slot = pool.slots[slot_id]
        return {
            "ip": "8.8.4.4",
            "country_code": "US",
            "via_seen": slot.via_proxy_url,
            "timeout_seen": timeout,
        }

    monkeypatch.setattr(pool, "probe_slot_geoip", _fake_probe)

    headers = {"X-Workbench-Token": "tok_gw_test"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw_app.app), base_url="http://testserver"
    ) as client:
        # 1. Idle slot succeeds via POST /slots/1/test, resolves via_proxy_url, and releases slot
        r_ok = await client.post(
            "/slots/1/test",
            headers=headers,
            json={
                "mode": "custom_proxy",
                "proxy_url": "http://u:p@proxy.example:8080",
                "via_proxy_mode": "always",
                "timeout": 12.0,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["geo_profile"]["ip"] == "8.8.4.4"
        assert body["geo_profile"]["via_seen"] == "http://127.0.0.1:7897"
        assert body["geo_profile"]["timeout_seen"] == 12.0
        assert pool.slots[1].mode == "disabled"
        assert len(resolved_via_calls) == 1

        # 2. Busy slot (active mode / assigned / active_connections) returns HTTP 409!
        pool.configure_slot(2, mode="custom_proxy", upstream_url="http://u:p@busy.example:8080", session_id="s_busy")
        r_busy = await client.post(
            "/slots/2/test",
            headers=headers,
            json={"mode": "custom_proxy", "upstream_url": "http://u:p@other.example:8080"},
        )
        assert r_busy.status_code == 409
        assert pool.slots[2].session_id == "s_busy"
        assert pool.slots[2].mode == "custom_proxy"

    # 3. Generation guard: if slot is reconfigured mid-probe, test_slot's finally MUST NOT release the new owner!
    async def _reconfiguring_probe(slot_id: int, *, timeout: float | None = None) -> dict[str, Any]:
        pool.configure_slot(slot_id, mode="direct_egress", session_id="new_owner")
        return {"ip": "9.9.9.9"}

    monkeypatch.setattr(pool, "probe_slot_geoip", _reconfiguring_probe)
    await pool.test_slot(3, mode="custom_proxy", upstream_url="http://u:p@temp.example:8080")
    assert pool.slots[3].mode == "direct_egress"
    assert pool.slots[3].session_id == "new_owner"

    # 4. _relay_bidirectional exits immediately when dst.is_closing() is True (no 300s hang!)
    class _SlowReader:
        async def read(self, _n: int) -> bytes:
            await asyncio.sleep(5.0)
            return b""

    class _ClosingWriter:
        def __init__(self, closing: bool = True) -> None:
            self._closing = closing
            self.transport = types.SimpleNamespace(get_write_buffer_size=lambda: 0)

        def is_closing(self) -> bool:
            return self._closing

        def write(self, _b: bytes) -> None:
            pass

        async def drain(self) -> None:
            pass

        def can_write_eof(self) -> bool:
            return False

    slot3 = pool.slots[3]
    await asyncio.wait_for(
        pool._relay_bidirectional(
            slot3,
            slot3.generation,
            _SlowReader(),  # type: ignore[arg-type]
            _ClosingWriter(True),  # type: ignore[arg-type]
            _SlowReader(),  # type: ignore[arg-type]
            _ClosingWriter(True),  # type: ignore[arg-type]
        ),
        timeout=0.5,
    )


def test_p1_7_bridge_call_thread_local_no_timeout_retry_and_non_idempotent_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    from host.source_params import JINGHONG_RUNTIME_MODULE_SOURCE

    ns: dict[str, Any] = {}
    exec(compile(JINGHONG_RUNTIME_MODULE_SOURCE, "jinghong_runtime.py", "exec"), ns)
    ns["_set_exec_token"]("exec_tok_p17")

    hits: dict[str, int] = {}
    hits_lock = threading.Lock()
    slow_started = threading.Event()
    behavior: dict[str, str] = {"mode": "normal"}

    class _P17Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            action = self.path.split("/internal/exec-bridge/", 1)[-1]
            with hits_lock:
                hits[action] = hits.get(action, 0) + 1
                n = hits[action]

            if action == "mail/wait-verification":
                slow_started.set()
                time.sleep(0.35)
            elif action == "proxy/info" and behavior["mode"] == "timeout_on_2" and n == 2:
                time.sleep(0.4)
                return
            elif action == "mail/lease" and behavior["mode"] == "drop_after_recv_on_2" and n == 2:
                # Server received POST #2 and drops socket before writing HTTP response
                self.close_connection = True
                return

            body = json.dumps({"ok": True, "action": action, "n": n}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _P17Handler)
    port = srv.server_address[1]
    t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
    t_srv.start()
    try:
        monkeypatch.setenv("JINGHONG_BRIDGE_URL", f"http://127.0.0.1:{port}/internal/exec-bridge")

        # 1. Thread-local connections: fast thread MUST NOT block behind 350ms wait-verification thread!
        slow_res: dict[str, Any] = {}
        fast_elapsed: list[float] = []

        def _slow_worker() -> None:
            try:
                slow_res["val"] = ns["_bridge_call"]("mail/wait-verification", {}, timeout=5.0)
            finally:
                ns["_close_bridge_conn"]()

        def _fast_worker() -> None:
            try:
                assert slow_started.wait(timeout=2.0)
                t0 = time.monotonic()
                r = ns["_bridge_call"]("proxy/info", {}, timeout=5.0)
                fast_elapsed.append(time.monotonic() - t0)
                assert r["ok"] is True
            finally:
                ns["_close_bridge_conn"]()

        t1 = threading.Thread(target=_slow_worker)
        t2 = threading.Thread(target=_fast_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert slow_res["val"]["ok"] is True
        assert fast_elapsed and fast_elapsed[0] < 0.25

        # 2. TimeoutError on a reused connection is NEVER retried (even for idempotent proxy/info)!
        hits.clear()
        behavior["mode"] = "timeout_on_2"
        assert ns["_bridge_call"]("proxy/info", {}, timeout=2.0)["n"] == 1
        with pytest.raises(TimeoutError):
            ns["_bridge_call"]("proxy/info", {}, timeout=0.12)
        assert hits["proxy/info"] == 2  # NOT 3!

        # 3. Non-idempotent mail/lease drop during response is NEVER retried!
        hits.clear()
        behavior["mode"] = "drop_after_recv_on_2"
        assert ns["_bridge_call"]("mail/lease", {}, timeout=2.0)["n"] == 1
        with pytest.raises((http.client.RemoteDisconnected, ConnectionResetError, OSError)):
            ns["_bridge_call"]("mail/lease", {}, timeout=2.0)
        assert hits["mail/lease"] == 2  # NOT 3 (no duplicate mailbox lease)!
    finally:
        ns["_close_bridge_conn"]()
        srv.shutdown()
        srv.server_close()


def test_p1_8_imap_trailing_uid_no_seq_fallback_uidvalidity_and_status_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host.maildesk_bridge import MaildeskScopedGateway
    from host.state_db import HostStateStore

    target_alias = "trailing@icloud.com"
    now = time.time()
    recent_date = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(now - 30))
    hdr_201 = "To: other@icloud.com\r\nSubject: Other\r\nFrom: a@x.com\r\n\r\n".encode()
    hdr_202 = f"X-iCloud-HME: p={target_alias}\r\nSubject: Trailing UID Code\r\nFrom: no@x.com\r\n\r\n".encode()
    full_202 = hdr_202 + f"Date: {recent_date}\r\n\r\nCode is 987654.\r\n".encode()
    internaldate_recent = time.strftime("%d-%b-%Y %H:%M:%S +0000", time.gmtime(now - 20)).encode()

    uidvalidity_holder = [b"111"]
    header_fetch_specs: list[bytes] = []

    class _TrailingUIDIMAP:
        def __init__(self, _h: str, _p: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, _u: str, _p: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mbox.strip('"')
            return "OK", [b"2"]

        def response(self, code: str) -> tuple[str, list[bytes]]:
            if code == "UIDVALIDITY":
                return "UIDVALIDITY", [uidvalidity_holder[0]]
            return code, [b""]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder == "INBOX" and "OR" not in args:
                    return "OK", [b"201 202"]
                return "OK", [b""]
            if cmd == "FETCH":
                uid_spec = args[0]
                item_spec = str(args[1])
                if "HEADER.FIELDS" in item_spec:
                    header_fetch_specs.append(uid_spec)
                    # iCloud-style: UID & INTERNALDATE appear in the trailing bytes element AFTER the tuple!
                    # Also include a bogus entry with sequence number 202 and NO UID token to ensure
                    # _IMAP_LEADING_NUM_RE fallback is gone and does NOT misattribute it!
                    parts: list[Any] = [
                        (b"202 (BODY[HEADER.FIELDS (To)] {50}", hdr_201),
                        (b"1 (BODY[HEADER.FIELDS (To)] {80}", hdr_201),
                        b' UID 201 INTERNALDATE "' + internaldate_recent + b'")',
                        (b"2 (BODY[HEADER.FIELDS (To)] {80}", hdr_202),
                        b' UID 202 INTERNALDATE "' + internaldate_recent + b'")',
                    ]
                    return "OK", parts
                if uid_spec == b"202":
                    return "OK", [(b"2 (BODY[] {120}", full_202), b" UID 202)"]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _TrailingUIDIMAP)
    seen: set[tuple[str, str, str]] = set()
    msgs = MaildeskScopedGateway._imap_fetch_sync(
        target_email=target_alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        since_epoch=now - 300,
        seen_nonmatching_uids=seen,
    )
    assert len(msgs) == 1
    assert msgs[0]["primary_code"] == "987654"
    assert ("INBOX", "111", "201") in seen
    assert ("INBOX", "111", "202") not in seen

    # If UIDVALIDITY changes to 222, cached ("INBOX", "111", "201") must NOT suppress UID 201!
    uidvalidity_holder[0] = b"222"
    header_fetch_specs.clear()
    MaildeskScopedGateway._imap_fetch_sync(
        target_email=target_alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        since_epoch=now - 300,
        seen_nonmatching_uids=seen,
    )
    assert b"201" in header_fetch_specs[0]
    assert ("INBOX", "222", "201") in seen

    # _last_mailbox_status TTL (60s) and bounded max size (1024)
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    writes: list[str] = []
    monkeypatch.setattr(store, "update_mailbox_status", lambda e, **_kw: writes.append(e))
    fake_mono = [100.0]
    monkeypatch.setattr("host.maildesk_bridge.time.monotonic", lambda: fake_mono[0])

    gw._update_mailbox_status_if_changed("u@example.com", status="active", last_error="")
    gw._update_mailbox_status_if_changed("u@example.com", status="active", last_error="")
    assert len(writes) == 1
    fake_mono[0] += 61.0
    gw._update_mailbox_status_if_changed("u@example.com", status="active", last_error="")
    assert len(writes) == 2

    for i in range(1100):
        gw._update_mailbox_status_if_changed(f"m{i}@example.com", status="active", last_error="")
    assert len(gw._last_mailbox_status) <= 1024


@pytest.mark.asyncio
async def test_p1_9_captcha_smart_wait_hidden_hcaptcha_anchor_tiles_probe_hint_and_tile_boxes_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import captcha_frame_driver, path_guard

    root = tmp_path.resolve()
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    # 1. _smart_wait(prev_action="click_hcaptcha") ignores hidden 0x0 pre-mounted frame=challenge!
    class _AbsentLoc:
        def __init__(self) -> None:
            self.first = self

        def nth(self, _i: int) -> "_AbsentLoc":
            return self

        async def count(self) -> int:
            return 0

        async def is_visible(self) -> bool:
            return False

    class _HiddenChallengeEl:
        async def is_visible(self) -> bool:
            return False

        async def bounding_box(self) -> dict[str, float]:
            return {"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0}

    hidden_hc_frame = types.SimpleNamespace(
        url="https://newassets.hcaptcha.com/captcha/v1/frame=challenge",
        frame_element=AsyncMock(return_value=_HiddenChallengeEl()),
    )
    hc_page = types.SimpleNamespace(
        url="https://site.test/hc",
        main_frame=types.SimpleNamespace(url="https://site.test/hc"),
        frames=[hidden_hc_frame],
        locator=lambda _s: _AbsentLoc(),
        frame_locator=lambda _s: _AbsentLoc(),
    )
    t0 = time.monotonic()
    await captcha_frame_driver._smart_wait(hc_page, 550, prev_action="click_hcaptcha")  # type: ignore[arg-type]
    assert (time.monotonic() - t0) >= 0.45  # did NOT exit prematurely at 250ms on hidden 0x0 frame!

    # 2. _smart_wait(prev_action="click_anchor") waits for tiles > 0 before exiting early
    tile_count = [0]

    class _AnchorBFrame:
        def locator(self, sel: str) -> Any:
            if sel == ".rc-imageselect-tile":
                return types.SimpleNamespace(count=AsyncMock(side_effect=lambda: tile_count[0]))
            return _AbsentLoc()

    bframe_vis = types.SimpleNamespace(
        first=None,
        count=AsyncMock(return_value=1),
        is_visible=AsyncMock(return_value=True),
    )
    bframe_vis.first = bframe_vis
    anchor_page = types.SimpleNamespace(
        url="https://site.test/rc",
        main_frame=types.SimpleNamespace(url="https://site.test/rc"),
        frames=[types.SimpleNamespace(url="https://www.google.com/recaptcha/api2/bframe?k=K")],
        locator=lambda sel: bframe_vis if sel == captcha_frame_driver.BFRAME_SELECTOR else _AbsentLoc(),
        frame_locator=lambda _sel: _AnchorBFrame(),
    )
    t0 = time.monotonic()
    await captcha_frame_driver._smart_wait(anchor_page, 500, prev_action="click_anchor")  # type: ignore[arg-type]
    assert (time.monotonic() - t0) >= 0.42  # empty bframe shell did NOT trigger early exit!

    # 3. probe(level=1) waits briefly up to 600ms when widget container hint (.g-recaptcha) is present
    anchor_ready = [False]

    class _DelayedAnchorLoc:
        def __init__(self, sel: str) -> None:
            self._sel = sel
            self.first = self

        def nth(self, _i: int) -> "_DelayedAnchorLoc":
            return self

        async def count(self) -> int:
            if ".g-recaptcha" in self._sel:
                return 1
            if self._sel == captcha_frame_driver.ANCHOR_SELECTOR:
                return 1 if anchor_ready[0] else 0
            return 0

        async def is_visible(self) -> bool:
            return self._sel == captcha_frame_driver.ANCHOR_SELECTOR and anchor_ready[0]

        async def bounding_box(self) -> dict[str, float]:
            return {"x": 50.0, "y": 60.0, "width": 304.0, "height": 78.0}

        async def get_attribute(self, name: str) -> str | None:
            if name == "src":
                return "https://www.google.com/recaptcha/api2/anchor?k=6Le_DELAYED"
            return None

    delayed_page = types.SimpleNamespace(
        url="https://site.test/delayed",
        main_frame=types.SimpleNamespace(url="https://site.test/delayed"),
        frames=[],
        locator=lambda sel: _DelayedAnchorLoc(sel),
        frame_locator=lambda _sel: _AbsentLoc(),
    )

    async def _mount_anchor() -> None:
        await asyncio.sleep(0.18)
        delayed_page.frames = [
            delayed_page.main_frame,
            types.SimpleNamespace(url="https://www.google.com/recaptcha/api2/anchor?k=6Le_DELAYED"),
        ]
        anchor_ready[0] = True

    mounter = asyncio.create_task(_mount_anchor())
    probed = await captcha_frame_driver.probe(delayed_page, "run_delayed", level=1)  # type: ignore[arg-type]
    await mounter
    assert probed["kind"] == "recaptcha_anchor"
    assert probed["sitekey"] == "6Le_DELAYED"

    # 4. _tile_boxes falls back to cell.bounding_box() when frame_box is None (never untranslated 0+r.x!)
    class _CellFallbackLoc:
        async def evaluate_all(self, _js: str) -> list[dict[str, Any]]:
            raise AssertionError("evaluate_all MUST NOT be used when frame_box is unavailable")

        async def count(self) -> int:
            return 1

        def nth(self, _i: int) -> Any:
            return types.SimpleNamespace(
                bounding_box=AsyncMock(return_value={"x": 410.0, "y": 290.0, "width": 100.0, "height": 100.0}),
                get_attribute=AsyncMock(return_value="rc-imageselect-tile"),
                locator=lambda _s: types.SimpleNamespace(count=AsyncMock(return_value=0)),
            )

    fallback_frame = types.SimpleNamespace(
        locator=lambda sel: _CellFallbackLoc() if sel == ".rc-imageselect-tile" else _AbsentLoc()
    )
    fb_boxes = await captcha_frame_driver._tile_boxes(fallback_frame, frame_box=None)
    assert len(fb_boxes) == 1
    assert fb_boxes[0]["x"] == 410 and fb_boxes[0]["y"] == 290


def test_p2_code_runner_racy_stat_small_file_and_fail_closed_no_global_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import code_runner, path_guard

    # Unlocked global cache removed completely
    assert not hasattr(code_runner, "_STAGE_EXEC_STAT_CACHE")

    sandbox_root = tmp_path / "sandbox"
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "SANDBOX_ROOT", sandbox_root)

    work_dir = path_guard.session_tmp_dir("run_racy_stat")
    exec_dir = tmp_path / "exec_racy"
    exec_dir.mkdir(mode=0o700)

    # 1. Fresh large file (>64KiB, mtime within 2s racy window): same-size overwrite with preserved mtime MUST sync!
    fresh_large = work_dir / "fresh_large.bin"
    fresh_large.write_bytes(b"X" * 70_000)
    # 2. Old small file (<=64KiB, mtime 20s ago): same-size overwrite with preserved mtime MUST sync!
    old_small = work_dir / "old_small.bin"
    old_small.write_bytes(b"S" * 1024)
    old_ts = time.time() - 20.0
    os.utime(old_small, (old_ts, old_ts))
    # 3. Old large file (>64KiB, mtime 20s ago): plain dict without stat_meta MUST fail closed and re-hash!
    old_large = work_dir / "old_large.bin"
    old_large.write_bytes(b"L" * 70_000)
    os.utime(old_large, (old_ts, old_ts))

    work_manifest, exec_manifest, exec_stat_meta = code_runner._stage_in_workdir(
        work_dir, exec_dir, return_stat_meta=True
    )

    # Overwrite fresh_large & old_small with same byte length and preserve exact mtime_ns!
    for fname, ch in (("fresh_large.bin", b"Y"), ("old_small.bin", b"T")):
        p = exec_dir / fname
        orig_st = os.lstat(p)
        p.write_bytes(ch * orig_st.st_size)
        os.utime(p, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    stats = code_runner._sync_back_workdir(
        exec_dir, work_dir, work_manifest, exec_manifest, exec_stat_meta=exec_stat_meta
    )
    assert stats["written"] == 2
    assert (work_dir / "fresh_large.bin").read_bytes()[:4] == b"YYYY"
    assert (work_dir / "old_small.bin").read_bytes()[:4] == b"TTTT"

    # Fail closed when orig_meta is None (plain dict exec_manifest and no exec_stat_meta)
    hash_seen: list[str] = []
    orig_sig = code_runner._file_signature

    def _spy(p: Path, st: os.stat_result) -> tuple[int, int, str]:
        hash_seen.append(p.name)
        return orig_sig(p, st)

    monkeypatch.setattr(code_runner, "_file_signature", _spy)
    plain_exec_manifest = dict(exec_manifest)
    code_runner._sync_back_workdir(exec_dir, work_dir, work_manifest, plain_exec_manifest, exec_stat_meta=None)
    assert "old_large.bin" in hash_seen

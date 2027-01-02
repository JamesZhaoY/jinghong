"""Unit tests for shared `sandbox/browser_driver_base.py` abstractions and driver inheritance."""

from __future__ import annotations

import asyncio
import base64
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from sandbox.browser_driver_base import (
    BaseBrowserLifecycleMixin,
    BaseBrowserSessionPool,
    _encode_jpeg_b64,
    _jpeg_size,
    encode_or_resize_jpeg,
)


def _import_drivers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Import camoucat_driver and chrome_driver cleanly without camoucat/playwright/patchright."""
    for mod_name, attrs in (
        ("camoucat", {"__path__": []}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda *a, **kw: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda *a, **kw: ""}),
        ("playwright", {"__path__": []}),
        (
            "playwright.async_api",
            {
                "Browser": object,
                "BrowserContext": object,
                "Page": object,
                "Request": object,
                "Response": object,
                "Frame": object,
                "Locator": object,
            },
        ),
        ("patchright", {"__path__": []}),
        ("patchright.async_api", {"async_playwright": None}),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    import sandbox.camoucat_driver as camoucat_driver
    import sandbox.chrome_driver as chrome_driver
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(camoucat_driver, "SANDBOX_ROOT", tmp_path)
    return camoucat_driver, chrome_driver


def _make_minimal_jpeg(width: int, height: int, payload: bytes = b"\x00\x11\x22\x33") -> bytes:
    """Build a minimal valid-header JPEG (SOI + SOF0 with exact dimensions + payload + EOI)."""
    sof0_body = (
        bytes([8])  # precision
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + bytes([3, 1, 0x11, 0, 2, 0x11, 1, 3, 0x11, 1])
    )
    sof0_len = (len(sof0_body) + 2).to_bytes(2, "big")
    return b"\xff\xd8\xff\xc0" + sof0_len + sof0_body + payload + b"\xff\xd9"


def test_both_pools_and_managers_inherit_shared_bases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    camoucat_driver, chrome_driver = _import_drivers(monkeypatch, tmp_path)

    assert issubclass(camoucat_driver.CamoucatSessionPool, BaseBrowserSessionPool)
    assert issubclass(chrome_driver.BrowserSessionPool, BaseBrowserSessionPool)
    assert issubclass(camoucat_driver.CamoucatManager, BaseBrowserLifecycleMixin)
    assert issubclass(chrome_driver.ChromeManager, BaseBrowserLifecycleMixin)

    # Core shared pool methods come directly from BaseBrowserSessionPool (not duplicated).
    for method_name in (
        "acquire_session",
        "get_or_create",
        "close_session_detailed",
        "reap_idle_sessions",
        "_reap_idle_sessions",
        "close_all",
        "list_sessions",
        "active_session_keys",
        "start_reaper",
        "stop_reaper",
        "abort_inflight_navigation",
        "_is_session_busy",
        "_evict_oldest_idle_if_full_unlocked",
    ):
        assert method_name in BaseBrowserSessionPool.__dict__
        assert getattr(camoucat_driver.CamoucatSessionPool, method_name) is getattr(
            BaseBrowserSessionPool, method_name
        )
        assert getattr(chrome_driver.BrowserSessionPool, method_name) is getattr(
            BaseBrowserSessionPool, method_name
        )


def test_lifecycle_mixin_lease_refcounting_and_state_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    camoucat_driver, chrome_driver = _import_drivers(monkeypatch, tmp_path)

    async def _run() -> None:
        for mgr_cls in (camoucat_driver.CamoucatManager, chrome_driver.ChromeManager):
            disp = camoucat_driver._SessionDisplay(110, 5911, managed=True)
            stopped = {"count": 0}

            async def _fake_stop() -> None:
                stopped["count"] += 1

            disp.stop = _fake_stop  # type: ignore[method-assign]
            mgr = mgr_cls(session_id="run_lc::default", display=disp)

            assert mgr.instance_id
            assert mgr._generation == 1
            assert mgr._lifecycle_state == "created"
            assert mgr._active_ops == 0
            assert mgr.has_active_work() is False
            assert mgr.is_busy() is False

            # Nested lease refcounting
            assert mgr.acquire_op_lease() == 1
            assert mgr.has_active_work() is True
            assert mgr.is_busy() is True
            assert mgr.acquire_op_lease() == 2
            assert mgr.release_op_lease() == 1
            assert mgr.has_active_work() is True
            assert mgr.release_op_lease() == 0
            assert mgr.has_active_work() is False
            # Clamps at 0 on extra release
            assert mgr.release_op_lease() == 0

            # Active _op_lock or _lock marks manager as busy
            async with mgr._op_lock:
                assert mgr.has_active_work() is True
            assert mgr.has_active_work() is False

            # Lifecycle transitions increment generation
            mgr._mark_launch_starting()
            assert mgr._lifecycle_state == "starting"
            assert mgr._generation == 2
            assert mgr.has_active_work() is False  # stuck starting without _lock is NOT busy
            async with mgr._lock:
                assert mgr.has_active_work() is True

            mgr._mark_launch_running()
            assert mgr._lifecycle_state == "running"
            assert mgr._generation == 3

            await mgr._mark_launch_failed(RuntimeError("boom"))
            assert mgr._lifecycle_state == "failed"
            assert mgr._generation == 4
            assert "boom" in mgr._last_error
            assert stopped["count"] == 1

    asyncio.run(_run())


@pytest.mark.parametrize("pool_kind", ["camoucat", "browser"])
def test_shared_pool_busy_safe_reaper_eviction_conditional_close_and_leases(
    pool_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    camoucat_driver, chrome_driver = _import_drivers(monkeypatch, tmp_path)

    async def _run() -> None:
        if pool_kind == "camoucat":
            pool: BaseBrowserSessionPool = camoucat_driver.CamoucatSessionPool(max_sessions=6)
        else:
            pool = chrome_driver.BrowserSessionPool(max_sessions=6)

        now = time.time()
        in_flight: dict[str, int] = {"busy_inflight::default": 1}
        pool.set_in_flight_check(lambda sk: in_flight.get(sk, 0))

        def _seed(sk: str, *, age: float = 0.0, engine: str = "firefox") -> Any:
            disp = pool._allocate_display_for(sk)
            if pool_kind == "browser" and engine == "chrome":
                mgr = chrome_driver.ChromeManager(session_id=sk, display=disp)
            else:
                mgr = camoucat_driver.CamoucatManager(session_id=sk, display=disp)
            mgr._lifecycle_state = "running"
            mgr._generation = 2
            mgr.last_active_at = now - age
            pool.sessions[sk] = mgr
            if pool_kind == "browser":
                pool._session_engine[sk] = engine  # type: ignore[attr-defined]
            return mgr

        # --- 1. Operation lease refcounting via acquire_session (including exception safety) ---
        m_leased = _seed("busy_leased::default", age=1800.0, engine="chrome")
        assert set(pool.active_session_keys()) == {"busy_leased::default"}
        assert "busy_leased::default" in pool.list_sessions()

        async with pool.acquire_session("busy_leased::default", create=False) as got1:
            assert got1 is m_leased
            assert m_leased._active_ops == 1
            async with pool.acquire_session("busy_leased::default", create=False) as got2:
                assert got2 is m_leased
                assert m_leased._active_ops == 2
            assert m_leased._active_ops == 1
        assert m_leased._active_ops == 0

        with pytest.raises(ValueError, match="boom"):
            async with pool.acquire_session("busy_leased::default", create=False):
                assert m_leased._active_ops == 1
                raise ValueError("boom")
        assert m_leased._active_ops == 0

        # --- 2. Busy-safe idle reaper protects leased, locked, and in-flight sessions ---
        m_locked = _seed("busy_locked::default", age=1800.0)
        m_inflight = _seed("busy_inflight::default", age=1800.0)
        _seed("idle_victim::default", age=1800.0)

        async with pool.acquire_session("busy_leased::default", create=False):
            m_leased.last_active_at = now - 1800.0
            async with m_locked._op_lock:
                m_locked.last_active_at = now - 1800.0
                reaped = await pool._reap_idle_sessions(idle_ttl_sec=60.0)

        assert reaped == ["idle_victim::default"]
        assert set(pool.active_session_keys()) == {
            "busy_leased::default",
            "busy_locked::default",
            "busy_inflight::default",
        }
        assert m_leased.last_active_at > now - 30.0
        assert m_locked.last_active_at > now - 30.0
        assert m_inflight.last_active_at > now - 30.0

        # --- 3. Conditional close_session_detailed checks instance_id, generation, and busy state ---
        closed_bad_inst, det_bad_inst = await pool.close_session_detailed(
            "busy_leased::default",
            expected_instance_id="wrong_instance_id",
            expected_generation=2,
            flush_artifacts=False,
        )
        assert closed_bad_inst == []
        assert det_bad_inst["skipped_state_changed"] == ["busy_leased::default"]

        closed_bad_gen, det_bad_gen = await pool.close_session_detailed(
            "busy_leased::default",
            expected_instance_id=m_leased.instance_id,
            expected_generation=999,
            flush_artifacts=False,
        )
        assert closed_bad_gen == []
        assert det_bad_gen["skipped_state_changed"] == ["busy_leased::default"]

        async with pool.acquire_session("busy_leased::default", create=False):
            closed_busy, det_busy = await pool.close_session_detailed(
                "busy_leased::default",
                expected_instance_id=m_leased.instance_id,
                expected_generation=2,
                skip_if_busy=True,
                flush_artifacts=False,
            )
            assert closed_busy == []
            assert det_busy["skipped_state_changed"] == ["busy_leased::default"]

        closed_ok, det_ok = await pool.close_session_detailed(
            "busy_leased::default",
            expected_instance_id=m_leased.instance_id,
            expected_generation=2,
            skip_if_busy=True,
            flush_artifacts=False,
        )
        assert closed_ok == ["busy_leased::default"]
        assert det_ok["skipped_state_changed"] == []
        assert "busy_leased::default" not in pool.sessions

        # --- 4. abort_inflight_navigation accepts both session_id and session_key kwargs ---
        aborted_calls: list[str] = []

        async def _fake_abort() -> bool:
            aborted_calls.append("ok")
            return True

        m_locked.abort_inflight_navigation = _fake_abort  # type: ignore[method-assign]
        assert await pool.abort_inflight_navigation(session_id="busy_locked::default") is True
        assert await pool.abort_inflight_navigation(session_key="busy_locked::default") is True
        assert len(aborted_calls) == 2

        # --- 5. Busy-safe max-session eviction ---
        in_flight.clear()
        await pool.close_all()
        pool.max_sessions = 2
        m_old_busy = _seed("old_busy::default", age=900.0)
        _seed("newer_idle::default", age=10.0)

        async with pool.acquire_session("old_busy::default", create=False):
            m_old_busy.last_active_at = now - 900.0
            m_third = await pool.get_or_create("third::default")
            assert m_third is not None
            assert set(pool.active_session_keys()) == {"old_busy::default", "third::default"}

            async with pool.acquire_session("third::default", create=False):
                with pytest.raises(RuntimeError, match="上限"):
                    await pool.get_or_create("fourth::default")
                assert set(pool.active_session_keys()) == {"old_busy::default", "third::default"}

        # --- 6. Background start_reaper / stop_reaper loop ---
        reaped_batches: list[list[str]] = []
        reaped_event = asyncio.Event()

        def _on_reaped(keys: list[str]) -> None:
            reaped_batches.append(list(keys))
            reaped_event.set()

        pool.sessions["third::default"].last_active_at = time.time() - 500.0
        t1 = pool.start_reaper(interval_sec=0.02, idle_ttl_sec=60.0, on_reaped=_on_reaped)
        t2 = pool.start_reaper(interval_sec=0.02, idle_ttl_sec=60.0, on_reaped=_on_reaped)
        assert t1 is not None and t1 is t2
        await asyncio.wait_for(reaped_event.wait(), timeout=2.0)
        assert any("third::default" in batch for batch in reaped_batches)
        assert "third::default" not in pool.sessions

        await pool.stop_reaper()
        assert pool._reaper_task is None
        await pool.close_all()
        assert pool.active_session_keys() == []

    asyncio.run(_run())


def test_encode_or_resize_jpeg_preserves_small_and_resizes_oversized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Small JPEG (800x600 <= max_side=1600) is preserved byte-for-byte without touching PIL.
    small_raw = _make_minimal_jpeg(800, 600, payload=b"small-payload")
    assert _jpeg_size(small_raw) == (800, 600)
    out_small, w_small, h_small = encode_or_resize_jpeg(small_raw, quality=72, max_side=1600)
    assert out_small is small_raw
    assert (w_small, h_small) == (800, 600)

    # Boundary JPEG (1600x1200 == max_side) is also preserved untouched.
    boundary_raw = _make_minimal_jpeg(1600, 1200, payload=b"boundary-payload")
    out_bnd, w_bnd, h_bnd = encode_or_resize_jpeg(boundary_raw, quality=72, max_side=1600)
    assert out_bnd is boundary_raw
    assert (w_bnd, h_bnd) == (1600, 1200)

    # Invalid/non-JPEG bytes do not raise and return (0, 0).
    assert _jpeg_size(b"not-a-jpeg") == (0, 0)
    assert _jpeg_size(b"\xff\xd8\xff\xc0\x00\x00\x00\x00\x00\x00") == (0, 0)
    bad_out, bw, bh = encode_or_resize_jpeg(b"not-a-jpeg", quality=72, max_side=800)
    assert bad_out == b"not-a-jpeg" and (bw, bh) == (0, 0)

    # 2. Oversized JPEG (3200x1600 > max_side=1600) with Pillow available resizes accurately.
    oversized_landscape = _make_minimal_jpeg(3200, 1600, payload=b"big-landscape")
    oversized_portrait = _make_minimal_jpeg(1200, 2400, payload=b"big-portrait")
    resize_calls: list[dict[str, Any]] = []

    class _FakeImageObj:
        def __init__(self, size: tuple[int, int]) -> None:
            self.size = size

        def __enter__(self) -> _FakeImageObj:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def convert(self, mode: str) -> _FakeImageObj:
            assert mode == "RGB"
            return self

        def resize(self, new_size: tuple[int, int], resample: Any) -> _FakeImageObj:
            resize_calls.append({"from": self.size, "to": new_size, "resample": resample})
            return _FakeImageObj(new_size)

        def save(self, buf: Any, *, format: str, quality: int, optimize: bool = False) -> None:
            assert format == "JPEG"
            resize_calls[-1]["quality"] = quality
            resize_calls[-1]["optimize"] = optimize
            buf.write(_make_minimal_jpeg(self.size[0], self.size[1], payload=b"resized"))

    fake_image_mod = types.ModuleType("PIL.Image")
    fake_image_mod.Resampling = types.SimpleNamespace(LANCZOS="LANCZOS")  # type: ignore[attr-defined]
    fake_image_mod.open = lambda bio: _FakeImageObj(_jpeg_size(bio.getvalue()))  # type: ignore[attr-defined]
    fake_pil_pkg = types.ModuleType("PIL")
    fake_pil_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_pil_pkg.Image = fake_image_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "PIL", fake_pil_pkg)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)

    out_land, w_land, h_land = encode_or_resize_jpeg(oversized_landscape, quality=95, max_side=1600)
    assert (w_land, h_land) == (1600, 800)
    assert _jpeg_size(out_land) == (1600, 800)
    assert resize_calls[-1]["to"] == (1600, 800)
    assert resize_calls[-1]["quality"] == 90  # clamped to <= 90

    out_port, w_port, h_port = encode_or_resize_jpeg(oversized_portrait, quality=10, max_side=1600)
    assert (w_port, h_port) == (800, 1600)
    assert _jpeg_size(out_port) == (800, 1600)
    assert resize_calls[-1]["to"] == (800, 1600)
    assert resize_calls[-1]["quality"] == 30  # clamped to >= 30

    b64, mime, bw2, bh2 = _encode_jpeg_b64(oversized_landscape, max_side=1600, quality=72)
    assert mime == "image/jpeg"
    assert (bw2, bh2) == (1600, 800)
    assert _jpeg_size(base64.b64decode(b64)) == (1600, 800)

    # 3. Without Pillow installed, oversized JPEG falls back gracefully without crashing.
    monkeypatch.setitem(sys.modules, "PIL", None)
    monkeypatch.setitem(sys.modules, "PIL.Image", None)
    fallback_bytes, fw, fh = encode_or_resize_jpeg(oversized_landscape, quality=72, max_side=1600)
    assert fallback_bytes is oversized_landscape
    assert (fw, fh) == (3200, 1600)

"""Engine-agnostic browser lifecycle, operation-lease, session-pool, and JPEG helpers.

Shared between `sandbox/camoucat_driver.py` (Camoucat/Firefox) and `sandbox/chrome_driver.py`
(Chrome/Patchright + dual-engine pool) so both drivers enforce the exact same concurrency,
busy-safe eviction/reaping, conditional close, and screenshot encoding invariants.
"""

from __future__ import annotations

import asyncio
import base64
import gc
import inspect
import io
import os
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from .log_utils import log_exception
from .path_guard import (
    SESSION_KEY_SEP,
    normalize_browser_subdir,
    normalize_session_id,
    normalize_session_key,
    parse_session_key,
    session_matches_scope,
)


def _jpeg_size(raw: bytes) -> tuple[int, int]:
    """Read width/height from a JPEG's SOF marker without decoding pixel data."""
    n = len(raw)
    if n < 4 or raw[0] != 0xFF or raw[1] != 0xD8:
        return 0, 0
    i = 2
    while i + 9 < n:
        if raw[i] != 0xFF:
            i += 1
            continue
        marker = raw[i + 1]
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        seg_len = int.from_bytes(raw[i + 2 : i + 4], "big")
        if seg_len < 2:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(raw[i + 5 : i + 7], "big")
            width = int.from_bytes(raw[i + 7 : i + 9], "big")
            return width, height
        i += 2 + seg_len
    return 0, 0


def encode_or_resize_jpeg(
    raw_bytes: bytes,
    *,
    quality: int = 72,
    max_side: int = 1600,
) -> tuple[bytes, int, int]:
    """Return `(jpeg_bytes, width, height)`, preserving small JPEGs untouched.

    When `max_side > 0` and either dimension exceeds `max_side`, downscales preserving aspect
    ratio via Pillow (`PIL.Image`) when installed. In slim sandbox images without Pillow,
    cleanly preserves the original bytes (where size budgets are enforced via Playwright's
    JPEG `quality` argument).
    """
    width, height = _jpeg_size(raw_bytes)
    target_max = int(max_side or 0)
    if target_max <= 0 or width <= 0 or height <= 0 or max(width, height) <= target_max:
        return raw_bytes, width, height
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return raw_bytes, width, height
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0 or max(orig_w, orig_h) <= target_max:
                return raw_bytes, orig_w or width, orig_h or height
            scale = target_max / float(max(orig_w, orig_h))
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", getattr(Image, "BICUBIC", 3))
            resized = img.convert("RGB").resize((new_w, new_h), resample)
            buf = io.BytesIO()
            clamped_q = max(30, min(int(quality), 90))
            resized.save(buf, format="JPEG", quality=clamped_q, optimize=True)
            out_bytes = buf.getvalue()
            out_w, out_h = _jpeg_size(out_bytes)
            return out_bytes, out_w or new_w, out_h or new_h
    except Exception:
        return raw_bytes, width, height


def _encode_jpeg_b64(
    raw: bytes,
    max_side: int = 1600,
    *,
    quality: int = 72,
) -> tuple[str, str, int, int]:
    """Return `(base64_jpeg, 'image/jpeg', width, height)` using `encode_or_resize_jpeg`."""
    out_bytes, width, height = encode_or_resize_jpeg(raw, quality=quality, max_side=max_side)
    return base64.b64encode(out_bytes).decode("ascii"), "image/jpeg", width, height


def _display_in_use(display_num: int) -> bool:
    """Detect an X display owned by any process, including an unlinked-but-listening socket.

    Xvfb binds both a filesystem socket and an abstract socket; a crashed server can leave
    the abstract name held while the file is gone, so checking the path alone is not enough.
    """
    if Path(f"/tmp/.X{display_num}-lock").exists():
        return True
    names = {f"/tmp/.X11-unix/X{display_num}", f"@/tmp/.X11-unix/X{display_num}"}
    try:
        with open("/proc/net/unix", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 8 and parts[7] in names:
                    return True
    except OSError:
        pass
    return Path(f"/tmp/.X11-unix/X{display_num}").exists()


class BaseBrowserLifecycleMixin:
    """Shared lifecycle state, generation tracking, and operation-lease refcounting for browser managers."""

    _lock: asyncio.Lock
    _op_lock: asyncio.Lock
    instance_id: str
    _created_at: float
    last_active_at: float
    _lifecycle_state: str
    _starting_since: float
    _failed_at: float
    _last_error: str
    _generation: int
    _active_ops: int

    def _init_lifecycle(self) -> None:
        self._lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self.instance_id = uuid.uuid4().hex
        self._created_at = time.time()
        self.last_active_at = self._created_at
        self._lifecycle_state = "created"
        self._starting_since = 0.0
        self._failed_at = 0.0
        self._last_error = ""
        self._generation = 1
        self._active_ops = 0

    def touch(self) -> None:
        self.last_active_at = time.time()

    def acquire_op_lease(self) -> int:
        """Increment active operation lease count and refresh `last_active_at`."""
        new_count = int(getattr(self, "_active_ops", 0) or 0) + 1
        self._active_ops = new_count
        self.touch()
        return new_count

    def release_op_lease(self) -> int:
        """Decrement active operation lease count (clamped at 0) and refresh `last_active_at`."""
        new_count = max(0, int(getattr(self, "_active_ops", 1) or 1) - 1)
        self._active_ops = new_count
        self.touch()
        return new_count

    def has_active_work(self) -> bool:
        """Return True if this manager holds an op lease, active lock, or transitional closing/starting lock."""
        if int(getattr(self, "_active_ops", 0) or 0) > 0:
            return True
        lock = getattr(self, "_lock", None)
        op_lock = getattr(self, "_op_lock", None)
        lock_locked = bool(lock is not None and lock.locked())
        op_lock_locked = bool(op_lock is not None and op_lock.locked())
        if lock_locked or op_lock_locked:
            return True
        lc = str(getattr(self, "_lifecycle_state", "") or "")
        return bool(lc == "closing" or (lc == "starting" and lock_locked))

    def is_busy(self) -> bool:
        return self.has_active_work()

    def _mark_launch_starting(self) -> None:
        self._lifecycle_state = "starting"
        self._starting_since = time.time()
        self._failed_at = 0.0
        self._last_error = ""
        self._generation = int(getattr(self, "_generation", 1)) + 1
        self.touch()

    def _mark_launch_running(self) -> None:
        self._lifecycle_state = "running"
        self._starting_since = 0.0
        self._failed_at = 0.0
        self._last_error = ""
        self._generation = int(getattr(self, "_generation", 1)) + 1
        self.touch()

    async def _mark_launch_failed(self, exc: BaseException) -> None:
        page = getattr(self, "_page", None)
        running = page is not None and not page.is_closed()
        if not running:
            self._lifecycle_state = "failed"
            self._starting_since = 0.0
            self._failed_at = time.time()
            self._last_error = str(exc)[:300]
            self._generation = int(getattr(self, "_generation", 1)) + 1
            self.touch()
            disp = getattr(self, "display", None)
            if disp is not None and getattr(disp, "managed", False):
                try:
                    await disp.stop()
                except Exception as stop_exc:
                    log_exception(f"{type(self).__name__}._mark_launch_failed: stop display", stop_exc)

    def _effective_lifecycle_state(self, *, running: bool) -> str:
        raw_state = str(getattr(self, "_lifecycle_state", "") or "")
        if raw_state == "closing":
            return "closing"
        if raw_state == "failed" and not running:
            return "failed"
        if raw_state == "starting" and not running:
            return "starting"
        if raw_state == "created" and not running:
            return "created"
        if running:
            return "running"
        return "closed"

    def _lifecycle_status_fields(self, *, running: bool) -> dict[str, Any]:
        lock = getattr(self, "_lock", None)
        op_lock = getattr(self, "_op_lock", None)
        last_active = float(getattr(self, "last_active_at", 0.0))
        return {
            "running": running,
            "instance_id": str(getattr(self, "instance_id", "") or ""),
            "lifecycle_state": self._effective_lifecycle_state(running=running),
            "generation": int(getattr(self, "_generation", 1)),
            "active_ops": int(getattr(self, "_active_ops", 0)),
            "busy": bool(
                int(getattr(self, "_active_ops", 0)) > 0
                or (lock is not None and lock.locked())
                or (op_lock is not None and op_lock.locked())
            ),
            "created_at": float(getattr(self, "_created_at", last_active)),
            "starting_since": float(getattr(self, "_starting_since", 0.0)),
            "failed_at": float(getattr(self, "_failed_at", 0.0)),
            "last_error": str(getattr(self, "_last_error", "") or ""),
        }


class BaseBrowserSessionPool:
    """Shared engine-agnostic session pool managing displays, operation leases, eviction, and reaping."""

    def __init__(self, *, max_sessions: int | None = None) -> None:
        self.max_sessions = max(1, min(int(max_sessions or os.environ.get("SANDBOX_MAX_BROWSERS", "8")), 16))
        self._pool_lock = asyncio.Lock()
        self.sessions: dict[str, Any] = {}
        self._default_display = self._make_display(99, 5900, managed=False)
        self._display_pool = list(range(100, 116))  # :100..:115 -> VNC 5901..5916; :99/5900 reserved for 'default'
        self._used_displays: set[int] = set()
        self._in_flight_check: Callable[[str], int] | None = None
        self._reaper_task: asyncio.Task[Any] | None = None

    # --- Subclass hooks ---

    def _make_display(self, display_num: int, vnc_port: int, *, managed: bool = True) -> Any:
        raise NotImplementedError("Subclasses must implement _make_display")

    def _is_display_in_use(self, display_num: int) -> bool:
        return _display_in_use(display_num)

    def _create_manager(
        self,
        sid: str,
        *,
        display: Any,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
    ) -> Any:
        raise NotImplementedError("Subclasses must implement _create_manager")

    def _on_session_removed(self, sid: str) -> None:
        """Called under `_pool_lock` whenever a session key is removed from `self.sessions`."""

    def _on_sessions_cleared(self) -> None:
        """Called under `_pool_lock` whenever `self.sessions` is cleared."""

    def _cleanup_empty_pool_temp_profiles(self) -> tuple[int, int]:
        """Sweep orphaned /tmp browser profiles when closing leaves the pool empty."""
        return 0, 0

    def _format_session_status(self, sid: str, mgr: Any) -> dict[str, Any]:
        return mgr.status()

    # --- Busy / display / lease mechanics ---

    def set_in_flight_check(self, check: Callable[[str], int] | None) -> None:
        self._in_flight_check = check

    def _is_session_busy(
        self,
        sid: str,
        mgr: Any,
        in_flight_check: Callable[[str], int] | None = None,
    ) -> bool:
        if hasattr(mgr, "has_active_work") and callable(mgr.has_active_work):
            if mgr.has_active_work():
                return True
        else:
            if int(getattr(mgr, "_active_ops", 0) or 0) > 0:
                return True
            lock = getattr(mgr, "_lock", None)
            op_lock = getattr(mgr, "_op_lock", None)
            lock_locked = bool(lock is not None and lock.locked())
            op_lock_locked = bool(op_lock is not None and op_lock.locked())
            if lock_locked or op_lock_locked:
                return True
            lc = str(getattr(mgr, "_lifecycle_state", "") or "")
            if lc == "closing" or (lc == "starting" and lock_locked):
                return True
        chk = in_flight_check if callable(in_flight_check) else self._in_flight_check
        if callable(chk) and int(chk(sid) or 0) > 0:
            return True
        return False

    def _allocate_display_for(self, sid: str) -> Any:
        if sid in ("default", "default::default"):
            return self._default_display
        for d in self._display_pool:
            # Another process (e.g. a one-off driver script) may already own this display;
            # its lock file lives on disk even though our in-process bookkeeping is fresh.
            if d not in self._used_displays and not self._is_display_in_use(d):
                self._used_displays.add(d)
                return self._make_display(d, 5900 + (d - 99), managed=True)
        raise RuntimeError(f"并发浏览器实例已达上限（最多 {len(self._display_pool)} 个独立会话显示槽位）")

    def _release_display(self, disp: Any) -> None:
        if disp is not None and getattr(disp, "managed", False):
            self._used_displays.discard(disp.display_num)

    @staticmethod
    def _acquire_lease_on(mgr: Any, *, require_attr: bool = False) -> bool:
        if mgr is None:
            return False
        if hasattr(mgr, "acquire_op_lease") and callable(mgr.acquire_op_lease):
            mgr.acquire_op_lease()
            return True
        if require_attr and not hasattr(mgr, "_active_ops"):
            return False
        mgr._active_ops = int(getattr(mgr, "_active_ops", 0) or 0) + 1
        if hasattr(mgr, "touch"):
            mgr.touch()
        return True

    @staticmethod
    def _release_lease_on(mgr: Any) -> None:
        if mgr is None:
            return
        if hasattr(mgr, "release_op_lease") and callable(mgr.release_op_lease):
            mgr.release_op_lease()
            return
        mgr._active_ops = max(0, int(getattr(mgr, "_active_ops", 1) or 1) - 1)
        if hasattr(mgr, "touch"):
            mgr.touch()

    async def _evict_oldest_idle_if_full_unlocked(self) -> None:
        """Evict the oldest IDLE session when `len(self.sessions) >= self.max_sessions`.

        Never evicts sessions holding operation leases, locks, or in-flight actions.
        Callers must hold `self._pool_lock`.
        """
        if len(self.sessions) < self.max_sessions:
            return
        evictable = [k for k, m in self.sessions.items() if not self._is_session_busy(k, m)]
        if not evictable:
            raise RuntimeError(
                f"并发浏览器实例已达上限（{self.max_sessions} 个会话均处于活跃执行中，请稍后重试或关闭空闲会话）"
            )
        oldest_sid = min(evictable, key=lambda k: self.sessions[k].last_active_at)
        victim = self.sessions.pop(oldest_sid, None)
        self._on_session_removed(oldest_sid)
        if victim is not None:
            try:
                await victim.close(stop_display=True)
            finally:
                self._release_display(victim.display)

    async def _get_or_create_unlocked(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
    ) -> Any:
        sid = normalize_session_key(session_id)
        existing = self.sessions.get(sid)
        if existing is not None:
            if (run_id or "").strip():
                existing.run_id = normalize_session_id(run_id)
            if (browser_id or "").strip():
                existing.browser_id = normalize_browser_subdir(browser_id) or "default"
            existing.touch()
            return existing

        await self._evict_oldest_idle_if_full_unlocked()
        disp = self._allocate_display_for(sid)
        mgr = self._create_manager(
            sid,
            display=disp,
            run_id=run_id,
            browser_id=browser_id,
            browser_engine=browser_engine,
        )
        self.sessions[sid] = mgr
        return mgr

    async def get_or_create(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
        session_key: str = "",
    ) -> Any:
        raw_sid = session_id or session_key
        async with self._pool_lock:
            return await self._get_or_create_unlocked(
                raw_sid,
                run_id=run_id,
                browser_id=browser_id,
                browser_engine=browser_engine,
            )

    @asynccontextmanager
    async def acquire_session(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
        create: bool = True,
        require_running: bool = False,
        session_key: str = "",
    ):
        """Atomically fetch/create a manager and hold an operation lease (`_active_ops`) under `_pool_lock`.

        Prevents reclaim, idle reaper, or max-session eviction from detaching/closing the manager
        between lookup and action execution.
        """
        sid = normalize_session_key(session_id or session_key)
        mgr: Any = None
        leased = False
        if create and "get_or_create" in self.__dict__:
            kw: dict[str, Any] = {}
            if run_id:
                kw["run_id"] = run_id
            if browser_id:
                kw["browser_id"] = browser_id
            if browser_engine:
                kw["browser_engine"] = browser_engine
            mgr = await self.get_or_create(sid, **kw)
            leased = self._acquire_lease_on(mgr, require_attr=True)
        elif not create and "get_existing" in self.__dict__:
            cand = self.get_existing(sid)
            if cand is not None and (not require_running or bool(cand.status().get("running"))):
                mgr = cand
                leased = self._acquire_lease_on(mgr, require_attr=True)
        else:
            async with self._pool_lock:
                if create:
                    mgr = await self._get_or_create_unlocked(
                        sid,
                        run_id=run_id,
                        browser_id=browser_id,
                        browser_engine=browser_engine,
                    )
                else:
                    cand = self.sessions.get(sid)
                    if cand is not None and (not require_running or bool(cand.status().get("running"))):
                        mgr = cand
                if mgr is not None:
                    leased = self._acquire_lease_on(mgr, require_attr=False)
        try:
            yield mgr
        finally:
            if leased and mgr is not None:
                self._release_lease_on(mgr)

    # --- Lookup / status / VNC / clipboard ---

    def get_existing(self, session_id: str = "", *, session_key: str = "") -> Any | None:
        sid = normalize_session_key(session_id or session_key)
        return self.sessions.get(sid)

    def active_session_keys(self) -> list[str]:
        return list(self.sessions.keys())

    def all_sessions_status(self) -> dict[str, dict[str, Any]]:
        return {sid: self._format_session_status(sid, mgr) for sid, mgr in self.sessions.items()}

    def list_sessions(self) -> dict[str, dict[str, Any]]:
        return self.all_sessions_status()

    @asynccontextmanager
    async def clipboard_display(self, session_id: str = "", expires_at: float = 0.0, *, session_key: str = ""):
        """Serialize with display startup/teardown, never hold the pool lock for X11 I/O."""
        raw_sid = session_id or session_key
        manager = self.get_existing(raw_sid)
        if not manager:
            yield None
            return
        display = manager.display
        async with asyncio.timeout(expires_at - time.time()), display._lock:
            # An uncontended lock may not yield even if the deadline has passed.
            if time.time() >= expires_at:
                raise TimeoutError
            # Closing removes the session before its display can be recycled.
            if self.get_existing(raw_sid) is not manager or not display.is_ready:
                yield None
                return
            manager.touch()
            yield display.display_str

    def get_vnc_port(self, session_id: str = "", *, session_key: str = "") -> int:
        sid = normalize_session_key(session_id or session_key)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            return mgr.display.vnc_port
        return 5900

    async def ensure_vnc_started(self, session_id: str = "", *, session_key: str = "") -> int:
        """Ensure x11vnc is running for the session's virtual display before bridging /websockify."""
        sid = normalize_session_key(session_id or session_key)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            port = await mgr.display.ensure_vnc_started()
            if port:
                return port
        return 5900

    # --- Conditional close / idle reaping / teardown ---

    async def close_session(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        include_children: bool = False,
        session_key: str = "",
    ) -> list[str]:
        closed_keys, _ = await self.close_session_detailed(
            session_id or session_key,
            run_id=run_id,
            include_children=include_children,
        )
        return closed_keys

    async def close_session_detailed(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        include_children: bool = False,
        flush_artifacts: bool = True,
        expected_instance_id: str | None = None,
        expected_generation: int | None = None,
        skip_if_busy: bool = False,
        in_flight_check: Callable[[str], int] | None = None,
        session_key: str = "",
    ) -> tuple[list[str], dict[str, Any]]:
        sid = normalize_session_key(session_id or session_key)
        target_run = normalize_session_id(run_id) if (run_id or "").strip() else parse_session_key(sid)[0]
        skipped_state_changed: list[str] = []
        async with self._pool_lock:
            if include_children:
                target_keys = [
                    k
                    for k, mgr in list(self.sessions.items())
                    if mgr.run_id == target_run or session_matches_scope(k, target_run)
                ]
            else:
                target_keys = [sid] if sid in self.sessions else []
            mgrs: list[tuple[str, Any]] = []
            for k in target_keys:
                cand = self.sessions.get(k)
                if cand is None:
                    continue
                if expected_instance_id is not None and str(getattr(cand, "instance_id", "") or "") != str(
                    expected_instance_id
                ):
                    skipped_state_changed.append(k)
                    continue
                if expected_generation is not None and int(getattr(cand, "_generation", 1)) != int(expected_generation):
                    skipped_state_changed.append(k)
                    continue
                if skip_if_busy:
                    if self._is_session_busy(k, cand, in_flight_check):
                        skipped_state_changed.append(k)
                        continue
                elif callable(in_flight_check) and int(in_flight_check(k) or 0) > 0:
                    skipped_state_changed.append(k)
                    continue
                mgrs.append((k, self.sessions.pop(k)))
                self._on_session_removed(k)

        closed_keys: list[str] = []
        totals: dict[str, Any] = {
            "cleared_har_entries": 0,
            "killed_orphan_pids": 0,
            "removed_temp_dirs": 0,
            "freed_tmp_bytes": 0,
            "removed_empty_capture_dirs": 0,
            "removed_captcha_tmp_dirs": 0,
            "skipped_state_changed": skipped_state_changed,
        }
        for k, mgr in mgrs:
            try:
                has_sibling_for_run = any(m.run_id == mgr.run_id for m in self.sessions.values())
                if flush_artifacts and not has_sibling_for_run:
                    st = await mgr.close(stop_display=True)
                else:
                    try:
                        st = await mgr.close(
                            stop_display=True,
                            flush_artifacts=flush_artifacts,
                            clean_run_captcha_tmp=not has_sibling_for_run,
                        )
                    except TypeError:
                        st = await mgr.close(stop_display=True)
                if isinstance(st, dict):
                    totals["cleared_har_entries"] += int(st.get("cleared_har_entries") or 0)
                    totals["killed_orphan_pids"] += int(st.get("killed_orphan_pids") or 0)
                    totals["removed_temp_dirs"] += int(st.get("removed_temp_dirs") or 0)
                    totals["freed_tmp_bytes"] += int(st.get("freed_tmp_bytes") or 0)
                    if st.get("removed_empty_capture_dir"):
                        totals["removed_empty_capture_dirs"] += 1
                    if st.get("removed_captcha_tmp"):
                        totals["removed_captcha_tmp_dirs"] += 1
            except Exception as exc:
                log_exception(f"{type(self).__name__}.close_session", exc)
            finally:
                disp = getattr(mgr, "display", None)
                if disp is not None:
                    if hasattr(disp, "stop") and callable(disp.stop):
                        try:
                            await disp.stop()
                        except Exception:
                            pass
                    self._release_display(disp)
            closed_keys.append(k)

        # Even if session was already evicted, sweep orphaned /tmp browser profiles if pool is empty.
        if not mgrs and not self.sessions:
            rem_dirs, freed_b = await asyncio.to_thread(self._cleanup_empty_pool_temp_profiles)
            totals["removed_temp_dirs"] += rem_dirs
            totals["freed_tmp_bytes"] += freed_b
            await asyncio.to_thread(gc.collect)
        return closed_keys, totals

    async def _reap_idle_sessions(
        self,
        idle_ttl_sec: float = 900.0,
        *,
        in_flight_check: Callable[[str], int] | None = None,
    ) -> list[str]:
        """Close idle browser sessions inactive longer than `idle_ttl_sec` to reclaim RAM/displays.

        Sessions with active operation leases, busy locks, or in-flight actions are deferred and
        touched rather than closed mid-action.
        """
        if idle_ttl_sec <= 0:
            return []
        cutoff = time.time() - idle_ttl_sec
        stale: list[tuple[str, Any]] = []
        async with self._pool_lock:
            for k, mgr in list(self.sessions.items()):
                if mgr.last_active_at >= cutoff:
                    continue
                if self._is_session_busy(k, mgr, in_flight_check):
                    mgr.touch()
                    continue
                popped = self.sessions.pop(k, None)
                self._on_session_removed(k)
                if popped is not None:
                    stale.append((k, popped))
        reaped: list[str] = []
        for k, mgr in stale:
            try:
                has_sibling_for_run = any(m.run_id == mgr.run_id for m in self.sessions.values())
                try:
                    await mgr.close(
                        stop_display=True,
                        flush_artifacts=False,
                        clean_run_captcha_tmp=not has_sibling_for_run,
                    )
                except TypeError:
                    await mgr.close(stop_display=True)
            except Exception as exc:
                log_exception(f"{type(self).__name__}.reap_idle_sessions", exc)
            finally:
                self._release_display(getattr(mgr, "display", None))
            reaped.append(k)
        return reaped

    async def reap_idle_sessions(
        self,
        idle_ttl_sec: float = 900.0,
        *,
        in_flight_check: Callable[[str], int] | None = None,
    ) -> list[str]:
        return await self._reap_idle_sessions(
            idle_ttl_sec=idle_ttl_sec,
            in_flight_check=in_flight_check,
        )

    def start_reaper(
        self,
        *,
        interval_sec: float = 60.0,
        idle_ttl_sec: float = 900.0,
        in_flight_check: Callable[[str], int] | None = None,
        on_reaped: Callable[[list[str]], Any] | None = None,
    ) -> asyncio.Task[Any] | None:
        """Start an idempotent periodic background task that reaps idle sessions."""
        if idle_ttl_sec <= 0 or interval_sec <= 0:
            return None
        if self._reaper_task is not None and not self._reaper_task.done():
            return self._reaper_task

        async def _reaper_loop() -> None:
            while True:
                await asyncio.sleep(interval_sec)
                try:
                    reaped = await self._reap_idle_sessions(
                        idle_ttl_sec=idle_ttl_sec,
                        in_flight_check=in_flight_check,
                    )
                    if reaped and callable(on_reaped):
                        res = on_reaped(reaped)
                        if inspect.isawaitable(res):
                            await res
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_exception(f"{type(self).__name__}.start_reaper", exc)

        self._reaper_task = asyncio.create_task(_reaper_loop())
        return self._reaper_task

    async def stop_reaper(self) -> None:
        """Stop the background idle-session reaper task if running."""
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def close_all(self) -> None:
        await self.stop_reaper()
        async with self._pool_lock:
            mgrs = list(self.sessions.values())
            self.sessions.clear()
            self._on_sessions_cleared()
        for mgr in mgrs:
            try:
                try:
                    await mgr.close(stop_display=True, flush_artifacts=False)
                except TypeError:
                    await mgr.close(stop_display=True)
            except Exception as exc:
                # One stuck browser must not block closing the rest of the pool.
                log_exception(f"{type(self).__name__}.close_all", exc)
            finally:
                self._release_display(getattr(mgr, "display", None))

    async def abort_inflight_navigation(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        session_key: str = "",
    ) -> bool:
        raw_run = (run_id or "").strip()
        raw_sid = (session_id or session_key or "").strip()
        if raw_run:
            target_run = normalize_session_id(raw_run)
            stopped = False
            for k, mgr in list(self.sessions.items()):
                if mgr.run_id == target_run or session_matches_scope(k, target_run):
                    if await mgr.abort_inflight_navigation():
                        stopped = True
            return stopped
        if raw_sid:
            sid_has_browser = SESSION_KEY_SEP in raw_sid
            target_sid = normalize_session_key(raw_sid)
            scope_run = normalize_session_id(raw_sid) if not sid_has_browser else ""
            stopped = False
            for k, mgr in list(self.sessions.items()):
                matched = (
                    (k == target_sid)
                    if sid_has_browser
                    else (mgr.run_id == scope_run or session_matches_scope(k, scope_run))
                )
                if matched and await mgr.abort_inflight_navigation():
                    stopped = True
            return stopped
        stopped = False
        for mgr in list(self.sessions.values()):
            if await mgr.abort_inflight_navigation():
                stopped = True
        return stopped

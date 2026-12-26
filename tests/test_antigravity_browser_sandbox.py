"""Unit tests for Antigravity-style chromeless Camoucat sandbox, nav APIs, visual overlay, and act_batch."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from sandbox.browser_fingerprint import evaluate_fingerprint_diagnostics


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


def _import_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _ensure_browser_stubs(monkeypatch)
    import sandbox.camoucat_driver as cd
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


class _RichFakeLocator:
    def __init__(self, page: _RichFakePage, selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    async def aria_snapshot(self, timeout: int = 5000) -> str:
        self._page.events.append(("aria_snapshot", self._selector))
        if self._page.custom_aria_snapshot:
            return self._page.custom_aria_snapshot
        return f'- heading "{self._page._title}"'

    async def evaluate(self, script: str) -> Any:
        if "scrollIntoView" in script:
            return None
        if "nonEditable" in script:
            if self._selector in self._page.non_editable_selectors:
                return {"nonEditable": True, "tag": "button"}
            return {"nonEditable": False}
        if "getBoundingClientRect" in script:
            if self._selector in self._page.fail_loc_eval_selectors:
                raise TimeoutError("locator.evaluate timed out")
            if self._selector in self._page.none_loc_eval_selectors:
                return None
            is_sens = self._selector in self._page.dom_sensitive_selectors
            return {"x": 40.0, "y": 80.0, "width": 160.0, "height": 34.0, "sensitive": is_sens}
        return None

    async def bounding_box(self, timeout: int = 250) -> dict[str, float]:
        self._page.events.append(("bounding_box", self._selector))
        return {"x": 40.0, "y": 80.0, "width": 160.0, "height": 34.0}

    async def scroll_into_view_if_needed(self, timeout: int = 10000) -> None:
        return None

    async def click(self, timeout: int = 15000) -> None:
        if self._selector in self._page.fail_selectors:
            raise RuntimeError(f"Element click failed: {self._selector}")
        if self._selector in self._page.cancel_on_click_selectors:
            raise asyncio.CancelledError()
        self._page.events.append(("click", self._selector))
        if self._selector in self._page.close_on_click_selectors:
            await self._page.close()
            return
        nav_to = self._page.navigate_on_click.get(self._selector)
        if nav_to:
            self._page.url = nav_to
            self._page._title = f"Page:{nav_to}"
        popup_url = self._page.popup_on_click.get(self._selector)
        if popup_url and self._page._ctx is not None:
            popup = await self._page._ctx.new_page()
            popup.url = popup_url
            popup._title = f"Popup:{popup_url}"
            self._page._ctx._emit("page", popup)

    async def focus(self, timeout: int = 4000) -> None:
        return None

    async def fill(self, value: str) -> None:
        self._page.input_values[self._selector] = value

    async def press_sequentially(self, text: str, delay: int = 30) -> None:
        if self._selector in self._page.fail_type_with_echo_selectors:
            raise RuntimeError(f"locator.press_sequentially({text!r}) failed with raw={text} json={json.dumps(text)}")
        if self._selector in self._page.fail_selectors:
            raise RuntimeError(f"Element type failed: {self._selector}")
        self._page.input_values[self._selector] = text
        self._page.events.append(("type", self._selector, text))
        nav_to = self._page.navigate_on_type.get(self._selector)
        if nav_to:
            self._page.url = nav_to
            self._page._title = f"Page:{nav_to}"

    async def input_value(self, timeout: int = 2000) -> str:
        return self._page.input_values.get(self._selector, "")

    async def press(self, key: str) -> None:
        self._page.events.append(("locator_press", self._selector, key))
        nav_to = self._page.navigate_on_enter.get(self._selector)
        if key == "Enter" and nav_to:
            self._page.url = nav_to
            self._page._title = f"Page:{nav_to}"


class _FakeKeyboard:
    def __init__(self, page: _RichFakePage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        if key in self._page.fail_keys_with_echo:
            raise RuntimeError(f"keyboard.press({key!r}) failed on key {key}")
        self._page.events.append(("keyboard_press", key))
        nav_to = self._page.navigate_on_key.get(key)
        if nav_to:
            self._page.url = nav_to
            self._page._title = f"Page:{nav_to}"


class _FakeMouse:
    def __init__(self, page: _RichFakePage) -> None:
        self._page = page

    async def wheel(self, dx: float, dy: float) -> None:
        self._page.events.append(("wheel", dx, dy))

    async def move(self, x: float, y: float) -> None:
        self._page.events.append(("mouse_move", x, y))

    async def down(self) -> None:
        self._page.events.append(("mouse_down",))

    async def up(self) -> None:
        self._page.events.append(("mouse_up",))


class _RichFakePage:
    def __init__(self, ctx: _RichFakeContext | None = None, url: str = "https://app.example/login") -> None:
        self._ctx = ctx
        self.url = url
        self._title = "Login"
        self._closed = False
        self.viewport_size = {"width": 1440, "height": 900}
        self.keyboard = _FakeKeyboard(self)
        self.mouse = _FakeMouse(self)
        self.events: list[tuple[Any, ...]] = []
        self.overlay_calls: list[dict[str, Any]] = []
        self.eval_calls: list[tuple[str, Any]] = []
        self.input_values: dict[str, str] = {}
        self.dom_sensitive_selectors: set[str] = set()
        self.fail_selectors: set[str] = set()
        self.fail_type_with_echo_selectors: set[str] = set()
        self.fail_keys_with_echo: set[str] = set()
        self.fail_loc_eval_selectors: set[str] = set()
        self.none_loc_eval_selectors: set[str] = set()
        self.non_editable_selectors: set[str] = set()
        self.cancel_on_click_selectors: set[str] = set()
        self.close_on_click_selectors: set[str] = set()
        self.navigate_on_click: dict[str, str] = {}
        self.navigate_on_type: dict[str, str] = {}
        self.popup_on_click: dict[str, str] = {}
        self.navigate_on_enter: dict[str, str] = {}
        self.navigate_on_key: dict[str, str] = {}
        self.fail_overlay_eval: bool = False
        self.custom_aria_snapshot: str = ""
        self.close_on_go_back: bool = False
        self.close_on_reload: bool = False
        self.interactive_items: list[dict[str, Any]] = [
            {"ref": "e1", "tag": "input", "type": "email", "name": "email", "selector": "#email", "label": "Email"},
            {
                "ref": "e2",
                "tag": "input",
                "type": "password",
                "name": "secret_box",
                "selector": "form > input:nth-of-type(2)",
                "label": "Password",
            },
            {"ref": "e3", "tag": "button", "type": "submit", "selector": "#submit-btn", "label": "Sign in"},
        ]
        self.iframes: list[dict[str, Any]] = []
        self._history: list[str] = [url]
        self._history_idx: int = 0
        self.go_back_error: Exception | None = None
        self.go_forward_error: Exception | None = None
        self.reload_error: Exception | None = None
        self.reload_calls: list[dict[str, Any]] = []
        self._listeners: dict[str, list[Any]] = {}
        self._opener: _RichFakePage | None = None
        self.brought_to_front: int = 0

    def set_default_timeout(self, ms: int) -> None:
        pass

    def is_closed(self) -> bool:
        return self._closed

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    async def opener(self) -> _RichFakePage | None:
        return self._opener

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1
        self.events.append(("bring_to_front",))

    async def title(self) -> str:
        return self._title

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 45000) -> Any:
        self._history = self._history[: self._history_idx + 1]
        self._history.append(url)
        self._history_idx = len(self._history) - 1
        self.url = url
        self._title = f"Title:{url}"
        return types.SimpleNamespace(status=200)

    async def go_back(self, wait_until: str = "domcontentloaded", timeout: int = 20000) -> Any:
        self.events.append(("go_back", wait_until, timeout))
        if self.close_on_go_back:
            await self.close()
            return None
        if self.go_back_error is not None:
            raise self.go_back_error
        if self._history_idx <= 0:
            return None
        self._history_idx -= 1
        self.url = self._history[self._history_idx]
        self._title = f"Title:{self.url}"
        return types.SimpleNamespace(status=200)

    async def go_forward(self, wait_until: str = "domcontentloaded", timeout: int = 20000) -> Any:
        self.events.append(("go_forward", wait_until, timeout))
        if self.go_forward_error is not None:
            raise self.go_forward_error
        if self._history_idx >= len(self._history) - 1:
            return None
        self._history_idx += 1
        self.url = self._history[self._history_idx]
        self._title = f"Title:{self.url}"
        return types.SimpleNamespace(status=200)

    async def reload(self, wait_until: str = "domcontentloaded", timeout: int = 30000) -> Any:
        self.reload_calls.append({"wait_until": wait_until, "timeout": timeout})
        if self.close_on_reload:
            await self.close()
            return None
        if self.reload_error is not None:
            raise self.reload_error
        return types.SimpleNamespace(status=200)

    async def screenshot(self, **kwargs: Any) -> bytes:
        self.events.append(("screenshot", dict(kwargs)))
        return b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x64\x00\x64\xff\xd9"

    def locator(self, selector: str) -> _RichFakeLocator:
        return _RichFakeLocator(self, selector)

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        self.eval_calls.append((script, arg))
        if "__jh_agent_overlay__" in script and arg is not None:
            if self.fail_overlay_eval:
                raise RuntimeError("Overlay eval blocked")
            self.overlay_calls.append(dict(arg))
            self.events.append(("overlay_flash", arg.get("label")))
            return True
        if "__jh_agent_overlay__" in script and "document.querySelectorAll('[data-jh-overlay=\"1\"]')" in script and "interactive" not in script:
            self.events.append(("overlay_clear",))
            return None
        if "[window.innerWidth, window.innerHeight]" in script:
            return [1440, 900]
        if "interactive" in script and "bodyPreview" in script:
            self.events.append(("js_probe",))
            return {
                "title": self._title,
                "interactive": list(self.interactive_items),
                "iframes": list(self.iframes),
                "bodyPreview": f"Body of {self.url}",
            }
        return {}

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._ctx is not None and self in self._ctx.pages:
                self._ctx.pages.remove(self)
            for cb in list(self._listeners.get("close") or []):
                cb(self)


class _RichFakeContext:
    def __init__(self, initial_url: str = "https://app.example/login") -> None:
        self.pages: list[_RichFakePage] = []
        self._initial_url = initial_url
        self._listeners: dict[str, list[Any]] = {}

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        lst = self._listeners.get(event)
        if lst and cb in lst:
            lst.remove(cb)

    def _emit(self, event: str, payload: Any) -> None:
        for cb in list(self._listeners.get(event) or []):
            cb(payload)

    async def new_page(self) -> _RichFakePage:
        p = _RichFakePage(self, url=self._initial_url)
        self.pages.append(p)
        return p

    async def close(self) -> None:
        for p in list(self.pages):
            await p.close()


class _RichFakeBrowser:
    def __init__(self, initial_url: str = "https://app.example/login") -> None:
        self._initial_url = initial_url
        self.contexts: list[_RichFakeContext] = []

    async def new_context(self, **kwargs: Any) -> _RichFakeContext:
        ctx = _RichFakeContext(initial_url=self._initial_url)
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        pass


def _attach_manager_runtime(
    monkeypatch: pytest.MonkeyPatch, cd: Any, tmp_path: Path, *, initial_url: str = "https://app.example/login"
) -> list[dict[str, Any]]:
    launches: list[dict[str, Any]] = []

    class _FakeCM:
        def __init__(self, **kwargs: Any) -> None:
            launches.append(kwargs)
            self.browser = _RichFakeBrowser(initial_url=initial_url)

        async def __aenter__(self) -> _RichFakeBrowser:
            return self.browser

        async def __aexit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _FakeCM)
    monkeypatch.setattr(
        cd,
        "get_camoucat_runtime_info",
        lambda: {"installed": True, "path": str(tmp_path), "pin": {"version": "159"}},
    )
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    monkeypatch.setattr(cd, "_sweep_session_browser_processes", AsyncMock(return_value=0))
    monkeypatch.setattr(cd, "_cleanup_orphan_temp_profiles", lambda: (0, 0))
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", lambda display_str: 1)
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))
    return launches


# ============================================================================
# 1. Chromeless Camoucat Mode
# ============================================================================


@pytest.mark.asyncio
async def test_chromeless_mode_injects_kiosk_aligns_outer_window_and_tracks_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    launches = _attach_manager_runtime(monkeypatch, cd, tmp_path)
    monkeypatch.setattr(cd, "_query_display_resolution", lambda _d: None)
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_kiosk::default", display=disp)

    # Default chromeless=None on fresh launch -> chromeless=True: injects --kiosk,
    # opens window.open popups as tabs, and aligns window.outerWidth / outerHeight.
    st1 = await mgr.start_or_reset_session(task_id="run_kiosk", fingerprint={"window": [1280, 720]})
    lk1 = launches[-1]
    assert lk1["args"] == ["--kiosk"]
    assert lk1["firefox_user_prefs"]["browser.link.open_newwindow"] == 3
    assert lk1["firefox_user_prefs"]["browser.link.open_newwindow.restriction"] == 0
    assert lk1["firefox_user_prefs"]["browser.link.open_newwindow.override.external"] == 3
    assert lk1["config"]["window.outerWidth"] == 1280
    assert lk1["config"]["window.outerHeight"] == 720
    assert st1["chromeless"] is True
    assert st1["config"]["chromeless"] is True
    assert mgr.status()["chromeless"] is True

    # Calling again with chromeless=None or True reuses cleanly without relaunch
    st_reuse = await mgr.start_or_reset_session(task_id="run_kiosk")
    assert st_reuse["reused"] is True
    assert len(launches) == 1

    # Explicit chromeless=False omits --kiosk, omits popup-override prefs & outerHeight, and restarts cleanly
    st2 = await mgr.start_or_reset_session(
        task_id="run_kiosk",
        chromeless=False,
        camou_config={"window.outerWidth": 1300},
    )
    assert st2["reused"] is False
    assert len(launches) == 2
    lk2 = launches[-1]
    assert "--kiosk" not in (lk2.get("args") or [])
    assert "browser.link.open_newwindow.restriction" not in lk2["firefox_user_prefs"]
    assert lk2["config"]["window.outerWidth"] == 1300
    assert "window.outerHeight" not in lk2["config"]
    assert st2["chromeless"] is False
    assert st2["config"]["chromeless"] is False
    assert mgr.status()["chromeless"] is False

    # Calling start_or_reset_session with chromeless=None PRESERVES running chromeless=False session!
    st2_reuse = await mgr.start_or_reset_session(task_id="run_kiosk", chromeless=None)
    assert st2_reuse["reused"] is True
    assert st2_reuse["chromeless"] is False
    assert len(launches) == 2

    # On managed=False display running at fixed 1440x900, want_chromeless=True aligns win_w/win_h to 1440x900
    monkeypatch.setattr(cd, "_query_display_resolution", lambda _d: (1440, 900))
    st3 = await mgr.start_or_reset_session(
        task_id="run_kiosk",
        chromeless=True,
        fingerprint={"window": [1280, 720]},
    )
    assert st3["reused"] is False
    lk3 = launches[-1]
    assert lk3["window"] == (1440, 900)
    assert lk3["config"]["window.outerWidth"] == 1440
    assert lk3["config"]["window.outerHeight"] == 900
    assert lk3["config"]["screen.width"] == 1440
    assert lk3["config"]["screen.height"] == 900

    await mgr.close()


# ============================================================================
# 2. Browser Navigation Methods & FastAPI Routes (back / forward / reload)
# ============================================================================


@pytest.mark.asyncio
async def test_browser_nav_methods_back_forward_reload_and_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path, initial_url="https://app.example/home")
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_nav::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_nav")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]

    # At start of history, go_back returns ok=True, navigated=False, and explicit http_status=None
    r_none = await mgr.go_back()
    assert r_none["ok"] is True
    assert r_none["navigated"] is False
    assert "http_status" in r_none and r_none["http_status"] is None
    assert r_none["url"] == "https://app.example/home"

    # Navigate to step 2 -> go_back -> go_forward -> reload
    await mgr.goto("https://app.example/step2")
    r_back = await mgr.go_back()
    assert r_back["ok"] is True
    assert r_back["navigated"] is True
    assert r_back["url"] == "https://app.example/home"
    assert r_back["http_status"] == 200

    r_fwd = await mgr.go_forward()
    assert r_fwd["ok"] is True
    assert r_fwd["navigated"] is True
    assert r_fwd["url"] == "https://app.example/step2"
    assert r_fwd["http_status"] == 200

    # Already at latest history entry -> go_forward returns navigated=False and http_status=None
    r_fwd_end = await mgr.go_forward()
    assert r_fwd_end["ok"] is True
    assert r_fwd_end["navigated"] is False
    assert "http_status" in r_fwd_end and r_fwd_end["http_status"] is None

    # Timeout and NS_BINDING_ABORTED on go_back & go_forward caught cleanly
    page.go_back_error = TimeoutError("Timeout 20000ms exceeded")
    r_err = await mgr.go_back()
    assert r_err["ok"] is True
    assert r_err["navigated"] is False
    assert r_err["http_status"] is None
    assert "Timeout" in r_err.get("warning", "")
    page.go_back_error = RuntimeError("Page.go_back: NS_BINDING_ABORTED")
    r_abort = await mgr.go_back()
    assert r_abort["ok"] is True
    assert r_abort["navigated"] is False
    assert "NS_BINDING_ABORTED" in r_abort.get("warning", "")
    page.go_back_error = None

    # Fatal closed-page / crashed / ValueError errors MUST be re-raised (never swallowed)
    class TargetClosedError(RuntimeError):
        pass

    page.go_back_error = TargetClosedError("Target page, context or browser has been closed")
    with pytest.raises(TargetClosedError):
        await mgr.go_back()
    page.go_back_error = None

    page.go_forward_error = RuntimeError("Target page, context or browser has been closed")
    with pytest.raises(RuntimeError, match="closed"):
        await mgr.go_forward()
    page.go_forward_error = ValueError("bad nav state")
    with pytest.raises(ValueError, match="bad nav state"):
        await mgr.go_forward()
    page.go_forward_error = None

    # Invalid wait_until rejected in go_back / go_forward / reload
    for fn in (mgr.go_back, mgr.go_forward, mgr.reload):
        with pytest.raises(ValueError, match="wait_until"):
            await fn(wait_until="invalid_state")

    # Reload forwards wait_until and reports http_status
    r_rel = await mgr.reload(wait_until="load")
    assert r_rel["ok"] is True
    assert r_rel["http_status"] == 200
    assert page.reload_calls[-1] == {"wait_until": "load", "timeout": 30000}

    # Reload timeout handled cleanly
    page.reload_error = TimeoutError("Timeout 30000ms exceeded")
    r_rel_to = await mgr.reload()
    assert r_rel_to["ok"] is True
    assert r_rel_to["http_status"] is None
    assert "Timeout" in r_rel_to.get("warning", "")
    page.reload_error = None

    # Page closing during go_back or reload raises RuntimeError before _snapshot_unlocked
    page.close_on_go_back = True
    with pytest.raises(RuntimeError, match="当前标签页已关闭"):
        await mgr.go_back()

    await mgr.close()


# ============================================================================
# 3. Ephemeral Visual Action Overlay Security & Snapshot Cleanliness
# ============================================================================


@pytest.mark.asyncio
async def test_action_overlay_security_skip_rules_and_snapshot_cleanliness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path, initial_url="https://app.example/login")
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_overlay::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_overlay")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]

    # Populate element refs & sensitive refs via initial snapshot
    await mgr.snapshot()
    assert "e2" in mgr._sensitive_refs
    assert "e1" not in mgr._sensitive_refs

    # Verify overlay is cleared BEFORE aria_snapshot in _snapshot_unlocked
    clear_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear")
    aria_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "aria_snapshot")
    assert clear_idx < aria_idx

    # 1. Non-sensitive type flashes ONLY generic "输入" — NEVER typed plaintext or selector!
    page.overlay_calls.clear()
    page.eval_calls.clear()
    secret_text = "MyUniqueTypedValue_98765"
    await mgr.type_text("e1", secret_text)
    assert len(page.overlay_calls) == 1
    assert page.overlay_calls[0]["label"] == "输入"
    serialized_evals = json.dumps(page.eval_calls, ensure_ascii=False)
    assert secret_text not in serialized_evals
    assert "#email" not in json.dumps(page.overlay_calls, ensure_ascii=False)

    # 2. skip_overlay=True suppresses overlay completely
    page.overlay_calls.clear()
    await mgr.type_text("e1", "plain@example.com", skip_overlay=True)
    assert page.overlay_calls == []

    # 3. Sensitive ref (e2 -> password), sensitive CSS selectors (including camelCase), and DOM-detected password
    #    ALL skip overlay AND clear any prior overlay BEFORE typing or clicking!
    camel_and_std_targets = (
        "e2",
        "#password",
        'input[name="card_cvv"]',
        'input[name="card_number"]',
        "#otp_code",
        "#cardCvv",
        "#cardCvc",
        "#cardPin",
        "#userPwd",
        "#smsOtp",
        "#emailOtp",
        "#pinCode",
        "#cardNumber",
        "#cardHolder",
    )
    for bad_target in camel_and_std_targets:
        page.overlay_calls.clear()
        page.events.clear()
        await mgr.type_text(bad_target, "TopSecret123!")
        assert page.overlay_calls == [], f"overlay must be skipped for sensitive target {bad_target!r}"
        clear_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear")
        type_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "type")
        assert clear_idx < type_idx, f"prior overlay must be cleared before typing into {bad_target!r}"

    # Clicking sensitive inputs also skips overlay and clears prior overlay
    for bad_click in ("e2", "#password", "#cardCvv", "#smsOtp"):
        page.overlay_calls.clear()
        page.events.clear()
        await mgr.click(bad_click)
        assert page.overlay_calls == [], f"click overlay must be skipped for sensitive target {bad_click!r}"
        clear_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear")
        click_idx = next(i for i, ev in enumerate(page.events) if ev[0] == "click")
        assert clear_idx < click_idx

    # Generic selector pointing to a live DOM <input type="password"> is also blocked and clears prior overlay
    page.dom_sensitive_selectors.add("#opaque_field")
    page.overlay_calls.clear()
    page.events.clear()
    await mgr.type_text("#opaque_field", "HiddenPass!")
    assert page.overlay_calls == []
    assert next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear") < next(
        i for i, ev in enumerate(page.events) if ev[0] == "type"
    )

    # Fail-closed: when locator.evaluate errors/times out or returns non-dict under check_sensitive=True,
    # overlay MUST NOT flash and MUST NOT fall back to bounding_box()!
    page.fail_loc_eval_selectors.add("#timeout_input")
    page.none_loc_eval_selectors.add("#none_input")
    for fc_target in ("#timeout_input", "#none_input"):
        page.overlay_calls.clear()
        page.events.clear()
        await mgr.type_text(fc_target, "SecretUnderTimeout")
        assert page.overlay_calls == [], f"must fail closed without overlay for {fc_target}"
        assert all(ev[0] != "bounding_box" for ev in page.events)
        page.overlay_calls.clear()
        page.events.clear()
        await mgr.click(fc_target)
        assert page.overlay_calls == [], f"click must fail closed without overlay for {fc_target}"
        assert all(ev[0] != "bounding_box" for ev in page.events)

    # ARIA snapshot redacts camelCase sensitive fields too
    page.custom_aria_snapshot = (
        '- textbox "cardCvv": 739\n'
        '- textbox "smsOtp": 482910\n'
        '- textbox "userPwd": MyPass99\n'
        '- textbox "cardNumber": 4111222233334444\n'
        '- textbox "email": alice@example.com'
    )
    snap_aria = await mgr.snapshot()
    assert "739" not in snap_aria["aria_snapshot"]
    assert "482910" not in snap_aria["aria_snapshot"]
    assert "MyPass99" not in snap_aria["aria_snapshot"]
    assert "4111222233334444" not in snap_aria["aria_snapshot"]
    assert "alice@example.com" in snap_aria["aria_snapshot"]
    page.custom_aria_snapshot = ""

    # 4. click -> "点击", drag -> "拖拽", scroll -> "滚动"
    page.overlay_calls.clear()
    await mgr.click("e3")
    assert [c["label"] for c in page.overlay_calls] == ["点击"]

    page.overlay_calls.clear()
    await mgr.drag(start_x=10, start_y=20, delta_x=120, steps=6, duration_ms=150)
    assert len(page.overlay_calls) == 1
    assert page.overlay_calls[0]["label"] == "拖拽"
    assert page.overlay_calls[0]["start"] == [10.0, 20.0]
    assert page.overlay_calls[0]["end"] == [130.0, 20.0]

    page.overlay_calls.clear()
    await mgr.scroll(400)
    assert [c["label"] for c in page.overlay_calls] == ["滚动"]

    # 5. press_key flashes "按键" ONLY for special keys, NEVER single-char secrets or key names
    page.overlay_calls.clear()
    for secret_key in ("a", "P", "7", "$", "Shift+A"):
        await mgr.press_key(secret_key)
    assert page.overlay_calls == []

    for special_key in ("Enter", "Tab", "Escape", "PageDown"):
        page.overlay_calls.clear()
        await mgr.press_key(special_key)
        assert len(page.overlay_calls) == 1
        assert page.overlay_calls[0]["label"] == "按键"
        assert special_key not in json.dumps(page.overlay_calls)

    # 6. Overlay JS failure never breaks the underlying browser action
    page.fail_overlay_eval = True
    snap = await mgr.click("e3")
    assert snap["url"] == "https://app.example/login"
    page.fail_overlay_eval = False

    # 7. Snapshot JS probe & hardened overlay CSS / Symbol timer cleanup
    driver_src = (Path(__file__).resolve().parents[1] / "sandbox" / "camoucat_driver.py").read_text(encoding="utf-8")
    assert 'closest(\'[data-jh-overlay="1"], #__jh_agent_overlay__\')' in driver_src
    assert 'if (isOverlayNode(el)) continue;' in driver_src
    assert "z-index:2147483646!important;" in driver_src
    assert "pointer-events:none!important;" in driver_src
    assert "user-select:none!important;" in driver_src
    assert "width:0;height:0;overflow:visible;" in driver_src
    assert "Symbol.for('__jh_ov_t')" in driver_src
    assert "delete window[tk]" in driver_src
    assert "border:2px solid #6366f1" in driver_src

    await mgr.close()


# ============================================================================
# 4. Compound Multi-Step Action act_batch
# ============================================================================


@pytest.mark.asyncio
async def test_act_batch_single_snapshot_skip_overlay_and_stop_conditions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path, initial_url="https://app.example/form")
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_batch::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_batch")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()

    # 1. Happy path: 4-step batch runs in 1 snapshot and respects skip_overlay_steps
    page.events.clear()
    page.overlay_calls.clear()
    res = await mgr.act_batch(
        [
            {"action": "type", "target": "e1", "text": "alice@example.com"},
            {"action": "type", "target": "#memo", "text": "SensitiveNote42"},
            {"action": "scroll", "delta_y": 300},
            {"action": "wait", "ms": 10},  # clamped to 50ms
            {"action": "click", "target": "e3"},
        ],
        skip_overlay_steps={1},
    )
    assert res["ok"] is True
    assert res["executed_steps"] == 5
    assert res["total_steps"] == 5
    assert res["stopped_reason"] == ""
    assert res["human_verification_required"] is False
    # Exactly ONE snapshot probe at the end
    assert sum(1 for ev in page.events if ev[0] == "js_probe") == 1
    # Step 1 overlay skipped; steps 0, 2, 4 flashed
    assert [c["label"] for c in page.overlay_calls] == ["输入", "滚动", "点击"]
    # Wait clamped to 50ms and no typed plaintext leaked in step_results
    assert res["step_results"][3]["ms"] == 50
    assert "SensitiveNote42" not in json.dumps(res["step_results"])
    assert "alice@example.com" not in json.dumps(res["step_results"])

    # 2. Stops cleanly on navigation (different origin+path) and skips remaining stale steps
    page.events.clear()
    page.navigate_on_click["#submit-btn"] = "https://app.example/dashboard"
    res_nav = await mgr.act_batch(
        [
            {"action": "type", "target": "e1", "text": "bob@example.com"},
            {"action": "click", "target": "e3"},
            {"action": "click", "target": "#stale-after-nav"},
        ]
    )
    assert res_nav["ok"] is True
    assert res_nav["executed_steps"] == 2
    assert res_nav["total_steps"] == 3
    assert res_nav["stopped_reason"] == "navigated"
    assert res_nav["url"] == "https://app.example/dashboard"
    assert ("click", "#stale-after-nav") not in page.events
    assert sum(1 for ev in page.events if ev[0] == "js_probe") == 1
    page.navigate_on_click.clear()

    # 2b. type with press_enter=True also stops cleanly on navigation
    page.events.clear()
    page.navigate_on_enter["#email"] = "https://app.example/search-results"
    res_enter_nav = await mgr.act_batch(
        [
            {"action": "type", "target": "e1", "text": "query", "press_enter": True},
            {"action": "click", "target": "#stale-after-enter"},
        ]
    )
    assert res_enter_nav["ok"] is True
    assert res_enter_nav["executed_steps"] == 1
    assert res_enter_nav["total_steps"] == 2
    assert res_enter_nav["stopped_reason"] == "navigated"
    assert ("click", "#stale-after-enter") not in page.events
    page.navigate_on_enter.clear()

    # 3. Stops cleanly on new_tab_opened and skips remaining steps
    page.events.clear()
    page.popup_on_click["#submit-btn"] = "https://oauth.example/authorize"
    res_tab = await mgr.act_batch(
        [
            {"action": "click", "target": "e3"},
            {"action": "type", "target": "e1", "text": "never-runs"},
        ]
    )
    assert res_tab["ok"] is True
    assert res_tab["executed_steps"] == 1
    assert res_tab["total_steps"] == 2
    assert res_tab["stopped_reason"] == "new_tab_opened"
    assert res_tab["new_tabs_opened"] == ["t2"]
    assert all(ev[0] != "type" for ev in page.events)
    page.popup_on_click.clear()

    # 4. Stops cleanly on step_error and still returns final snapshot + human_verification_required
    page.events.clear()
    page.fail_selectors.add("#broken-btn")
    page.iframes = [{"src": "https://challenges.cloudflare.com/turnstile", "title": "Turnstile", "visible": True}]
    res_err = await mgr.act_batch(
        [
            {"action": "scroll", "delta_y": 200},
            {"action": "click", "target": "#broken-btn"},
            {"action": "click", "target": "e3"},
        ]
    )
    assert res_err["ok"] is False
    assert res_err["executed_steps"] == 2
    assert res_err["total_steps"] == 3
    assert res_err["stopped_reason"] == "step_error"
    assert res_err["step_results"][0]["ok"] is True
    assert res_err["step_results"][1]["ok"] is False
    assert "Element click failed" in res_err["step_results"][1]["error"]
    assert res_err["human_verification_required"] is True
    assert ("click", "#submit-btn") not in page.events
    assert sum(1 for ev in page.events if ev[0] == "js_probe") == 1

    # 5. Validation errors for invalid batches
    with pytest.raises(ValueError, match="1..10"):
        await mgr.act_batch([])
    with pytest.raises(ValueError, match="1..10"):
        await mgr.act_batch([{"action": "wait", "ms": 50}] * 11)
    with pytest.raises(ValueError, match="不支持"):
        await mgr.act_batch([{"action": "goto", "url": "https://evil.example"}])

    await mgr.close()


# ============================================================================
# 5. FastAPI Endpoints Integration (start chromeless, back/forward/reload, type skip_overlay, act-batch)
# ============================================================================


@pytest.mark.asyncio
async def test_sandbox_server_routes_chromeless_nav_skip_overlay_and_act_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import path_guard, server as sbx_server

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)

    recorded: dict[str, Any] = {}

    class _StubMgr:
        def __init__(self, *, running: bool = True) -> None:
            self._running = running

        def status(self) -> dict[str, Any]:
            return {"running": self._running}

        async def start_or_reset_session(self, **kwargs: Any) -> dict[str, Any]:
            recorded["start"] = kwargs
            return {"session_id": "run_api::default", "running": True, "chromeless": kwargs.get("chromeless", True)}

        async def goto(self, url: str, **kwargs: Any) -> dict[str, Any]:
            recorded["goto"] = {"url": url, **kwargs}
            return {"ok": True, "url": url}

        async def go_back(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
            recorded["back"] = {"wait_until": wait_until, "lightweight": lightweight}
            return {"ok": True, "navigated": True, "http_status": 200, "url": "https://example.com/1"}

        async def go_forward(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
            recorded["forward"] = {"wait_until": wait_until, "lightweight": lightweight}
            return {"ok": True, "navigated": True, "http_status": 200, "url": "https://example.com/2"}

        async def reload(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
            recorded["reload"] = {"wait_until": wait_until, "lightweight": lightweight}
            return {"ok": True, "http_status": 200, "url": "https://example.com/2"}

        async def type_text(self, target: str, text: str, **kwargs: Any) -> dict[str, Any]:
            if target == "#non-edit-btn":
                raise ValueError("target element is not an editable input")
            recorded["type"] = {"target": target, "text": text, **kwargs}
            return {"ok": True, "url": "https://example.com/2"}

        async def act_batch(
            self, steps: list[dict[str, Any]], *, skip_overlay_steps: set[int] | None = None
        ) -> dict[str, Any]:
            if not steps:
                raise ValueError("steps 不能为空")
            for st in steps:
                if st.get("action") == "wait" and str(st.get("ms", "")).lower() in ("inf", "-inf", "nan"):
                    raise ValueError("steps[0] (wait) 的 ms 不能是 NaN 或 Infinity")
            recorded["act_batch"] = {"steps": steps, "skip_overlay_steps": sorted(skip_overlay_steps or set())}
            return {
                "ok": True,
                "executed_steps": len(steps),
                "total_steps": len(steps),
                "stopped_reason": "",
                "step_results": [{"index": i, "action": s["action"], "ok": True} for i, s in enumerate(steps)],
            }

    stub_mgr = _StubMgr(running=True)
    get_or_create_mock = AsyncMock(return_value=stub_mgr)
    existing_holder: dict[str, Any] = {"mgr": stub_mgr}
    monkeypatch.setattr(sbx_server.camoucat_pool, "get_or_create", get_or_create_mock)
    monkeypatch.setattr(sbx_server.camoucat_pool, "get_existing", lambda _sid: existing_holder["mgr"])

    headers = {"X-Workbench-Token": sbx_server.SANDBOX_RPC_TOKEN}
    transport = httpx.ASGITransport(app=sbx_server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.local") as client:
        # Auth guard enforced on new endpoints
        unauth = await client.post("/browser/back", json={"session_id": "run_api"})
        assert unauth.status_code == 401

        # /browser/start forwards chromeless=None when omitted (preserves running mode), plus explicit True/False
        r_start_default = await client.post("/browser/start", headers=headers, json={"session_id": "run_api"})
        assert r_start_default.status_code == 200
        assert recorded["start"]["chromeless"] is None

        r_start_on = await client.post(
            "/browser/start", headers=headers, json={"session_id": "run_api", "chromeless": True}
        )
        assert r_start_on.status_code == 200
        assert recorded["start"]["chromeless"] is True

        r_start_off = await client.post(
            "/browser/start", headers=headers, json={"session_id": "run_api", "chromeless": False}
        )
        assert r_start_off.status_code == 200
        assert recorded["start"]["chromeless"] is False

        # /browser/back, /browser/forward, /browser/reload (requires running session)
        r_back = await client.post("/browser/back", headers=headers, json={"session_id": "run_api"})
        assert r_back.status_code == 200
        assert r_back.json()["navigated"] is True

        r_fwd = await client.post("/browser/forward", headers=headers, json={"session_id": "run_api"})
        assert r_fwd.status_code == 200
        assert r_fwd.json()["navigated"] is True

        r_rel = await client.post(
            "/browser/reload",
            headers=headers,
            json={"session_id": "run_api", "wait_until": "networkidle"},
        )
        assert r_rel.status_code == 200
        assert r_rel.json()["http_status"] == 200
        assert recorded["reload"]["wait_until"] == "networkidle"

        # Invalid wait_until rejected by Pydantic Literal validation
        r_rel_bad = await client.post(
            "/browser/reload",
            headers=headers,
            json={"session_id": "run_api", "wait_until": "bogus_event"},
        )
        assert r_rel_bad.status_code == 422

        # /browser/type forwards skip_overlay and maps ValueError -> 400
        r_type = await client.post(
            "/browser/type",
            headers=headers,
            json={"session_id": "run_api", "target": "e1", "text": "hello", "skip_overlay": True},
        )
        assert r_type.status_code == 200
        assert recorded["type"]["skip_overlay"] is True

        r_type_non_edit = await client.post(
            "/browser/type",
            headers=headers,
            json={"session_id": "run_api", "target": "#non-edit-btn", "text": "hello"},
        )
        assert r_type_non_edit.status_code == 400

        # /browser/act-batch forwards steps & skip_overlay_steps and maps ValueError -> 400
        r_batch = await client.post(
            "/browser/act-batch",
            headers=headers,
            json={
                "session_id": "run_api",
                "steps": [
                    {"action": "type", "target": "e1", "text": "user@example.com"},
                    {"action": "click", "target": "e2"},
                ],
                "skip_overlay_steps": [0],
            },
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["executed_steps"] == 2
        assert recorded["act_batch"]["skip_overlay_steps"] == [0]

        r_bad = await client.post(
            "/browser/act-batch",
            headers=headers,
            json={"session_id": "run_api", "steps": []},
        )
        assert r_bad.status_code == 400

        r_inf = await client.post(
            "/browser/act-batch",
            headers=headers,
            json={"session_id": "run_api", "steps": [{"action": "wait", "ms": "inf"}]},
        )
        assert r_inf.status_code == 400

        # Idle session (None or running=False) MUST return 400 and NEVER call get_or_create
        for idle_mgr in (None, _StubMgr(running=False)):
            existing_holder["mgr"] = idle_mgr
            get_or_create_mock.reset_mock()
            for endpoint, payload in (
                ("/browser/back", {"session_id": "run_idle"}),
                ("/browser/forward", {"session_id": "run_idle"}),
                ("/browser/reload", {"session_id": "run_idle"}),
                ("/browser/act-batch", {"session_id": "run_idle", "steps": [{"action": "wait", "ms": 50}]}),
                (
                    "/browser/goto",
                    {"session_id": "run_idle", "url": "https://example.com", "require_running": True},
                ),
            ):
                resp = await client.post(endpoint, headers=headers, json=payload)
                assert resp.status_code == 400, f"{endpoint} must return 400 when session is idle"
                assert "浏览器会话未启动" in resp.json()["detail"]
            assert get_or_create_mock.call_count == 0


# ============================================================================
# 6. P0/P1/P2 Regression Tests: Secret Scrubbing, Non-Editable Guard, Overlay Cleanup,
#    act_batch Edge Cases, and Fingerprint inner>outer Check
# ============================================================================


@pytest.mark.asyncio
async def test_secret_scrubbing_in_type_text_press_key_and_act_batch_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path)
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_scrub::default", display=disp)

    # Direct helper unit checks: raw, repr, JSON-escaped, and single-char without corrupting [redacted]
    tricky_secret = 'P@ss"w0rd\nSecret'
    raw_err = f"fill failed raw={tricky_secret} repr={tricky_secret!r} json={json.dumps(tricky_secret)}"
    scrubbed = cd._scrub_step_error(raw_err, [tricky_secret])
    assert tricky_secret not in scrubbed
    assert repr(tricky_secret) not in scrubbed
    assert json.dumps(tricky_secret) not in scrubbed
    assert "[redacted]" in scrubbed

    single_char_scrub = cd._scrub_step_error("keyboard.press('a') failed", ["a"])
    assert "'a'" not in single_char_scrub
    assert "[red[redacted]cted]" not in single_char_scrub

    await mgr.start_or_reset_session(task_id="run_scrub")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()

    # 1. Direct type_text / _type_text_unlocked scrubs secret from exception and clears __context__
    page.fail_type_with_echo_selectors.add("#email")
    secret_pw = 'MySuper"Secret\nPass99!'
    with pytest.raises(RuntimeError) as exc_info:
        await mgr.type_text("e1", secret_pw)
    assert secret_pw not in str(exc_info.value)
    assert repr(secret_pw) not in str(exc_info.value)
    assert json.dumps(secret_pw) not in str(exc_info.value)
    assert "[redacted]" in str(exc_info.value)
    assert exc_info.value.__context__ is None or exc_info.value.__suppress_context__ is True

    # 2. act_batch scrubs typed plaintext on step error
    res_type_err = await mgr.act_batch([{"action": "type", "target": "e1", "text": secret_pw}])
    assert res_type_err["ok"] is False
    assert res_type_err["stopped_reason"] == "step_error"
    err_str = res_type_err["step_results"][0]["error"]
    assert secret_pw not in err_str
    assert repr(secret_pw) not in err_str
    assert "[redacted]" in err_str
    page.fail_type_with_echo_selectors.clear()

    # 3. act_batch scrubs non-special press_key secrets (single char / Shift+X), preserves special keys
    page.fail_keys_with_echo.update({"7", "Shift+Q", "Enter"})
    for sec_key in ("7", "Shift+Q"):
        res_key_err = await mgr.act_batch([{"action": "press_key", "key": sec_key}])
        assert res_key_err["ok"] is False
        k_err = res_key_err["step_results"][0]["error"]
        assert sec_key not in k_err
        assert "[redacted]" in k_err
        assert "key" not in res_key_err["step_results"][0]

    res_enter_err = await mgr.act_batch([{"action": "press_key", "key": "Enter"}])
    assert res_enter_err["ok"] is False
    assert "Enter" in res_enter_err["step_results"][0]["error"]

    await mgr.close()


@pytest.mark.asyncio
async def test_type_text_rejects_non_editable_controls_before_click(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path)
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_nonedit::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_nonedit")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()

    page.non_editable_selectors.add("#submit-btn")
    page.events.clear()
    page.overlay_calls.clear()

    with pytest.raises(ValueError, match="target element is not an editable input"):
        await mgr.type_text("e3", "NeverClickPayButton")

    # Crucially, loc.click() and loc.press_sequentially() MUST NOT have been invoked!
    assert ("click", "#submit-btn") not in page.events
    assert all(ev[0] != "type" for ev in page.events)
    assert page.overlay_calls == []

    # Same protection inside act_batch (no click, secret scrubbed)
    res_batch = await mgr.act_batch([{"action": "type", "target": "e3", "text": "CardSecret42"}])
    assert res_batch["ok"] is False
    assert res_batch["stopped_reason"] == "step_error"
    assert "not an editable input" in res_batch["step_results"][0]["error"]
    assert "CardSecret42" not in res_batch["step_results"][0]["error"]
    assert ("click", "#submit-btn") not in page.events

    await mgr.close()


@pytest.mark.asyncio
async def test_overlay_cleared_before_screenshots_captcha_grid_and_on_abort_or_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    from sandbox import captcha_frame_driver

    _attach_manager_runtime(monkeypatch, cd, tmp_path)
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_ov_clean::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_ov_clean")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()

    # 1. screenshot() clears overlay BEFORE page.screenshot()
    page.events.clear()
    await mgr.screenshot()
    assert next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear") < next(
        i for i, ev in enumerate(page.events) if ev[0] == "screenshot"
    )

    # 2. screenshot_raw() clears overlay BEFORE page.screenshot()
    page.events.clear()
    await mgr.screenshot_raw()
    assert next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear") < next(
        i for i, ev in enumerate(page.events) if ev[0] == "screenshot"
    )

    # 3. captcha_frame_driver._grid_shot() clears overlay BEFORE page.screenshot()
    page.events.clear()
    shot = await captcha_frame_driver._grid_shot(page, None, tmp_path / "grid.jpg")  # type: ignore[arg-type]
    assert shot["width"] == 100
    assert next(i for i, ev in enumerate(page.events) if ev[0] == "overlay_clear") < next(
        i for i, ev in enumerate(page.events) if ev[0] == "screenshot"
    )

    # 4. Mutating action clears overlay on regular Exception
    page.fail_selectors.add("#submit-btn")
    page.events.clear()
    with pytest.raises(RuntimeError, match="Element click failed"):
        await mgr.click("e3")
    assert ("overlay_clear",) in page.events
    page.fail_selectors.clear()

    # 5. Mutating action clears overlay on asyncio.CancelledError
    page.cancel_on_click_selectors.add("#submit-btn")
    page.events.clear()
    with pytest.raises(asyncio.CancelledError):
        await mgr.click("e3")
    assert ("overlay_clear",) in page.events

    # 6. act_batch clears overlay on asyncio.CancelledError
    page.events.clear()
    with pytest.raises(asyncio.CancelledError):
        await mgr.act_batch([{"action": "click", "target": "e3"}])
    assert ("overlay_clear",) in page.events
    page.cancel_on_click_selectors.clear()

    await mgr.close()


@pytest.mark.asyncio
async def test_act_batch_post_step_checks_spa_hash_tab_closed_and_finite_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    _attach_manager_runtime(monkeypatch, cd, tmp_path, initial_url="https://app.example/app#/login")
    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_batch2::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_batch2")
    page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()

    # 1. Non-finite wait ms / scroll delta_y raise ValueError (not OverflowError), and delta_y is clamped
    for bad_step in (
        {"action": "wait", "ms": "inf"},
        {"action": "wait", "ms": float("nan")},
        {"action": "scroll", "delta_y": "inf"},
        {"action": "scroll", "delta_y": float("-inf")},
    ):
        with pytest.raises(ValueError):
            await mgr.act_batch([bad_step])

    res_clamp = await mgr.act_batch(
        [{"action": "scroll", "delta_y": 999999}, {"action": "scroll", "delta_y": -999999}]
    )
    assert res_clamp["step_results"][0]["delta_y"] == 50000
    assert res_clamp["step_results"][1]["delta_y"] == -50000

    # 2. SPA hash route (#/login -> #/dashboard) stops batch cleanly as "navigated"
    page.events.clear()
    page.navigate_on_click["#submit-btn"] = "https://app.example/app#/dashboard"
    res_spa = await mgr.act_batch(
        [
            {"action": "click", "target": "e3"},
            {"action": "click", "target": "#should-not-run"},
        ]
    )
    assert res_spa["stopped_reason"] == "navigated"
    assert res_spa["executed_steps"] == 1
    assert ("click", "#should-not-run") not in page.events
    page.navigate_on_click.clear()

    # 3. Plain in-page anchor (#section-2) does NOT stop batch
    page.url = "https://app.example/docs"
    page.events.clear()
    page.navigate_on_click["#submit-btn"] = "https://app.example/docs#section-2"
    res_anchor = await mgr.act_batch(
        [
            {"action": "click", "target": "e3"},
            {"action": "scroll", "delta_y": 100},
        ]
    )
    assert res_anchor["stopped_reason"] == ""
    assert res_anchor["executed_steps"] == 2
    page.navigate_on_click.clear()

    # 4. type(press_enter=False) causing auto-redirect stops batch
    page.url = "https://app.example/otp"
    page.events.clear()
    page.navigate_on_type["#email"] = "https://app.example/verified"
    res_type_nav = await mgr.act_batch(
        [
            {"action": "type", "target": "e1", "text": "123456", "press_enter": False},
            {"action": "click", "target": "#stale-after-auto-submit"},
        ]
    )
    assert res_type_nav["stopped_reason"] == "navigated"
    assert res_type_nav["executed_steps"] == 1
    assert ("click", "#stale-after-auto-submit") not in page.events
    page.navigate_on_type.clear()

    # 5. wait step during which page redirects stops batch
    page.url = "https://app.example/redirecting"
    page.events.clear()

    async def _sleep_redirect(_sec: float) -> None:
        page.url = "https://app.example/final"

    monkeypatch.setattr(cd.asyncio, "sleep", _sleep_redirect)
    res_wait_nav = await mgr.act_batch(
        [
            {"action": "wait", "ms": 100},
            {"action": "click", "target": "#stale-after-wait"},
        ]
    )
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))
    assert res_wait_nav["stopped_reason"] == "navigated"
    assert res_wait_nav["executed_steps"] == 1
    assert ("click", "#stale-after-wait") not in page.events

    # 6. page.is_closed() stops batch with stopped_reason="tab_closed", skips fingerprint check on closed page,
    #    and switches to the surviving tab for the final snapshot!
    await mgr.new_tab("https://app.example/child-tab", switch=True)
    child_page: _RichFakePage = mgr._page  # type: ignore[assignment]
    await mgr.snapshot()
    child_page.close_on_click_selectors.add("#submit-btn")
    fp_refresh_mock = AsyncMock()
    monkeypatch.setattr(mgr, "_refresh_fingerprint_diagnostics", fp_refresh_mock)

    res_closed = await mgr.act_batch(
        [
            {"action": "click", "target": "e3"},
            {"action": "click", "target": "#never-runs-on-closed"},
        ]
    )
    assert res_closed["ok"] is True
    assert res_closed["stopped_reason"] == "tab_closed"
    assert res_closed["executed_steps"] == 1
    assert res_closed["active_tab_id"] == "t1"
    assert res_closed["url"] == "https://app.example/final"
    assert fp_refresh_mock.call_count == 0

    await mgr.close()


def test_evaluate_fingerprint_diagnostics_flags_inner_exceeds_outer() -> None:
    diag_w = evaluate_fingerprint_diagnostics(
        {
            "inner_width": 1440,
            "inner_height": 900,
            "outer_width": 1280,
            "outer_height": 900,
            "screen_width": 1440,
            "screen_height": 900,
            "language": "en-US",
            "timezone": "UTC",
        },
        expected_window=(1280, 900),
        expected_screen=(1440, 900),
        expected_locale="en-US",
        expected_timezone="UTC",
    )
    assert "window_inner_exceeds_outer" in diag_w["mismatch_fields"]
    assert diag_w["fingerprint_status"] == "partial"

    diag_h = evaluate_fingerprint_diagnostics(
        {
            "inner_width": 1280,
            "inner_height": 900,
            "outer_width": 1280,
            "outer_height": 720,
        },
        expected_window=(1280, 720),
        expected_screen=(1280, 720),
    )
    assert "window_inner_exceeds_outer" in diag_h["mismatch_fields"]

    diag_ok = evaluate_fingerprint_diagnostics(
        {
            "inner_width": 1280,
            "inner_height": 720,
            "outer_width": 1280,
            "outer_height": 720,
            "screen_width": 1280,
            "screen_height": 720,
            "language": "en-US",
            "timezone": "UTC",
        },
        expected_window=(1280, 720),
        expected_screen=(1280, 720),
        expected_locale="en-US",
        expected_timezone="UTC",
    )
    assert "window_inner_exceeds_outer" not in diag_ok["mismatch_fields"]
    assert diag_ok["fingerprint_status"] == "aligned"


@pytest.mark.anyio
async def test_kiosk_multi_tab_x11_window_activation_and_popup_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-tab switching in --kiosk mode must EWMH-activate each tab's owning X11 window,
    and human-triggered popups must sync active_tab_id + X11 window ownership."""
    cd = _import_driver(monkeypatch, tmp_path)
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True, "path": str(tmp_path)})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": {4242} if state["launched"] else set())
    monkeypatch.setattr(cd, "_sweep_session_browser_processes", AsyncMock(return_value=0))
    monkeypatch.setattr(cd, "_cleanup_orphan_temp_profiles", lambda: (0, 0))
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))

    state: dict[str, Any] = {
        "launched": False,
        "next_wid": 0x1001,
        "client_wids": [],
        "active_wid": None,
        "activate_calls": [],
        "snap_calls": 0,
        "miss_once_for": {0x1002},
    }

    class _WindowSpawningContext:
        def __init__(self) -> None:
            self.pages: list[_RichFakePage] = []
            self._listeners: dict[str, list[Any]] = {}

        def on(self, ev: str, cb: Any) -> None:
            self._listeners.setdefault(ev, []).append(cb)

        def remove_listener(self, ev: str, cb: Any) -> None:
            if ev in self._listeners and cb in self._listeners[ev]:
                self._listeners[ev].remove(cb)

        def _emit(self, ev: str, arg: Any) -> None:
            for cb in list(self._listeners.get(ev, [])):
                cb(arg)

        async def new_page(self) -> _RichFakePage:
            p = _RichFakePage(self, url="about:blank")
            self.pages.append(p)
            wid = state["next_wid"]
            state["next_wid"] += 1
            state["client_wids"].append(wid)
            # Simulate Fluxbox --kiosk bug: window 1 keeps focus even when window 2 spawns!
            if state["active_wid"] is None:
                state["active_wid"] = wid
            self._emit("page", p)
            return p

        async def clear_permissions(self) -> None:
            pass

        async def close(self) -> None:
            for p in list(self.pages):
                if not p.is_closed():
                    await p.close()
            state["client_wids"].clear()

    class _FakeBrowser:
        def __init__(self) -> None:
            self.ctx = _WindowSpawningContext()

        async def new_context(self, **kwargs: Any) -> _WindowSpawningContext:
            return self.ctx

        async def close(self) -> None:
            pass

    class _FakeCamou:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> _FakeBrowser:
            state["launched"] = True
            return _FakeBrowser()

        async def __aexit__(self, *args: Any) -> None:
            state["launched"] = False

    monkeypatch.setattr(cd, "AsyncCamoucat", _FakeCamou)

    def _fake_list_clients(display_str: str, *, pids: set[int] | None = None) -> list[int]:
        assert pids and 4242 in pids
        return list(state["client_wids"])

    def _fake_activate(display_str: str, wid: int) -> bool:
        state["activate_calls"].append(wid)
        if wid in state["miss_once_for"]:
            # Simulate slow Fluxbox map transition on first call -> triggers retry
            state["miss_once_for"].discard(wid)
            return True
        state["active_wid"] = wid
        return True

    def _fake_get_active(display_str: str) -> int | None:
        return state["active_wid"]

    def _fake_snap(display_str: str) -> int:
        state["snap_calls"] += 1
        return len(state["client_wids"])

    monkeypatch.setattr(cd, "_list_x11_client_windows", _fake_list_clients)
    monkeypatch.setattr(cd, "_activate_x11_window", _fake_activate)
    monkeypatch.setattr(cd, "_get_x11_active_window", _fake_get_active)
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", _fake_snap)

    disp = cd._SessionDisplay(105, 5905, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager(session_id="run_x11tabs::default", display=disp)

    await mgr.start_or_reset_session(task_id="run_x11tabs", chromeless=True)
    assert mgr._tab_x11_windows["t1"] == 0x1001
    assert state["active_wid"] == 0x1001

    # 1. new_tab(switch=True) spawns window 0x1002, retries EWMH activate, and brings 0x1002 to top
    await mgr.new_tab("https://tab2.example", switch=True)
    assert mgr._active_tab_id == "t2"
    assert mgr._tab_x11_windows["t2"] == 0x1002
    assert state["active_wid"] == 0x1002
    assert state["activate_calls"].count(0x1002) >= 2

    # 2. switch_tab("t1") and switch_tab("t2") flip X11 active window back and forth
    await mgr.switch_tab("t1")
    assert state["active_wid"] == 0x1001
    assert mgr._tabs["t1"].brought_to_front >= 1  # type: ignore[attr-defined]

    await mgr.switch_tab("t2")
    assert state["active_wid"] == 0x1002
    assert mgr._tabs["t2"].brought_to_front >= 1  # type: ignore[attr-defined]

    # 3. Background new_tab(switch=False) spawns 0x1003 but keeps t2 (0x1002) visually active
    await mgr.new_tab("https://tab3-bg.example", switch=False)
    assert mgr._active_tab_id == "t2"
    assert mgr._tab_x11_windows["t3"] == 0x1003
    assert state["active_wid"] == 0x1002

    # 4. Direct human target="_blank" popup inside t1's window (no new X11 window, locks unlocked)
    await mgr.switch_tab("t1")
    assert state["active_wid"] == 0x1001
    p1 = mgr._tabs["t1"]
    ctx = mgr._context
    assert ctx is not None
    human_popup = _RichFakePage(ctx, url="https://popup.example/human")  # type: ignore[arg-type]
    human_popup._opener = p1  # type: ignore[assignment]
    ctx.pages.append(human_popup)
    ctx._emit("page", human_popup)
    # Allow background _bind_popup_tab_window task to finish
    if mgr._bg_tab_tasks:
        await asyncio.gather(*list(mgr._bg_tab_tasks))
    assert mgr._active_tab_id == "t4"
    assert mgr._tab_x11_windows["t4"] == 0x1001
    assert state["active_wid"] == 0x1001

    # Switch away to t2 (0x1002), then back to t4 (same window 0x1001)
    await mgr.switch_tab("t2")
    assert state["active_wid"] == 0x1002
    await mgr.switch_tab("t4")
    assert state["active_wid"] == 0x1001
    assert human_popup.brought_to_front >= 1

    # 5. Closing t4 cleans its mapping and activates remaining active tab's X11 window
    state["client_wids"].remove(0x1003)
    await mgr.close_tab("t3")
    assert "t3" not in mgr._tab_x11_windows

    await mgr.switch_tab("t2")
    assert state["active_wid"] == 0x1002
    state["client_wids"].remove(0x1002)
    await mgr.close_tab("t2")
    assert "t2" not in mgr._tab_x11_windows
    assert mgr._active_tab_id == "t4"
    assert state["active_wid"] == 0x1001

    # 6. Self-closing active tab (e.g. window.close() or Ctrl+W in noVNC) raises surviving tab
    await human_popup.close()
    if mgr._bg_tab_tasks:
        await asyncio.gather(*list(mgr._bg_tab_tasks))
    assert mgr._active_tab_id == "t1"
    assert "t4" not in mgr._tab_x11_windows
    assert state["active_wid"] == 0x1001

    await mgr.close()
    assert mgr._tab_x11_windows == {}


@pytest.mark.anyio
async def test_x11_window_fallback_hint_resolution_on_unmapped_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a tab has no cached X11 window ID, _raise_tab_window resolves via hint & caches it."""
    cd = _import_driver(monkeypatch, tmp_path)
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))

    activated: list[int] = []
    hint_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(cd, "_list_x11_client_windows", lambda d, *, pids=None: [0x2001, 0x2002])
    monkeypatch.setattr(cd, "_get_x11_active_window", lambda d: activated[-1] if activated else 0x2001)
    monkeypatch.setattr(cd, "_activate_x11_window", lambda d, w: (activated.append(w), True)[1])

    def _fake_hint(
        display_str: str,
        *,
        title: str = "",
        pids: set[int] | None = None,
        prefer_demands_attention: bool = False,
        exclude_wids: set[int] | None = None,
    ) -> int | None:
        hint_calls.append(
            {
                "title": title,
                "prefer_demands_attention": prefer_demands_attention,
                "exclude_wids": set(exclude_wids or ()),
            }
        )
        return 0x2002

    monkeypatch.setattr(cd, "_find_x11_window_for_hint", _fake_hint)

    disp = cd._SessionDisplay(106, 5906, managed=False)
    mgr = cd.CamoucatManager(session_id="run_hint::default", display=disp)
    mgr._tracked_pids = {9001}
    p1 = _RichFakePage(url="https://one.example")
    p2 = _RichFakePage(url="https://two.example")
    p2._title = "Second Tab"
    mgr._tabs = {"t1": p1, "t2": p2}  # type: ignore[dict-item]
    mgr._tab_titles = {"t1": "First Tab", "t2": "Second Tab"}
    mgr._tab_x11_windows = {"t1": 0x2001}
    mgr._active_tab_id = "t1"
    mgr._page = p1  # type: ignore[assignment]

    await mgr._activate_tab("t2")
    assert mgr._tab_x11_windows["t2"] == 0x2002
    assert activated == [0x2002]
    assert len(hint_calls) == 1
    assert hint_calls[0]["prefer_demands_attention"] is True
    assert hint_calls[0]["exclude_wids"] == {0x2001}


@pytest.mark.anyio
async def test_x11_first_activation_order_and_lightweight_ui_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cached-window tab switch must EWMH-activate BEFORE bring_to_front() (avoiding Juggler 1s stall),
    and lightweight=True must bypass heavy ARIA/DOM snapshot probing while invalidating stale refs."""
    cd = _import_driver(monkeypatch, tmp_path)
    monkeypatch.setattr(cd.sys, "platform", "linux")
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))

    order_log: list[str] = []

    class _OrderedPage(_RichFakePage):
        async def bring_to_front(self) -> None:
            order_log.append(f"btf:{self.url}")
            await super().bring_to_front()

    monkeypatch.setattr(
        cd,
        "_activate_x11_window",
        lambda d, w: (order_log.append(f"x11:{hex(w)}"), True)[1],
    )
    monkeypatch.setattr(cd, "_get_x11_active_window", lambda d: int(order_log[-1].split(":", 1)[1], 16) if order_log and order_log[-1].startswith("x11:") else None)
    monkeypatch.setattr(cd, "_list_x11_client_windows", lambda d, *, pids=None: [0x3001, 0x3002])

    disp = cd._SessionDisplay(107, 5907, managed=False)
    mgr = cd.CamoucatManager(session_id="run_fast::default", display=disp)
    mgr._tracked_pids = {7777}
    p1 = _OrderedPage(url="https://one.example")
    p1._title = "One"
    p2 = _OrderedPage(url="https://two.example")
    p2._title = "Two"
    mgr._tabs = {"t1": p1, "t2": p2}  # type: ignore[dict-item]
    mgr._tab_titles = {"t1": "One", "t2": "Two"}
    mgr._tab_x11_windows = {"t1": 0x3001, "t2": 0x3002}
    mgr._active_tab_id = "t1"
    mgr._page = p1  # type: ignore[assignment]
    mgr._element_refs = {"e1": "#stale"}

    snap_spy = AsyncMock(side_effect=AssertionError("lightweight mode must NOT invoke _snapshot_unlocked"))
    monkeypatch.setattr(mgr, "_snapshot_unlocked", snap_spy)

    # 1. Lightweight switch_tab activates X11 window FIRST, then bring_to_front(), and skips snapshot
    res_sw = await mgr.switch_tab("t2", lightweight=True)
    assert order_log == ["x11:0x3002", "btf:https://two.example"]
    assert res_sw["ok"] is True
    assert res_sw["lightweight"] is True
    assert res_sw["active_tab_id"] == "t2"
    assert res_sw["url"] == "https://two.example"
    assert res_sw["title"] == "Two"
    assert len(res_sw["tabs"]) == 2
    assert mgr._element_refs == {}
    assert snap_spy.call_count == 0

    # 2. Lightweight goto/reload/back/forward skip snapshot and clear stale element refs
    mgr._element_refs = {"e1": "#stale2"}
    res_go = await mgr.goto("https://two.example/next", lightweight=True)
    assert res_go["lightweight"] is True
    assert res_go["url"] == "https://two.example/next"
    assert mgr._element_refs == {}

    mgr._element_refs = {"e1": "#stale3"}
    res_back = await mgr.go_back(lightweight=True)
    assert res_back["lightweight"] is True
    assert res_back["navigated"] is True
    assert res_back["url"] == "https://two.example"
    assert mgr._element_refs == {}

    mgr._element_refs = {"e1": "#stale4"}
    res_fwd = await mgr.go_forward(lightweight=True)
    assert res_fwd["lightweight"] is True
    assert res_fwd["navigated"] is True
    assert res_fwd["url"] == "https://two.example/next"
    assert mgr._element_refs == {}

    mgr._element_refs = {"e1": "#stale5"}
    res_rel = await mgr.reload(lightweight=True)
    assert res_rel["lightweight"] is True
    assert mgr._element_refs == {}
    assert snap_spy.call_count == 0

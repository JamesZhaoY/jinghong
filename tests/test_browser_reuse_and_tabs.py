"""Regression tests for single-browser instance reuse and multi-tab management."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator, make_browser_session_key
from host.state_db import HostStateStore
from host.tool_dag import resource_keys


def _import_camoucat_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Import sandbox.camoucat_driver cleanly even on host venvs without camoucat/playwright installed."""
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
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector
        self.first = self

    async def aria_snapshot(self, timeout: int = 5000) -> str:
        return f'- heading "{self._page._title}"'

    async def evaluate(self, script: str) -> None:
        return None

    async def scroll_into_view_if_needed(self, timeout: int = 10000) -> None:
        return None

    async def click(self, timeout: int = 15000) -> None:
        self._page.clicks.append(self._selector)
        if self._page._popup_url_on_click and self._page._ctx is not None:
            popup = await self._page._ctx.new_page()
            popup.url = self._page._popup_url_on_click
            popup._title = "Popup Page"
            self._page._ctx._emit("page", popup)
            self._page._popup_url_on_click = ""


class _FakePage:
    def __init__(self, ctx: _FakeContext, url: str = "about:blank", title: str = "") -> None:
        self._ctx = ctx
        self.url = url
        self._title = title
        self._closed = False
        self.brought_to_front = 0
        self.clicks: list[str] = []
        self._listeners: dict[str, list[Any]] = {}
        self._popup_url_on_click = ""

    def set_default_timeout(self, ms: int) -> None:
        pass

    def is_closed(self) -> bool:
        return self._closed

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 45000) -> Any:
        self.url = url
        self._title = f"Title:{url}"
        return types.SimpleNamespace(status=200)

    async def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def evaluate(self, script: str) -> dict[str, Any]:
        return {
            "interactive": [{"ref": "e1", "tag": "a", "selector": "#open-popup", "label": "Open"}],
            "iframes": [],
            "bodyPreview": f"Body of {self.url}",
        }

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self in self._ctx.pages:
                self._ctx.pages.remove(self)
            for cb in list(self._listeners.get("close") or []):
                cb(self)


class _FakeContext:
    def __init__(self) -> None:
        self.pages: list[_FakePage] = []
        self._listeners: dict[str, list[Any]] = {}
        self.closed = False

    def on(self, event: str, cb: Any) -> None:
        self._listeners.setdefault(event, []).append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        lst = self._listeners.get(event)
        if lst and cb in lst:
            lst.remove(cb)

    def _emit(self, event: str, payload: Any) -> None:
        for cb in list(self._listeners.get(event) or []):
            cb(payload)

    async def new_page(self) -> _FakePage:
        p = _FakePage(self)
        self.pages.append(p)
        return p

    async def close(self) -> None:
        self.closed = True
        for p in list(self.pages):
            await p.close()


class _FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[_FakeContext] = []
        self.closed = False

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        ctx = _FakeContext()
        self.contexts.append(ctx)
        return ctx

    async def close(self) -> None:
        self.closed = True


def _patch_camoucat_runtime(monkeypatch: pytest.MonkeyPatch, cd: Any) -> dict[str, Any]:
    state: dict[str, Any] = {"launches": 0, "browsers": []}

    class _FakeAsyncCamoucat:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self._browser: _FakeBrowser | None = None

        async def __aenter__(self) -> _FakeBrowser:
            state["launches"] += 1
            self._browser = _FakeBrowser()
            state["browsers"].append(self._browser)
            return self._browser

        async def __aexit__(self, *exc: Any) -> None:
            if self._browser is not None:
                await self._browser.close()

    monkeypatch.setattr(cd, "AsyncCamoucat", _FakeAsyncCamoucat)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    monkeypatch.setattr(cd, "_sweep_session_browser_processes", AsyncMock(return_value=0))
    monkeypatch.setattr(cd, "_cleanup_orphan_temp_profiles", lambda: (0, 0))
    monkeypatch.setattr(cd.asyncio, "sleep", AsyncMock(return_value=None))
    return state


def test_camoucat_manager_reuses_running_instance_by_default_and_resets_when_needed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    state = _patch_camoucat_runtime(monkeypatch, cd)

    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager(session_id="run_reuse1::default", display=disp)

    async def _run() -> None:
        geo_us = {"ip": "1.2.3.4", "timezone": "America/New_York", "locale": "en-US"}
        st1 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile=geo_us,
            task_id="run_reuse1",
        )
        assert st1["reused"] is False
        assert st1["active_tab_id"] == "t1"
        assert st1["tab_count"] == 1
        assert state["launches"] == 1

        # Navigate Page A
        await mgr.goto("https://site-a.example/form")

        # Calling start_or_reset_session again without reset=True reuses the SAME browser instance & keeps Page A!
        st2 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile=geo_us,
            task_id="run_reuse1",
        )
        assert st2["reused"] is True
        assert state["launches"] == 1
        assert st2["current_url"] == "https://site-a.example/form"
        assert st2["active_tab_id"] == "t1"
        assert len(st2["tabs"]) == 1

        # Rotating exit IP / region cleanly restarts to realign browser GeoIP fingerprint
        geo_jp = {"ip": "5.6.7.8", "timezone": "Asia/Tokyo", "locale": "ja-JP"}
        st3 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile=geo_jp,
            task_id="run_reuse1",
        )
        assert st3["reused"] is False
        assert state["launches"] == 2
        assert st3["current_url"] == "about:blank"

        # Explicit reset=True always recreates cleanly even with identical proxy/geo
        st4 = await mgr.start_or_reset_session(
            proxy_url="http://proxy-gateway:19001",
            geo_profile=geo_jp,
            task_id="run_reuse1",
            reset=True,
        )
        assert st4["reused"] is False
        assert state["launches"] == 3

        await mgr.close()

    asyncio.run(_run())


def test_camoucat_manager_multi_tab_a_to_b_popup_and_return_to_a(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    state = _patch_camoucat_runtime(monkeypatch, cd)

    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager(session_id="run_tabs1::default", display=disp)

    async def _run() -> None:
        # Listing tabs before launch does NOT spawn a browser
        empty = await mgr.list_tabs()
        assert empty["running"] is False
        assert empty["tab_count"] == 0
        assert state["launches"] == 0

        await mgr.start_or_reset_session(task_id="run_tabs1")
        assert state["launches"] == 1

        # Page A in t1
        snap_a = await mgr.goto("https://site-a.example/workspace")
        assert snap_a["active_tab_id"] == "t1"
        assert snap_a["tab_count"] == 1
        assert snap_a["url"] == "https://site-a.example/workspace"

        # Open Site B in a NEW TAB on the SAME browser instance!
        snap_b = await mgr.goto("https://site-b.example/fetch-token", new_tab=True)
        assert state["launches"] == 1
        assert snap_b["opened_tab_id"] == "t2"
        assert snap_b["active_tab_id"] == "t2"
        assert snap_b["tab_count"] == 2
        assert snap_b["url"] == "https://site-b.example/fetch-token"
        urls_by_id = {t["tab_id"]: t["url"] for t in snap_b["tabs"]}
        assert urls_by_id["t1"] == "https://site-a.example/workspace"
        assert urls_by_id["t2"] == "https://site-b.example/fetch-token"

        # Switch back to Page A via 1-based index "1"
        sw_a = await mgr.switch_tab("1")
        assert sw_a["active_tab_id"] == "t1"
        assert sw_a["url"] == "https://site-a.example/workspace"
        assert mgr._page.brought_to_front >= 1  # type: ignore[union-attr]

        # Clicking a link that opens a target="_blank" popup auto-registers t3
        mgr._page._popup_url_on_click = "https://oauth.example/popup"  # type: ignore[union-attr]
        click_res = await mgr.click("e1")
        assert click_res["new_tabs_opened"] == ["t3"]
        assert click_res["tab_count"] == 3

        # Switch to t2 and close it -> returns cleanly to remaining tab
        await mgr.switch_tab("t2")
        c2 = await mgr.close_tab()
        assert c2["closed"] is True
        assert c2["closed_tab_id"] == "t2"
        assert c2["tab_count"] == 2

        # Close t3 explicitly -> automatically focuses t1 (Page A)
        c3 = await mgr.close_tab("t3")
        assert c3["closed"] is True
        assert c3["closed_tab_id"] == "t3"
        assert c3["active_tab_id"] == "t1"
        assert c3["url"] == "https://site-a.example/workspace"
        assert c3["tab_count"] == 1

        # Refuses to close the last remaining tab (browser process stays alive!)
        c_last = await mgr.close_tab()
        assert c_last["closed"] is False
        assert c_last["tab_count"] == 1
        assert state["launches"] == 1

        # Invalid tab_id raises ValueError
        with pytest.raises(ValueError, match="未找到标签页"):
            await mgr.switch_tab("t99")

        await mgr.close()
        assert mgr.status()["running"] is False

    asyncio.run(_run())


def test_orchestrator_reuses_manual_slot_preserves_taint_and_serializes_tab_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = HostStateStore(data_dir=tmp_path)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=types.SimpleNamespace(),
        mail_gw=types.SimpleNamespace(),
        llm_gw=types.SimpleNamespace(),
        event_broadcaster=lambda _ev, _data: None,
    )
    run_id = "run_tab_orch"
    sid = make_browser_session_key(run_id, "default")
    run = ActiveRunState(run_id=run_id, title="tab reuse", provider_id="prov_1")
    orch.active_runs[run_id] = run

    # Tool DAG must serialize tab tools on the same browser_id
    for tool_name in ("browser_new_tab", "browser_list_tabs", "browser_switch_tab", "browser_close_tab"):
        assert resource_keys(tool_name, {"browser_id": "default"}) == ("browser:default",)
        assert resource_keys(tool_name, {"browser_id": "b2"}) == ("browser:b2",)

    # Simulate user clicking "开机" in StageDrawer -> /api/browser/start registers slot_info
    manual_slot = {
        "slot_id": 2,
        "proxy_url": "http://proxy-gateway:19002",
        "geo_profile": {"ip": "9.9.9.9", "timezone": "America/New_York", "locale": "en-US"},
    }
    orch.register_session_slot(sid, 2, run_id=run_id, slot_info=manual_slot)
    assert run.browser_slots[sid]["proxy_url"] == "http://proxy-gateway:19002"

    # Pretend Tab 1 already has sensitive CVV taint on bank.example/pay
    orch._browser_sensitive_taint[(run_id, "default")] = "https://bank.example/pay"
    orch._browser_cvv_scrubbers[(run_id, "default")] = [("vault_card1", "739")]

    alloc_mock = AsyncMock(side_effect=AssertionError("must NOT reallocate proxy slot when manual slot exists"))
    orch.docker_mgr.allocate_working_slot = alloc_mock

    rpc_calls: list[tuple[str, str, Any]] = []

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_calls.append((method, path, kwargs))
        if path == "browser/start":
            body = kwargs["json_body"]
            return {
                "session_id": sid,
                "running": True,
                "reused": not body.get("reset", False),
                "current_url": "https://bank.example/pay",
                "active_tab_id": "t1",
                "tab_count": 1,
                "tabs": [{"tab_id": "t1", "url": "https://bank.example/pay", "active": True}],
            }
        if path == "browser/tabs/new":
            return {
                "session_id": sid,
                "opened_tab_id": "t2",
                "active_tab_id": "t2",
                "url": "https://site-b.example/info",
                "text_preview": "Card cvv 739 leaked",
                "tab_count": 2,
            }
        if path == "browser/tabs":
            return {"session_id": sid, "running": True, "active_tab_id": "t2", "tab_count": 2, "tabs": []}
        if path == "browser/tabs/switch":
            return {"session_id": sid, "active_tab_id": "t1", "url": "https://bank.example/pay", "tab_count": 2}
        if path == "browser/tabs/close":
            return {"session_id": sid, "closed": True, "closed_tab_id": "t2", "active_tab_id": "t1", "url": "https://bank.example/pay", "tab_count": 1}
        if path == "browser/goto":
            return {"session_id": sid, "opened_tab_id": "t3", "active_tab_id": "t3", "url": "https://site-c.example", "tab_count": 2}
        if path == "browser/screenshot":
            if (run_id, "default") in orch._browser_sensitive_taint:
                raise AssertionError("screenshot must NOT run while browser is sensitive-tainted")
            return {"ok": True}
        return {"ok": True}

    orch.docker_mgr.sandbox_rpc = _fake_rpc

    async def _run() -> None:
        # 1. browser_open_session without reset reuses manual slot, passes reset=False, and PRESERVES taint!
        r_open = await orch._execute_tool(run, "browser_open_session", {})
        assert r_open["reused"] is True
        assert rpc_calls[-1][2]["json_body"]["proxy_url"] == "http://proxy-gateway:19002"
        assert rpc_calls[-1][2]["json_body"]["reset"] is False
        assert (run_id, "default") in orch._browser_sensitive_taint
        assert (run_id, "default") in orch._browser_cvv_scrubbers

        # 2. browser_new_tab keeps taint alive and scrubs CVV from output
        r_new = await orch._execute_tool(run, "browser_new_tab", {"url": "https://site-b.example/info"})
        assert r_new["opened_tab_id"] == "t2"
        assert "739" not in r_new["text_preview"]
        assert (run_id, "default") in orch._browser_sensitive_taint

        # 3. browser_goto(new_tab=True) passes new_tab=True and preserves taint
        r_goto = await orch._execute_tool(run, "browser_goto", {"url": "https://site-c.example", "new_tab": True})
        assert rpc_calls[-1][2]["json_body"]["new_tab"] is True
        assert r_goto["active_tab_id"] == "t3"
        assert (run_id, "default") in orch._browser_sensitive_taint

        # 4. browser_list_tabs / switch_tab / close_tab all work and preserve taint
        r_list = await orch._execute_tool(run, "browser_list_tabs", {})
        assert r_list["tab_count"] == 2
        r_sw = await orch._execute_tool(run, "browser_switch_tab", {"tab_id": "t1"})
        assert r_sw["active_tab_id"] == "t1"
        r_cl = await orch._execute_tool(run, "browser_close_tab", {"tab_id": "t2"})
        assert r_cl["closed"] is True
        assert (run_id, "default") in orch._browser_sensitive_taint

        # 5. Explicit browser_open_session(reset=True) resets browser (reused=False) and clears taint
        r_reset = await orch._execute_tool(run, "browser_open_session", {"reset": True})
        assert r_reset["reused"] is False
        assert (run_id, "default") not in orch._browser_sensitive_taint
        assert (run_id, "default") not in orch._browser_cvv_scrubbers

    asyncio.run(_run())


def test_per_tab_taint_isolation_and_slot_preservation(tmp_path: Path) -> None:
    """Interacting with / navigating / refreshing Tab 2 must NEVER clear Tab 1's sensitive taint or CVV scrubber."""
    store = HostStateStore(tmp_path)
    docker_mgr = types.SimpleNamespace(
        _reserved_slots=set(),
        allocate_working_slot=AsyncMock(),
        sandbox_rpc=AsyncMock(),
        gateway_request=AsyncMock(return_value={"closed_connections": 0}),
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=types.SimpleNamespace(),
        llm_gw=types.SimpleNamespace(),
        event_broadcaster=lambda *_args, **_kwargs: None,
    )
    run_id = "run_tabtaint"
    sid = make_browser_session_key(run_id, "default")
    run = ActiveRunState(run_id=run_id, title="tab taint", provider_id="p1")
    orch.active_runs[run_id] = run

    # Test reserved-slot invalidation & direct-mode reuse
    manual_slot = {
        "slot_id": 2,
        "proxy_url": "http://proxy-gateway:19002",
        "geo_profile": {"ip": "9.9.9.9"},
    }
    orch.register_session_slot(sid, 2, run_id=run_id, slot_info=manual_slot)
    docker_mgr._reserved_slots.add(2)
    new_slot = orch.get_slot_id_for_session(sid, run_id=run_id)
    assert new_slot != 2
    assert sid not in orch._session_slot_info
    assert sid not in run.browser_slots

    # Test direct-mode registration clears run.active_slot & preserves use_proxy=False on browser_open_session(reset=False),
    # and subsequent proxy_allocate_slot clears direct mode so browser_open_session uses the newly allocated proxy!
    run.active_slot = {"slot_id": 3, "proxy_url": "http://proxy-gateway:19003"}
    orch.register_direct_browser(sid, run_id=run_id, browser_id="default")
    assert sid in orch._direct_browser_sids
    assert run.active_slot == {}
    docker_mgr.allocate_working_slot = AsyncMock(
        return_value={"slot": {"slot_id": new_slot, "proxy_url": f"http://proxy-gateway:1900{new_slot}"}}
    )
    asyncio.run(orch._execute_tool(run, "proxy_allocate_slot", {"region": "jp"}))
    assert sid not in orch._direct_browser_sids
    assert run.browser_slots[sid]["slot_id"] == new_slot

    # Track live tab state across simulated multi-tab interactions
    tab_state = {
        "active": "t1",
        "tabs": {
            "t1": "https://bank.example/pay",
            "t2": "https://site-b.example/info",
        },
        "t1_shots": 0,
        "t2_shots": 0,
    }

    def _tabs_payload() -> list[dict[str, Any]]:
        return [
            {"tab_id": tid, "url": u, "active": tid == tab_state["active"]}
            for tid, u in tab_state["tabs"].items()
        ]

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/type":
            return {
                "session_id": sid,
                "url": tab_state["tabs"]["t1"],
                "active_tab_id": "t1",
                "tabs": _tabs_payload(),
                "text_preview": "CVV entered 739",
            }
        if path == "browser/tabs/switch":
            tab_state["active"] = kwargs["json_body"]["tab_id"]
            return {
                "session_id": sid,
                "url": tab_state["tabs"][tab_state["active"]],
                "active_tab_id": tab_state["active"],
                "tabs": _tabs_payload(),
                "text_preview": "Card cvv 739 on bank page" if tab_state["active"] == "t1" else "Site B info",
            }
        if path in ("browser/click", "browser/scroll", "browser/snapshot"):
            act = tab_state["active"]
            return {
                "session_id": sid,
                "url": tab_state["tabs"][act],
                "active_tab_id": act,
                "tabs": _tabs_payload(),
                "text_preview": "Card cvv 739" if act == "t1" else "Site B ok",
            }
        if path == "browser/goto":
            act = tab_state["active"]
            tab_state["tabs"][act] = kwargs["json_body"]["url"]
            return {
                "session_id": sid,
                "url": tab_state["tabs"][act],
                "active_tab_id": act,
                "tabs": _tabs_payload(),
            }
        if path == "browser/screenshot":
            act = tab_state["active"]
            if act == "t1":
                tab_state["t1_shots"] += 1
            else:
                tab_state["t2_shots"] += 1
            return {
                "session_id": sid,
                "url": tab_state["tabs"][act],
                "title": act,
                "active_tab_id": act,
                "image_b64": "",
            }
        if path == "health":
            act = tab_state["active"]
            return {
                "browser_sessions": {
                    sid: {
                        "running": True,
                        "current_url": tab_state["tabs"][act],
                        "active_tab_id": act,
                        "tabs": _tabs_payload(),
                    }
                }
            }
        return {"ok": True}

    orch.docker_mgr.sandbox_rpc = _fake_rpc

    async def _run() -> None:
        # 1. Seed per-tab taint + CVV directly as browser_type would on Tab t1
        key = (run_id, "default")
        orch._browser_tab_taint[key] = {"t1": "https://bank.example/pay"}
        orch._browser_tab_cvv_scrubbers[key] = {"t1": [("vault_card1", "739")]}
        orch._sync_browser_taint_mirrors(key)

        # 2. Switch to Tab t2, click, scroll, goto a DIFFERENT URL on t2, AND manual refresh!
        await orch._execute_tool(run, "browser_switch_tab", {"tab_id": "t2"})
        await orch._execute_tool(run, "browser_click", {"target": "#btn"})
        await orch._execute_tool(run, "browser_scroll", {"delta_y": 300})
        await orch._execute_tool(run, "browser_goto", {"url": "https://site-b.example/page2"})
        await orch.refresh_browser_preview(run_id, "default")

        # Tab t1 MUST STILL be tainted & CVV 739 MUST STILL be tracked!
        assert "t1" in orch._browser_tab_taint.get(key, {})
        assert key in orch._browser_sensitive_taint
        assert ("vault_card1", "739") in orch._get_all_cvv_scrubbers(key)

        # 3. Switch back to Tab t1 -> screenshot MUST be blocked (t1_shots == 0) & CVV scrubbed!
        sw_back = await orch._execute_tool(run, "browser_switch_tab", {"tab_id": "t1"})
        snap_t1 = await orch._execute_tool(run, "browser_snapshot", {})
        assert tab_state["t1_shots"] == 0, "tainted Tab t1 must NOT be screenshotted after Tab t2 activity"
        assert "739" not in sw_back["text_preview"]
        assert "739" not in snap_t1["text_preview"]

        # 4. Navigating Tab t1 itself away from bank.example/pay clears Tab t1's taint cleanly
        await orch._execute_tool(run, "browser_goto", {"url": "https://bank.example/receipt"})
        assert key not in orch._browser_sensitive_taint
        assert key not in orch._browser_cvv_scrubbers
        assert tab_state["t1_shots"] == 1

        # 5. If both specific-tab taint ("t1") AND fail-closed unknown taint ("") exist,
        # clearing "t1" must still block screenshot because "" remains fail-closed!
        orch._browser_tab_taint[key] = {"t1": "https://bank.example/login", "": ""}
        orch._sync_browser_taint_mirrors(key)
        shots_before = tab_state["t1_shots"]
        await orch._execute_tool(run, "browser_snapshot", {})
        assert tab_state["t1_shots"] == shots_before
        assert "" in orch._browser_tab_taint.get(key, {})

    asyncio.run(_run())


def test_camoucat_close_tab_failure_and_require_page_race(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify _require_page race cannot replace a proxied browser and failed close_tab never pops/duplicates."""
    cd = _import_camoucat_driver(monkeypatch, tmp_path)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda **_kw: set())
    monkeypatch.setattr(cd, "_sweep_session_browser_processes", AsyncMock(return_value=0))
    monkeypatch.setattr(cd, "_cleanup_orphan_temp_profiles", lambda: (0, 0))

    launches: list[dict[str, Any]] = []
    launch_gate = asyncio.Event()

    class _SlowFakeCamoucat:
        def __init__(self, **kwargs: Any) -> None:
            self._kwargs = kwargs
            launches.append(kwargs)
            self._browser = _FakeBrowser()

        async def __aenter__(self) -> Any:
            if self._kwargs.get("proxy"):
                await launch_gate.wait()
            return self._browser

        async def __aexit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr(cd, "AsyncCamoucat", _SlowFakeCamoucat)

    async def _run() -> None:
        disp = cd._SessionDisplay(99, 5900, managed=False)
        monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
        mgr = cd.CamoucatManager("run_race::default", display=disp)

        # Start a proxied browser in background, then race _require_page() while launch is in-flight
        t_start = asyncio.create_task(
            mgr.start_or_reset_session(
                proxy_url="http://proxy-gateway:19001",
                geo_profile={"ip": "1.2.3.4", "timezone": "UTC", "locale": "en-US"},
                reset=False,
            )
        )
        await asyncio.sleep(0.05)
        t_req = asyncio.create_task(mgr._require_page())
        await asyncio.sleep(0.05)
        launch_gate.set()
        await asyncio.gather(t_start, t_req)

        # Only ONE launch occurred and it kept the proxy!
        assert len(launches) == 1
        assert launches[0].get("proxy", {}).get("server") == "http://proxy-gateway:19001"

        # new_tab(switch=False) brings original active tab back to front
        p1 = mgr._tabs["t1"]
        before_front = p1.brought_to_front
        bg = await mgr.new_tab("https://bg.example", switch=False)
        assert bg["opened_tab_id"] == "t2"
        assert bg["active_tab_id"] == "t1"
        assert p1.brought_to_front == before_front + 1

        # Failing page.close() must return closed=False and keep t2 intact without duplicating tab IDs
        p2 = mgr._tabs["t2"]

        async def _fail_close() -> None:
            raise RuntimeError("page.close timed out")

        p2.close = _fail_close  # type: ignore[method-assign]
        res_fail = await mgr.close_tab("t2")
        assert res_fail["closed"] is False
        assert "error" in res_fail
        assert list(mgr._tabs.keys()) == ["t1", "t2"]

    asyncio.run(_run())

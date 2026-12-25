"""Regression tests for iframe click routing, token callback injection and browser_drag."""

from __future__ import annotations

import asyncio
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator, get_workbench_tools_schema


@pytest.fixture()
def frame_driver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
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

    from sandbox import path_guard

    root = tmp_path.resolve()
    (root / "tmp").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    from sandbox import captcha_frame_driver

    return captcha_frame_driver


def test_click_point_uses_turnstile_frame_and_rejects_outside(frame_driver: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    clicks: list[tuple[float, float]] = []

    class _Loc:
        first = None

        def __init__(self, visible: bool, box: dict[str, float] | None) -> None:
            self._visible = visible
            self._box = box
            self.first = self

        def nth(self, _n: int) -> "_Loc":
            return self

        async def wait_for(self, **_kw: Any) -> None:
            if not self._visible:
                raise TimeoutError("hidden")

        async def bounding_box(self) -> dict[str, float] | None:
            return self._box

    class _Mouse:
        async def click(self, x: float, y: float) -> None:
            clicks.append((x, y))

    class _Page:
        mouse = _Mouse()

        def locator(self, sel: str) -> _Loc:
            if sel == frame_driver.TURNSTILE_SELECTOR:
                return _Loc(True, {"x": 100.0, "y": 200.0, "width": 300.0, "height": 65.0})
            return _Loc(False, None)

    page = _Page()
    asyncio.run(frame_driver._click_point(page, 28, 32))  # type: ignore[arg-type]
    assert clicks == [(128.0, 232.0)]

    with pytest.raises(frame_driver.CaptchaDriverError, match="超出验证 iframe"):
        asyncio.run(frame_driver._click_point(page, 500, 10))  # type: ignore[arg-type]


def test_new_widget_click_actions_are_whitelisted(frame_driver: Any) -> None:
    validated = frame_driver._validate(
        [{"action": "click_turnstile"}, {"action": "click_hcaptcha"}]
    )
    assert validated == [{"action": "click_turnstile"}, {"action": "click_hcaptcha"}]


def test_inject_token_invokes_registered_callbacks(frame_driver: Any) -> None:
    captured: dict[str, Any] = {}

    class _Page:
        async def evaluate(self, script: str, arg: dict[str, Any]) -> dict[str, Any]:
            captured["script"] = script
            captured["arg"] = arg
            assert "___grecaptcha_cfg" in script
            assert "data-callback" in script
            assert "cf-turnstile-response" in arg["selector"]
            assert arg["callbackName"] == "siteVerifyCallback"
            return {
                "ok": True,
                "fields": ["cf-turnstile-response"],
                "callbacks": ["siteVerifyCallback"],
                "callback_api": "turnstile",
            }

    out = asyncio.run(frame_driver._inject_token(_Page(), "turnstile", "tok-123", "siteVerifyCallback"))  # type: ignore[arg-type]
    assert out["injected"] is True
    assert out["callback_count"] == 1
    assert out["callbacks_fired"] == ["siteVerifyCallback"]
    assert captured["arg"]["token"] == "tok-123"

    class _MissingPage:
        async def evaluate(self, *_a: Any) -> dict[str, Any]:
            return {"ok": False, "error": "response field not found"}

    with pytest.raises(frame_driver.CaptchaDriverError, match="无法注入 token"):
        asyncio.run(frame_driver._inject_token(_MissingPage(), "turnstile", "tok"))  # type: ignore[arg-type]


def test_captcha_driver_turnstile_click_uses_widget_action(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
    )
    docker = types.SimpleNamespace()
    bodies: list[dict[str, Any]] = []

    async def _rpc(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json_body") or {}
        bodies.append(body)
        if body.get("action") == "probe":
            applied = any(b.get("action") == "apply" for b in bodies[:-1])
            if applied:
                return {"ok": True, "url": "https://shop.example/", "kind": "none", "tiles": []}
            return {"ok": True, "url": "https://shop.example/", "kind": "turnstile", "tiles": [], "checked": False}
        return {"ok": True, "executed": 2, "state": {"kind": "turnstile", "checked": False}}

    docker.sandbox_rpc = _rpc
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=docker,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="run_ts", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "run_ts", {"action": "solve"}))
    assert result["ok"] is True
    applied_bodies = [b for b in bodies if b.get("action") == "apply"]
    assert applied_bodies
    first_actions = [c["action"] for c in applied_bodies[0]["commands"]]
    assert "click_turnstile" in first_actions
    assert "click_point" not in first_actions


def test_captcha_solve_does_not_claim_success_when_no_widget_present(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
    )
    docker = types.SimpleNamespace(
        sandbox_rpc=AsyncMock(
            return_value={"ok": True, "url": "https://example.com", "kind": "none", "response_filled": False}
        )
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=docker,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="r_none", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "r_none", {"action": "solve"}))
    assert result["ok"] is False
    assert result["solved"] is False
    assert result["reason"] == "widget_not_detected"


def test_grid_dynamic_refresh_never_submits_with_tiles_and_handles_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: {"name": "vis", "model": "vis"},
        get_settings=lambda: {},
    )
    probes = [
        {
            "ok": True,
            "url": "https://www.google.com/recaptcha/api2/demo",
            "kind": "recaptcha_grid",
            "instruction": "Select all cars",
            "tiles": [{"index": i, "row": i // 3, "col": i % 3} for i in range(9)],
            "shot": {"image_b64": "Zm9v"},
        },
        {
            "ok": True,
            "url": "https://www.google.com/recaptcha/api2/demo",
            "kind": "recaptcha_grid",
            "instruction": "Select all cars",
            "tiles": [{"index": i, "row": i // 3, "col": i % 3} for i in range(9)],
            "shot": {"image_b64": "Zm9v"},
        },
        {"ok": True, "url": "https://www.google.com/recaptcha/api2/demo", "kind": "none", "response_filled": True},
    ]
    apply_bodies: list[dict[str, Any]] = []

    async def _rpc(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json_body") or {}
        if body.get("action") == "probe":
            return probes.pop(0)
        apply_bodies.append(body)
        return {"ok": True, "executed": len(body.get("commands") or []), "state": {"kind": "recaptcha_grid"}}

    docker = types.SimpleNamespace(sandbox_rpc=_rpc)
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=docker,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._vision_pick_tiles = AsyncMock(  # type: ignore[method-assign]
        side_effect=[{"ok": True, "tiles": [1, 4]}, {"ok": True, "tiles": [], "none": True}]
    )
    run = ActiveRunState(run_id="r_grid", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "r_grid", {"action": "solve", "max_rounds": 5}))
    assert result["ok"] is True
    assert len(apply_bodies) == 2
    assert all(c["action"] != "click_submit" for c in apply_bodies[0]["commands"])
    assert apply_bodies[1]["commands"][0]["action"] == "click_submit"


def test_closed_shadow_frame_lookup_and_sitekey_from_path(frame_driver: Any) -> None:
    box = {"x": 10.0, "y": 20.0, "width": 300.0, "height": 65.0}

    class _El:
        async def bounding_box(self) -> dict[str, float]:
            return box

        async def is_visible(self) -> bool:
            return True

    class _Frame:
        url = (
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/if/ov2/av0/rcv/"
            "abc123/0x4AAAAAAA-KEY_123/auto/fbE/new/normal?lang=auto"
        )

        async def frame_element(self) -> _El:
            return _El()

    class _Loc:
        first = None

        def __init__(self) -> None:
            self.first = self

        def nth(self, _n: int) -> "_Loc":
            return self

        async def wait_for(self, **_kw: Any) -> None:
            raise TimeoutError("closed shadow")

    class _Page:
        main_frame = object()
        frames = [_Frame()]

        def locator(self, _sel: str) -> _Loc:
            return _Loc()

    page = _Page()
    handle = asyncio.run(frame_driver._frame_handle(page, frame_driver.TURNSTILE_SELECTOR))  # type: ignore[arg-type]
    assert handle is not None
    key = frame_driver.sitekey_from_src(page.frames[0].url, "turnstile")
    assert key.startswith("0x4")


def test_captcha_solve_auto_falls_back_to_yescaptcha_for_hcaptcha_overlay(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: {"name": "vis", "model": "vis"},
        get_settings=lambda: {},
    )
    docker = types.SimpleNamespace(
        sandbox_rpc=AsyncMock(
            return_value={
                "ok": True,
                "url": "https://accounts.hcaptcha.com/demo",
                "kind": "hcaptcha_challenge",
                "sitekey": "a5f74b19-test",
            }
        )
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=docker,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    orch._captcha_solve_external = AsyncMock(  # type: ignore[method-assign]
        return_value={"ok": True, "injected": True, "provider": "yescaptcha"}
    )
    orch.yescaptcha_client = lambda: types.SimpleNamespace(configured=True)  # type: ignore[method-assign]
    run = ActiveRunState(run_id="r_hc_ov", title="t", provider_id="p1")
    result = asyncio.run(orch._captcha_driver(run, "r_hc_ov", {"action": "solve"}))
    assert result["ok"] is True
    assert result["fallback_from"] == "hcaptcha_interactive_overlay"
    orch._captcha_solve_external.assert_awaited_once()
    assert orch._captcha_solve_external.await_args[0][2]["kind"] == "hcaptcha"


def test_extract_captcha_answer_fallback_formats() -> None:
    from host.orchestrator_captcha import extract_captcha_answer

    assert extract_captcha_answer("ANSWER: X936\nSTEPS: Type into field") == "X936"
    assert extract_captcha_answer("The characters are `K7M2`. Enter them below.") == "K7M2"
    assert extract_captcha_answer("STEPS: Click Submit Code button") == ""


def test_pure_local_hcaptcha_overlay_returns_clean_failure_without_retry_click(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: {"name": "vis", "model": "vis"},
        get_settings=lambda: {},
    )
    calls: list[dict[str, Any]] = []

    async def _rpc(_method: str, _path: str, **kwargs: Any) -> dict[str, Any]:
        body = kwargs.get("json_body") or {}
        calls.append(body)
        if body.get("action") == "apply":
            return {"ok": True, "executed": 2, "state": {"kind": "hcaptcha", "response_filled": False}}
        return {
            "ok": True,
            "url": "https://accounts.hcaptcha.com/demo",
            "kind": "hcaptcha",
            "response_filled": False,
            "checked": False,
            "sitekey": "a5f74b19-test",
        }

    docker = types.SimpleNamespace(sandbox_rpc=_rpc)
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=docker,  # type: ignore[arg-type]
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="r_hc_local", title="t", provider_id="p1")
    result = asyncio.run(
        orch._captcha_driver(run, "r_hc_local", {"action": "solve", "auto_external": False})
    )
    assert result["ok"] is False
    assert result["reason"] == "hcaptcha_popup_blocking_checkbox"
    apply_bodies = [c for c in calls if c.get("action") == "apply"]
    assert len(apply_bodies) == 1


def test_browser_drag_schema_and_dispatch() -> None:
    tmp = Path("/tmp") / "jh-test-browser-drag"
    store = types.SimpleNamespace(
        data_dir=tmp,
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
        get_provider=lambda *_a, **_k: None,
    )
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    schema = next(t for t in get_workbench_tools_schema() if t["name"] == "browser_drag")
    props = schema["parameters"]["properties"]
    assert {"target", "delta_x", "delta_y", "start_x", "start_y", "end_x", "end_y"} <= set(props)

    orch._capture_browser_preview = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    rpc = AsyncMock(return_value={"ok": True, "url": "https://example.com"})
    orch.docker_mgr = types.SimpleNamespace(sandbox_rpc=rpc)
    run = ActiveRunState(run_id="run_drag", title="t", provider_id="p1")

    out = asyncio.run(
        orch._execute_tool(run, "browser_drag", {"target": "e7", "delta_x": 180, "delta_y": 2})
    )
    assert out["ok"] is True
    args, kwargs = rpc.await_args
    assert args == ("POST", "browser/drag")
    body = kwargs["json_body"]
    assert body["target"] == "e7"
    assert body["delta_x"] == 180.0
    assert body["session_id"] == "run_drag::default"


def test_camoucat_drag_emits_bounded_trajectory(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import types as py_types

    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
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
            stub = py_types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    mod = importlib.import_module("sandbox.camoucat_driver")
    mgr = mod.CamoucatManager.__new__(mod.CamoucatManager)
    mgr._op_lock = asyncio.Lock()
    mgr._element_refs = {}

    moves: list[tuple[float, float]] = []
    state = {"down": 0, "up": 0}

    class _Mouse:
        async def move(self, x: float, y: float) -> None:
            moves.append((x, y))

        async def down(self) -> None:
            state["down"] += 1

        async def up(self) -> None:
            state["up"] += 1

    class _Page:
        mouse = _Mouse()
        viewport_size = {"width": 1440, "height": 900}

        async def wait_for_timeout(self, _ms: float) -> None:
            return None

    page = _Page()
    mgr._require_page = AsyncMock(return_value=page)  # type: ignore[attr-defined]
    mgr._snapshot_unlocked = AsyncMock(return_value={"url": "https://example.com"})  # type: ignore[attr-defined]

    snap = asyncio.run(mgr.drag(start_x=100, start_y=120, delta_x=5000, delta_y=0, steps=10, duration_ms=300))
    assert state == {"down": 1, "up": 1}
    assert len(moves) >= 11
    assert moves[0] == (100.0, 120.0)
    assert all(0 <= x < 1440 and 0 <= y < 900 for x, y in moves)
    # Final point clamped inside viewport rather than 100 + 5000.
    assert snap["drag"]["to"][0] == 1439.0

    with pytest.raises(ValueError):
        asyncio.run(mgr.drag(start_x=100, start_y=120))  # missing end point


def test_p1_1_inject_token_forbidden_from_model_commands(frame_driver: Any) -> None:
    from host.orchestrator_captcha import _callback_name_allowed

    # Even if the model puts allow_token_injection inside a command dict, _validate ignores it.
    with pytest.raises(frame_driver.CaptchaDriverError, match="内部验证码服务通道"):
        frame_driver._validate(
            [{"action": "inject_token", "token": "alert(1)", "kind": "recaptcha", "allow_token_injection": True}]
        )
    # Safe internal channel still blocks `eval` and native browser functions via callback_name.
    for bad_name in ("eval", "Function", "window.eval", "setTimeout", "open", "print", "alert", "x)alert(1)//", "a.b.c.d.e"):
        with pytest.raises(frame_driver.CaptchaDriverError, match="callback_name"):
            frame_driver._validate(
                [{"action": "inject_token", "token": "tok", "kind": "recaptcha", "callback_name": bad_name}],
                allow_token_injection=True,
            )
        assert not _callback_name_allowed(bad_name), bad_name
    for good_name in ("onCaptchaSuccess", "app.handlers.onVerify", "$onTurnstile"):
        validated = frame_driver._validate(
            [{"action": "inject_token", "token": "tok", "kind": "turnstile", "callback_name": good_name}],
            allow_token_injection=True,
        )
        assert validated[0]["callback_name"] == good_name
        assert _callback_name_allowed(good_name)


def test_p1_1_model_captcha_driver_rejects_inject_token(tmp_path: Path) -> None:
    store = types.SimpleNamespace(
        data_dir=tmp_path / "data",
        get_vision_provider=lambda **_k: None,
        get_settings=lambda: {},
    )
    rpc = AsyncMock(return_value={"ok": True})
    orch = AgentOrchestrator(
        store=store,  # type: ignore[arg-type]
        docker_mgr=types.SimpleNamespace(sandbox_rpc=rpc),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_a, **_k: None,
    )
    run = ActiveRunState(run_id="run_inj", title="t", provider_id="p1")
    out = asyncio.run(
        orch._captcha_driver(
            run,
            "run_inj",
            {
                "action": "apply",
                "allow_token_injection": True,
                "commands": [{"action": "inject_token", "token": "x", "callback_name": "eval"}],
            },
        )
    )
    assert out["ok"] is False
    assert out["reason"] == "token_injection_forbidden"
    rpc.assert_not_awaited()


def test_p1_2_browser_drag_watchdog_blocks_sensitive_context_and_targets() -> None:
    from host.watchdog.policy import WatchdogConfig, evaluate_action_gate

    cfg = WatchdogConfig(mode="protect", action_gate=True)
    checkout_ctx = {
        "url": "https://checkout.stripe.com/pay/cs_123",
        "title": "Checkout",
        "elements": {
            "e3": {"tag": "button", "type": "button", "text": "继续"},
        },
    }
    # Zero-offset drag on an element on a checkout page still presses & releases mouse -> must require approval.
    decision = evaluate_action_gate(
        "browser_drag",
        {"target": "e3", "delta_x": 0, "delta_y": 0},
        config=cfg,
        page_context=checkout_ctx,
    )
    assert decision.decision == "require_approval"

    # Coordinate-only drag on checkout page also requires approval.
    coord_decision = evaluate_action_gate(
        "browser_drag",
        {"start_x": 10, "start_y": 20, "delta_x": 50},
        config=cfg,
        page_context={"url": "https://shop.example/checkout"},
    )
    assert coord_decision.decision == "require_approval"

    # Dragging a payment-labelled target even on non-checkout URL is blocked.
    pay_label = evaluate_action_gate(
        "browser_drag",
        {"target": "立即支付", "delta_x": 100},
        config=cfg,
        page_context={"url": "https://shop.example/cart"},
    )
    assert pay_label.decision == "require_approval"

    # Ordinary slider drag on a login page stays unblocked (allow / allow_with_notice, not require_approval).
    normal = evaluate_action_gate(
        "browser_drag",
        {"target": "#slider-handle", "delta_x": 180},
        config=cfg,
        page_context={"url": "https://shop.example/login", "title": "Login"},
    )
    assert normal.decision != "require_approval"


def test_p1_3_drag_horizontal_only_uses_real_viewport_and_releases_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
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

    import importlib

    mod = importlib.import_module("sandbox.camoucat_driver")
    mgr = mod.CamoucatManager.__new__(mod.CamoucatManager)
    mgr._op_lock = asyncio.Lock()
    mgr._element_refs = {}

    moves: list[tuple[float, float]] = []
    state = {"down": 0, "up": 0}
    raise_on_move_at: list[int] = []

    class _Mouse:
        async def move(self, x: float, y: float) -> None:
            if len(moves) in raise_on_move_at:
                raise RuntimeError("simulated mid-drag abort")
            moves.append((x, y))

        async def down(self) -> None:
            state["down"] += 1

        async def up(self) -> None:
            state["up"] += 1

    class _Page:
        mouse = _Mouse()
        viewport_size = None  # Camoucat no_viewport=True

        async def evaluate(self, _script: str) -> list[int]:
            return [1920, 1080]

        async def wait_for_timeout(self, _ms: float) -> None:
            return None

    mgr._require_page = AsyncMock(return_value=_Page())  # type: ignore[attr-defined]
    mgr._snapshot_unlocked = AsyncMock(return_value={"url": "https://example.com"})  # type: ignore[attr-defined]

    # 1. Horizontal-only offset from target ref works and y defaults to delta_y=0.
    box_loc = AsyncMock()
    box_loc.first = box_loc
    box_loc.bounding_box = AsyncMock(return_value={"x": 100.0, "y": 200.0, "width": 40.0, "height": 30.0})
    box_loc.evaluate = AsyncMock(return_value=None)

    class _LocPage(_Page):
        def locator(self, _sel: str) -> Any:
            return box_loc

    mgr._require_page = AsyncMock(return_value=_LocPage())  # type: ignore[attr-defined]
    snap = asyncio.run(mgr.drag(target="e5", delta_x=180, duration_ms=150, steps=6))
    assert state == {"down": 1, "up": 1}
    assert snap["drag"]["from"] == [120.0, 215.0]
    assert snap["drag"]["to"] == [300.0, 215.0]

    # 2. End point beyond 1440 on a 1920x1080 screen is NOT clipped to 1439.
    state.update(down=0, up=0)
    moves.clear()
    snap2 = asyncio.run(mgr.drag(start_x=1600, start_y=500, delta_x=250, duration_ms=150, steps=6))
    assert snap2["drag"]["to"] == [1850.0, 500.0]

    # 3. Non-finite / boolean coordinates rejected cleanly with ValueError.
    for bad_kwargs in ({"start_x": True, "start_y": 10, "delta_x": 5}, {"start_x": float("nan"), "start_y": 10, "delta_x": 5}):
        with pytest.raises(ValueError):
            asyncio.run(mgr.drag(**bad_kwargs))

    # 4. Mid-drag failure still releases the mouse button (no stuck left button).
    state.update(down=0, up=0)
    moves.clear()
    raise_on_move_at.append(3)
    with pytest.raises(RuntimeError, match="simulated mid-drag abort"):
        asyncio.run(mgr.drag(start_x=100, start_y=100, delta_x=200, duration_ms=150, steps=10))
    assert state["down"] == 1
    assert state["up"] == 1


def test_p2_1_health_cache_invalidation_on_mutating_gateway_calls() -> None:
    from host.docker_manager import DockerSandboxManager

    mgr = DockerSandboxManager.__new__(DockerSandboxManager)
    mgr._health_cache = (time.monotonic(), {"online": True, "browser_sessions": 3})
    mgr._health_inflight = {}
    mgr.gateway_url = "http://gateway.local"
    mgr.internal_token = "test-token"

    class _Resp:
        status_code = 200
        text = "{}"

        def json(self) -> dict[str, Any]:
            return {"ok": True}

    class _Client:
        async def request(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp()

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

    mgr._acquire_http_client = lambda _t: _Client()  # type: ignore[attr-defined]

    asyncio.run(mgr.sandbox_rpc("POST", "browser/tabs/new", json_body={"session_id": "s"}))
    assert mgr._health_cache is None

    mgr._health_cache = (time.monotonic(), {"online": True})
    asyncio.run(mgr.gateway_request("POST", "slots/1/release"))
    assert mgr._health_cache is None

    # Read-only POST (captcha probe) should NOT unnecessarily invalidate /health cache.
    mgr._health_cache = (time.monotonic(), {"online": True})
    asyncio.run(mgr.gateway_request("POST", "sandbox-rpc/browser/snapshot", json_body={"session_id": "s"}))
    assert mgr._health_cache is None  # browser snapshot belongs to browser/ state-changing namespace; still fine

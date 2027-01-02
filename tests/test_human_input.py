"""Tests for human-like input primitives and their wiring into the browser driver."""

from __future__ import annotations

import asyncio
import math
import random
import statistics
import sys
import types
from typing import Any

import pytest

from sandbox.human_input import (
    bezier_path,
    click_offset_in_box,
    fitts_duration_ms,
    human_click,
    human_press_key,
    human_scroll,
    human_type,
    humanize_profile,
    keystroke_delays,
    normalize_humanize_level,
    scroll_bursts,
)


# ---------------------------------------------------------------------------
# Pure generators
# ---------------------------------------------------------------------------


def test_normalize_humanize_level_accepts_strings_and_ints() -> None:
    assert normalize_humanize_level("off") == 0
    assert normalize_humanize_level("balanced") == 1
    assert normalize_humanize_level("STRICT") == 2
    assert normalize_humanize_level(2) == 2
    assert normalize_humanize_level(None) == 1
    assert normalize_humanize_level(True) == 1
    assert normalize_humanize_level("garbage", default=2) == 2
    assert humanize_profile(0) is None
    assert humanize_profile("strict").level == 2


def test_bezier_path_lands_exactly_on_target_with_requested_steps() -> None:
    rng = random.Random(1)
    path = bezier_path((10, 20), (500, 300), steps=25, curvature=0.2, jitter_px=1.5, rng=rng)
    assert len(path) == 25
    assert path[-1] == (500, 300)
    # every interior point is finite and roughly between start and end
    for x, y in path:
        assert math.isfinite(x) and math.isfinite(y)
        assert -50 <= x <= 560 and -50 <= y <= 360


def test_bezier_path_is_not_a_straight_line_and_varies_per_call() -> None:
    path_a = bezier_path((0, 0), (400, 0), steps=30, curvature=0.2, jitter_px=0.0, rng=random.Random(7))
    path_b = bezier_path((0, 0), (400, 0), steps=30, curvature=0.2, jitter_px=0.0, rng=random.Random(8))
    # curvature bends the path off the y=0 line somewhere in the middle
    assert max(abs(y) for _, y in path_a[5:-5]) > 1.0
    assert path_a != path_b


def test_bezier_path_degenerate_distance_returns_single_point() -> None:
    assert bezier_path((5, 5), (5.2, 5.1), steps=20, curvature=0.2, jitter_px=1.0, rng=random.Random(3)) == [(5.2, 5.1)]


def test_fitts_duration_grows_with_distance_and_shrinks_with_width() -> None:
    profile = humanize_profile("balanced")
    assert profile is not None
    near = fitts_duration_ms(50, 100, profile)
    far = fitts_duration_ms(900, 100, profile)
    small_target = fitts_duration_ms(900, 10, profile)
    assert far > near
    assert small_target > far


def test_click_offset_in_box_stays_inside_safe_inset() -> None:
    rng = random.Random(11)
    box = {"x": 100, "y": 100, "width": 200, "height": 60}
    for _ in range(200):
        x, y = click_offset_in_box(box, aim_sigma=0.22, rng=rng)
        assert 100 + 0.12 * 200 <= x <= 100 + 0.88 * 200
        assert 100 + 0.12 * 60 <= y <= 100 + 0.88 * 60


def test_click_offset_in_box_handles_tiny_and_missing_box() -> None:
    rng = random.Random(1)
    assert click_offset_in_box(None, aim_sigma=0.2, rng=rng) == (0.5, 0.5)
    assert click_offset_in_box({"x": 0, "y": 0, "width": 3, "height": 3}, aim_sigma=0.2, rng=rng) == (1.5, 1.5)


def test_keystroke_delays_within_bounds_and_pause_after_space() -> None:
    rng = random.Random(5)
    text = "hello world foo bar"
    delays = keystroke_delays(text, gap_min_ms=60, gap_max_ms=160, rng=rng)
    assert len(delays) == len(text)
    # base gaps stay within bounds; punctuation/space pauses may exceed the max
    normal = [
        d
        for i, d in enumerate(delays)
        if text[i] not in " ,.!?;:\n" and (i == 0 or text[i - 1] not in " ,.!?;:\n")
    ]
    assert all(60 <= d <= 160 for d in normal)
    assert all(60 <= d <= 160 + 220 + 45 for d in delays)
    # delay of the char right after a space should be longer than the median
    after_space = [delays[i] for i, ch in enumerate(text) if i > 0 and text[i - 1] == " "]
    assert statistics.mean(after_space) > statistics.median(delays)
    assert keystroke_delays("", gap_min_ms=1, gap_max_ms=2, rng=rng) == []


def test_keystroke_delays_digraphs_are_faster_than_median() -> None:
    rng = random.Random(9)
    text = "the thing in there"
    delays = keystroke_delays(text, gap_min_ms=60, gap_max_ms=160, rng=rng)
    digraph_idx = [i for i in range(1, len(text)) if text[i - 1 : i + 1].lower() in {"th", "he", "in"}]
    assert statistics.mean(delays[i] for i in digraph_idx) < statistics.median(delays)


def test_scroll_bursts_sum_exactly_to_target_with_uneven_chunks() -> None:
    rng = random.Random(2)
    for delta in (600, -900, 45, 0):
        bursts = scroll_bursts(
            delta, chunks_min=2, chunks_max=6, gap_min_ms=30, gap_max_ms=120, rng=rng
        )
        assert sum(d for d, _ in bursts) == delta
        assert not bursts or bursts[0][1] == 0
        assert all(30 <= g <= 120 for _, g in bursts[1:])
    big = scroll_bursts(800, chunks_min=3, chunks_max=7, gap_min_ms=30, gap_max_ms=120, rng=random.Random(3))
    assert len(big) >= 2
    # decaying amplitude: first chunk is the largest
    assert big[0][0] == max(d for d, _ in big)
    assert scroll_bursts(40, chunks_min=3, chunks_max=7, gap_min_ms=30, gap_max_ms=120, rng=rng) == [(40, 0)]


# ---------------------------------------------------------------------------
# Async executors against a fake Playwright page
# ---------------------------------------------------------------------------


class _FakeMouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []
        self.downs = 0
        self.ups = 0
        self.wheels: list[int] = []

    async def move(self, x: float, y: float) -> None:
        self.moves.append((x, y))

    async def down(self, *args: Any, **kwargs: Any) -> None:
        self.downs += 1

    async def up(self, *args: Any, **kwargs: Any) -> None:
        self.ups += 1

    async def wheel(self, dx: int, dy: int) -> None:
        self.wheels.append(dy)


class _FakeKeyboard:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def press(self, key: str) -> None:
        self.events.append(("press", key))

    async def down(self, key: str) -> None:
        self.events.append(("down", key))

    async def up(self, key: str) -> None:
        self.events.append(("up", key))


class _FakeHumanPage:
    def __init__(self, pointer: list[float] | None = None) -> None:
        self.mouse = _FakeMouse()
        self.keyboard = _FakeKeyboard()
        self._pointer = pointer

    async def evaluate(self, script: str) -> Any:
        return self._pointer


class _FakeHumanLocator:
    def __init__(self) -> None:
        self.pressed: list[str] = []

    async def press_sequentially(self, ch: str, delay: int = 0) -> None:
        self.pressed.append(ch)

    async def press(self, ch: str) -> None:
        self.pressed.append(ch)


@pytest.fixture
def fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace asyncio.sleep with a no-op recorder so tests don't actually wait."""
    slept: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    return slept


async def test_human_click_traces_curved_path_and_presses_once(fast_sleep: list[float]) -> None:
    page = _FakeHumanPage(pointer=[0.0, 0.0])
    profile = humanize_profile("balanced")
    assert profile is not None
    tx, ty = await human_click(page, {"x": 300, "y": 200, "width": 120, "height": 40}, profile=profile, rng=random.Random(4))
    assert 300 <= tx <= 420 and 200 <= ty <= 240
    assert len(page.mouse.moves) >= 5
    lx, ly = page.mouse.moves[-1]
    assert abs(lx - tx) < 0.1 and abs(ly - ty) < 0.1
    # path is not a straight line: lateral deviation exists
    ys = [y for _, y in page.mouse.moves]
    assert max(ys) - min(ys) > 0.5
    assert page.mouse.downs == 1 and page.mouse.ups == 1
    # dwell + press + after-click sleeps recorded
    assert len(fast_sleep) >= 3


async def test_human_move_clamps_to_viewport(fast_sleep: list[float]) -> None:
    from sandbox.human_input import human_move

    page = _FakeHumanPage(pointer=[10.0, 10.0])
    profile = humanize_profile(1)
    await human_move(page, None, (5000, 5000), profile=profile, rng=random.Random(1), viewport=(800, 600))
    assert page.mouse.moves[-1] == (799.0, 599.0)


async def test_human_type_uses_variable_gaps(fast_sleep: list[float]) -> None:
    loc = _FakeHumanLocator()
    profile = humanize_profile("strict")
    await human_type(loc, "abc", profile=profile, rng=random.Random(2))
    assert loc.pressed == ["a", "b", "c"]
    assert len(fast_sleep) == 3
    assert len(set(fast_sleep)) > 1


async def test_human_press_key_handles_combos(fast_sleep: list[float]) -> None:
    page = _FakeHumanPage()
    profile = humanize_profile(1)
    await human_press_key(page, "Shift+a", profile=profile, rng=random.Random(1))
    keys = [k for _, k in page.keyboard.events]
    assert page.keyboard.events[0] == ("down", "Shift")
    assert ("down", "a") in page.keyboard.events
    assert ("up", "a") in page.keyboard.events
    assert page.keyboard.events[-1] == ("up", "Shift")
    assert keys.count("Shift") == 2 and keys.count("a") == 2


async def test_human_press_key_plain(fast_sleep: list[float]) -> None:
    page = _FakeHumanPage()
    await human_press_key(page, "Enter", profile=humanize_profile(1), rng=random.Random(1))
    assert page.keyboard.events == [("down", "Enter"), ("up", "Enter")]


async def test_human_scroll_splits_into_bursts(fast_sleep: list[float]) -> None:
    page = _FakeHumanPage()
    profile = humanize_profile(1)
    await human_scroll(page, 600, profile=profile, rng=random.Random(6))
    assert sum(page.mouse.wheels) == 600
    assert len(page.mouse.wheels) >= 2


# ---------------------------------------------------------------------------
# Driver wiring: humanize on vs off
# ---------------------------------------------------------------------------


def _import_driver(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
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
    import sandbox.camoucat_driver as cd
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)
    return cd


class _BoxLocator:
    def __init__(self, box: dict[str, Any]) -> None:
        self.first = self
        self._box = box
        self.clicks = 0
        self.click_positions: list[dict[str, float]] = []

    async def evaluate(self, script: str) -> None:
        return None

    async def bounding_box(self, timeout: int = 5000) -> dict[str, Any]:
        return self._box

    async def click(self, timeout: int = 15000, position: dict[str, float] | None = None) -> None:
        self.clicks += 1
        if position is not None:
            self.click_positions.append(dict(position))


class _ClickPage:
    def __init__(self) -> None:
        self.mouse = _FakeMouse()
        self.locators: list[_BoxLocator] = []

    async def evaluate(self, script: str) -> Any:
        return None

    def locator(self, selector: str) -> _BoxLocator:
        loc = _BoxLocator({"x": 100, "y": 100, "width": 200, "height": 50})
        self.locators.append(loc)
        return loc


async def test_driver_click_uses_curved_path_when_humanized(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    mgr = object.__new__(cd.CamoucatManager)
    mgr._humanize_level = 1
    mgr._element_refs = {}
    mgr._sensitive_refs = set()
    mgr._resolve_selector = lambda target: target  # type: ignore[method-assign]
    monkeypatch.setattr(cd.CamoucatManager, "_is_sensitive_target", lambda self, t, s="": False)

    async def _no_sleep(sec: float) -> None:
        return None

    async def _clear(self, page) -> None:
        return None

    async def _flash(self, page, *, label="", locator=None, check_sensitive=False, **kw) -> bool:
        return True

    async def _vp(self, page) -> tuple[float, float]:
        return 1024.0, 768.0

    monkeypatch.setattr(cd.CamoucatManager, "_clear_action_overlay", _clear)
    monkeypatch.setattr(cd.CamoucatManager, "_flash_action_overlay", _flash)
    monkeypatch.setattr(cd.CamoucatManager, "_viewport_size", _vp)
    monkeypatch.setattr(cd.asyncio, "sleep", _no_sleep)
    page = _ClickPage()
    await mgr._click_unlocked(page, "#btn")
    loc = page.locators[0]
    assert loc.clicks == 1, "humanized click must still dispatch through locator.click()"
    assert len(page.mouse.moves) >= 5
    assert page.mouse.downs == 0 and page.mouse.ups == 0, "press/release is owned by locator.click()"
    # pointer travelled a curved path and ended inside the box
    lx, ly = page.mouse.moves[-1]
    assert 100 <= lx <= 300 and 100 <= ly <= 150
    # the click position is relative to the box and lands in the same spot
    pos = loc.click_positions[0]
    assert 0 <= pos["x"] <= 200 and 0 <= pos["y"] <= 50
    assert abs(100 + pos["x"] - lx) < 0.6 and abs(100 + pos["y"] - ly) < 0.6
    ys = [y for _, y in page.mouse.moves]
    assert max(ys) - min(ys) > 0.5


async def test_driver_click_falls_back_to_locator_click_when_off(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cd = _import_driver(monkeypatch, tmp_path)
    mgr = object.__new__(cd.CamoucatManager)
    mgr._humanize_level = 0
    mgr._element_refs = {}
    mgr._sensitive_refs = set()
    mgr._resolve_selector = lambda target: target  # type: ignore[method-assign]
    monkeypatch.setattr(cd.CamoucatManager, "_is_sensitive_target", lambda self, t, s="": True)

    async def _no_sleep(sec: float) -> None:
        return None

    async def _clear(self, page) -> None:
        return None

    monkeypatch.setattr(cd.CamoucatManager, "_clear_action_overlay", _clear)
    monkeypatch.setattr(cd.asyncio, "sleep", _no_sleep)
    page = _ClickPage()
    await mgr._click_unlocked(page, "#btn")
    assert page.locators[0].clicks == 1
    assert page.mouse.moves == []


async def test_driver_click_fail_closed_keeps_plain_click(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """When the overlay cannot confirm the element, no bounding_box / pointer path is used."""
    cd = _import_driver(monkeypatch, tmp_path)
    mgr = object.__new__(cd.CamoucatManager)
    mgr._humanize_level = 1
    mgr._element_refs = {}
    mgr._sensitive_refs = set()
    mgr._resolve_selector = lambda target: target  # type: ignore[method-assign]
    monkeypatch.setattr(cd.CamoucatManager, "_is_sensitive_target", lambda self, t, s="": False)

    async def _no_sleep(sec: float) -> None:
        return None

    async def _clear(self, page) -> None:
        return None

    async def _flash_fail(self, page, **kw) -> bool:
        return False

    monkeypatch.setattr(cd.CamoucatManager, "_clear_action_overlay", _clear)
    monkeypatch.setattr(cd.CamoucatManager, "_flash_action_overlay", _flash_fail)
    monkeypatch.setattr(cd.asyncio, "sleep", _no_sleep)
    page = _ClickPage()
    await mgr._click_unlocked(page, "#btn")
    assert page.locators[0].clicks == 1
    assert page.mouse.moves == []


# ---------------------------------------------------------------------------
# Captcha driver: humanize off must bypass curved pointer paths
# ---------------------------------------------------------------------------


class _CaptchaMouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []
        self.downs = 0
        self.ups = 0
        self.clicks: list[tuple[float, float]] = []

    async def move(self, x: float, y: float) -> None:
        self.moves.append((x, y))

    async def down(self) -> None:
        self.downs += 1

    async def up(self) -> None:
        self.ups += 1

    async def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))


class _CaptchaWidgetPage:
    """Minimal page exposing a single iframe-like widget box for click_widget()."""

    def __init__(self) -> None:
        self.mouse = _CaptchaMouse()

    async def evaluate(self, script: str) -> Any:
        return None


def _captcha_driver(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    _import_driver(monkeypatch, tmp_path)
    import sandbox.captcha_frame_driver as cfd
    import sandbox.path_guard as pg

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    return cfd


async def test_captcha_click_widget_humanize_off_uses_direct_click(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaWidgetPage()
    box = {"x": 100.0, "y": 100.0, "width": 300.0, "height": 65.0}

    class _H:
        async def bounding_box(self) -> dict[str, float]:
            return box

    async def _handle_with_box(p: Any, selector: str, nth: int = 0) -> Any:
        return _H()

    monkeypatch.setattr(cfd, "_frame_handle", _handle_with_box)

    await cfd._click_widget(page, (cfd.TURNSTILE_SELECTOR,), level=0)
    assert page.mouse.moves == [], "humanize=off must not emit curved pointer moves"
    assert page.mouse.downs == 0 and page.mouse.ups == 0
    assert len(page.mouse.clicks) == 1
    cx, cy = page.mouse.clicks[0]
    assert 100 <= cx <= 400 and 100 <= cy <= 165


async def test_captcha_click_widget_humanize_on_traces_pointer(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaWidgetPage()
    box = {"x": 100.0, "y": 100.0, "width": 300.0, "height": 65.0}

    class _H:
        async def bounding_box(self) -> dict[str, float]:
            return box

    async def _handle_with_box(p: Any, selector: str, nth: int = 0) -> Any:
        return _H()

    monkeypatch.setattr(cfd, "_frame_handle", _handle_with_box)
    await cfd._click_widget(page, (cfd.TURNSTILE_SELECTOR,), level=1)
    assert len(page.mouse.moves) >= 3
    assert page.mouse.downs == 1 and page.mouse.ups == 1
    assert page.mouse.clicks == []


async def test_captcha_apply_passes_humanize_level_to_clicks(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """apply(humanize=0) must propagate to every click helper, not just the first."""
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaWidgetPage()
    seen_levels: list[int | None] = []

    async def _rec_click_widget(p: Any, selectors: tuple[str, ...], *, position=None, level=None) -> None:
        seen_levels.append(level)

    async def _rec_click_point(p: Any, x: float, y: float, *, level=None) -> None:
        seen_levels.append(level)

    async def _rec_probe(p: Any, sid: str, *, level: int = 1, include_shot: bool = True, force_shot: bool = False, **kw):
        return {"kind": "none"}

    monkeypatch.setattr(cfd, "_click_widget", _rec_click_widget)
    monkeypatch.setattr(cfd, "_click_point", _rec_click_point)
    monkeypatch.setattr(cfd, "probe", _rec_probe)

    async def _no_sleep(sec: float) -> None:
        return None

    monkeypatch.setattr(cfd.asyncio, "sleep", _no_sleep)
    res = await cfd.apply(
        page,
        "run_hz",
        [
            {"action": "click_turnstile"},
            {"action": "click_point", "x": 10, "y": 20},
        ],
        level=1,
        humanize=0,
        include_shot=False,
    )
    assert res["ok"] is True
    assert seen_levels == [0, 0]


class _CaptchaInputLocator:
    """Fake locator inside a captcha iframe recording fill / press_sequentially / click."""

    def __init__(self, value: str = "") -> None:
        self.first = self
        self.fills: list[str] = []
        self.typed: list[str] = []
        self.clicks = 0
        self._count = 1
        self.value = value

    async def count(self) -> int:
        return self._count

    async def fill(self, value: str, timeout: int = 4000) -> None:
        self.fills.append(value)
        self.value = value

    async def click(self, timeout: int = 4000, position: Any = None) -> None:
        self.clicks += 1

    async def press_sequentially(self, ch: str, delay: int = 0) -> None:
        self.typed.append(ch)
        self.value += ch

    async def bounding_box(self, timeout: int = 4000) -> dict[str, float] | None:
        return None


class _CaptchaInputPage(_CaptchaWidgetPage):
    def __init__(self) -> None:
        super().__init__()
        self.keyboard = _FakeKeyboard()


def _patch_captcha_frame(monkeypatch: pytest.MonkeyPatch, cfd: Any, locator: Any) -> None:
    class _Frame:
        def locator(self, _sel: str) -> Any:
            return locator

    async def _frame_locator(p: Any, _sel: str) -> Any:
        return _Frame()

    async def _probe_none(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"kind": "none"}

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(cfd, "_frame_locator", _frame_locator)
    monkeypatch.setattr(cfd, "probe", _probe_none)
    monkeypatch.setattr(cfd.asyncio, "sleep", _no_sleep)


@pytest.mark.parametrize(
    ("action", "extra", "humanize"),
    [
        ("click_submit", {}, 0),
        ("click_reload", {}, 0),
        ("click_audio", {}, 0),
        ("type_text", {"text": "abc"}, 0),
        ("press_key", {"key": "Enter"}, 0),
        ("click_submit", {}, 1),
        ("click_reload", {}, 1),
        ("click_audio", {}, 1),
        ("type_text", {"text": "abc"}, 1),
        ("press_key", {"key": "Enter"}, 1),
    ],
)
async def test_captcha_batch_actions_respect_humanize(
    monkeypatch: pytest.MonkeyPatch, tmp_path, action: str, extra: dict[str, Any], humanize: int
) -> None:
    """Every captcha batch action must route through the humanized executor when on,
    and through the raw Playwright primitive when off."""
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaInputPage()
    loc = _CaptchaInputLocator()
    _patch_captcha_frame(monkeypatch, cfd, loc)
    # Click helpers inside the frame go through _human_click_locator; with no bounding
    # box they fall back to locator.click(), which is still a locator-level click.
    res = await cfd.apply(page, "run_hz", [{"action": action, **extra}], level=1, humanize=humanize, include_shot=False)
    assert res["ok"] is True, res
    is_click = action.startswith("click_")
    if humanize == 0:
        if action == "type_text":
            assert loc.fills == ["abc"] and loc.typed == []
        elif action == "press_key":
            assert page.keyboard.events == [("press", "Enter")]
        elif is_click:
            assert loc.clicks >= 1
    else:
        if action == "type_text":
            assert loc.fills == [""] and loc.typed == list("abc")
        elif action == "press_key":
            assert page.keyboard.events == [("down", "Enter"), ("up", "Enter")]
        elif is_click:
            assert loc.clicks >= 1


async def test_captcha_apply_humanize_none_falls_back_to_default(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Direct callers without humanize keep the historical default (balanced)."""
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaInputPage()
    loc = _CaptchaInputLocator()
    _patch_captcha_frame(monkeypatch, cfd, loc)
    await cfd.apply(page, "run_hz", [{"action": "type_text", "text": "x"}], level=1, include_shot=False)
    assert loc.typed == ["x"] and loc.fills == [""]


@pytest.mark.parametrize("humanize", [0, 1, 2])
async def test_captcha_type_text_overwrites_existing_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path, humanize: int
) -> None:
    """type_text must keep fill()'s overwrite semantics regardless of humanization level."""
    cfd = _captcha_driver(monkeypatch, tmp_path)
    page = _CaptchaInputPage()
    loc = _CaptchaInputLocator(value="old")
    _patch_captcha_frame(monkeypatch, cfd, loc)
    res = await cfd.apply(page, "run_hz", [{"action": "type_text", "text": "new"}], level=1, humanize=humanize, include_shot=False)
    assert res["ok"] is True, res
    assert loc.value == "new", f"expected overwrite to 'new', got {loc.value!r}"
    if humanize == 0:
        assert loc.fills == ["new"] and loc.typed == []
    else:
        assert loc.fills == [""], "humanized path must clear via fill('') before typing"
        assert loc.typed == list("new")


async def test_sandbox_captcha_dispatch_inherits_session_humanize(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Omitting humanize must inherit the live session's level, not hard-code balanced."""
    cfd = _captcha_driver(monkeypatch, tmp_path)
    from sandbox import server as sbx_server

    class _Mgr:
        _humanize_level = 0
        _op_lock = asyncio.Lock()

        async def _require_page(self) -> Any:
            return _CaptchaInputPage()

    captured: dict[str, Any] = {}

    async def _fake_apply(page: Any, sid: str, cmds: list, **kw: Any) -> dict[str, Any]:
        captured.update(kw)
        return {"ok": True, "executed": [], "state": {}}

    async def _fake_run_with_session(sid: str, action: Any, **kw: Any) -> Any:
        return await action(_Mgr())

    async def _read_cmds(_sid: str) -> list:
        return [{"action": "wait", "ms": 1}]

    monkeypatch.setattr(cfd, "apply", _fake_apply)
    monkeypatch.setattr(cfd, "read_commands", _read_cmds)
    monkeypatch.setattr(sbx_server, "_run_with_browser_session", _fake_run_with_session)

    res = await sbx_server._dispatch_captcha_driver(session_id="run_x::default", action="apply")
    assert res["ok"] is True
    assert captured["humanize"] == 0, "must inherit session humanize=off instead of balanced"

    _Mgr._humanize_level = 2
    await sbx_server._dispatch_captcha_driver(session_id="run_x::default", action="apply")
    assert captured["humanize"] == 2

    # Explicit request still overrides the session level
    await sbx_server._dispatch_captcha_driver(session_id="run_x::default", action="apply", humanize="off")
    assert captured["humanize"] == 0


async def test_sandbox_captcha_dispatch_rejects_unknown_humanize(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _captcha_driver(monkeypatch, tmp_path)
    from sandbox import server as sbx_server

    called = False

    async def _fake_run_with_session(sid: str, action: Any, **kw: Any) -> Any:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(sbx_server, "_run_with_browser_session", _fake_run_with_session)
    with pytest.raises(sbx_server.HTTPException) as exc_info:
        await sbx_server._dispatch_captcha_driver(session_id="run_x::default", action="apply", humanize="turbo")
    assert exc_info.value.status_code == 422
    assert called is False


def test_sandbox_captcha_request_models_reject_unknown_humanize() -> None:
    from pydantic import ValidationError

    from sandbox import server as sbx_server

    for model in (sbx_server.BrowserCaptchaDriverRequest, sbx_server.CaptchaProbeRequest, sbx_server.CaptchaApplyRequest):
        assert model(humanize="off").humanize == "off"
        assert model(humanize="").humanize == ""
        with pytest.raises(ValidationError):
            model(humanize="turbo")


def test_fingerprint_humanize_accepts_bool_and_level_strings_without_validation_conflict() -> None:
    from sandbox.camoucat_driver import normalize_browser_launch_overrides

    for raw_val, expected in (
        (True, True),
        (False, False),
        ("off", "off"),
        ("BALANCED", "balanced"),
        ("Strict", "strict"),
    ):
        res = normalize_browser_launch_overrides(fingerprint={"humanize": raw_val})
        assert res["fingerprint"]["humanize"] == expected

    for bad_val in ("turbo", 2, ["balanced"]):
        with pytest.raises(ValueError, match="fingerprint.humanize"):
            normalize_browser_launch_overrides(fingerprint={"humanize": bad_val})


def test_host_settings_and_task_policy_humanize_roundtrip(tmp_path) -> None:
    from types import SimpleNamespace

    from host.state_db import HostStateStore
    from host.task_policy import TaskOptions, policy_context, resolve_options

    store = HostStateStore(tmp_path / "data")
    assert store.get_settings()["humanize_default"] == ""

    store.update_settings({"humanize_default": "strict"})
    assert store.get_settings()["humanize_default"] == "strict"

    store.update_settings({"humanize_default": ""})
    assert store.get_settings()["humanize_default"] == ""

    with pytest.raises(ValueError, match="humanize_default"):
        store.update_settings({"humanize_default": "turbo"})

    resolved, _ = resolve_options(store, TaskOptions(humanize="strict"), {}, [])
    assert resolved["humanize"] == "strict"

    # Subsequent turn without explicit override inherits previous humanize setting
    inherited, _ = resolve_options(store, TaskOptions(), resolved, [])
    assert inherited["humanize"] == "strict"

    fake_run = SimpleNamespace(
        policy="standard",
        skill_context="",
        validation_rules=[],
        usage_totals={"task_policy": {"humanize": "strict"}},
    )
    assert "strict" in policy_context(fake_run)


@pytest.mark.asyncio
async def test_browser_open_session_clearing_task_humanize_resets_reused_browser(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Clearing task_policy.humanize back to '' with empty humanize_default must send 'balanced'
    and reset an already-open reused browser session from off (0) back to balanced (1)."""
    from types import SimpleNamespace

    from host.orchestrator_tools.browser_tools import _handle_browser_open_session
    from host.orchestrator_tools import ToolExecContext
    from host.state_db import HostStateStore
    from host.task_policy import TaskOptions, resolve_options

    cd = _import_driver(monkeypatch, tmp_path)
    store = HostStateStore(tmp_path / "data")
    assert store.get_settings()["humanize_default"] == ""

    # Prepare a live CamoucatManager whose session is already running with humanize=off (0)
    mgr = cd.CamoucatManager(session_id="run_hz_reset::default")

    class _FakePage:
        url = "https://example.com"

        def is_closed(self) -> bool:
            return False

    mgr._page = _FakePage()  # type: ignore[assignment]
    mgr._humanize_level = 0
    mgr._current_config = {
        "proxy_url": "",
        "exit_ip": "",
        "locale": "",
        "timezone_id": "",
        "profile_id": "",
        "overrides_signature": "",
        "chromeless": True,
        "humanize": 0,
    }
    tracker_installed: list[int] = []

    async def _stub_tracker(_page: Any) -> None:
        tracker_installed.append(mgr._humanize_level)

    async def _stub_tabs() -> list[dict[str, Any]]:
        return [{"tab_id": "t1", "url": "https://example.com", "title": "Example", "active": True}]

    monkeypatch.setattr(mgr, "_sync_tabs", lambda: [])
    monkeypatch.setattr(mgr, "_install_pointer_tracker", _stub_tracker)
    monkeypatch.setattr(mgr, "_collect_tab_summaries", _stub_tabs)
    monkeypatch.setattr("sandbox.camoucat_driver._snap_browser_window_to_display", lambda *_a, **_kw: None)

    sent_bodies: list[dict[str, Any]] = []

    class _FakeDockerMgr:
        async def sandbox_rpc(self, method: str, path: str, json_body: dict[str, Any] | None = None, **_kw: Any):
            assert method == "POST" and path == "browser/start"
            body = dict(json_body or {})
            sent_bodies.append(body)
            return await mgr.start_or_reset_session(
                proxy_url=str(body.get("proxy_url") or ""),
                task_id=str(body.get("task_id") or ""),
                browser_id=str(body.get("browser_id") or ""),
                chromeless=body.get("chromeless"),
                humanize=body.get("humanize"),
            )

    class _FakeOrch:
        def __init__(self) -> None:
            self.store = store
            self.docker_mgr = _FakeDockerMgr()
            self._direct_browser_sids: set[str] = set()
            self._session_slots: dict[str, Any] = {}

        def register_direct_browser(self, sid: str, **_kw: Any) -> None:
            self._direct_browser_sids.add(sid)

        def _emit_browser_action(self, *args: Any, **kwargs: Any) -> None:
            return None

        def mark_browser_opened(self, *args: Any, **kwargs: Any) -> None:
            return None

        def _clear_browser_taint(self, *args: Any, **kwargs: Any) -> None:
            return None

        def _extract_tab_context(self, _res: Any) -> tuple[str, list[str]]:
            return "", []

        def _get_all_cvv_scrubbers(self, _key: Any) -> list[str]:
            return []

        async def _schedule_browser_preview(self, *args: Any, **kwargs: Any) -> None:
            return None

    orch = _FakeOrch()

    # Step 1: Turn 1 sets humanize="off"
    pol1, _ = resolve_options(store, TaskOptions.model_validate({"humanize": "off"}), {}, [])
    run = SimpleNamespace(
        run_id="run_hz_reset",
        usage_totals={"task_policy": {"humanize": pol1["humanize"]}},
        browser_sessions={},
        active_browser_id="default",
        proxy_slots={},
    )
    ctx = ToolExecContext(
        name="browser_open_session",
        bid="default",
        sid="run_hz_reset::default",
        sandbox_scope_id="run_hz_reset",
        sandbox_sid="run_hz_reset::default",
    )
    res1 = await _handle_browser_open_session(orch, run, {"use_active_proxy": False}, ctx)
    assert sent_bodies[-1]["humanize"] == "off"
    assert res1["reused"] is True
    assert mgr._humanize_level == 0
    assert mgr._current_config["humanize"] == 0

    # Step 2: Turn 2 clears humanize back to "Follow system default" ("") while humanize_default is ""
    pol2, _ = resolve_options(store, TaskOptions.model_validate({"humanize": ""}), pol1, [])
    assert pol2["humanize"] == ""
    run.usage_totals["task_policy"]["humanize"] = pol2["humanize"]

    res2 = await _handle_browser_open_session(orch, run, {"use_active_proxy": False}, ctx)
    assert sent_bodies[-1]["humanize"] == "balanced"
    assert res2["reused"] is True
    assert mgr._humanize_level == 1
    assert mgr._current_config["humanize"] == 1
    assert 1 in tracker_installed

    # Step 3: When system humanize_default is updated to "strict", cleared task policy applies "strict" (2)
    store.update_settings({"humanize_default": "strict"})
    res3 = await _handle_browser_open_session(orch, run, {"use_active_proxy": False}, ctx)
    assert sent_bodies[-1]["humanize"] == "strict"
    assert res3["reused"] is True
    assert mgr._humanize_level == 2
    assert mgr._current_config["humanize"] == 2


@pytest.mark.asyncio
async def test_sandbox_browser_start_preserves_explicit_empty_humanize(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """P3-01: /browser/start must preserve explicit humanize='' (reset to default balanced=1)
    distinct from omitted humanize (None, keep existing session level)."""
    cd = _import_driver(monkeypatch, tmp_path)
    from sandbox import server as sbx_server

    mgr = cd.CamoucatManager(session_id="run_api_hz::default")

    class _FakePage:
        url = "https://example.com"

        def is_closed(self) -> bool:
            return False

    mgr._page = _FakePage()  # type: ignore[assignment]
    mgr._humanize_level = 0
    mgr._current_config = {
        "proxy_url": "",
        "exit_ip": "",
        "locale": "",
        "timezone_id": "",
        "profile_id": "",
        "overrides_signature": "",
        "chromeless": True,
        "humanize": 0,
    }

    async def _stub_tracker(_page: Any) -> None:
        return None

    async def _stub_tabs() -> list[dict[str, Any]]:
        return [{"tab_id": "t1", "url": "https://example.com", "title": "Example", "active": True}]

    monkeypatch.setattr(mgr, "_sync_tabs", lambda: [])
    monkeypatch.setattr(mgr, "_install_pointer_tracker", _stub_tracker)
    monkeypatch.setattr(mgr, "_collect_tab_summaries", _stub_tabs)
    monkeypatch.setattr("sandbox.camoucat_driver._snap_browser_window_to_display", lambda *_a, **_kw: None)

    async def _fake_run_with_session(_sid: str, action: Any, **_kw: Any) -> Any:
        return await action(mgr)

    monkeypatch.setattr(sbx_server, "_run_with_browser_session", _fake_run_with_session)

    # 1. Explicit "off" keeps level 0
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate({"session_id": "run_api_hz::default", "humanize": "off"})
    )
    assert mgr._humanize_level == 0
    assert mgr._current_config["humanize"] == 0

    # 2. Omitted humanize passes None -> preserves existing level 0
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate({"session_id": "run_api_hz::default"})
    )
    assert mgr._humanize_level == 0
    assert mgr._current_config["humanize"] == 0

    # 3. Explicit empty string "" resets back to balanced (1)
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate({"session_id": "run_api_hz::default", "humanize": ""})
    )
    assert mgr._humanize_level == 1
    assert mgr._current_config["humanize"] == 1

    # 4. Explicit "off" then "balanced" transitions 0 -> 1
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate({"session_id": "run_api_hz::default", "humanize": "off"})
    )
    assert mgr._humanize_level == 0
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate({"session_id": "run_api_hz::default", "humanize": "balanced"})
    )
    assert mgr._humanize_level == 1

    # 5. Omitted top-level humanize still lets fingerprint.humanize apply (reuse path)
    strict_sig = cd.normalize_browser_launch_overrides(fingerprint={"humanize": "strict"})["signature"]
    mgr._current_config["overrides_signature"] = strict_sig
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest.model_validate(
            {"session_id": "run_api_hz::default", "fingerprint": {"humanize": "strict"}}
        )
    )
    assert mgr._humanize_level == 2
    assert mgr._current_config["humanize"] == 2

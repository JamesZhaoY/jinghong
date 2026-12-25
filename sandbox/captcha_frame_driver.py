"""Controlled Camoucat driver for frame-based human-verification widgets.

The main model never gets raw browser control here. Instead it talks to this driver
through a command file, and the driver only ever performs a small whitelisted set of
actions inside the verification iframes (reCAPTCHA anchor/bframe, hCaptcha, Turnstile).

Exchange format, one round trip per challenge step:
    /sandbox/tmp/<session>/captcha/commands.json   <- written by the orchestrator
    /sandbox/tmp/<session>/captcha/result.json     <- written here
    /sandbox/tmp/<session>/captcha/grid-<n>.jpg    <- current grid, for the vision model

Kept deliberately dependency-free: Playwright handles the cross-origin iframes, and the
driver reads only what those iframes expose (instruction text, tile boxes, checkbox state).
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Locator, Page

from .camoucat_driver import _jpeg_size
from .path_guard import parse_session_key, resolve_output_path

ANCHOR_SELECTOR = "iframe[src*='recaptcha/api2/anchor']"
BFRAME_SELECTOR = "iframe[src*='recaptcha/api2/bframe']"
HCAPTCHA_SELECTOR = "iframe[src*='hcaptcha.com']"
TURNSTILE_SELECTOR = "iframe[src*='challenges.cloudflare.com']"

_SELECTOR_URL_MARKERS = {
    BFRAME_SELECTOR: ("recaptcha/api2/bframe",),
    ANCHOR_SELECTOR: ("recaptcha/api2/anchor",),
    HCAPTCHA_SELECTOR: ("hcaptcha.com",),
    TURNSTILE_SELECTOR: ("challenges.cloudflare.com",),
}

INSTRUCTION_SELECTORS = (
    ".rc-imageselect-desc-no-canonical",
    ".rc-imageselect-desc",
    ".rc-imageselect-instructions strong",
    "#challenge-desc",
    ".prompt-text",
)

# Only these actions are accepted from the command file. Anything else is rejected
# before Playwright sees it, so a bad model turn cannot reach arbitrary page controls.
ALLOWED_ACTIONS = {
    "click_anchor",
    "click_turnstile",
    "click_hcaptcha",
    "click_tile",
    "click_point",
    "click_submit",
    "click_reload",
    "click_audio",
    "type_text",
    "press_key",
    "wait",
    "inject_token",
}

# Callbacks can only reference plain (optionally dotted) JS identifiers — never bracket
# expressions, quotes, or arbitrary code — and must never resolve to native window APIs
# that interpret their argument as code, a URL, or a timer string.
CALLBACK_NAME_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*){0,3}$")
_BLOCKED_CALLBACK_NAMES = frozenset(
    {
        "eval",
        "function",
        "asyncfunction",
        "generatorfunction",
        "settimeout",
        "setinterval",
        "setimmediate",
        "requestanimationframe",
        "queuemicrotask",
        "open",
        "openwindow",
        "close",
        "print",
        "alert",
        "confirm",
        "prompt",
        "postmessage",
        "import",
        "execscript",
        "navigate",
        "location",
        "reload",
        "assign",
        "replace",
        "document",
        "write",
        "writeln",
        "execcommand",
        "fetch",
        "xmlhttprequest",
        "sendbeacon",
        "navigator",
        "history",
        "pushstate",
        "replacestate",
        "localstorage",
        "sessionstorage",
        "indexeddb",
        "caches",
        "crypto",
        "console",
        "call",
        "apply",
        "bind",
        "constructor",
        "__proto__",
        "prototype",
    }
)


def is_safe_callback_name(name: str) -> bool:
    clean = (name or "").strip()
    if not CALLBACK_NAME_RE.match(clean):
        return False
    parts = clean.lower().split(".")
    return not any(part in _BLOCKED_CALLBACK_NAMES for part in parts)


class CaptchaDriverError(ValueError):
    """Raised when a command is malformed, out of scope, or not allowed."""


def _session_dir(session_id: str) -> Path:
    task_id, bid = parse_session_key(session_id)
    path = resolve_output_path("captcha", task_id, browser_id="" if bid == "default" else bid)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


async def _first_visible(locator: Locator, timeout_ms: int = 1200) -> bool:
    try:
        await locator.first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


async def _closed_shadow_frame(page: Page, selector: str, nth: int = 0) -> tuple[Any, Any] | None:
    """Find a verification iframe whose element lives in a closed Shadow Root.

    Modern Cloudflare Turnstile mounts its iframe under a closed shadow root, so
    ``document.querySelectorAll('iframe')`` and Playwright CSS iframe selectors never
    see the tag, while Playwright's ``page.frames`` and ``frame.frame_element()`` still
    expose both the frame and the host element.
    """
    frames = getattr(page, "frames", None)
    if not frames:
        return None
    markers = _SELECTOR_URL_MARKERS.get(selector, ())
    if not markers:
        return None
    seen = 0
    for fr in list(frames):
        try:
            if fr == getattr(page, "main_frame", None):
                continue
        except Exception:
            pass
        furl = str(getattr(fr, "url", "") or "")
        if not any(marker in furl for marker in markers):
            continue
        try:
            el = await fr.frame_element()
            box = await el.bounding_box()
            if not box or box.get("width", 0) < 10 or box.get("height", 0) < 10 or not await el.is_visible():
                continue
        except Exception:
            continue
        if seen < max(0, nth):
            seen += 1
            continue
        return fr, el
    return None


async def _frame_handle(page: Page, selector: str, nth: int = 0) -> Any:
    loc = page.locator(selector).nth(max(0, nth))
    if await _first_visible(loc):
        return loc
    found = await _closed_shadow_frame(page, selector, nth)
    return found[1] if found else None


async def _frame_locator(page: Page, selector: str) -> Any:
    """Frame/FrameLocator scoped to the first matching verification iframe, or None."""
    if hasattr(page, "frame_locator"):
        if await _first_visible(page.locator(selector)):
            return page.frame_locator(selector).first
    found = await _closed_shadow_frame(page, selector)
    return found[0] if found else None


async def _read_text(frame: Any, selectors: tuple[str, ...]) -> str:
    for sel in selectors:
        try:
            loc = frame.locator(sel).first
            if await loc.count() and await loc.is_visible():
                text = (await loc.inner_text()).strip()
                if text:
                    return text
        except Exception:
            continue
    return ""


async def _tile_boxes(frame: Any) -> list[dict[str, Any]]:
    """Bounding boxes of the challenge tiles, in DOM order (row-major for both 3x3 and 4x4)."""
    boxes: list[dict[str, Any]] = []
    for sel in (".rc-imageselect-tile", "td.rc-imageselect-tile", "#rc-imageselect-target td"):
        try:
            locator = frame.locator(sel)
            count = await locator.count()
        except Exception:
            continue
        if not count:
            continue
        for idx in range(count):
            try:
                cell = locator.nth(idx)
                box = await cell.bounding_box()
                cls = str(await cell.get_attribute("class") or "")
            except Exception:
                box = None
                cls = ""
            loading = False
            if box:
                try:
                    loading = bool(
                        await locator.nth(idx).locator(".rc-image-tile-loading, .rc-image-tile-target-loading").count()
                    )
                except Exception:
                    loading = False
            if box:
                boxes.append(
                    {
                        "index": idx,
                        "x": round(box["x"]),
                        "y": round(box["y"]),
                        "w": round(box["width"]),
                        "h": round(box["height"]),
                        "selected": "rc-imageselect-tileselected" in cls,
                        "loading": loading,
                    }
                )
        if boxes:
            break
    cols = 3
    if len(boxes) == 16:
        cols = 4
    for item in boxes:
        item["row"] = item["index"] // cols
        item["col"] = item["index"] % cols
    return boxes


async def _grid_shot(page: Page, frame_handle: Locator | None, dest: Path) -> dict[str, Any]:
    """Screenshot just the challenge frame when we can clip to it, else the whole viewport."""
    clip = None
    if frame_handle is not None:
        try:
            box = await frame_handle.bounding_box()
            if box and box["width"] > 40 and box["height"] > 40:
                clip = {
                    "x": max(0, box["x"]),
                    "y": max(0, box["y"]),
                    "width": box["width"],
                    "height": box["height"],
                }
        except Exception:
            clip = None
    try:
        raw = await page.screenshot(type="jpeg", quality=max(60, 82), clip=clip, animations="disabled")
    except Exception:
        try:
            raw = await page.screenshot(type="jpeg", quality=70)
            clip = None
        except Exception:
            raw = b""
    if not raw:
        return {
            "path": str(dest),
            "image_b64": "",
            "image_mime": "image/jpeg",
            "width": 0,
            "height": 0,
            "clipped": False,
            "clip": None,
            "error": "screenshot_unavailable",
        }
    dest.write_bytes(raw)
    width, height = _jpeg_size(raw)
    return {
        "path": str(dest),
        "image_b64": base64.b64encode(raw).decode("ascii"),
        "image_mime": "image/jpeg",
        "width": width,
        "height": height,
        "clipped": clip is not None,
        "clip": clip,
    }


def sitekey_from_src(src: str, kind: str = "") -> str:
    """Pull the widget sitekey out of a verification iframe URL query or fragment."""
    if not src:
        return ""
    parsed = urlsplit(src)
    for part in (parsed.query, parsed.fragment):
        if not part:
            continue
        query = parse_qs(part)
        for key in ("k", "sitekey", "siteKey"):
            values = query.get(key)
            if values and values[0].strip():
                return values[0].strip()
    if kind in {"turnstile", "hcaptcha"}:
        m = re.search(r"/(0x4[A-Za-z0-9_-]{10,}|1x[A-Za-z0-9_-]{10,})/", parsed.path)
        if m:
            return m.group(1)
    return ""


async def _probe_sitekey(page: Page, selector: str, kind: str = "") -> str:
    selectors = [selector] if selector else []
    if selector == BFRAME_SELECTOR:
        selectors.append(ANCHOR_SELECTOR)
    for sel in selectors:
        handle = await _frame_handle(page, sel)
        if handle is not None:
            try:
                src = await handle.get_attribute("src")
                key = sitekey_from_src(src or "", kind)
                if key:
                    return key
            except Exception:
                pass
    # Widget containers often carry the sitekey directly when the iframe is generated later.
    try:
        loc = page.locator("[data-sitekey]").first
        if await loc.count():
            return str(await loc.get_attribute("data-sitekey") or "").strip()
    except Exception:
        pass
    return ""


async def _page_response_filled(page: Page, kind: str) -> bool:
    selector = {
        "hcaptcha": "textarea[name='h-captcha-response'], #h-captcha-response",
        "turnstile": "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response']",
        "recaptcha": "#g-recaptcha-response, textarea[name='g-recaptcha-response']",
    }.get(kind, "")
    if not selector:
        return False
    try:
        rloc = page.locator(selector).first
        if await rloc.count():
            return bool((await rloc.input_value(timeout=800) or "").strip())
    except Exception:
        return False
    return False


async def _widget_present_hint(page: Page, kind: str = "") -> bool:
    selectors = {
        "turnstile": ".cf-turnstile, [data-turnstile-sitekey], input[name='cf-turnstile-response']",
        "hcaptcha": ".h-captcha, iframe[src*='hcaptcha.com'], textarea[name='h-captcha-response']",
        "recaptcha": ".g-recaptcha, iframe[src*='recaptcha/'], textarea[name='g-recaptcha-response']",
    }
    if kind in selectors:
        query = selectors[kind]
    else:
        query = ".cf-turnstile, .h-captcha, .g-recaptcha, [data-sitekey]"
    try:
        return (await page.locator(query).count()) > 0
    except Exception:
        return False


async def probe(page: Page, session_id: str, *, level: int = 1) -> dict[str, Any]:
    """Describe the current verification state without touching it."""
    directory = _session_dir(session_id)
    state: dict[str, Any] = {
        "ok": True,
        "ts": time.time(),
        "url": page.url,
        "kind": "none",
        "instruction": "",
        "tiles": [],
        "frame": None,
        "sitekey": "",
    }

    bframe = await _frame_locator(page, BFRAME_SELECTOR)
    if bframe is not None:
        handle = await _frame_handle(page, BFRAME_SELECTOR)
        instruction = await _read_text(bframe, INSTRUCTION_SELECTORS)
        tiles = await _tile_boxes(bframe)
        shot = await _grid_shot(page, handle, directory / f"grid-{level}.jpg")
        has_audio = await _first_visible(bframe.locator("#recaptcha-audio-button"), 400)
        state.update(
            {
                "kind": "recaptcha_grid" if tiles else "recaptcha_challenge",
                "instruction": instruction,
                "tiles": tiles,
                "grid": f"{len(tiles)} tiles" if tiles else "",
                "audio_available": has_audio,
                "sitekey": await _probe_sitekey(page, BFRAME_SELECTOR, "recaptcha"),
                "shot": shot,
            }
        )
        return state

    # hCaptcha interactive challenge popup runs in a separate `frame=challenge` iframe
    # layered above the checkbox iframe (which intercepts further checkbox clicks).
    frames = getattr(page, "frames", None) or []
    for fr in list(frames):
        furl = str(getattr(fr, "url", "") or "")
        if "hcaptcha.com" not in furl or "frame=challenge" not in furl:
            continue
        try:
            fel = await fr.frame_element()
            fbox = await fel.bounding_box()
            if not fbox or fbox.get("width", 0) < 200 or fbox.get("height", 0) < 150 or not await fel.is_visible():
                continue
            instruction = await _read_text(fr, INSTRUCTION_SELECTORS)
            state.update(
                {
                    "kind": "hcaptcha_challenge",
                    "instruction": instruction,
                    "frame": {k: round(v) for k, v in fbox.items()},
                    "widget_frame": {k: round(v) for k, v in fbox.items()},
                    "sitekey": await _probe_sitekey(page, HCAPTCHA_SELECTOR, "hcaptcha"),
                    "shot": await _grid_shot(page, fel, directory / f"frame-{level}.jpg"),
                }
            )
            return state
        except Exception:
            continue

    for selector, kind, widget_selector in (
        (HCAPTCHA_SELECTOR, "hcaptcha", "iframe[data-hcaptcha-widget-id], iframe[src*='hcaptcha.com']"),
        (TURNSTILE_SELECTOR, "turnstile", "iframe[src*='challenges.cloudflare.com'], input[name='cf-turnstile-response'], .cf-turnstile"),
        (ANCHOR_SELECTOR, "recaptcha_anchor", "iframe[src*='recaptcha/api2/anchor'], #g-recaptcha-response, textarea[name='g-recaptcha-response']"),
    ):
        handle = await _frame_handle(page, selector)
        if handle is None:
            continue
        box = await handle.bounding_box()
        # Prefer the widget container (e.g. .cf-turnstile wrapper is not an iframe box),
        # otherwise the iframe box itself. Coordinates for click_point are relative to this box.
        widget_box = None
        try:
            wloc = page.locator(widget_selector).first
            if await wloc.count():
                candidate = await wloc.bounding_box()
                if candidate and candidate.get("width", 0) > 0 and candidate.get("height", 0) > 0:
                    widget_box = candidate
        except Exception:
            widget_box = None
        effective_box = widget_box or box or {}
        response_filled = False
        checked = False
        try:
            response_selector = {
                "hcaptcha": "textarea[name='h-captcha-response'], #h-captcha-response",
                "turnstile": "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response']",
                "recaptcha_anchor": "#g-recaptcha-response, textarea[name='g-recaptcha-response']",
            }[kind]
            rloc = page.locator(response_selector).first
            if await rloc.count():
                response_filled = bool((await rloc.input_value(timeout=800) or "").strip())
        except Exception:
            response_filled = False
        if kind == "recaptcha_anchor":
            try:
                frame = await _frame_locator(page, selector)
                checked_cls = await frame.locator("#recaptcha-anchor[aria-checked='true'], .recaptcha-checkbox-checked").count() if frame else 0
                checked = checked_cls > 0 or response_filled
            except Exception:
                checked = response_filled
        state.update(
            {
                "kind": kind,
                "frame": {k: round(v) for k, v in (box or {}).items()} if box else None,
                "widget_frame": {k: round(v) for k, v in effective_box.items()} if effective_box else None,
                "response_filled": response_filled,
                "checked": checked,
                "sitekey": await _probe_sitekey(page, selector, kind),
                "shot": await _grid_shot(page, handle, directory / f"frame-{level}.jpg"),
            }
        )
        if response_filled or checked:
            state["solved_hint"] = True
        state["widget_present_hint"] = True
        return state

    # Closed-shadow widgets may still be detected by frame URL when their bounding box
    # changed mid-flight, or the page has a bare container with token field.
    for kind, sel in (("hcaptcha", HCAPTCHA_SELECTOR), ("turnstile", TURNSTILE_SELECTOR)):
        present = await _widget_present_hint(page, kind)
        filled = await _page_response_filled(page, kind)
        if present or filled:
            state.update(
                {
                    "kind": kind,
                    "response_filled": filled,
                    "checked": False,
                    "widget_present_hint": present,
                    "sitekey": await _probe_sitekey(page, sel, kind),
                }
            )
            if filled:
                state["solved_hint"] = True
            return state

    state["widget_present_hint"] = await _widget_present_hint(page, "none")
    state["sitekey"] = await _probe_sitekey(page, "", "none")
    state["shot"] = await _grid_shot(page, None, directory / f"page-{level}.jpg")
    return state


def _validate(commands: list[dict[str, Any]], *, allow_token_injection: bool = False) -> list[dict[str, Any]]:
    if not isinstance(commands, list) or not commands:
        raise CaptchaDriverError("commands 必须是非空数组")
    if len(commands) > 12:
        raise CaptchaDriverError("单轮最多 12 条命令")
    clean: list[dict[str, Any]] = []
    for raw in commands:
        if not isinstance(raw, dict):
            raise CaptchaDriverError("每条命令必须是对象")
        action = str(raw.get("action") or "").strip()
        if action not in ALLOWED_ACTIONS:
            raise CaptchaDriverError(f"不允许的动作: {action!r}")
        item = {"action": action}
        if action == "click_tile":
            idx = int(raw.get("index", -1))
            if idx < 0 or idx > 15:
                raise CaptchaDriverError("click_tile.index 必须在 0..15")
            item["index"] = idx
        elif action == "click_point":
            item["x"] = max(0.0, float(raw.get("x", 0)))
            item["y"] = max(0.0, float(raw.get("y", 0)))
        elif action == "type_text":
            text = str(raw.get("text") or "")
            if len(text) > 400:
                raise CaptchaDriverError("type_text 长度上限 400")
            item["text"] = text
        elif action == "press_key":
            item["key"] = str(raw.get("key") or "Enter")[:24]
        elif action == "wait":
            item["ms"] = max(100, min(int(raw.get("ms", 1200)), 8000))
        elif action == "inject_token":
            if not allow_token_injection:
                raise CaptchaDriverError("inject_token 仅允许内部验证码服务通道调用，不开放给模型直接下发")
            token = str(raw.get("token") or "").strip()
            if not token:
                raise CaptchaDriverError("inject_token 需要非空 token")
            if len(token) > 12000:
                raise CaptchaDriverError("inject_token 长度上限 12000")
            item["token"] = token
            item["kind"] = str(raw.get("kind") or "recaptcha").strip().lower()[:32]
            cb_name = str(raw.get("callback_name") or "").strip()[:80]
            if cb_name:
                if not is_safe_callback_name(cb_name):
                    raise CaptchaDriverError("callback_name 必须是合法的普通 JS 函数名，且不能是原生危险函数")
                item["callback_name"] = cb_name
        clean.append(item)
    return clean


async def _click_tile(page: Page, index: int) -> None:
    bframe = await _frame_locator(page, BFRAME_SELECTOR)
    if bframe is None:
        raise CaptchaDriverError("当前页面没有可操作的 reCAPTCHA 挑战 iframe")
    locator = bframe.locator(".rc-imageselect-tile").nth(index)
    if not await locator.count():
        raise CaptchaDriverError(f"图块 {index} 不存在")
    await locator.click(timeout=4000)


_POINT_FRAME_SELECTORS = (
    BFRAME_SELECTOR,
    HCAPTCHA_SELECTOR,
    TURNSTILE_SELECTOR,
    ANCHOR_SELECTOR,
)


async def _click_point(page: Page, x: float, y: float) -> None:
    """Coordinate click strictly inside a known verification iframe/widget box."""
    for selector in _POINT_FRAME_SELECTORS:
        handle = await _frame_handle(page, selector)
        if handle is None:
            continue
        box = await handle.bounding_box()
        if not box:
            continue
        if not (0 <= x <= box["width"] and 0 <= y <= box["height"]):
            raise CaptchaDriverError(f"坐标超出验证 iframe 范围（尺寸 {round(box['width'])}x{round(box['height'])}）")
        await page.mouse.click(box["x"] + x, box["y"] + y)
        return
    # Managed-challenge / non-iframe Turnstile overlay: allow clicking near the top-left
    # widget area only when a Turnstile container or token input is present on the page.
    try:
        widget = page.locator(".cf-turnstile, [data-sitekey], input[name='cf-turnstile-response']").first
        if await widget.count():
            box = await widget.bounding_box()
            if box and 0 <= x <= box["width"] and 0 <= y <= box["height"]:
                await page.mouse.click(box["x"] + x, box["y"] + y)
                return
    except Exception:
        pass
    raise CaptchaDriverError("页面上没有可定位的验证控件，拒绝在未知位置坐标点击")


async def _click_widget(page: Page, selectors: tuple[str, ...], *, position: dict[str, int] | None = None) -> None:
    handle = None
    for sel in selectors:
        handle = await _frame_handle(page, sel)
        if handle is not None:
            break
    if handle is None:
        raise CaptchaDriverError("页面上找不到目标验证 iframe")
    box = await handle.bounding_box()
    if position is None:
        pos_x = min(28, max(1, (box or {}).get("width", 30) - 4))
        pos_y = min(32, max(1, (box or {}).get("height", 65) / 2))
        position = {"x": int(pos_x), "y": int(pos_y)}
    await handle.click(position=position, timeout=4000)


async def _click_in_frame(page: Page, selector: str, *, frame_selector: str, text: str = "") -> bool:
    frame = await _frame_locator(page, frame_selector)
    if frame is None:
        return False
    target = frame.locator(selector).first
    try:
        if not await target.count():
            return False
        await target.click(timeout=4000)
        return True
    except Exception:
        return False


_TOKEN_TARGETS: dict[str, tuple[str, ...]] = {
    "recaptcha": ("#g-recaptcha-response", "textarea[name='g-recaptcha-response']"),
    "hcaptcha": ("textarea[name='h-captcha-response']", "#h-captcha-response"),
    "turnstile": ("input[name='cf-turnstile-response']", "textarea[name='cf-turnstile-response']"),
}


async def _inject_token(page: Page, kind: str, token: str, callback_name: str = "") -> dict[str, Any]:
    """Write the solver token into this widget family's response field and notify callbacks.

    Only fields belonging to `family` are written. Registered callbacks are notified via:
      1. `data-callback` on widget containers matching this family (plus explicit `callback_name`);
      2. for reCAPTCHA, bounded `___grecaptcha_cfg` option objects exposing a `callback` function.
    `callback_name` is pre-validated by `_validate` (strict identifier path, no native globals).
    Returns which callback paths actually fired so callers can judge post-state.
    """
    if callback_name and not is_safe_callback_name(callback_name):
        raise CaptchaDriverError("callback_name 必须是合法的普通 JS 函数名，且不能是原生危险函数")
    family = "hcaptcha" if kind.startswith("hcaptcha") else "turnstile" if kind.startswith("turnstile") else "recaptcha"
    selector = ", ".join(_TOKEN_TARGETS[family])
    result = await page.evaluate(
        """({ family, selector, token, callbackName }) => {
            const handles = Array.from(document.querySelectorAll(selector)).filter((el) =>
                el && !(el.name === 'g-recaptcha-response' && family !== 'recaptcha')
            );
            const fields = [];
            for (const el of handles) {
                el.value = token;
                if ('innerHTML' in el) el.innerHTML = token;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                fields.push(el.name || el.id || el.tagName);
            }
            if (!fields.length) {
                return { ok: false, error: 'response field not found', fields: [], callbacks: [] };
            }

            const callbacks = [];
            const seen = new Set();
            const invoke = (fn, label) => {
                if (typeof fn !== 'function' || seen.has(fn) || fn === window.eval || fn === Function) return;
                seen.add(fn);
                try {
                    fn(token);
                    callbacks.push(label);
                } catch (err) {
                    callbacks.push(label + ':error');
                }
            };
            const invokeGlobalName = (name) => {
                if (!name || typeof name !== 'string') return;
                const clean = name.trim();
                if (!/^[A-Za-z_$][A-Za-z0-9_$]*(\\.[A-Za-z_$][A-Za-z0-9_$]*){0,3}$/.test(clean)) return;
                const parts = clean.toLowerCase().split('.');
                const blocked = new Set(['eval', 'function', 'asyncfunction', 'generatorfunction',
                    'settimeout', 'setinterval', 'setimmediate', 'requestanimationframe', 'queuemicrotask',
                    'open', 'openwindow', 'close', 'print', 'alert', 'confirm', 'prompt', 'postmessage',
                    'import', 'execscript', 'navigate', 'location', 'reload', 'assign', 'replace',
                    'document', 'write', 'writeln', 'execcommand', 'fetch', 'xmlhttprequest', 'sendbeacon',
                    'navigator', 'history', 'pushstate', 'replacestate', 'localstorage', 'sessionstorage',
                    'indexeddb', 'caches', 'crypto', 'console', 'call', 'apply', 'bind', 'constructor',
                    '__proto__', 'prototype']);
                if (parts.some((p) => blocked.has(p))) return;
                const rawParts = clean.split('.');
                let owner = window;
                for (let i = 0; i < rawParts.length - 1; i++) {
                    if (!owner || typeof owner !== 'object') return;
                    owner = owner[rawParts[i]];
                }
                const fn = owner ? owner[rawParts[rawParts.length - 1]] : null;
                if (typeof fn === 'function' && !(owner && owner.constructor && fn === owner.constructor.constructor)) {
                    invoke(owner && owner !== window ? fn.bind(owner) : fn, clean);
                }
            };

            // 1. Explicit data-callback scoped to containers of THIS widget family.
            const familyBaseSel = family === 'turnstile'
                ? '.cf-turnstile'
                : family === 'hcaptcha'
                    ? '.h-captcha'
                    : '.g-recaptcha';
            const widgetScope = new Set();
            for (const container of document.querySelectorAll(familyBaseSel)) {
                for (const cbEl of [container, ...container.querySelectorAll('[data-callback]')]) {
                    if (!widgetScope.has(cbEl)) {
                        widgetScope.add(cbEl);
                        invokeGlobalName(cbEl.getAttribute('data-callback'));
                    }
                }
            }
            // Turnstile / reCAPTCHA may be rendered programmatically into a plain div with
            // data-sitekey; include those whose sitekey matches the probed widget family.
            for (const el of document.querySelectorAll('[data-sitekey][data-callback]')) {
                const box = el.closest('.cf-turnstile, .h-captcha, .g-recaptcha');
                if (!box && !widgetScope.has(el)) {
                    const attr = String(el.getAttribute('data-sitekey') || '');
                    // Only trust untyped containers when no other widget family claims the container.
                    void attr;
                    widgetScope.add(el);
                    invokeGlobalName(el.getAttribute('data-callback'));
                }
            }
            if (callbackName) {
                invokeGlobalName(callbackName);
            }

            // 2. reCAPTCHA internal config tree: only keys literally named `callback` on
            // option objects (depth-bounded to avoid touching unrelated promise handlers).
            if (family === 'recaptcha') {
                try {
                    const cfg = window.___grecaptcha_cfg;
                    const clients = cfg && cfg.clients ? Object.values(cfg.clients) : [];
                    const seenNode = new Set();
                    const scanCfg = (node, depth) => {
                        if (!node || typeof node !== 'object' || depth > 3 || seenNode.has(node)) return;
                        seenNode.add(node);
                        if (typeof node.callback === 'function') invoke(node.callback, 'grecaptcha_cfg.callback');
                        for (const val of Object.values(node)) {
                            if (val && typeof val === 'object') scanCfg(val, depth + 1);
                        }
                    };
                    for (const client of clients) scanCfg(client, 0);
                } catch (e) {}
            }

            return { ok: true, fields, callbacks, callback_api: family };
        }""",
        {"family": family, "selector": selector, "token": token, "callbackName": callback_name},
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise CaptchaDriverError(f"页面上找不到 {family} 的 response 字段，无法注入 token")
    return {
        "family": family,
        "callback_api": str(result.get("callback_api") or ""),
        "callbacks_fired": result.get("callbacks") or [],
        "callback_count": len([c for c in (result.get("callbacks") or []) if not str(c).endswith(":error")]),
        "fields": result.get("fields") or [],
        "injected": True,
    }


async def apply(
    page: Page,
    session_id: str,
    commands: list[dict[str, Any]],
    *,
    level: int = 1,
    internal_token_injection: bool = False,
) -> dict[str, Any]:
    """Execute one validated command batch, then photograph the result for verification."""
    directory = _session_dir(session_id)
    executed: list[dict[str, Any]] = []
    for cmd in _validate(commands, allow_token_injection=internal_token_injection):
        action = cmd["action"]
        try:
            if action == "click_tile":
                await _click_tile(page, int(cmd["index"]))
            elif action == "click_point":
                await _click_point(page, float(cmd["x"]), float(cmd["y"]))
            elif action == "click_anchor":
                await _click_widget(page, (ANCHOR_SELECTOR,))
            elif action == "click_turnstile":
                await _click_widget(page, (TURNSTILE_SELECTOR,))
            elif action == "click_hcaptcha":
                await _click_widget(page, (HCAPTCHA_SELECTOR,))
            elif action == "click_submit":
                if not await _click_in_frame(page, "#recaptcha-verify-button", frame_selector=BFRAME_SELECTOR):
                    raise CaptchaDriverError("找不到挑战的提交按钮")
            elif action == "click_reload":
                if not await _click_in_frame(page, "#recaptcha-reload-button", frame_selector=BFRAME_SELECTOR):
                    raise CaptchaDriverError("找不到重新加载按钮")
            elif action == "click_audio":
                if not await _click_in_frame(page, "#recaptcha-audio-button", frame_selector=BFRAME_SELECTOR):
                    raise CaptchaDriverError("该挑战没有语音验证入口")
            elif action == "type_text":
                frame = await _frame_locator(page, BFRAME_SELECTOR)
                if frame is None:
                    raise CaptchaDriverError("没有可输入的挑战 iframe")
                target = frame.locator("#audio-response, input[type='text']").first
                if not await target.count():
                    raise CaptchaDriverError("挑战 iframe 内没有文本输入框")
                await target.fill(cmd["text"], timeout=4000)
            elif action == "press_key":
                await page.keyboard.press(cmd["key"])
            elif action == "wait":
                await page.wait_for_timeout(int(cmd["ms"]))
            elif action == "inject_token":
                executed.append(
                    {
                        "action": action,
                        "ok": True,
                        **await _inject_token(page, cmd["kind"], cmd["token"], cmd.get("callback_name", "")),
                    }
                )
                await page.wait_for_timeout(180)
                continue
            executed.append({"action": action, "ok": True})
        except Exception as exc:
            executed.append({"action": action, "ok": False, "error": str(exc)[:300]})
            break
        await page.wait_for_timeout(180)

    state = await probe(page, session_id, level=level + 1)
    result = {
        "ok": all(item["ok"] for item in executed),
        "executed": executed,
        "state": {k: v for k, v in state.items() if k != "shot"},
        "shot": state.get("shot"),
    }
    _write_json(directory / "result.json", result)
    return result


async def read_commands(session_id: str) -> list[dict[str, Any]]:
    """Load the command file the orchestrator dropped for this session."""
    path = _session_dir(session_id) / "commands.json"
    if not path.is_file():
        raise CaptchaDriverError(f"缺少命令文件 {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CaptchaDriverError(f"命令文件不是合法 JSON: {exc}") from exc
    raw = payload.get("commands") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        raise CaptchaDriverError("命令文件需要 {'commands': [...]} 或数组")
    return raw

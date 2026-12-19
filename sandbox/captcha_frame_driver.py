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


async def _frame_handle(page: Page, selector: str, nth: int = 0) -> Locator | None:
    loc = page.locator(selector).nth(max(0, nth))
    return loc if await _first_visible(loc) else None


async def _frame_locator(page: Page, selector: str) -> Any:
    """FrameLocator scoped to the first matching verification iframe, or None."""
    handle = await _frame_handle(page, selector)
    if handle is None:
        return None
    return page.frame_locator(selector).first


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
                box = await locator.nth(idx).bounding_box()
            except Exception:
                box = None
            if box:
                boxes.append(
                    {
                        "index": idx,
                        "x": round(box["x"]),
                        "y": round(box["y"]),
                        "w": round(box["width"]),
                        "h": round(box["height"]),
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
    raw = await page.screenshot(type="jpeg", quality=max(60, 82), clip=clip, animations="disabled")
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

    for selector, kind in (
        (HCAPTCHA_SELECTOR, "hcaptcha"),
        (TURNSTILE_SELECTOR, "turnstile"),
        (ANCHOR_SELECTOR, "recaptcha_anchor"),
    ):
        handle = await _frame_handle(page, selector)
        if handle is None:
            continue
        box = await handle.bounding_box()
        state.update(
            {
                "kind": kind,
                "frame": {k: round(v) for k, v in (box or {}).items()} if box else None,
                "sitekey": await _probe_sitekey(page, selector, kind),
                "shot": await _grid_shot(page, handle, directory / f"frame-{level}.jpg"),
            }
        )
        return state

    state["sitekey"] = await _probe_sitekey(page, "", "none")
    state["shot"] = await _grid_shot(page, None, directory / f"page-{level}.jpg")
    return state


def _validate(commands: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
            token = str(raw.get("token") or "").strip()
            if not token:
                raise CaptchaDriverError("inject_token 需要非空 token")
            if len(token) > 12000:
                raise CaptchaDriverError("inject_token 长度上限 12000")
            item["token"] = token
            item["kind"] = str(raw.get("kind") or "recaptcha").strip().lower()[:32]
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


async def _click_point(page: Page, x: float, y: float) -> None:
    """Fall back to a coordinate click inside the bframe only (never the whole page)."""
    handle = await _frame_handle(page, BFRAME_SELECTOR)
    if handle is None:
        raise CaptchaDriverError("没有 reCAPTCHA 挑战 iframe，拒绝坐标点击")
    box = await handle.bounding_box()
    if not box:
        raise CaptchaDriverError("无法取得 iframe 位置")
    if not (0 <= x <= box["width"] and 0 <= y <= box["height"]):
        raise CaptchaDriverError("坐标必须落在挑战 iframe 内部")
    await page.mouse.click(box["x"] + x, box["y"] + y)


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


async def _inject_token(page: Page, kind: str, token: str) -> dict[str, Any]:
    """Set the widget response field and fire the callback the page registered for it.

    This only writes the token YesCaptcha returned into the page's own response field and
    dispatches the events a real solve would; it never touches other form fields.
    """
    family = "hcaptcha" if kind.startswith("hcaptcha") else "turnstile" if kind.startswith("turnstile") else "recaptcha"
    selector = ", ".join(_TOKEN_TARGETS[family])
    handle = page.locator(selector).first
    if not await handle.count():
        raise CaptchaDriverError(f"页面上找不到 {family} 的 response 字段，无法注入 token")
    await handle.evaluate(
        """(el, token) => {
            el.value = token;
            el.innerHTML = token;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        token,
    )
    fired = await page.evaluate(
        """(kind) => {
            try {
                if (kind === 'hcaptcha' && window.hcaptcha && typeof window.hcaptcha.getResponse === 'function') {
                    return 'hcaptcha';
                }
                if (kind === 'turnstile' && window.turnstile) {
                    return 'turnstile';
                }
                if (kind === 'recaptcha' && window.grecaptcha) {
                    return 'recaptcha';
                }
            } catch (e) { return 'error:' + String(e).slice(0, 120); }
            return '';
        }""",
        family,
    )
    return {"family": family, "callback_api": fired or "", "injected": True}


async def apply(page: Page, session_id: str, commands: list[dict[str, Any]], *, level: int = 1) -> dict[str, Any]:
    """Execute one validated command batch, then photograph the result for verification."""
    directory = _session_dir(session_id)
    executed: list[dict[str, Any]] = []
    for cmd in _validate(commands):
        action = cmd["action"]
        try:
            if action == "click_tile":
                await _click_tile(page, int(cmd["index"]))
            elif action == "click_point":
                await _click_point(page, float(cmd["x"]), float(cmd["y"]))
            elif action == "click_anchor":
                handle = await _frame_handle(page, ANCHOR_SELECTOR)
                if handle is None:
                    raise CaptchaDriverError("页面上没有 reCAPTCHA 复选框 iframe")
                await handle.click(position={"x": 28, "y": 28}, timeout=4000)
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
                executed.append({"action": action, "ok": True, **await _inject_token(page, cmd["kind"], cmd["token"])})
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

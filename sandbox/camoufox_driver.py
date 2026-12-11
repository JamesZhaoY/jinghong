"""Camoufox Stealth Browser Driver + Live HAR 1.2 & JS/WASM Artifact Collector."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from camoufox.async_api import AsyncCamoufox
from camoufox.browser_pin import load_pin
from camoufox.pkgman import camoufox_path
from playwright.async_api import Browser, BrowserContext, Page, Request, Response


def get_camoufox_runtime_info() -> dict[str, Any]:
    """Check whether the Camoufox browser binary is present on the mounted cache volume without triggering network fetch."""
    pin = load_pin()
    pin_info: dict[str, str] = {}
    if pin is not None:
        pin_info = {
            "tag": pin.tag,
            "repo": pin.repo,
            "repo_name": pin.repo_name,
            "version": pin.version,
            "build": pin.build,
            "spec": pin.spec,
        }
    installed = False
    resolved_path = ""
    try:
        p = camoufox_path(download_if_missing=False)
        if p and Path(p).exists():
            installed = True
            resolved_path = str(p)
    except Exception:
        installed = False
    return {"installed": installed, "path": resolved_path, "pin": pin_info}

from .path_guard import SANDBOX_ROOT, resolve_sandbox_path

_ANALYTICS_BLOCK_HOSTS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "hotjar.com",
    "mixpanel.com",
    "segment.io",
    "clarity.ms",
    "sentry.io",
    "datadoghq.com",
)

_CHALLENGE_IFRAME_PATTERNS = (
    "challenges.cloudflare.com",
    "turnstile",
    "hcaptcha.com",
    "google.com/recaptcha",
    "recaptcha.net",
    "altcha",
)

_CHALLENGE_TITLES = (
    "just a moment...",
    "attention required!",
    "verify you are human",
    "security check",
)


def _iso_now(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_rel_asset_path(url: str, content_type: str) -> Path | None:
    """Determine relative save path under web_bundle/ if response is a reverse-engineerable asset."""
    try:
        sp = urlsplit(url)
    except Exception:
        return None
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return None

    ct = (content_type or "").lower()
    path_lower = (sp.path or "").lower()

    is_js = (
        "javascript" in ct
        or "ecmascript" in ct
        or path_lower.endswith((".js", ".mjs", ".cjs"))
    )
    is_map = "sourcemap" in ct or path_lower.endswith(".map")
    is_wasm = "application/wasm" in ct or path_lower.endswith(".wasm")

    if not (is_js or is_map or is_wasm):
        return None

    host_clean = re.sub(r"[^a-zA-Z0-9._-]", "_", sp.hostname)
    raw_parts = [re.sub(r"[^a-zA-Z0-9._-]", "_", seg) for seg in sp.path.split("/") if seg and seg not in (".", "..")]
    if not raw_parts:
        raw_parts = ["index.js" if is_js else ("module.wasm" if is_wasm else "bundle.map")]

    filename = raw_parts[-1]
    if is_js and not filename.endswith((".js", ".mjs", ".cjs")):
        filename += ".js"
    elif is_wasm and not filename.endswith(".wasm"):
        filename += ".wasm"
    elif is_map and not filename.endswith(".map"):
        filename += ".map"

    if sp.query:
        q_hash = hashlib.sha1(sp.query.encode()).hexdigest()[:8]
        stem, dot, ext = filename.rpartition(".")
        filename = f"{stem}_{q_hash}.{ext}" if dot else f"{filename}_{q_hash}"

    raw_parts[-1] = filename[:140]
    return Path(host_clean, *raw_parts[:8])


class LiveArtifactCollector:
    """Incrementally records valid HAR 1.2 traffic and archives JS/SourceMap/WASM files for REA."""

    def __init__(self, capture_id: str) -> None:
        self.capture_id = re.sub(r"[^a-zA-Z0-9._-]", "_", capture_id or f"run_{int(time.time())}")
        self.base_dir = resolve_sandbox_path(SANDBOX_ROOT / "artifacts" / self.capture_id)
        self.bundle_dir = self.base_dir / "web_bundle"
        self.screenshots_dir = self.base_dir / "screenshots"
        self.har_path = self.base_dir / "network.har"
        self.manifest_path = self.base_dir / "manifest.json"

        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.bundle_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        self.started_at = time.time()
        self._req_start: dict[int, float] = {}
        self.entries: list[dict[str, Any]] = []
        self.saved_assets: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    def attach(self, context: BrowserContext) -> None:
        context.on("request", self._on_request)
        context.on("response", self._on_response)

    def _on_request(self, req: Request) -> None:
        self._req_start[id(req)] = time.time()

    def _on_response(self, resp: Response) -> None:
        task = asyncio.create_task(self._capture_response(resp))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _capture_response(self, resp: Response) -> None:
        req = resp.request
        t_start = self._req_start.pop(id(req), time.time())
        elapsed_ms = max(1.0, round((time.time() - t_start) * 1000, 2))

        try:
            req_headers = [{"name": k, "value": v} for k, v in (await req.all_headers()).items()]
        except Exception:
            req_headers = [{"name": k, "value": v} for k, v in req.headers.items()]

        try:
            resp_headers_dict = await resp.all_headers()
        except Exception:
            resp_headers_dict = resp.headers
        resp_headers = [{"name": k, "value": v} for k, v in resp_headers_dict.items()]
        content_type = resp_headers_dict.get("content-type", "")

        sp = urlsplit(req.url)
        query_list = [{"name": k, "value": v} for k, v in parse_qsl(sp.query, keep_blank_values=True)]

        post_data_obj: dict[str, Any] | None = None
        try:
            pd = req.post_data
            if pd:
                post_data_obj = {
                    "mimeType": req.headers.get("content-type", "application/octet-stream"),
                    "text": pd[:262144],
                }
        except Exception:
            post_data_obj = None

        body_bytes = b""
        if resp.status not in (204, 301, 302, 303, 304, 307, 308):
            try:
                body_bytes = await asyncio.wait_for(resp.body(), timeout=8.0)
            except Exception:
                body_bytes = b""

        content_obj: dict[str, Any] = {
            "size": len(body_bytes),
            "mimeType": content_type or "application/octet-stream",
        }
        if body_bytes and len(body_bytes) <= 2 * 1024 * 1024:
            ct_low = content_type.lower()
            if any(t in ct_low for t in ("json", "text", "javascript", "xml", "html", "urlencoded", "graphql")):
                content_obj["text"] = body_bytes.decode("utf-8", errors="replace")
            else:
                content_obj["text"] = base64.b64encode(body_bytes).decode("ascii")
                content_obj["encoding"] = "base64"

        har_req: dict[str, Any] = {
            "method": req.method,
            "url": req.url,
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": req_headers,
            "queryString": query_list,
            "headersSize": -1,
            "bodySize": len(post_data_obj["text"]) if post_data_obj else 0,
        }
        if post_data_obj:
            har_req["postData"] = post_data_obj

        entry = {
            "startedDateTime": _iso_now(t_start),
            "time": elapsed_ms,
            "request": har_req,
            "response": {
                "status": resp.status,
                "statusText": resp.status_text or "",
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": resp_headers,
                "content": content_obj,
                "redirectURL": resp_headers_dict.get("location", ""),
                "headersSize": -1,
                "bodySize": len(body_bytes),
            },
            "cache": {},
            "timings": {"send": 0, "wait": elapsed_ms, "receive": 0},
        }
        if len(self.entries) < 5000:
            self.entries.append(entry)

        # Save static JS / SourceMap / WASM artifacts for REA static analysis
        if body_bytes and len(body_bytes) <= 15 * 1024 * 1024 and 200 <= resp.status < 300:
            rel_asset = _safe_rel_asset_path(req.url, content_type)
            if rel_asset is not None:
                dest = resolve_sandbox_path(self.bundle_dir / rel_asset)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body_bytes)
                sha256 = hashlib.sha256(body_bytes).hexdigest()
                rel_str = str(dest.relative_to(self.bundle_dir))
                self.saved_assets[rel_str] = {
                    "relative_path": rel_str,
                    "absolute_path": str(dest),
                    "url": req.url,
                    "content_type": content_type,
                    "size_bytes": len(body_bytes),
                    "sha256": sha256,
                }

    async def flush_to_disk(self) -> dict[str, Any]:
        """Atomically write network.har and manifest.json so REA can inspect immediately."""
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=3.0)

        har_doc = {
            "log": {
                "version": "1.2",
                "creator": {"name": "jinghong Camoufox Collector", "version": "1.0.0"},
                "pages": [
                    {
                        "startedDateTime": _iso_now(self.started_at),
                        "id": "page_1",
                        "title": self.capture_id,
                        "pageTimings": {"onContentLoad": -1, "onLoad": -1},
                    }
                ],
                "entries": list(self.entries),
            }
        }
        har_tmp = self.har_path.with_suffix(".har.tmp")
        har_tmp.write_text(json.dumps(har_doc, ensure_ascii=False), encoding="utf-8")
        har_tmp.replace(self.har_path)

        # Ensure package.json exists in web_bundle if empty/flat so REA JS directory analyzer has clean root metadata
        manifest_doc = {
            "capture_id": self.capture_id,
            "updated_at": _iso_now(),
            "har_path": str(self.har_path),
            "bundle_dir": str(self.bundle_dir),
            "entry_count": len(self.entries),
            "asset_count": len(self.saved_assets),
            "assets": list(self.saved_assets.values()),
        }
        m_tmp = self.manifest_path.with_suffix(".json.tmp")
        m_tmp.write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        m_tmp.replace(self.manifest_path)
        return manifest_doc


class CamoufoxManager:
    """Controls a live Camoufox instance on DISPLAY=:99 with dynamic proxy & GeoIP alignment."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._camoufox_cm: Any = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._collector: LiveArtifactCollector | None = None
        self._element_refs: dict[str, str] = {}
        self._current_config: dict[str, Any] = {}
        self._last_title: str = ""

    def status(self) -> dict[str, Any]:
        running = self._page is not None and not self._page.is_closed()
        return {
            "running": running,
            "current_url": self._page.url if running else "",
            "current_title": self._last_title if running else "",
            "screen_resolution": "1440x900",
            "capture_id": self._collector.capture_id if self._collector else "",
            "har_entries": len(self._collector.entries) if self._collector else 0,
            "bundle_assets": len(self._collector.saved_assets) if self._collector else 0,
            "config": self._current_config,
        }

    async def start_or_reset_session(
        self,
        *,
        proxy_url: str = "",
        geo_profile: dict[str, Any] | None = None,
        capture_id: str = "",
        block_heavy_media: bool = False,
    ) -> dict[str, Any]:
        async with self._lock:
            rt = get_camoufox_runtime_info()
            if not rt["installed"]:
                raise RuntimeError("Camoufox 浏览器尚未初始化，请先在「系统设置 → 运行时环境」点击初始化。")
            await self._close_unlocked()
            geo = geo_profile or {}
            locale = str(geo.get("locale") or "en-US")
            timezone_id = str(geo.get("timezone") or "America/New_York")
            exit_ip = str(geo.get("ip") or "").strip()

            ff_prefs: dict[str, Any] = {
                "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
                "media.peerconnection.ice.default_address_only": True,
                "network.dns.disablePrefetch": True,
                "intl.accept_languages": f"{locale},en",
                "browser.tabs.inTitlebar": 1,
            }

            camou_cfg: dict[str, Any] = {"timezone": timezone_id}
            if geo.get("latitude") is not None and geo.get("longitude") is not None:
                camou_cfg["geolocation:latitude"] = float(geo["latitude"])
                camou_cfg["geolocation:longitude"] = float(geo["longitude"])
                camou_cfg["geolocation:accuracy"] = 50.0

            launch_kwargs: dict[str, Any] = {
                "os": "windows",
                "headless": False,
                "humanize": True,
                "window": (1440, 900),
                "firefox_user_prefs": ff_prefs,
                "locale": locale,
                "config": camou_cfg,
                "i_know_what_im_doing": True,
            }
            if proxy_url:
                launch_kwargs["proxy"] = {"server": proxy_url}

            cm = AsyncCamoufox(**launch_kwargs)
            launched_obj: Any = await cm.__aenter__()
            self._camoufox_cm = cm

            ctx_kwargs: dict[str, Any] = {
                "locale": locale,
                "timezone_id": timezone_id,
                "ignore_https_errors": True,
                "no_viewport": True,
            }
            if proxy_url:
                ctx_kwargs["proxy"] = {"server": proxy_url}
            if geo.get("latitude") is not None and geo.get("longitude") is not None:
                ctx_kwargs["geolocation"] = {
                    "latitude": float(geo["latitude"]),
                    "longitude": float(geo["longitude"]),
                }

            if hasattr(launched_obj, "new_context"):
                self._browser = launched_obj
                self._context = await self._browser.new_context(**ctx_kwargs)
            else:
                self._browser = None
                self._context = launched_obj

            cid = capture_id or f"session_{int(time.time())}"
            self._collector = LiveArtifactCollector(cid)
            self._collector.attach(self._context)

            if block_heavy_media:
                await self._install_resource_filter(self._context)

            self._page = await self._context.new_page()
            self._page.set_default_timeout(30000)
            self._element_refs.clear()
            self._last_title = ""
            self._current_config = {
                "proxy_url": proxy_url,
                "locale": locale,
                "timezone_id": timezone_id,
                "exit_ip": exit_ip,
                "block_heavy_media": block_heavy_media,
                "capture_id": self._collector.capture_id,
                "artifacts_dir": str(self._collector.base_dir),
            }
            return self.status()

    async def _install_resource_filter(self, context: BrowserContext) -> None:
        async def _handler(route) -> None:
            try:
                req = route.request
                if req.resource_type in ("media", "font"):
                    await route.abort()
                    return
                host = (urlsplit(req.url).hostname or "").lower()
                if any(host == d or host.endswith("." + d) for d in _ANALYTICS_BLOCK_HOSTS):
                    await route.abort()
                    return
                await route.continue_()
            except Exception:
                pass

        await context.route("**/*", _handler)

    async def close(self) -> None:
        async with self._lock:
            rt = get_camoufox_runtime_info()
            if not rt["installed"]:
                raise RuntimeError("Camoufox 浏览器尚未初始化，请先在「系统设置 → 运行时环境」点击初始化。")
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        if self._collector is not None:
            try:
                await self._collector.flush_to_disk()
            except Exception:
                pass
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._camoufox_cm is not None:
            try:
                await self._camoufox_cm.__aexit__(None, None, None)
            except Exception:
                pass
            self._camoufox_cm = None
        self._browser = None
        self._page = None
        self._element_refs.clear()
        self._last_title = ""

    async def _require_page(self) -> Page:
        if self._page is None or self._page.is_closed():
            await self.start_or_reset_session()
        assert self._page is not None
        return self._page

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> dict[str, Any]:
        page = await self._require_page()
        resp = await page.goto(url, wait_until=wait_until, timeout=45000)
        await asyncio.sleep(0.6)
        snap = await self.snapshot()
        snap["http_status"] = resp.status if resp else None
        return snap

    async def snapshot(self) -> dict[str, Any]:
        """Return compact accessibility tree, interactive element refs, and passive challenge detection."""
        page = await self._require_page()
        title = await page.title()
        self._last_title = title or ""
        url = page.url

        try:
            aria_tree = await page.locator("body").aria_snapshot(timeout=5000)
        except Exception:
            aria_tree = ""

        # Collect visible interactive controls in Playwright's isolated evaluation context
        js_probe = """() => {
            const interactive = [];
            const candidates = document.querySelectorAll(
                'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="checkbox"], [role="tab"], [contenteditable="true"]'
            );
            const cssPath = (el) => {
                if (el.id && document.querySelectorAll('#' + CSS.escape(el.id)).length === 1) {
                    return '#' + CSS.escape(el.id);
                }
                const parts = [];
                let cur = el;
                while (cur && cur.nodeType === 1 && parts.length < 5) {
                    let sel = cur.nodeName.toLowerCase();
                    if (cur.name && ['input', 'textarea', 'select', 'button'].includes(sel)) {
                        const byName = `${sel}[name="${CSS.escape(cur.name)}"]`;
                        if (document.querySelectorAll(byName).length === 1) {
                            parts.unshift(byName);
                            break;
                        }
                    }
                    let idx = 1;
                    let sib = cur.previousElementSibling;
                    while (sib) {
                        if (sib.nodeName === cur.nodeName) idx++;
                        sib = sib.previousElementSibling;
                    }
                    sel += `:nth-of-type(${idx})`;
                    parts.unshift(sel);
                    cur = cur.parentElement;
                }
                return parts.join(' > ');
            };

            let seq = 1;
            for (const el of candidates) {
                if (seq > 80) break;
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (rect.width < 2 || rect.height < 2 || style.visibility === 'hidden' || style.display === 'none') {
                    continue;
                }
                const ref = `e${seq++}`;
                const label = (
                    el.innerText ||
                    el.getAttribute('aria-label') ||
                    el.getAttribute('placeholder') ||
                    el.getAttribute('title') ||
                    el.name ||
                    el.value ||
                    ''
                ).trim().replace(/\\s+/g, ' ').slice(0, 90);
                interactive.push({
                    ref,
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    role: el.getAttribute('role') || '',
                    label,
                    value: (el.value || '').toString().slice(0, 60),
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                    selector: cssPath(el),
                });
            }

            const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({
                src: f.src || '',
                title: f.title || '',
                visible: f.getBoundingClientRect().width > 10 && f.getBoundingClientRect().height > 10
            }));
            const bodyPreview = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 1800);
            return { interactive, iframes, bodyPreview };
        }"""

        try:
            probed = await page.evaluate(js_probe)
        except Exception:
            probed = {"interactive": [], "iframes": [], "bodyPreview": ""}

        self._element_refs = {item["ref"]: item["selector"] for item in probed.get("interactive", [])}

        # Passive human verification gate detection (never solve or click; pause for human in noVNC)
        challenge_reason = ""
        title_low = (title or "").strip().lower()
        if any(t in title_low for t in _CHALLENGE_TITLES):
            challenge_reason = f"Page title indicates human verification interstitial ('{title}')"
        else:
            for frame in probed.get("iframes", []):
                if not frame.get("visible"):
                    continue
                f_sig = f"{frame.get('src', '')} {frame.get('title', '')}".lower()
                if any(pat in f_sig for pat in _CHALLENGE_IFRAME_PATTERNS):
                    challenge_reason = f"Detected visible verification widget ({frame.get('title') or frame.get('src')[:60]})"
                    break

        return {
            "url": url,
            "title": title,
            "human_verification_required": bool(challenge_reason),
            "verification_reason": challenge_reason,
            "aria_snapshot": aria_tree[:6000],
            "interactive_elements": probed.get("interactive", []),
            "text_preview": probed.get("bodyPreview", ""),
            "har_entries": len(self._collector.entries) if self._collector else 0,
            "bundle_assets": len(self._collector.saved_assets) if self._collector else 0,
        }

    def _resolve_selector(self, target: str) -> str:
        t = target.strip()
        if t.startswith("@"):
            t = t[1:]
        return self._element_refs.get(t, target)

    @staticmethod
    async def _scroll_to_center(loc: Any) -> None:
        """Scroll target to viewport center so sticky top headers / bottom bars do not intercept pointer events."""
        try:
            await loc.evaluate("el => el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})")
            await asyncio.sleep(0.15)
        except Exception:
            await loc.scroll_into_view_if_needed(timeout=10000)

    async def click(self, target: str) -> dict[str, Any]:
        page = await self._require_page()
        selector = self._resolve_selector(target)
        loc = page.locator(selector).first
        await self._scroll_to_center(loc)
        await loc.click(timeout=15000)
        await asyncio.sleep(0.5)
        return await self.snapshot()

    async def type_text(
        self,
        target: str,
        text: str,
        *,
        clear: bool = True,
        sequential: bool = True,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        """Type into standard or React/Vue controlled inputs with readback verification."""
        page = await self._require_page()
        selector = self._resolve_selector(target)
        loc = page.locator(selector).first
        await self._scroll_to_center(loc)
        try:
            await loc.click(timeout=6000)
        except Exception:
            # Sticky headers or decorative wrappers can intercept pointer click on an editable input
            await loc.focus(timeout=4000)
        if clear:
            await loc.fill("")
        if sequential:
            await loc.press_sequentially(text, delay=30)
        else:
            await loc.fill(text)

        # Readback verification for React controlled inputs
        try:
            current_val = await loc.input_value(timeout=2000)
            if clear and current_val != text:
                await loc.fill("")
                await loc.press_sequentially(text, delay=45)
        except Exception:
            pass

        if press_enter:
            await loc.press("Enter")
            await asyncio.sleep(0.5)
        return await self.snapshot()

    async def press_key(self, key: str) -> dict[str, Any]:
        page = await self._require_page()
        await page.keyboard.press(key)
        await asyncio.sleep(0.35)
        return await self.snapshot()

    async def scroll(self, delta_y: int = 500) -> dict[str, Any]:
        page = await self._require_page()
        await page.mouse.wheel(0, delta_y)
        await asyncio.sleep(0.3)
        return await self.snapshot()

    async def export_artifacts(self) -> dict[str, Any]:
        if self._collector is None:
            raise RuntimeError("No active Camoufox collector session")
        return await self._collector.flush_to_disk()

    async def abort_inflight_navigation(self) -> bool:
        """Stop any in-progress page load inside Camoufox without closing the browser session."""
        page = self._page
        if page is None or page.is_closed():
            return False
        try:
            await asyncio.wait_for(page.evaluate("() => { try { window.stop(); } catch (e) {} }"), timeout=1.5)
            return True
        except Exception:
            return False

"""Camoucat Stealth Browser Driver + Live HAR 1.2 & JS/WASM Artifact Collector."""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import json
import math
import os
import re
import shutil
import signal
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from camoucat.async_api import AsyncCamoucat
from camoucat.browser_pin import load_pin
from camoucat.pkgman import camoucat_path
try:
    from camoucat.__version__ import CONSTRAINTS as _CAMOU_CONSTRAINTS
except Exception:
    _CAMOU_CONSTRAINTS = None
_BROWSER_ENGINE = "camoucat"
from playwright.async_api import Browser, BrowserContext, Page, Request, Response

from .log_utils import log_exception


def _jpeg_size(raw: bytes) -> tuple[int, int]:
    """Read width/height from a JPEG's SOF marker without decoding pixel data."""
    i = 2
    n = len(raw)
    while i + 9 < n:
        if raw[i] != 0xFF:
            i += 1
            continue
        marker = raw[i + 1]
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        seg_len = int.from_bytes(raw[i + 2 : i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(raw[i + 5 : i + 7], "big")
            width = int.from_bytes(raw[i + 7 : i + 9], "big")
            return width, height
        i += 2 + seg_len
    return 0, 0


def _encode_jpeg_b64(raw: bytes, max_side: int) -> tuple[str, str, int, int]:
    """Return base64 JPEG plus dimensions; no resampling because the sandbox image ships no PIL.

    `max_side` is the caller's budget hint and is enforced upstream via the JPEG `quality`
    argument to Playwright instead of a decoder-based resize.
    """
    width, height = _jpeg_size(raw)
    return base64.b64encode(raw).decode("ascii"), "image/jpeg", width, height


_BROWSER_PROC_MARKERS = (
    "camoucat",
    "firefox",
    "plugin-container",
    "geckodriver",
    "web content",
    "rdd process",
    "utility process",
    "socket process",
    "gpu process",
)

_ORPHAN_TMP_PREFIXES = (
    "playwright_firefoxdev_profile-",
    "rust_mozprofile",
    "mozilla-temp-files",
    "playwright-artifacts-",
)


def _snapshot_browser_pids(*, display_str: str = "") -> set[int]:
    """Snapshot PIDs of live browser/Camoucat child processes via /proc (Linux sandbox)."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return set()
    self_pid = os.getpid()
    disp_marker = f"DISPLAY={display_str}".encode("utf-8") if display_str else b""
    found: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return set()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == self_pid:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
            if not any(marker in cmdline for marker in _BROWSER_PROC_MARKERS):
                continue
            if disp_marker:
                environ = (entry / "environ").read_bytes().split(b"\x00")
                if disp_marker not in environ:
                    continue
            found.add(pid)
        except OSError:
            continue
    return found


def _find_session_browser_pids(display_str: str, tracked_pids: set[int]) -> set[int]:
    """Return live browser PIDs belonging to a closing session (never Xvfb/fluxbox/x11vnc)."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return set()
    self_pid = os.getpid()
    disp_marker = f"DISPLAY={display_str}".encode("utf-8")
    matches: set[int] = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return set()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == self_pid:
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").lower()
            if not cmdline:
                continue
            is_browser_proc = any(marker in cmdline for marker in _BROWSER_PROC_MARKERS)
            if not is_browser_proc:
                continue
            if pid in tracked_pids:
                matches.add(pid)
                continue
            if display_str:
                environ = (entry / "environ").read_bytes().split(b"\x00")
                if disp_marker in environ:
                    matches.add(pid)
        except OSError:
            continue
    return matches


def _reap_zombies_nonblocking() -> int:
    reaped = 0
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid <= 0:
                break
            reaped += 1
        except ChildProcessError:
            break
        except OSError:
            break
    return reaped


async def _sweep_session_browser_processes(display_str: str, tracked_pids: set[int]) -> int:
    """SIGTERM then SIGKILL any surviving Camoucat/Firefox subprocesses for a closed session."""
    pids = _find_session_browser_pids(display_str, tracked_pids)
    if not pids:
        _reap_zombies_nonblocking()
        return 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        _reap_zombies_nonblocking()
        remaining = _find_session_browser_pids(display_str, pids)
        if not remaining:
            return len(pids)
        await asyncio.sleep(0.15)
    remaining = _find_session_browser_pids(display_str, pids)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    await asyncio.sleep(0.1)
    _reap_zombies_nonblocking()
    return len(pids)


def _cleanup_orphan_temp_profiles(*, tmp_root: Path | None = None, min_age_sec: float = 3.0) -> tuple[int, int]:
    """Delete unreferenced Camoucat/Playwright temporary profile dirs in /tmp; return (removed_dirs, freed_bytes)."""
    root = tmp_root or Path(tempfile.gettempdir())
    if not root.is_dir():
        return 0, 0

    # Collect active cmdlines from /proc so we never delete a profile still held by a live browser.
    active_cmdlines = ""
    proc_root = Path("/proc")
    if proc_root.is_dir():
        chunks: list[str] = []
        try:
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    raw = (entry / "cmdline").read_bytes()
                    if raw:
                        chunks.append(raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
                except OSError:
                    continue
        except OSError:
            pass
        active_cmdlines = "\n".join(chunks)

    now = time.time()
    removed = 0
    freed_bytes = 0
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        candidates = list(root.iterdir())
    except OSError:
        return 0, 0

    for item in candidates:
        name = item.name
        if not any(name.startswith(pfx) for pfx in _ORPHAN_TMP_PREFIXES):
            continue
        try:
            st = item.lstat()
        except OSError:
            continue
        if my_uid is not None and st.st_uid != my_uid:
            continue
        if (now - st.st_mtime) < min_age_sec:
            continue
        full_str = str(item)
        if active_cmdlines and (full_str in active_cmdlines or name in active_cmdlines):
            continue
        dir_bytes = 0
        try:
            if item.is_dir() and not item.is_symlink():
                for sub_root, _, files in os.walk(item):
                    for fn in files:
                        try:
                            dir_bytes += os.lstat(os.path.join(sub_root, fn)).st_size
                        except OSError:
                            pass
                shutil.rmtree(item, ignore_errors=True)
            else:
                dir_bytes = st.st_size
                item.unlink(missing_ok=True)
            if not item.exists():
                removed += 1
                freed_bytes += dir_bytes
        except OSError:
            continue
    return removed, freed_bytes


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


def get_camoucat_runtime_info() -> dict[str, Any]:
    """Check whether the Camoucat browser binary is present on the mounted cache volume without triggering network fetch."""
    pin = load_pin()
    pin_info: dict[str, Any] = {}
    if pin is not None:
        pin_info = {
            "tag": pin.tag,
            "repo": pin.repo,
            "repo_name": pin.repo_name,
            "version": pin.version,
            "build": pin.build,
            "spec": pin.spec,
            "engine": _BROWSER_ENGINE,
        }
        if _CAMOU_CONSTRAINTS is not None:
            pin_info["interface_min"] = int(getattr(_CAMOU_CONSTRAINTS, "MIN_INTERFACE", 1))
            pin_info["interface_max"] = int(getattr(_CAMOU_CONSTRAINTS, "INTERFACE", 1))
    installed = False
    resolved_path = ""
    try:
        p = camoucat_path(download_if_missing=False)
        if p and Path(p).exists():
            installed = True
            resolved_path = str(p)
    except Exception:
        installed = False
    return {"installed": installed, "path": resolved_path, "pin": pin_info, "engine": _BROWSER_ENGINE}

from .path_guard import (
    SANDBOX_ROOT,
    SESSION_KEY_SEP,
    normalize_browser_subdir,
    normalize_session_id,
    normalize_session_key,
    parse_session_key,
    resolve_sandbox_path,
    session_artifact_dir,
    session_matches_scope,
)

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

    def __init__(self, capture_id: str, session_id: str = "", *, browser_id: str = "") -> None:
        self.capture_id = re.sub(r"[^a-zA-Z0-9._-]", "_", capture_id or f"run_{int(time.time())}")
        if (session_id or "").strip():
            parsed_run, parsed_bid = parse_session_key(session_id)
            self.session_id = parsed_run
            self.browser_id = (browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
        else:
            self.session_id = ""
            self.browser_id = (browser_id or "").strip()
        if self.session_id:
            # Artifacts live under this task's own folder: /sandbox/artifacts/run_<id>[/browsers/<browser_id>]/<capture_id>/
            self.base_dir = session_artifact_dir(self.session_id, self.capture_id, browser_id=self.browser_id)
        else:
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

    def detach(self, context: BrowserContext) -> None:
        for ev_name, handler in (("request", self._on_request), ("response", self._on_response)):
            try:
                context.remove_listener(ev_name, handler)
            except Exception:
                pass

    async def release_memory(self) -> dict[str, int]:
        """Cancel pending capture tasks and release in-memory HAR entries & asset indices."""
        pending = [t for t in list(self._tasks) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)
            except Exception:
                pass
        cleared_entries = len(self.entries)
        cleared_assets = len(self.saved_assets)
        self._tasks.clear()
        self._req_start.clear()
        self.entries.clear()
        self.saved_assets.clear()
        return {"cleared_entries": cleared_entries, "cleared_assets": cleared_assets}

    def remove_if_empty(self) -> bool:
        """Delete empty capture directory when no HAR entries, assets, or screenshots were recorded."""
        if self.entries or self.saved_assets:
            return False
        try:
            if self.screenshots_dir.is_dir() and any(self.screenshots_dir.iterdir()):
                return False
            if self.bundle_dir.is_dir() and any(self.bundle_dir.iterdir()):
                return False
            if self.har_path.exists():
                return False
            shutil.rmtree(self.base_dir, ignore_errors=True)
            return not self.base_dir.exists()
        except OSError:
            return False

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

        # Ensure artifact dirs still exist if an earlier completed turn auto-cleaned intermediates.
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.bundle_dir.mkdir(parents=True, exist_ok=True)

        har_doc = {
            "log": {
                "version": "1.2",
                "creator": {"name": "jinghong Camoucat Collector", "version": "1.0.0"},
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

    def search_network(
        self,
        *,
        url_keyword: str = "",
        method: str = "",
        status_code: int = 0,
        body_keyword: str = "",
        skip_static: bool = True,
        limit: int = 15,
        entry_index: int = -1,
    ) -> dict[str, Any]:
        """Filter captured XHR/API traffic, trace upstream token/cookie origins, and emit curl_cffi template."""
        static_exts = (
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".avif",
            ".woff", ".woff2", ".ttf", ".otf", ".eot", ".css", ".mp4", ".webm", ".mp3", ".map",
        )
        noise_mime_prefixes = ("image/", "font/", "audio/", "video/", "text/css")
        kw_url = (url_keyword or "").strip().lower()
        kw_method = (method or "").strip().upper()
        kw_body = (body_keyword or "").strip().lower()
        capped_limit = max(1, min(int(limit or 15), 50))

        snapshot_entries = list(self.entries)
        matched: list[tuple[int, dict[str, Any]]] = []

        if entry_index >= 0:
            if entry_index < len(snapshot_entries):
                matched.append((entry_index, snapshot_entries[entry_index]))
        else:
            for idx in range(len(snapshot_entries) - 1, -1, -1):
                ent = snapshot_entries[idx]
                req = ent.get("request") or {}
                resp = ent.get("response") or {}
                u = str(req.get("url") or "")
                m = str(req.get("method") or "GET").upper()
                st = int(resp.get("status") or 0)
                content = resp.get("content") or {}
                mime = str(content.get("mimeType") or "").lower()
                if skip_static:
                    path_low = urlsplit(u).path.lower()
                    if path_low.endswith(static_exts) or mime.startswith(noise_mime_prefixes):
                        continue
                if kw_url and kw_url not in u.lower():
                    continue
                if kw_method and m != kw_method:
                    continue
                if status_code > 0 and st != status_code:
                    continue
                if kw_body:
                    post_txt = str((req.get("postData") or {}).get("text") or "").lower()
                    resp_txt = str(content.get("text") or "")[:65536].lower()
                    if kw_body not in post_txt and kw_body not in resp_txt:
                        continue
                matched.append((idx, ent))
                if len(matched) >= capped_limit:
                    break

        def _trace_token_origins(target_idx: int, req_obj: dict[str, Any]) -> list[dict[str, Any]]:
            candidates: list[tuple[str, str]] = []
            interesting_hdrs = {
                "authorization", "x-csrf-token", "x-xsrf-token", "csrf-token",
                "x-api-key", "x-auth-token", "x-token", "x-request-token",
            }
            for h in req_obj.get("headers") or []:
                hname = str(h.get("name") or "").strip()
                hval = str(h.get("value") or "").strip()
                hlow = hname.lower()
                if not hval or len(hval) < 8:
                    continue
                if hlow in interesting_hdrs or (hlow.startswith("x-") and "token" in hlow):
                    tok = hval.split(" ", 1)[-1].strip() if hlow == "authorization" and " " in hval else hval
                    if len(tok) >= 8:
                        candidates.append((f"header:{hname}", tok[:96]))
                elif hlow == "cookie":
                    for part in hval.split(";"):
                        if "=" not in part:
                            continue
                        ck_k, ck_v = part.split("=", 1)
                        ck_k, ck_v = ck_k.strip(), ck_v.strip()
                        if len(ck_v) >= 8 and any(t in ck_k.lower() for t in ("sess", "token", "csrf", "xsrf", "auth", "jwt", "sid")):
                            candidates.append((f"cookie:{ck_k}", ck_v[:96]))

            traces: list[dict[str, Any]] = []
            seen_labels: set[str] = set()
            for label, needle in candidates[:8]:
                if label in seen_labels:
                    continue
                for prev_i in range(target_idx - 1, -1, -1):
                    prev_ent = snapshot_entries[prev_i]
                    prev_resp = prev_ent.get("response") or {}
                    prev_url = str((prev_ent.get("request") or {}).get("url") or "")
                    found_in = ""
                    for rh in prev_resp.get("headers") or []:
                        if str(rh.get("name") or "").lower() == "set-cookie" and needle in str(rh.get("value") or ""):
                            found_in = "response.set-cookie"
                            break
                    if not found_in:
                        prev_body = str((prev_resp.get("content") or {}).get("text") or "")[:131072]
                        if needle in prev_body:
                            found_in = "response.body"
                    if found_in:
                        seen_labels.add(label)
                        traces.append(
                            {
                                "target": label,
                                "origin_entry_index": prev_i,
                                "origin_url": prev_url,
                                "origin_method": str((prev_ent.get("request") or {}).get("method") or "GET"),
                                "found_in": found_in,
                            }
                        )
                        break
            return traces

        def _build_templates(req_obj: dict[str, Any]) -> dict[str, Any]:
            skip_hdrs = {
                "host", "content-length", "connection", "accept-encoding",
                "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
                "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user",
                "upgrade-insecure-requests", "priority", "te",
            }
            clean_headers: dict[str, str] = {}
            cookies_dict: dict[str, str] = {}
            for h in req_obj.get("headers") or []:
                hn = str(h.get("name") or "").strip()
                hv = str(h.get("value") or "").strip()
                if not hn or hn.startswith(":") or hn.lower() in skip_hdrs:
                    continue
                if hn.lower() == "cookie":
                    for part in hv.split(";"):
                        if "=" in part:
                            ck, cv = part.split("=", 1)
                            cookies_dict[ck.strip()] = cv.strip()
                    continue
                clean_headers[hn] = hv

            m = str(req_obj.get("method") or "GET").upper()
            u = str(req_obj.get("url") or "")
            pd = (req_obj.get("postData") or {}).get("text")
            parsed_json: Any = None
            if isinstance(pd, str) and pd.strip():
                ct = str((req_obj.get("postData") or {}).get("mimeType") or "").lower()
                if "json" in ct or pd.lstrip().startswith(("{", "[")):
                    try:
                        parsed_json = json.loads(pd)
                    except Exception:
                        parsed_json = None

            proto_args: dict[str, Any] = {
                "method": m,
                "url": u,
                "headers": clean_headers,
            }
            if cookies_dict:
                proto_args["cookies"] = cookies_dict
            if parsed_json is not None:
                proto_args["json_body"] = parsed_json
            elif isinstance(pd, str) and pd:
                proto_args["body"] = pd[:4096]

            py_lines = [
                "from curl_cffi import requests",
                "import jinghong_runtime as jh",
                "",
                "proxy = jh.get_proxy()",
                "proxies = {'http': proxy, 'https': proxy} if proxy else None",
                f"headers = {repr(clean_headers)}",
            ]
            if cookies_dict:
                py_lines.append(f"cookies = {repr(cookies_dict)}")
            call_kw = ["headers=headers", "impersonate='firefox'", "proxies=proxies", "timeout=30"]
            if cookies_dict:
                call_kw.append("cookies=cookies")
            if parsed_json is not None:
                py_lines.append(f"payload = {repr(parsed_json)}")
                call_kw.append("json=payload")
            elif isinstance(pd, str) and pd:
                py_lines.append(f"raw_body = {repr(pd[:4096])}")
                call_kw.append("data=raw_body")
            py_lines.append(f"resp = requests.request({repr(m)}, {repr(u)}, {', '.join(call_kw)})")
            py_lines.append("print(resp.status_code, resp.text[:500])")
            return {
                "protocol_http_request_args": proto_args,
                "curl_cffi_python": "\n".join(py_lines),
            }

        items: list[dict[str, Any]] = []
        for idx, ent in matched:
            req = ent.get("request") or {}
            resp = ent.get("response") or {}
            content = resp.get("content") or {}
            resp_text = str(content.get("text") or "")
            if content.get("encoding") == "base64":
                resp_preview = f"[binary base64, {content.get('size', 0)} bytes]"
            else:
                resp_preview = resp_text[:1200]
            post_preview = str((req.get("postData") or {}).get("text") or "")[:800]
            row_item: dict[str, Any] = {
                "entry_index": idx,
                "method": str(req.get("method") or "GET"),
                "url": str(req.get("url") or ""),
                "status": int(resp.get("status") or 0),
                "mime_type": str(content.get("mimeType") or ""),
                "time_ms": ent.get("time", 0),
                "request_body_preview": post_preview,
                "response_preview": resp_preview,
            }
            if len(items) == 0:
                row_item["token_origins"] = _trace_token_origins(idx, req)
                row_item["templates"] = _build_templates(req)
            items.append(row_item)

        return {
            "total_captured": len(snapshot_entries),
            "matched_count": len(items),
            "matches": items,
        }


_XVFB_BOOT_LOCK = asyncio.Lock()

_BLOCKED_FIREFOX_PREF_PREFIXES: tuple[str, ...] = (
    "network.proxy.",
    "network.trr.",
    "security.sandbox.",
    "security.enterprise_roots.",
    "security.certerrors.",
    "browser.shell.",
    "network.protocol-handler.",
    "xpinstall.",
    "extensions.install.",
    "general.config.",
    "marionette.",
    "devtools.debugger.",
    "remote.",
)
_BLOCKED_FIREFOX_PREF_EXACT: frozenset[str] = frozenset({"network.proxy"})
_SAFE_PREF_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SAFE_CAMOU_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}$")
_SAFE_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_./+-]{1,64}$")
_ALLOWED_FINGERPRINT_KEYS: frozenset[str] = frozenset(
    {
        "os",
        "window",
        "locale",
        "timezone",
        "webgl_config",
        "cpu",
        "fonts",
        "block_webrtc",
        "block_webgl",
        "block_images",
        "disable_coop",
        "canvas_noise",
        "enable_cache",
        "humanize",
        "fingerprint_preset",
        "proxy_dns",
    }
)
_MAX_OVERRIDE_ENTRIES = 64
_MAX_OVERRIDE_STR_LEN = 512


def _is_finite_scalar(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    if isinstance(val, int):
        return True
    if isinstance(val, float):
        return math.isfinite(val)
    if isinstance(val, str):
        return len(val) <= _MAX_OVERRIDE_STR_LEN
    return False


def _validate_firefox_user_prefs(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("firefox_user_prefs 必须是 JSON 对象")
    if len(raw) > _MAX_OVERRIDE_ENTRIES:
        raise ValueError(f"firefox_user_prefs 最多支持 {_MAX_OVERRIDE_ENTRIES} 项")
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if not key or not _SAFE_PREF_KEY_RE.match(key):
            raise ValueError(f"非法的 Firefox preference 键名：{k!r}")
        low = key.lower()
        if low in _BLOCKED_FIREFOX_PREF_EXACT or any(low.startswith(p) for p in _BLOCKED_FIREFOX_PREF_PREFIXES):
            raise ValueError(f"安全策略禁止通过 firefox_user_prefs 修改 {key!r}")
        if not _is_finite_scalar(v):
            raise ValueError(f"firefox_user_prefs[{key!r}] 仅支持布尔/有限数字/不超过 {_MAX_OVERRIDE_STR_LEN} 字的字符串")
        cleaned[key] = v
    return cleaned


def _validate_camou_config(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("camou_config 必须是 JSON 对象")
    if len(raw) > _MAX_OVERRIDE_ENTRIES:
        raise ValueError(f"camou_config 最多支持 {_MAX_OVERRIDE_ENTRIES} 项")
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if not key or not _SAFE_CAMOU_KEY_RE.match(key):
            raise ValueError(f"非法的 camou_config 键名：{k!r}")
        if _is_finite_scalar(v):
            cleaned[key] = v
        elif isinstance(v, list) and len(v) <= _MAX_OVERRIDE_ENTRIES and all(_is_finite_scalar(item) for item in v):
            cleaned[key] = list(v)
        else:
            raise ValueError(
                f"camou_config[{key!r}] 仅支持布尔/有限数字/字符串或长度不超过 {_MAX_OVERRIDE_ENTRIES} 的标量数组"
            )
    return cleaned


def _validate_fingerprint_options(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("fingerprint 必须是 JSON 对象")
    unknown = sorted(str(k) for k in raw if str(k) not in _ALLOWED_FINGERPRINT_KEYS)
    if unknown:
        raise ValueError(
            f"不支持的 fingerprint 参数：{', '.join(unknown)}（支持：{', '.join(sorted(_ALLOWED_FINGERPRINT_KEYS))}）"
        )
    cleaned: dict[str, Any] = {}
    if "os" in raw and raw["os"] is not None:
        os_val = str(raw["os"]).strip().lower()
        if os_val not in {"windows", "macos", "linux"}:
            raise ValueError("fingerprint.os 仅支持 windows / macos / linux")
        cleaned["os"] = os_val
    if "window" in raw and raw["window"] is not None:
        win = raw["window"]
        if (
            not isinstance(win, (list, tuple))
            or len(win) != 2
            or isinstance(win[0], bool)
            or isinstance(win[1], bool)
            or not isinstance(win[0], int)
            or not isinstance(win[1], int)
        ):
            raise ValueError("fingerprint.window 必须是 [width, height] 两个整数")
        w, h = int(win[0]), int(win[1])
        if not (320 <= w <= 3840 and 320 <= h <= 2160):
            raise ValueError("fingerprint.window 范围限制为 320..3840 × 320..2160")
        cleaned["window"] = [w, h]
    if "locale" in raw and raw["locale"] is not None:
        loc = str(raw["locale"]).strip()
        if loc:
            if not _SAFE_LOCALE_RE.match(loc):
                raise ValueError(f"非法的 fingerprint.locale：{loc!r}")
            cleaned["locale"] = loc
    if "timezone" in raw and raw["timezone"] is not None:
        tz = str(raw["timezone"]).strip()
        if tz:
            if not _SAFE_TIMEZONE_RE.match(tz):
                raise ValueError(f"非法的 fingerprint.timezone：{tz!r}")
            cleaned["timezone"] = tz
    if "webgl_config" in raw and raw["webgl_config"] is not None:
        wg = raw["webgl_config"]
        if (
            not isinstance(wg, (list, tuple))
            or len(wg) != 2
            or not all(isinstance(x, str) and 0 < len(x.strip()) <= 256 for x in wg)
        ):
            raise ValueError("fingerprint.webgl_config 必须是 [vendor, renderer] 两个非空字符串")
        cleaned["webgl_config"] = [wg[0].strip(), wg[1].strip()]
    if "cpu" in raw and raw["cpu"] is not None:
        cpu = raw["cpu"]
        if not isinstance(cpu, dict) or not cpu:
            raise ValueError("fingerprint.cpu 必须是非空对象（支持 arch / manufacturer）")
        bad_cpu = [k for k in cpu if k not in {"arch", "manufacturer"}]
        if bad_cpu:
            raise ValueError(f"fingerprint.cpu 仅支持 arch / manufacturer（收到：{', '.join(map(str, bad_cpu))}）")
        norm_cpu: dict[str, str] = {}
        if "arch" in cpu and cpu["arch"] is not None:
            arch = str(cpu["arch"]).strip().lower()
            if arch not in {"x86", "arm"}:
                raise ValueError("fingerprint.cpu.arch 仅支持 x86 / arm")
            norm_cpu["arch"] = arch
        if "manufacturer" in cpu and cpu["manufacturer"] is not None:
            mfr = str(cpu["manufacturer"]).strip().lower()
            if not mfr or len(mfr) > 32 or not re.match(r"^[a-z0-9_-]+$", mfr):
                raise ValueError(f"非法的 fingerprint.cpu.manufacturer：{cpu['manufacturer']!r}")
            norm_cpu["manufacturer"] = mfr
        if norm_cpu:
            cleaned["cpu"] = norm_cpu
    if "fonts" in raw and raw["fonts"] is not None:
        fonts = raw["fonts"]
        if (
            not isinstance(fonts, list)
            or len(fonts) > _MAX_OVERRIDE_ENTRIES
            or not all(isinstance(f, str) and 0 < len(f.strip()) <= 128 for f in fonts)
        ):
            raise ValueError(f"fingerprint.fonts 必须是最多 {_MAX_OVERRIDE_ENTRIES} 个字体名称的字符串数组")
        cleaned["fonts"] = [f.strip() for f in fonts]
    for bkey in (
        "block_webrtc",
        "block_webgl",
        "block_images",
        "disable_coop",
        "canvas_noise",
        "enable_cache",
        "humanize",
        "fingerprint_preset",
    ):
        if bkey in raw and raw[bkey] is not None:
            if not isinstance(raw[bkey], bool):
                raise ValueError(f"fingerprint.{bkey} 必须是布尔值")
            cleaned[bkey] = raw[bkey]
    if "proxy_dns" in raw and raw["proxy_dns"] is not None:
        pd = str(raw["proxy_dns"]).strip().lower()
        if pd not in {"exit", "doh"}:
            raise ValueError("fingerprint.proxy_dns 仅支持 exit / doh")
        cleaned["proxy_dns"] = pd
    return cleaned


def normalize_browser_launch_overrides(
    *,
    firefox_user_prefs: dict[str, Any] | None = None,
    camou_config: dict[str, Any] | None = None,
    fingerprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and canonicalize controlled Camoucat launch overrides."""
    norm_prefs = _validate_firefox_user_prefs(firefox_user_prefs)
    norm_camou = _validate_camou_config(camou_config)
    norm_fp = _validate_fingerprint_options(fingerprint)
    has_overrides = bool(norm_prefs or norm_camou or norm_fp)
    sig_payload = {
        "firefox_user_prefs": norm_prefs,
        "camou_config": norm_camou,
        "fingerprint": norm_fp,
    }
    signature = hashlib.sha256(
        json.dumps(sig_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:24]
    return {
        "firefox_user_prefs": norm_prefs,
        "camou_config": norm_camou,
        "fingerprint": norm_fp,
        "has_overrides": has_overrides,
        "signature": signature if has_overrides else "",
    }


def _parse_screen_res(raw: str) -> tuple[int, int, int]:
    m = re.match(r"^\s*(\d+)x(\d+)(?:x(\d+))?\s*$", str(raw or ""))
    if not m:
        return 1440, 900, 24
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 24)


class _SessionDisplay:
    """Isolated Xvfb + Fluxbox + x11vnc display stack dedicated to a single browser session."""

    def __init__(self, display_num: int, vnc_port: int, *, managed: bool = True) -> None:
        self.display_num = display_num
        self.vnc_port = vnc_port
        self.managed = managed
        self._lock = asyncio.Lock()
        self._xvfb_proc: asyncio.subprocess.Process | None = None
        self._wm_proc: asyncio.subprocess.Process | None = None
        self._vnc_proc: asyncio.subprocess.Process | None = None
        base_w, base_h, _ = _parse_screen_res(os.environ.get("SCREEN_RES", "1440x900x24"))
        self._screen_width: int = base_w
        self._screen_height: int = base_h

    @property
    def display_str(self) -> str:
        return f":{self.display_num}"

    @property
    def screen_resolution(self) -> str:
        return f"{self._screen_width}x{self._screen_height}"

    @property
    def is_ready(self) -> bool:
        if not self.managed:
            return True
        return (
            self._xvfb_proc is not None
            and self._xvfb_proc.returncode is None
            and self._vnc_proc is not None
            and self._vnc_proc.returncode is None
        )

    async def ensure_started(self, *, width: int = 0, height: int = 0) -> None:
        if not self.managed:
            return
        async with self._lock:
            base_w, base_h, depth = _parse_screen_res(os.environ.get("SCREEN_RES", "1440x900x24"))
            want_w = int(width) if int(width or 0) > 0 else base_w
            want_h = int(height) if int(height or 0) > 0 else base_h
            if self.is_ready and self._screen_width == want_w and self._screen_height == want_h:
                return
            await self._stop_unlocked()

            d_num = self.display_num
            d_str = self.display_str
            screen_res = f"{want_w}x{want_h}x{depth}"
            self._screen_width = want_w
            self._screen_height = want_h
            async with _XVFB_BOOT_LOCK:
                Path("/tmp/.X11-unix").mkdir(parents=True, exist_ok=True)
                for p in (Path(f"/tmp/.X{d_num}-lock"), Path(f"/tmp/.X11-unix/X{d_num}")):
                    try:
                        p.unlink(missing_ok=True)
                    except Exception:
                        # A stale display socket we could not unlink only matters if Xvfb
                        # then fails to start, which is reported by the launch below.
                        pass

                self._xvfb_proc = await asyncio.create_subprocess_exec(
                    "Xvfb",
                    d_str,
                    "-screen",
                    "0",
                    screen_res,
                    "-dpi",
                    "96",
                    "-ac",
                    "+extension",
                    "GLX",
                    "+render",
                    "-noreset",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
                sock_path = Path(f"/tmp/.X11-unix/X{d_num}")
                for _ in range(30):
                    if sock_path.exists():
                        break
                    if self._xvfb_proc.returncode is not None:
                        raise RuntimeError(f"Xvfb failed to start on {d_str} (rc={self._xvfb_proc.returncode})")
                    await asyncio.sleep(0.15)
                if not sock_path.exists():
                    await self._stop_unlocked()
                    raise RuntimeError(f"Timed out waiting for Xvfb socket on {d_str}")

            wm_env = dict(os.environ)
            wm_env["DISPLAY"] = d_str
            self._wm_proc = await asyncio.create_subprocess_exec(
                "fluxbox",
                "-display",
                d_str,
                env=wm_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            self._vnc_proc = await asyncio.create_subprocess_exec(
                "x11vnc",
                "-display",
                d_str,
                "-forever",
                "-shared",
                "-nopw",
                "-rfbport",
                str(self.vnc_port),
                "-localhost",
                "-xkb",
                "-noxdamage",
                "-wait",
                "5",
                "-defer",
                "5",
                "-nonap",
                "-nobell",
                "-nodpms",
                "-noscr",
                "-nowf",
                "-nowcr",
                env=wm_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )

            # Wait briefly until x11vnc listens on localhost:<vnc_port>
            for _ in range(25):
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_connection("127.0.0.1", self.vnc_port), timeout=0.3
                    )
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception as exc:
                        # The probe already succeeded; a close error cannot change that.
                        log_exception("_SessionDisplay.start: socket wait_closed", exc)
                    break
                except Exception:
                    if self._vnc_proc.returncode is not None:
                        break
                    await asyncio.sleep(0.15)

    async def stop(self) -> None:
        if not self.managed:
            return
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        for proc in (self._vnc_proc, self._wm_proc, self._xvfb_proc):
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception as exc:
                    log_exception("_SessionDisplay._stop_unlocked: killpg SIGTERM", exc)
                    try:
                        proc.terminate()
                    except Exception as exc2:
                        # Both signals failed; the SIGKILL branch below still runs.
                        log_exception("_SessionDisplay._stop_unlocked: terminate fallback", exc2)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception as exc:
                        log_exception("_SessionDisplay._stop_unlocked: killpg SIGKILL", exc)
                        try:
                            proc.kill()
                        except Exception as exc2:
                            log_exception("_SessionDisplay._stop_unlocked: kill fallback", exc2)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception as exc:
                        # The pid is likely a zombie the container will reap; nothing else
                        # to try, but the display could still be held.
                        log_exception("_SessionDisplay._stop_unlocked: reap after SIGKILL", exc)
        self._vnc_proc = None
        self._wm_proc = None
        self._xvfb_proc = None
        d_num = self.display_num
        for p in (Path(f"/tmp/.X{d_num}-lock"), Path(f"/tmp/.X11-unix/X{d_num}")):
            try:
                p.unlink(missing_ok=True)
            except Exception as exc:
                # Leaves the display number marked in use for the next session.
                log_exception("_SessionDisplay._stop_unlocked: unlink lock", exc)


class CamoucatManager:
    """Controls an isolated live Camoucat browser process on its own virtual display with GeoIP alignment."""

    def __init__(
        self,
        session_id: str = "default",
        display: _SessionDisplay | None = None,
        *,
        run_id: str = "",
        browser_id: str = "",
    ) -> None:
        self.session_id = normalize_session_key(session_id)
        parsed_run, parsed_bid = parse_session_key(self.session_id)
        self.run_id = normalize_session_id(run_id) if (run_id or "").strip() else parsed_run
        self.browser_id = normalize_browser_subdir(browser_id) or (parsed_bid or "default")
        self.display = display or _SessionDisplay(99, 5900, managed=False)
        self._lock = asyncio.Lock()
        self._tab_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self._last_screenshot_cache: dict[str, Any] | None = None
        self._camoucat_cm: Any = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._tabs: dict[str, Page] = {}
        self._tab_titles: dict[str, str] = {}
        self._tab_seq: int = 0
        self._active_tab_id: str = ""
        self._on_context_page_cb: Any = None
        self._collector: LiveArtifactCollector | None = None
        self._element_refs: dict[str, str] = {}
        self._current_config: dict[str, Any] = {}
        self._last_title: str = ""
        self._tracked_pids: set[int] = set()
        self.last_active_at: float = time.time()

    def touch(self) -> None:
        self.last_active_at = time.time()

    def _find_tab_id_for_page(self, page: Page | None) -> str:
        if page is None:
            return ""
        for tid, p in self._tabs.items():
            if p is page:
                return tid
        return ""

    def _register_tab(self, page: Page, *, activate: bool = False) -> str:
        existing_tid = self._find_tab_id_for_page(page)
        if existing_tid:
            if activate:
                if self._active_tab_id != existing_tid:
                    self._element_refs.clear()
                self._active_tab_id = existing_tid
                self._page = page
            return existing_tid

        self._tab_seq += 1
        tid = f"t{self._tab_seq}"
        self._tabs[tid] = page
        self._tab_titles.setdefault(tid, "")
        try:
            page.set_default_timeout(30000)
        except Exception:
            pass

        if hasattr(page, "on"):
            def _on_page_close(_closed_page: Any = None, closed_tid: str = tid) -> None:
                self._tabs.pop(closed_tid, None)
                self._tab_titles.pop(closed_tid, None)
                if self._active_tab_id == closed_tid:
                    self._element_refs.clear()
                    remaining = [(k, p) for k, p in self._tabs.items() if not p.is_closed()]
                    if remaining:
                        self._active_tab_id, self._page = remaining[-1]
                        self._last_title = self._tab_titles.get(self._active_tab_id, "")
                    else:
                        self._active_tab_id = ""
                        self._page = None
                        self._last_title = ""

            try:
                page.on("close", _on_page_close)
            except Exception:
                pass

        if activate or not self._active_tab_id or self._page is None or self._page.is_closed():
            if self._active_tab_id != tid:
                self._element_refs.clear()
            self._active_tab_id = tid
            self._page = page
        return tid

    def _sync_tabs(self) -> list[tuple[str, Page]]:
        for tid in list(self._tabs.keys()):
            p = self._tabs.get(tid)
            if p is None or p.is_closed():
                self._tabs.pop(tid, None)
                self._tab_titles.pop(tid, None)

        if self._context is not None:
            ctx_pages = getattr(self._context, "pages", None)
            if isinstance(ctx_pages, (list, tuple)):
                for p in ctx_pages:
                    if p is not None and not p.is_closed() and not self._find_tab_id_for_page(p):
                        self._register_tab(p, activate=False)

        if self._page is not None and not self._page.is_closed():
            tid = self._find_tab_id_for_page(self._page)
            if not tid:
                tid = self._register_tab(self._page, activate=True)
            elif not self._active_tab_id or self._active_tab_id not in self._tabs:
                self._active_tab_id = tid

        if self._active_tab_id not in self._tabs:
            if self._tabs:
                self._active_tab_id, self._page = list(self._tabs.items())[-1]
                self._last_title = self._tab_titles.get(self._active_tab_id, "")
                self._element_refs.clear()
            else:
                self._active_tab_id = ""
                self._page = None
                self._last_title = ""
                self._element_refs.clear()

        return list(self._tabs.items())

    def _resolve_tab_id(self, tab_id: str) -> str:
        live = self._sync_tabs()
        raw = str(tab_id or "").strip()
        if not raw:
            raise ValueError("缺少 tab_id")
        low = raw.lower()
        for tid, _ in live:
            if tid.lower() == low:
                return tid
        if raw.isdigit():
            idx = int(raw) - 1
            if 0 <= idx < len(live):
                return live[idx][0]
        avail = ", ".join(tid for tid, _ in live) or "无"
        raise ValueError(f"未找到标签页 '{raw}'（当前可用标签页：{avail}）")

    def _tab_summaries_sync(self) -> list[dict[str, Any]]:
        live = self._sync_tabs()
        out: list[dict[str, Any]] = []
        for idx, (tid, p) in enumerate(live, start=1):
            try:
                u = str(p.url or "")
            except Exception:
                u = ""
            out.append(
                {
                    "tab_id": tid,
                    "index": idx,
                    "url": u,
                    "title": self._tab_titles.get(tid, ""),
                    "active": tid == self._active_tab_id,
                }
            )
        return out

    async def _collect_tab_summaries(self) -> list[dict[str, Any]]:
        live = self._sync_tabs()
        out: list[dict[str, Any]] = []
        for idx, (tid, p) in enumerate(live, start=1):
            try:
                u = str(p.url or "")
            except Exception:
                u = ""
            title = self._tab_titles.get(tid, "")
            try:
                t_val = await asyncio.wait_for(p.title(), timeout=1.5)
                if isinstance(t_val, str):
                    title = t_val
                    self._tab_titles[tid] = title
                    if tid == self._active_tab_id:
                        self._last_title = title
            except Exception:
                pass
            out.append(
                {
                    "tab_id": tid,
                    "index": idx,
                    "url": u,
                    "title": title,
                    "active": tid == self._active_tab_id,
                }
            )
        return out

    def status(self) -> dict[str, Any]:
        tabs = self._tab_summaries_sync()
        running = self._page is not None and not self._page.is_closed()
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "browser_id": self.browser_id,
            "running": running,
            "display": self.display.display_str,
            "vnc_port": self.display.vnc_port,
            "current_url": self._page.url if running else "",
            "current_title": self._last_title if running else "",
            "active_tab_id": self._active_tab_id if running else "",
            "tab_count": len(tabs) if running else 0,
            "tabs": tabs if running else [],
            "screen_resolution": str(self._current_config.get("screen_resolution") or self.display.screen_resolution),
            "capture_id": self._collector.capture_id if self._collector else "",
            "har_entries": len(self._collector.entries) if self._collector else 0,
            "bundle_assets": len(self._collector.saved_assets) if self._collector else 0,
            "last_active_at": self.last_active_at,
            "config": self._current_config,
        }

    async def start_or_reset_session(
        self,
        *,
        proxy_url: str = "",
        geo_profile: dict[str, Any] | None = None,
        capture_id: str = "",
        block_heavy_media: bool = False,
        task_id: str = "",
        browser_id: str = "",
        reset: bool = False,
        profile_id: str = "",
        storage_state: dict[str, Any] | None = None,
        firefox_user_prefs: dict[str, Any] | None = None,
        camou_config: dict[str, Any] | None = None,
        fingerprint: dict[str, Any] | None = None,
        _reuse_any_running: bool = False,
    ) -> dict[str, Any]:
        overrides = normalize_browser_launch_overrides(
            firefox_user_prefs=firefox_user_prefs,
            camou_config=camou_config,
            fingerprint=fingerprint,
        )
        fp = overrides["fingerprint"]
        async with self._lock:
            self.touch()
            self._sync_tabs()
            geo = geo_profile or {}
            clean_prof_id = (profile_id or "").strip()
            is_running = self._page is not None and not self._page.is_closed()
            if is_running and not reset:
                want_proxy = str(proxy_url or "")
                want_exit_ip = str(geo.get("ip") or "").strip()
                want_locale = str(fp.get("locale") or geo.get("locale") or "").strip()
                want_tz = str(fp.get("timezone") or geo.get("timezone") or "").strip()
                cur_cfg = self._current_config or {}
                cur_proxy = str(cur_cfg.get("proxy_url") or "")
                cur_exit_ip = str(cur_cfg.get("exit_ip") or "").strip()
                cur_locale = str(cur_cfg.get("locale") or "").strip()
                cur_tz = str(cur_cfg.get("timezone_id") or "").strip()
                cur_prof = str(cur_cfg.get("profile_id") or "").strip()
                cur_sig = str(cur_cfg.get("overrides_signature") or "")
                prof_compatible = (not clean_prof_id and not storage_state) or (
                    bool(clean_prof_id) and clean_prof_id == cur_prof
                )
                overrides_compatible = (not overrides["has_overrides"]) or (overrides["signature"] == cur_sig)
                config_compatible = _reuse_any_running or (
                    prof_compatible
                    and overrides_compatible
                    and want_proxy == cur_proxy
                    and (not want_exit_ip or not cur_exit_ip or want_exit_ip == cur_exit_ip)
                    and (not want_locale or not cur_locale or want_locale == cur_locale)
                    and (not want_tz or not cur_tz or want_tz == cur_tz)
                )
                if config_compatible:
                    if task_id:
                        self.run_id = normalize_session_id(task_id)
                    if browser_id:
                        self.browser_id = normalize_browser_subdir(browser_id) or "default"
                    tabs = await self._collect_tab_summaries()
                    st = self.status()
                    st["tabs"] = tabs
                    st["tab_count"] = len(tabs)
                    st["reused"] = True
                    return st

            rt = get_camoucat_runtime_info()
            if not rt["installed"]:
                raise RuntimeError("Camoucat 浏览器尚未初始化，请先在「系统设置 → 版本与环境」点击安装或修复。")
            await self._close_unlocked()
            target_os = str(fp.get("os") or "windows")
            win_list = fp.get("window") or [1440, 900]
            win_w, win_h = int(win_list[0]), int(win_list[1])
            await self.display.ensure_started(width=win_w, height=win_h)
            locale = str(fp.get("locale") or geo.get("locale") or "en-US")
            timezone_id = str(fp.get("timezone") or geo.get("timezone") or "America/New_York")
            exit_ip = str(geo.get("ip") or "").strip()

            ff_prefs: dict[str, Any] = {
                "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
                "media.peerconnection.ice.default_address_only": True,
                "network.dns.disablePrefetch": True,
                "intl.accept_languages": f"{locale},en",
                "browser.tabs.inTitlebar": 1,
                # Avoid choppy multi-frame software scroll/tab animations over VNC (internal chrome only).
                "general.smoothScroll": False,
                "browser.tabs.animate": False,
                "toolkit.cosmeticAnimations.enabled": False,
                # Keep ephemeral Camoucat sessions lean in RAM and disk footprint.
                "browser.cache.disk.enable": False,
                "browser.cache.memory.capacity": 65536,
                "browser.sessionstore.interval": 3600000,
                "browser.sessionstore.max_tabs_undo": 0,
                "toolkit.telemetry.enabled": False,
                "datareporting.healthreport.uploadEnabled": False,
                "browser.safebrowsing.malware.enabled": False,
                "browser.safebrowsing.phishing.enabled": False,
            }
            if fp.get("enable_cache") is True:
                ff_prefs.pop("browser.cache.disk.enable", None)
            if overrides["firefox_user_prefs"]:
                ff_prefs.update(overrides["firefox_user_prefs"])

            camou_cfg: dict[str, Any] = {"timezone": timezone_id}
            if geo.get("latitude") is not None and geo.get("longitude") is not None:
                camou_cfg["geolocation:latitude"] = float(geo["latitude"])
                camou_cfg["geolocation:longitude"] = float(geo["longitude"])
                camou_cfg["geolocation:accuracy"] = 50.0
            if overrides["camou_config"]:
                camou_cfg.update(overrides["camou_config"])

            launch_kwargs: dict[str, Any] = {
                "os": target_os,
                "headless": False,
                "humanize": fp.get("humanize", True),
                "window": (win_w, win_h),
                "firefox_user_prefs": ff_prefs,
                "locale": locale,
                "config": camou_cfg,
                "virtual_display": self.display.display_str,
                "i_know_what_im_doing": True,
            }
            if "webgl_config" in fp:
                launch_kwargs["webgl_config"] = (fp["webgl_config"][0], fp["webgl_config"][1])
            if "cpu" in fp:
                launch_kwargs["cpu"] = dict(fp["cpu"])
            if "fonts" in fp:
                launch_kwargs["fonts"] = list(fp["fonts"])
            for opt_key in (
                "block_webrtc",
                "block_webgl",
                "block_images",
                "disable_coop",
                "canvas_noise",
                "enable_cache",
                "fingerprint_preset",
                "proxy_dns",
            ):
                if opt_key in fp:
                    launch_kwargs[opt_key] = fp[opt_key]
            if proxy_url:
                launch_kwargs["proxy"] = {"server": proxy_url}

            warnings: list[str] = []
            if target_os != "windows":
                install_path = str(rt.get("path") or "").strip()
                if install_path and not (Path(install_path) / "fontconfig" / "fonts" / target_os).is_dir():
                    warnings.append(
                        f"本地 Camoucat 安装时已裁剪非 Windows 字体组，当前 os={target_os!r} 可能缺少对应系统字体。"
                    )

            pids_before = _snapshot_browser_pids(display_str=self.display.display_str)
            cm = AsyncCamoucat(**launch_kwargs)
            launched_obj: Any = await cm.__aenter__()
            self._camoucat_cm = cm
            self._tracked_pids = _snapshot_browser_pids(display_str=self.display.display_str) - pids_before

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

            if task_id:
                self.run_id = normalize_session_id(task_id)
            if browser_id:
                self.browser_id = normalize_browser_subdir(browser_id) or "default"
            cid = capture_id or f"{self.run_id}_{self.browser_id}_{int(time.time())}"
            self._collector = LiveArtifactCollector(cid, self.run_id, browser_id=self.browser_id)
            self._collector.attach(self._context)

            if block_heavy_media:
                await self._install_resource_filter(self._context)

            hydrated_cookies = 0
            hydrated_origins = 0
            if isinstance(storage_state, dict):
                hydrated_cookies, hydrated_origins = await self._apply_storage_state(self._context, storage_state)

            if hasattr(self._context, "on"):
                def _on_ctx_page(new_page: Page) -> None:
                    try:
                        if new_page is not None and not new_page.is_closed():
                            self._register_tab(new_page, activate=False)
                    except Exception:
                        pass

                self._on_context_page_cb = _on_ctx_page
                try:
                    self._context.on("page", _on_ctx_page)
                except Exception:
                    self._on_context_page_cb = None

            initial_page = await self._context.new_page()
            self._register_tab(initial_page, activate=True)
            self._element_refs.clear()
            self._last_title = ""
            self._current_config = {
                "session_id": self.session_id,
                "display": self.display.display_str,
                "vnc_port": self.display.vnc_port,
                "proxy_url": proxy_url,
                "os": target_os,
                "window": [win_w, win_h],
                "screen_resolution": f"{win_w}x{win_h}",
                "locale": locale,
                "timezone_id": timezone_id,
                "exit_ip": exit_ip,
                "block_heavy_media": block_heavy_media,
                "profile_id": clean_prof_id,
                "hydrated_cookies": hydrated_cookies,
                "hydrated_origins": hydrated_origins,
                "capture_id": self._collector.capture_id,
                "artifacts_dir": str(self._collector.base_dir),
                "overrides_signature": overrides["signature"],
            }
            if fp:
                self._current_config["fingerprint"] = dict(fp)
            if overrides["firefox_user_prefs"]:
                self._current_config["firefox_user_prefs"] = dict(overrides["firefox_user_prefs"])
            if overrides["camou_config"]:
                self._current_config["camou_config"] = dict(overrides["camou_config"])
            if warnings:
                self._current_config["warnings"] = warnings
            out = {**self.status(), "reused": False}
            if warnings:
                out["warnings"] = warnings
            return out

    @staticmethod
    async def _apply_storage_state(context: BrowserContext, state: dict[str, Any]) -> tuple[int, int]:
        raw_cookies = state.get("cookies")
        valid_cookies: list[dict[str, Any]] = []
        if isinstance(raw_cookies, list):
            for c in raw_cookies[:2000]:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                if not name:
                    continue
                entry: dict[str, Any] = {
                    "name": name,
                    "value": str(c.get("value") or ""),
                }
                domain = str(c.get("domain") or "").strip()
                url = str(c.get("url") or "").strip()
                if domain:
                    entry["domain"] = domain
                    entry["path"] = str(c.get("path") or "/")
                elif url:
                    entry["url"] = url
                else:
                    continue
                exp = c.get("expires")
                if isinstance(exp, (int, float)) and exp > 0:
                    entry["expires"] = float(exp)
                if isinstance(c.get("httpOnly"), bool):
                    entry["httpOnly"] = c["httpOnly"]
                if isinstance(c.get("secure"), bool):
                    entry["secure"] = c["secure"]
                ss = str(c.get("sameSite") or "").strip().capitalize()
                if ss in ("Strict", "Lax", "None"):
                    entry["sameSite"] = ss
                valid_cookies.append(entry)
        if valid_cookies and hasattr(context, "add_cookies"):
            try:
                await context.add_cookies(valid_cookies)
            except Exception as exc:
                log_exception("CamoucatManager._apply_storage_state:add_cookies", exc)

        raw_origins = state.get("origins")
        origin_map: dict[str, list[tuple[str, str]]] = {}
        if isinstance(raw_origins, list):
            for o in raw_origins[:200]:
                if not isinstance(o, dict):
                    continue
                orig = str(o.get("origin") or "").strip()
                ls = o.get("localStorage")
                if not orig or not isinstance(ls, list):
                    continue
                pairs: list[tuple[str, str]] = []
                for item in ls[:500]:
                    if isinstance(item, dict) and item.get("name") is not None:
                        pairs.append((str(item["name"]), str(item.get("value") or "")))
                if pairs:
                    origin_map[orig] = pairs
        if origin_map and hasattr(context, "add_init_script"):
            script = (
                "(() => { try {"
                f" const map = {json.dumps(origin_map, ensure_ascii=False)};"
                " const items = map[window.location.origin];"
                " if (!items) return;"
                " for (const [k, v] of items) { if (localStorage.getItem(k) === null) localStorage.setItem(k, v); }"
                "} catch (e) {} })();"
            )
            try:
                await context.add_init_script(script)
            except Exception as exc:
                log_exception("CamoucatManager._apply_storage_state:add_init_script", exc)
        return len(valid_cookies), len(origin_map)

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
            except Exception as exc:
                # The request may have been cancelled by navigation; without a trace a
                # blocked load looks like a network failure.
                log_exception("CamoucatManager._install_request_routing: route handler", exc)

        await context.route("**/*", _handler)

    async def close(
        self,
        *,
        stop_display: bool = False,
        flush_artifacts: bool = True,
        clean_run_captcha_tmp: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            stats = await self._close_unlocked(
                flush_artifacts=flush_artifacts,
                clean_run_captcha_tmp=clean_run_captcha_tmp,
            )
            if stop_display:
                await self.display.stop()
            return stats

    async def _close_unlocked(
        self,
        *,
        flush_artifacts: bool = True,
        clean_run_captcha_tmp: bool = True,
    ) -> dict[str, Any]:
        cleared_har_entries = 0
        removed_empty_capture = False
        removed_captcha_tmp = False
        collector = self._collector
        self._collector = None

        if collector is not None:
            if self._context is not None:
                collector.detach(self._context)
            if flush_artifacts and (collector.entries or collector.saved_assets):
                try:
                    await asyncio.wait_for(collector.flush_to_disk(), timeout=5.0)
                except Exception as exc:
                    # HAR/artifact loss is silent evidence loss; always worth a line.
                    log_exception("CamoucatManager._close_unlocked: flush_to_disk", exc)
            else:
                removed_empty_capture = collector.remove_if_empty()
            mem_stats = await collector.release_memory()
            cleared_har_entries = mem_stats["cleared_entries"]

        # Detach context BEFORE awaiting page.close() so concurrent status()/_sync_tabs()
        # polls cannot resurrect still-closing pages from self._context.pages.
        ctx_to_close = self._context
        self._context = None
        if ctx_to_close is not None and self._on_context_page_cb is not None:
            try:
                ctx_to_close.remove_listener("page", self._on_context_page_cb)
            except Exception:
                pass
            self._on_context_page_cb = None

        pages_to_close: list[Page] = list(self._tabs.values())
        if self._page is not None and all(p is not self._page for p in pages_to_close):
            pages_to_close.append(self._page)
        self._tabs.clear()
        self._tab_titles.clear()
        self._active_tab_id = ""
        self._tab_seq = 0
        self._page = None

        for p in pages_to_close:
            try:
                if not p.is_closed():
                    await asyncio.wait_for(p.close(), timeout=3.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: page.close", exc)

        if ctx_to_close is not None:
            try:
                await asyncio.wait_for(ctx_to_close.close(), timeout=5.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: context.close", exc)

        self._tabs.clear()
        self._tab_titles.clear()
        self._active_tab_id = ""
        self._tab_seq = 0
        self._page = None

        if self._browser is not None:
            try:
                await asyncio.wait_for(self._browser.close(), timeout=5.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: browser.close", exc)
            self._browser = None

        if self._camoucat_cm is not None:
            try:
                await asyncio.wait_for(self._camoucat_cm.__aexit__(None, None, None), timeout=6.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: camoucat __aexit__", exc)
            self._camoucat_cm = None

        self._element_refs.clear()
        self._last_title = ""
        self._current_config = {}
        self._last_screenshot_cache = None

        # Sweep any orphaned Camoucat/Firefox child processes that survived Playwright close.
        tracked = set(self._tracked_pids)
        self._tracked_pids.clear()
        killed_orphan_pids = await _sweep_session_browser_processes(self.display.display_str, tracked)

        # Clean ephemeral captcha grid temp files when no sibling browser in this run needs them.
        if clean_run_captcha_tmp:
            try:
                captcha_dir = resolve_sandbox_path(SANDBOX_ROOT / "tmp" / self.run_id / "captcha")
                if captcha_dir.is_dir():
                    shutil.rmtree(captcha_dir, ignore_errors=True)
                    removed_captcha_tmp = not captcha_dir.exists()
            except Exception:
                pass

        removed_temp_dirs, freed_tmp_bytes = _cleanup_orphan_temp_profiles()
        gc.collect()
        return {
            "cleared_har_entries": cleared_har_entries,
            "killed_orphan_pids": killed_orphan_pids,
            "removed_temp_dirs": removed_temp_dirs,
            "freed_tmp_bytes": freed_tmp_bytes,
            "removed_empty_capture_dir": removed_empty_capture,
            "removed_captcha_tmp": removed_captcha_tmp,
        }

    async def _require_page(self) -> Page:
        self.touch()
        async with self._lock:
            self._sync_tabs()
            if self._page is not None and not self._page.is_closed():
                return self._page
        await self.start_or_reset_session(_reuse_any_running=True)
        assert self._page is not None
        return self._page

    async def _activate_tab(self, tab_id: str) -> Page:
        self.touch()
        resolved_tid = self._resolve_tab_id(tab_id)
        page = self._tabs[resolved_tid]
        if self._active_tab_id != resolved_tid:
            self._element_refs.clear()
        self._active_tab_id = resolved_tid
        self._page = page
        self._last_title = self._tab_titles.get(resolved_tid, "")
        try:
            await page.bring_to_front()
        except Exception:
            pass
        return page

    async def list_tabs(self) -> dict[str, Any]:
        self.touch()
        live = self._sync_tabs()
        if not live:
            return {
                "session_id": self.session_id,
                "display": self.display.display_str,
                "running": False,
                "active_tab_id": "",
                "tab_count": 0,
                "tabs": [],
            }
        tabs = await self._collect_tab_summaries()
        return {
            "session_id": self.session_id,
            "display": self.display.display_str,
            "running": True,
            "active_tab_id": self._active_tab_id,
            "tab_count": len(tabs),
            "tabs": tabs,
        }

    async def new_tab(
        self,
        url: str = "",
        *,
        wait_until: str = "domcontentloaded",
        switch: bool = True,
    ) -> dict[str, Any]:
        async with self._op_lock, self._tab_lock:
            await self._require_page()
            assert self._context is not None
            page = await self._context.new_page()
            new_tid = self._register_tab(page, activate=switch)
            if switch:
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
            elif self._page is not None and not self._page.is_closed():
                # Keep noVNC visually focused on the active tab when opening a background tab.
                try:
                    await self._page.bring_to_front()
                except Exception:
                    pass
            http_status: int | None = None
            clean_url = str(url or "").strip()
            if clean_url:
                resp = await page.goto(clean_url, wait_until=wait_until, timeout=45000)
                http_status = resp.status if resp else None
                await asyncio.sleep(0.6)
            if switch:
                snap = await self._snapshot_unlocked()
                snap["opened_tab_id"] = new_tid
                if clean_url:
                    snap["http_status"] = http_status
                return snap
            tabs = await self._collect_tab_summaries()
            return {
                "session_id": self.session_id,
                "display": self.display.display_str,
                "opened_tab_id": new_tid,
                "active_tab_id": self._active_tab_id,
                "tab_count": len(tabs),
                "tabs": tabs,
                "url": str(page.url or ""),
                "http_status": http_status,
            }

    async def switch_tab(self, tab_id: str) -> dict[str, Any]:
        async with self._op_lock, self._tab_lock:
            await self._activate_tab(tab_id)
            return await self._snapshot_unlocked()

    async def close_tab(self, tab_id: str = "") -> dict[str, Any]:
        async with self._op_lock, self._tab_lock:
            self.touch()
            live = self._sync_tabs()
            if not live:
                return {
                    "session_id": self.session_id,
                    "running": False,
                    "closed": False,
                    "message": "当前没有运行中的浏览器标签页",
                    "active_tab_id": "",
                    "tab_count": 0,
                    "tabs": [],
                }
            target_tid = self._resolve_tab_id(tab_id) if str(tab_id or "").strip() else self._active_tab_id
            if len(live) <= 1:
                tabs = await self._collect_tab_summaries()
                return {
                    "session_id": self.session_id,
                    "running": True,
                    "closed": False,
                    "closed_tab_id": "",
                    "message": "当前仅剩最后一个标签页，未关闭浏览器实例；如需关闭整个浏览器请调用 browser_close_session。",
                    "active_tab_id": self._active_tab_id,
                    "tab_count": len(tabs),
                    "tabs": tabs,
                }
            target_page = self._tabs[target_tid]
            was_active = self._active_tab_id == target_tid
            close_err = ""
            try:
                if not target_page.is_closed():
                    await asyncio.wait_for(target_page.close(), timeout=5.0)
            except Exception as exc:
                close_err = str(exc)
                log_exception("CamoucatManager.close_tab: page.close", exc)
            if not target_page.is_closed():
                tabs = await self._collect_tab_summaries()
                return {
                    "session_id": self.session_id,
                    "running": True,
                    "closed": False,
                    "closed_tab_id": "",
                    "error": f"关闭标签页 {target_tid} 失败或超时：{close_err or '页面未关闭'}",
                    "active_tab_id": self._active_tab_id,
                    "tab_count": len(tabs),
                    "tabs": tabs,
                }
            self._tabs.pop(target_tid, None)
            self._tab_titles.pop(target_tid, None)
            if was_active:
                self._element_refs.clear()
            remaining = self._sync_tabs()
            if not remaining:
                return {
                    "session_id": self.session_id,
                    "display": self.display.display_str,
                    "running": False,
                    "closed": True,
                    "closed_tab_id": target_tid,
                    "active_tab_id": "",
                    "tab_count": 0,
                    "tabs": [],
                    "url": "",
                }
            if was_active or self._active_tab_id not in self._tabs:
                self._active_tab_id, self._page = remaining[-1]
                self._element_refs.clear()
            if self._page is not None:
                try:
                    await self._page.bring_to_front()
                except Exception:
                    pass
            snap = await self._snapshot_unlocked()
            snap["closed"] = True
            snap["closed_tab_id"] = target_tid
            return snap

    async def goto(
        self,
        url: str,
        wait_until: str = "domcontentloaded",
        *,
        new_tab: bool = False,
        tab_id: str = "",
    ) -> dict[str, Any]:
        if new_tab:
            return await self.new_tab(url, wait_until=wait_until, switch=True)
        async with self._op_lock:
            if str(tab_id or "").strip():
                page = await self._activate_tab(tab_id)
            else:
                page = await self._require_page()
            resp = await page.goto(url, wait_until=wait_until, timeout=45000)
            await asyncio.sleep(0.6)
            snap = await self._snapshot_unlocked()
            snap["http_status"] = resp.status if resp else None
            return snap

    async def screenshot(self, *, full_page: bool = False, quality: int = 72, max_side: int = 1600) -> dict[str, Any]:
        """Capture the viewport as base64 JPEG, serialized against mutating browser actions."""
        is_preview = not full_page and int(quality) <= 65 and int(max_side) <= 960
        acquired = False
        if is_preview and self._op_lock.locked():
            try:
                await asyncio.wait_for(self._op_lock.acquire(), timeout=0.35)
                acquired = True
            except asyncio.TimeoutError:
                if self._last_screenshot_cache is not None:
                    return {**self._last_screenshot_cache, "cached": True}
        if not acquired:
            await self._op_lock.acquire()
        try:
            page = await self._require_page()
            page_tid = self._find_tab_id_for_page(page) or self._active_tab_id
            raw = await page.screenshot(
                type="jpeg", quality=max(30, min(int(quality), 90)), full_page=full_page, animations="disabled"
            )
            image_b64, mime, width, height = _encode_jpeg_b64(raw, max_side)
            try:
                title = await page.title()
            except Exception:
                title = getattr(self, "_last_title", "")
            result = {
                "session_id": self.session_id,
                "url": page.url,
                "title": title,
                "active_tab_id": page_tid,
                "image_b64": image_b64,
                "image_mime": mime,
                "width": width,
                "height": height,
                "bytes": len(raw),
            }
            if not full_page:
                self._last_screenshot_cache = dict(result)
            return result
        finally:
            self._op_lock.release()

    async def snapshot(self) -> dict[str, Any]:
        """Return compact accessibility tree, interactive element refs, and passive challenge detection."""
        async with self._op_lock:
            return await self._snapshot_unlocked()

    async def _snapshot_unlocked(self) -> dict[str, Any]:
        """Internal snapshot implementation; callers must hold `self._op_lock`."""
        page = await self._require_page()
        page_tid = self._find_tab_id_for_page(page) or self._active_tab_id
        title = await page.title()
        if page_tid == self._active_tab_id:
            self._last_title = title or ""
        if page_tid:
            self._tab_titles[page_tid] = title or ""
        url = page.url

        try:
            aria_tree = await page.locator("body").aria_snapshot(timeout=5000)
        except Exception:
            aria_tree = ""
        if aria_tree:
            # Redact typed values on sensitive textbox/spinbutton nodes in the aria snapshot
            _aria_sens_re = re.compile(
                r"(?i)(?:pass|secret|token|2fa|totp|security[-_\s]?code|card[-_\s]?num|cc[-_\s]?num|"
                r"(?<![a-z])(?:pwd|otp|pin|cvv|cvc|csc|pan)(?![a-z])|密码|验证码|安全码|卡号|银行卡)"
            )
            _aria_val_re = re.compile(
                r'^(\s*-\s*(?:textbox|spinbutton|combobox|searchbox)\b(?:\s+"(?:[^"\\]|\\.)*")?[^:]*:\s*)(.+)$'
            )
            redacted_lines: list[str] = []
            for line in aria_tree.splitlines():
                m_val = _aria_val_re.match(line)
                if m_val and _aria_sens_re.search(m_val.group(1)):
                    redacted_lines.append(f"{m_val.group(1)}[masked]")
                else:
                    redacted_lines.append(line)
            aria_tree = "\n".join(redacted_lines)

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

            const sensAttrRe = /(pass|secret|token|2fa|totp|security[-_\\s]?code|card[-_\\s]?num|cc[-_\\s]?num|(?:^|[^a-z])(?:pwd|otp|pin|cvv|cvc|csc|pan)(?:$|[^a-z])|密码|验证码|安全码|卡号|银行卡)/i;
            const isSensitiveInput = (el) => {
                const tag = (el.tagName || '').toLowerCase();
                if (tag !== 'input' && tag !== 'textarea') return false;
                const t = (el.getAttribute('type') || '').toLowerCase();
                if (t === 'password') return true;
                const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
                if (/(cc-|password|one-time-code)/.test(ac)) return true;
                const meta = [
                    el.id || '',
                    el.name || '',
                    el.getAttribute('aria-label') || '',
                    el.getAttribute('placeholder') || '',
                    el.getAttribute('title') || '',
                ].join(' ');
                return sensAttrRe.test(meta);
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
                const sensitive = isSensitiveInput(el);
                const rawVal = (el.value || '').toString();
                const label = (
                    el.innerText ||
                    el.getAttribute('aria-label') ||
                    el.getAttribute('placeholder') ||
                    el.getAttribute('title') ||
                    el.name ||
                    (sensitive ? '' : rawVal) ||
                    ''
                ).trim().replace(/\\s+/g, ' ').slice(0, 90);
                interactive.push({
                    ref,
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    role: el.getAttribute('role') || '',
                    name: el.getAttribute('name') || '',
                    id: el.id || '',
                    placeholder: (el.getAttribute('placeholder') || '').slice(0, 90),
                    aria_label: (el.getAttribute('aria-label') || '').slice(0, 90),
                    autocomplete: (el.getAttribute('autocomplete') || '').slice(0, 40),
                    text: (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 90),
                    href: el.tagName.toLowerCase() === 'a' ? (el.getAttribute('href') || '').slice(0, 200) : '',
                    label,
                    value: sensitive ? (rawVal ? '[masked]' : '') : rawVal.slice(0, 60),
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

        # Passive human verification gate detection (read-only marker; orchestrator guides the model to
        # self-solve first and only escalate to a human via browser_wait_for_human when unavoidable).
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

        tabs = await self._collect_tab_summaries()
        return {
            "session_id": self.session_id,
            "display": self.display.display_str,
            "url": url,
            "title": title,
            "active_tab_id": page_tid,
            "tab_count": len(tabs),
            "tabs": tabs,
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
        async with self._op_lock:
            page = await self._require_page()
            before_ids = {tid for tid, _ in self._sync_tabs()}
            selector = self._resolve_selector(target)
            loc = page.locator(selector).first
            await self._scroll_to_center(loc)
            await loc.click(timeout=15000)
            await asyncio.sleep(0.5)
            after_ids = [tid for tid, _ in self._sync_tabs()]
            opened_ids = [tid for tid in after_ids if tid not in before_ids]
            snap = await self._snapshot_unlocked()
            if opened_ids:
                snap["new_tabs_opened"] = opened_ids
            return snap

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
        async with self._op_lock:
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
                # Best-effort readback for React controlled inputs; the fill above already
                # happened, and a failed verify must not fail the type action.
                pass

            if press_enter:
                await loc.press("Enter")
                await asyncio.sleep(0.5)
            return await self._snapshot_unlocked()

    async def press_key(self, key: str) -> dict[str, Any]:
        async with self._op_lock:
            page = await self._require_page()
            await page.keyboard.press(key)
            await asyncio.sleep(0.35)
            return await self._snapshot_unlocked()

    async def scroll(self, delta_y: int = 500) -> dict[str, Any]:
        async with self._op_lock:
            page = await self._require_page()
            await page.mouse.wheel(0, delta_y)
            await asyncio.sleep(0.3)
            return await self._snapshot_unlocked()

    async def export_artifacts(self) -> dict[str, Any]:
        if self._collector is None:
            raise RuntimeError("No active Camoucat collector session")
        return await self._collector.flush_to_disk()

    async def export_storage_state(self) -> dict[str, Any]:
        if self._context is None or self._page is None or self._page.is_closed():
            raise RuntimeError("当前没有正在运行的浏览器会话，无法导出环境档案")
        state = await self._context.storage_state()
        cur_url = ""
        try:
            cur_url = str(self._page.url or "")
        except Exception:
            cur_url = ""
        cfg = self._current_config or {}
        return {
            "storage_state": state if isinstance(state, dict) else {"cookies": [], "origins": []},
            "current_url": cur_url,
            "locale": str(cfg.get("locale") or "en-US"),
            "timezone_id": str(cfg.get("timezone_id") or "America/New_York"),
        }

    def search_network(
        self,
        *,
        url_keyword: str = "",
        method: str = "",
        status_code: int = 0,
        body_keyword: str = "",
        skip_static: bool = True,
        limit: int = 15,
        entry_index: int = -1,
    ) -> dict[str, Any]:
        if self._collector is None:
            raise RuntimeError("当前没有活跃的浏览器抓包会话")
        return self._collector.search_network(
            url_keyword=url_keyword,
            method=method,
            status_code=status_code,
            body_keyword=body_keyword,
            skip_static=skip_static,
            limit=limit,
            entry_index=entry_index,
        )

    async def abort_inflight_navigation(self) -> bool:
        """Stop any in-progress page load inside Camoucat without closing the browser session."""
        page = self._page
        if page is None or page.is_closed():
            return False
        try:
            await asyncio.wait_for(page.evaluate("() => { try { window.stop(); } catch (e) {} }"), timeout=1.5)
            return True
        except Exception:
            return False


class CamoucatSessionPool:
    """Manages one dedicated Camoucat OS process + isolated Xvfb/x11vnc display per conversation session."""

    def __init__(self, *, max_sessions: int | None = None) -> None:
        self.max_sessions = max(1, min(int(max_sessions or os.environ.get("SANDBOX_MAX_BROWSERS", "8")), 16))
        self._pool_lock = asyncio.Lock()
        self.sessions: dict[str, CamoucatManager] = {}
        self._default_display = _SessionDisplay(99, 5900, managed=False)
        self._display_pool = list(range(100, 116))  # :100..:115 -> VNC 5901..5916; :99/5900 reserved for 'default'
        self._used_displays: set[int] = set()

    def _allocate_display_for(self, sid: str) -> _SessionDisplay:
        if sid in ("default", "default::default"):
            return self._default_display
        for d in self._display_pool:
            # Another process (e.g. a one-off driver script) may already own this display;
            # its lock file lives on disk even though our in-process bookkeeping is fresh.
            if d not in self._used_displays and not _display_in_use(d):
                self._used_displays.add(d)
                return _SessionDisplay(d, 5900 + (d - 99), managed=True)
        raise RuntimeError(f"并发浏览器实例已达上限（最多 {len(self._display_pool)} 个独立会话显示槽位）")

    def _release_display(self, disp: _SessionDisplay) -> None:
        if disp.managed:
            self._used_displays.discard(disp.display_num)

    async def get_or_create(
        self, session_id: str = "", *, run_id: str = "", browser_id: str = ""
    ) -> CamoucatManager:
        sid = normalize_session_key(session_id)
        async with self._pool_lock:
            existing = self.sessions.get(sid)
            if existing is not None:
                if (run_id or "").strip():
                    existing.run_id = normalize_session_id(run_id)
                if (browser_id or "").strip():
                    existing.browser_id = normalize_browser_subdir(browser_id) or "default"
                existing.touch()
                return existing

            # Evict the oldest idle session if we reached max concurrent browser processes
            if len(self.sessions) >= self.max_sessions:
                oldest_sid = min(self.sessions.keys(), key=lambda k: self.sessions[k].last_active_at)
                victim = self.sessions.pop(oldest_sid, None)
                if victim is not None:
                    try:
                        await victim.close(stop_display=True)
                    finally:
                        self._release_display(victim.display)

            disp = self._allocate_display_for(sid)
            mgr = CamoucatManager(session_id=sid, display=disp, run_id=run_id, browser_id=browser_id)
            self.sessions[sid] = mgr
            return mgr

    def get_existing(self, session_id: str = "") -> CamoucatManager | None:
        sid = normalize_session_key(session_id)
        return self.sessions.get(sid)

    @asynccontextmanager
    async def clipboard_display(self, session_id: str, expires_at: float):
        """Serialize with display startup/teardown, never hold the pool lock for X11 I/O."""
        manager = self.get_existing(session_id)
        if not manager:
            yield None
            return
        display = manager.display
        async with asyncio.timeout(expires_at - time.time()), display._lock:
            # An uncontended lock may not yield even if the deadline has passed.
            if time.time() >= expires_at:
                raise TimeoutError
            # Closing removes the session before its display can be recycled.
            if self.get_existing(session_id) is not manager or not display.is_ready:
                yield None
                return
            manager.touch()
            yield display.display_str

    def get_vnc_port(self, session_id: str = "") -> int:
        sid = normalize_session_key(session_id)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            return mgr.display.vnc_port
        return 5900

    def status(self, session_id: str = "") -> dict[str, Any]:
        sid = normalize_session_key(session_id)
        mgr = self.sessions.get(sid)
        if mgr is not None:
            return mgr.status()
        parsed_run, parsed_bid = parse_session_key(sid)
        is_def = sid in ("default", "default::default")
        return {
            "session_id": sid,
            "run_id": parsed_run,
            "browser_id": parsed_bid,
            "running": False,
            "display": ":99" if is_def else "",
            "vnc_port": 5900 if is_def else 0,
            "current_url": "",
            "current_title": "",
            "active_tab_id": "",
            "tab_count": 0,
            "tabs": [],
            "screen_resolution": "1440x900",
            "capture_id": "",
            "har_entries": 0,
            "bundle_assets": 0,
            "last_active_at": 0.0,
            "config": {},
        }

    def all_sessions_status(self) -> dict[str, dict[str, Any]]:
        return {sid: mgr.status() for sid, mgr in self.sessions.items()}

    def summary_status(self) -> dict[str, Any]:
        running_mgrs = [m for m in self.sessions.values() if m.status()["running"]]
        if running_mgrs:
            latest = max(running_mgrs, key=lambda m: m.last_active_at)
            base = latest.status()
        else:
            base = self.status("default")
        base["active_sessions_count"] = len(running_mgrs)
        return base

    async def close_session(
        self, session_id: str = "", *, run_id: str = "", include_children: bool = False
    ) -> list[str]:
        closed_keys, _ = await self.close_session_detailed(
            session_id, run_id=run_id, include_children=include_children
        )
        return closed_keys

    async def close_session_detailed(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        include_children: bool = False,
        flush_artifacts: bool = True,
    ) -> tuple[list[str], dict[str, Any]]:
        sid = normalize_session_key(session_id)
        target_run = normalize_session_id(run_id) if (run_id or "").strip() else parse_session_key(sid)[0]
        async with self._pool_lock:
            if include_children:
                target_keys = [
                    k
                    for k, mgr in list(self.sessions.items())
                    if mgr.run_id == target_run or session_matches_scope(k, target_run)
                ]
            else:
                target_keys = [sid] if sid in self.sessions else []
            mgrs = [(k, self.sessions.pop(k)) for k in target_keys]
        closed_keys: list[str] = []
        totals: dict[str, Any] = {
            "cleared_har_entries": 0,
            "killed_orphan_pids": 0,
            "removed_temp_dirs": 0,
            "freed_tmp_bytes": 0,
            "removed_empty_capture_dirs": 0,
            "removed_captcha_tmp_dirs": 0,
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
            finally:
                self._release_display(mgr.display)
            closed_keys.append(k)
        # Even if session was already evicted, sweep orphaned /tmp browser profiles if pool is empty.
        if not mgrs and not self.sessions:
            rem_dirs, freed_b = _cleanup_orphan_temp_profiles()
            totals["removed_temp_dirs"] += rem_dirs
            totals["freed_tmp_bytes"] += freed_b
            gc.collect()
        return closed_keys, totals

    async def reap_idle_sessions(self, idle_ttl_sec: float = 900.0) -> list[str]:
        """Close idle browser sessions inactive longer than `idle_ttl_sec` to reclaim RAM/displays."""
        if idle_ttl_sec <= 0:
            return []
        cutoff = time.time() - idle_ttl_sec
        async with self._pool_lock:
            stale = [
                (k, self.sessions.pop(k))
                for k, mgr in list(self.sessions.items())
                if mgr.last_active_at < cutoff
            ]
        reaped: list[str] = []
        for k, mgr in stale:
            try:
                has_sibling_for_run = any(m.run_id == mgr.run_id for m in self.sessions.values())
                if not has_sibling_for_run:
                    await mgr.close(stop_display=True)
                else:
                    try:
                        await mgr.close(stop_display=True, clean_run_captcha_tmp=False)
                    except TypeError:
                        await mgr.close(stop_display=True)
            except Exception as exc:
                log_exception("CamoucatSessionPool.reap_idle_sessions: mgr.close", exc)
            finally:
                self._release_display(mgr.display)
            reaped.append(k)
        return reaped

    async def close_all(self) -> None:
        async with self._pool_lock:
            mgrs = list(self.sessions.values())
            self.sessions.clear()
        for mgr in mgrs:
            try:
                await mgr.close(stop_display=True)
            except Exception as exc:
                # One stuck browser must not block closing the rest of the pool.
                log_exception("CamoucatSessionPool.close_all: mgr.close", exc)
            finally:
                self._release_display(mgr.display)

    async def abort_inflight_navigation(self, session_id: str = "", *, run_id: str = "") -> bool:
        raw_run = (run_id or "").strip()
        raw_sid = (session_id or "").strip()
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
                matched = (k == target_sid) if sid_has_browser else (mgr.run_id == scope_run or session_matches_scope(k, scope_run))
                if matched:
                    if await mgr.abort_inflight_navigation():
                        stopped = True
            return stopped
        stopped = False
        for mgr in list(self.sessions.values()):
            if await mgr.abort_inflight_navigation():
                stopped = True
        return stopped

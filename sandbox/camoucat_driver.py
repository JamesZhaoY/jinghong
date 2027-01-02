"""Camoucat Stealth Browser Driver + Live HAR 1.2 & JS/WASM Artifact Collector."""

from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from camoucat.async_api import AsyncCamoucat
from camoucat.browser_pin import load_pin
from camoucat.pkgman import camoucat_path
try:
    from camoucat.fingerprints import Screen as _CamouScreen
except Exception:
    _CamouScreen = None
try:
    from camoucat.__version__ import CONSTRAINTS as _CAMOU_CONSTRAINTS
except Exception:
    _CAMOU_CONSTRAINTS = None
_BROWSER_ENGINE = "camoucat"
from playwright.async_api import Browser, BrowserContext, Page

from .browser_fingerprint import (
    FINGERPRINT_SELF_CHECK_JS,
    check_fonts_for_os,
    derive_profile_noise_seed,
    evaluate_fingerprint_diagnostics,
    extract_pinnable_fingerprint,
    resolve_locale_and_timezone,
)
from .human_input import (
    HumanizeProfile,
    bezier_path,
    click_offset_in_box,
    human_move,
    human_press_key,
    human_scroll,
    human_type,
    humanize_profile,
    normalize_humanize_level,
)
from .log_utils import log_exception


def _mask_proxy_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        if not parsed.scheme or not parsed.hostname:
            return "<configured>"
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme.lower()}://{host}{port}"
    except Exception:
        return "<configured>"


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
    pids = await asyncio.to_thread(_find_session_browser_pids, display_str, tracked_pids)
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
        remaining = await asyncio.to_thread(_find_session_browser_pids, display_str, pids)
        if not remaining:
            return len(pids)
        await asyncio.sleep(0.15)
    remaining = await asyncio.to_thread(_find_session_browser_pids, display_str, pids)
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
    session_matches_scope,
)

_ANALYTICS_BLOCK_HOSTS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adservice.google.com",
    "hotjar.com",
    "mixpanel.com",
    "segment.io",
    "clarity.ms",
    "sentry.io",
    "datadoghq.com",
    "analytics.tiktok.com",
    "bat.bing.com",
    "snap.licdn.com",
    "amplitude.com",
    "fullstory.com",
    "logrocket.com",
    "nr-data.net",
    "newrelic.com",
    "bugsnag.com",
    "incoming.telemetry.mozilla.org",
    "firefox.settings.services.mozilla.com",
    "detectportal.firefox.com",
    "push.services.mozilla.com",
    "aus5.mozilla.org",
    "shavar.services.mozilla.com",
)

_CHALLENGE_IFRAME_PATTERNS = (
    "challenges.cloudflare.com",
    "turnstile",
    "hcaptcha.com",
    "google.com/recaptcha",
    "recaptcha.net",
    "altcha",
)

_CHALLENGE_EXEMPT_HOSTS = (
    "challenges.cloudflare.com",
    "hcaptcha.com",
    "recaptcha.net",
    "arkoselabs.com",
    "funcaptcha.com",
    "geetest.com",
    "captcha-delivery.com",
    "datadome.co",
    "stripe.com",
    "js.stripe.com",
    "paypal.com",
)

_DIRECT_DOWNLOAD_EXTENSIONS = (
    ".zip",
    ".tar.gz",
    ".tgz",
    ".xz",
    ".7z",
    ".rar",
    ".apk",
    ".ipa",
    ".exe",
    ".dmg",
    ".msi",
    ".deb",
    ".rpm",
    ".iso",
    ".pkg",
    ".appimage",
    ".whl",
)
_DIRECT_DOWNLOAD_MAX_BYTES = 64 * 1024 * 1024
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
    }
)


def _is_challenge_url(url: str) -> bool:
    low = str(url or "").lower()
    if not low:
        return False
    parsed = urlsplit(low)
    host = (parsed.hostname or "").strip(".")
    if any(host == d or host.endswith("." + d) for d in _CHALLENGE_EXEMPT_HOSTS):
        return True
    if any(pat in low for pat in _CHALLENGE_IFRAME_PATTERNS):
        return True
    return False


def _is_offloadable_binary_download(req: Any, url: str) -> bool:
    if str(getattr(req, "method", "GET") or "GET").upper() != "GET":
        return False
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    path_low = (parsed.path or "").lower()
    if not any(path_low.endswith(ext) for ext in _DIRECT_DOWNLOAD_EXTENSIONS):
        return False
    req_headers = getattr(req, "headers", None) or {}
    if any(str(k).lower() == "authorization" and str(v).strip() for k, v in req_headers.items()):
        return False
    return True

_CHALLENGE_TITLES = (
    "just a moment...",
    "attention required!",
    "verify you are human",
    "security check",
)

_ACTION_OVERLAY_LABELS: frozenset[str] = frozenset({"点击", "输入", "拖拽", "按键", "滚动"})

_CAMEL_BOUNDARY_RE_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_RE_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")

_SENSITIVE_TARGET_RE = re.compile(
    r"(?i)(?:password|passwd|passphrase|passcode|secret|token|2fa|totp|"
    r"security[-_\s]?code|credit[-_\s]?card|card[-_\s]?number|card[-_\s]?num|cc[-_\s]?num|"
    r"cardnumber|card[-_\s]?holder|"
    r"(?<![a-z])(?:pass|pwd|otp|pin|cvv|cvc|csc|pan|card)(?![a-z])|"
    r"密码|验证码|安全码|卡号|银行卡)"
)

_JS_SENSITIVE_HELPER_SRC = (
    "const normSens = (s) => String(s || '')"
    ".replace(/([a-z0-9])([A-Z])/g, '$1 $2')"
    ".replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2');"
    "const sensRe = /(password|passwd|passphrase|passcode|secret|token|2fa|totp|"
    "security[-_\\s]?code|credit[-_\\s]?card|card[-_\\s]?number|card[-_\\s]?num|cc[-_\\s]?num|"
    "cardnumber|card[-_\\s]?holder|"
    "(?:^|[^a-z])(?:pass|pwd|otp|pin|cvv|cvc|csc|pan|card)(?:$|[^a-z])|"
    "密码|验证码|安全码|卡号|银行卡)/i;"
)


def _normalize_sensitive_text(text: str) -> str:
    s = str(text or "")
    if not s:
        return ""
    s = _CAMEL_BOUNDARY_RE_1.sub(r"\1 \2", s)
    s = _CAMEL_BOUNDARY_RE_2.sub(r"\1 \2", s)
    return s


def _matches_sensitive_text(text: str) -> bool:
    norm = _normalize_sensitive_text(text)
    return bool(norm and _SENSITIVE_TARGET_RE.search(norm))


def _scrub_step_error(err_text: str, secret_values: Sequence[str]) -> str:
    """Replace any non-empty secret value (raw, repr(), or JSON-escaped) with '[redacted]'."""
    out = str(err_text or "")
    if not out:
        return out
    variants: set[str] = set()
    for raw in secret_values:
        if not isinstance(raw, str) or not raw:
            continue
        variants.add(raw)
        r_val = repr(raw)
        if r_val:
            variants.add(r_val)
            if len(r_val) >= 2 and r_val[0] == r_val[-1] and r_val[0] in ("'", '"'):
                inner_r = r_val[1:-1]
                if inner_r:
                    variants.add(inner_r)
        for ensure_ascii in (True, False):
            try:
                j_val = json.dumps(raw, ensure_ascii=ensure_ascii)
            except Exception:
                continue
            if j_val:
                variants.add(j_val)
                if len(j_val) >= 2 and j_val[0] == '"' and j_val[-1] == '"':
                    inner_j = j_val[1:-1]
                    if inner_j:
                        variants.add(inner_j)
    if not variants:
        return out
    ordered = sorted(variants, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(v) for v in ordered))
    return pattern.sub("[redacted]", out)


def _build_scrubbed_exception(exc: Exception, secret_values: Sequence[str]) -> Exception:
    """Reconstruct `exc` with any secret values scrubbed from its message, or return `exc` unchanged."""
    raw_msg = str(exc)
    scrubbed = _scrub_step_error(raw_msg, secret_values)
    if scrubbed == raw_msg:
        return exc
    exc_cls = type(exc)
    try:
        rebuilt = exc_cls(scrubbed)
        rebuilt_msg = str(rebuilt)
        if rebuilt_msg == scrubbed or not any(
            isinstance(s, str) and s and s in rebuilt_msg for s in secret_values
        ):
            return rebuilt
    except Exception:
        pass
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in exc_cls.__name__.lower():
        return TimeoutError(scrubbed)
    return RuntimeError(scrubbed)


_VALID_WAIT_UNTIL: frozenset[str] = frozenset({"load", "domcontentloaded", "networkidle", "commit"})


def _validate_wait_until(wait_until: str) -> str:
    val = str(wait_until or "").strip()
    if val not in _VALID_WAIT_UNTIL:
        raise ValueError(
            f"不支持的 wait_until={wait_until!r}（仅支持：{', '.join(sorted(_VALID_WAIT_UNTIL))}）"
        )
    return val


def _is_recoverable_nav_error(exc: Exception) -> bool:
    """Return True only for timeout or navigation-aborted errors; never swallow closed/crashed pages or ValueError."""
    if isinstance(exc, (ValueError, TypeError)):
        return False
    cls_name = type(exc).__name__.lower()
    msg_low = str(exc).lower()
    fatal_markers = (
        "targetclosed",
        "target page",
        "has been closed",
        "session closed",
        "crashed",
        "connection closed",
        "disconnected",
        "browser closed",
        "context closed",
    )
    if any(m in cls_name or m in msg_low for m in fatal_markers):
        return False
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in cls_name or "timeout" in msg_low:
        return True
    abort_markers = (
        "ns_binding_aborted",
        "err_aborted",
        "aborted",
        "interrupted by another navigation",
        "frame was detached",
        "cannot navigate",
        "no history",
    )
    return any(m in msg_low for m in abort_markers)


_CHECK_EDITABLE_TARGET_JS = """el => {
    if (!el || el.nodeType !== 1) return { nonEditable: false };
    if (el.isContentEditable) return { nonEditable: false };
    const ceAttr = (el.getAttribute('contenteditable') || '').toLowerCase();
    if (ceAttr === 'true' || ceAttr === 'plaintext-only') return { nonEditable: false };
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'textarea' || tag === 'select') return { nonEditable: false };
    if (tag === 'input') {
        const t = (el.getAttribute('type') || 'text').toLowerCase();
        if (t === 'submit' || t === 'button' || t === 'image' || t === 'reset') {
            return { nonEditable: true, tag, type: t };
        }
        return { nonEditable: false };
    }
    if (tag === 'button') {
        return { nonEditable: true, tag };
    }
    if (tag === 'a' && el.hasAttribute('href')) {
        return { nonEditable: true, tag };
    }
    const role = (el.getAttribute('role') || '').toLowerCase().trim();
    if (role === 'button' || role === 'link') {
        return { nonEditable: true, tag, role };
    }
    return { nonEditable: false };
}"""

_SPECIAL_OVERLAY_KEYS: frozenset[str] = frozenset(
    {
        "enter",
        "return",
        "tab",
        "escape",
        "esc",
        "pagedown",
        "pageup",
        "home",
        "end",
        "arrowup",
        "arrowdown",
        "arrowleft",
        "arrowright",
        "up",
        "down",
        "left",
        "right",
        "backspace",
        "delete",
        "insert",
        "f1",
        "f2",
        "f3",
        "f4",
        "f5",
        "f6",
        "f7",
        "f8",
        "f9",
        "f10",
        "f11",
        "f12",
    }
)

_ACT_BATCH_ALLOWED_ACTIONS: frozenset[str] = frozenset({"click", "type", "press_key", "scroll", "wait"})

_LOCATOR_RECT_AND_SENSITIVE_JS = (
    """el => {
    const tag = (el.tagName || '').toLowerCase();
    const t = (el.getAttribute('type') || '').toLowerCase();
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
    const meta = [
        el.id || '',
        el.name || '',
        el.getAttribute('aria-label') || '',
        el.getAttribute('placeholder') || '',
        el.getAttribute('title') || '',
    ].join(' ');
    __SENSITIVE_HELPER__
    const sensitive = (tag === 'input' || tag === 'textarea' || Boolean(el.isContentEditable)) && (
        t === 'password' || /(cc-|password|one-time-code)/.test(ac) || sensRe.test(normSens(meta))
    );
    const r = el.getBoundingClientRect();
    return { x: r.left, y: r.top, width: r.width, height: r.height, sensitive };
}"""
).replace("__SENSITIVE_HELPER__", _JS_SENSITIVE_HELPER_SRC)

_CLEAR_OVERLAY_JS = """() => {
    try {
        const tk = Symbol.for('__jh_ov_t');
        if (window[tk]) {
            clearTimeout(window[tk]);
            delete window[tk];
        }
        if ('__jhOverlayTimer' in window) {
            try { clearTimeout(window.__jhOverlayTimer); } catch (e) {}
            delete window.__jhOverlayTimer;
        }
        const byId = document.getElementById('__jh_agent_overlay__');
        if (byId) byId.remove();
        document.querySelectorAll('[data-jh-overlay="1"]').forEach((n) => n.remove());
    } catch (e) {}
}"""

_FLASH_OVERLAY_JS = (
    """(opts) => {
    try {
        const ALLOWED = { '点击': 1, '输入': 1, '拖拽': 1, '按键': 1, '滚动': 1 };
        const label = opts && typeof opts.label === 'string' && ALLOWED[opts.label] ? opts.label : '';
        if (!label) return false;
        const durationMs = Math.max(150, Math.min(Number(opts.durationMs) || 650, 2000));
        const vw = Math.max(1, window.innerWidth || document.documentElement.clientWidth || 1280);
        const vh = Math.max(1, window.innerHeight || document.documentElement.clientHeight || 720);

        __SENSITIVE_HELPER__
        const isSensitiveEl = (el) => {
            if (!el || el.nodeType !== 1) return false;
            const tag = (el.tagName || '').toLowerCase();
            if (tag !== 'input' && tag !== 'textarea' && !el.isContentEditable) return false;
            const t = (el.getAttribute('type') || '').toLowerCase();
            if (t === 'password') return true;
            const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
            if (/(cc-|password|one-time-code)/.test(ac)) return true;
            const meta = [
                el.id || '', el.name || '',
                el.getAttribute('aria-label') || '',
                el.getAttribute('placeholder') || '',
                el.getAttribute('title') || ''
            ].join(' ');
            return sensRe.test(normSens(meta));
        };

        let box = null;
        if (opts.rect && Number.isFinite(opts.rect.x) && Number.isFinite(opts.rect.y)) {
            const rw = Math.max(12, Number(opts.rect.width) || 0);
            const rh = Math.max(12, Number(opts.rect.height) || 0);
            box = { x: Number(opts.rect.x), y: Number(opts.rect.y), width: rw, height: rh };
        } else if (Array.isArray(opts.start) && opts.start.length >= 2) {
            const sx = Number(opts.start[0]) || 0;
            const sy = Number(opts.start[1]) || 0;
            const hasEnd = Array.isArray(opts.end) && opts.end.length >= 2;
            const ex = hasEnd ? (Number(opts.end[0]) || sx) : sx;
            const ey = hasEnd ? (Number(opts.end[1]) || sy) : sy;
            const minX = Math.min(sx, ex);
            const minY = Math.min(sy, ey);
            const maxX = Math.max(sx, ex);
            const maxY = Math.max(sy, ey);
            box = {
                x: minX - 10,
                y: minY - 10,
                width: Math.max(24, (maxX - minX) + 20),
                height: Math.max(24, (maxY - minY) + 20),
                sx, sy, ex, ey,
            };
        } else if (label === '输入' || label === '按键' || label === '点击') {
            const active = document.activeElement;
            if (active && active !== document.body && active !== document.documentElement) {
                if (opts.checkSensitive && isSensitiveEl(active)) {
                    return false;
                } else if (typeof active.getBoundingClientRect === 'function') {
                    const r = active.getBoundingClientRect();
                    if (r.width >= 4 && r.height >= 4) {
                        box = { x: r.left, y: r.top, width: r.width, height: r.height };
                    }
                }
            }
        }
        if (!box) {
            const cx = Math.round(vw / 2);
            const cy = label === '滚动'
                ? Math.round(vh * (Number(opts.deltaY || 0) < 0 ? 0.25 : 0.75))
                : Math.round(vh / 2);
            box = { x: cx - 36, y: cy - 18, width: 72, height: 36 };
        }

        const tk = Symbol.for('__jh_ov_t');
        if (window[tk]) {
            clearTimeout(window[tk]);
            delete window[tk];
        }
        if ('__jhOverlayTimer' in window) {
            try { clearTimeout(window.__jhOverlayTimer); } catch (e) {}
            delete window.__jhOverlayTimer;
        }
        const prev = document.getElementById('__jh_agent_overlay__');
        if (prev) prev.remove();

        const root = document.createElement('div');
        root.id = '__jh_agent_overlay__';
        root.setAttribute('data-jh-overlay', '1');
        root.setAttribute('aria-hidden', 'true');
        root.setAttribute('role', 'presentation');
        root.style.cssText = 'position:fixed;top:0;left:0;width:0;height:0;overflow:visible;pointer-events:none!important;user-select:none!important;z-index:2147483646!important;';

        const bx = Math.max(2, Math.min(vw - 14, box.x - 2));
        const by = Math.max(2, Math.min(vh - 14, box.y - 2));
        const bw = Math.max(12, Math.min(vw - bx - 2, box.width + 4));
        const bh = Math.max(12, Math.min(vh - by - 2, box.height + 4));

        const frame = document.createElement('div');
        frame.setAttribute('data-jh-overlay', '1');
        frame.style.cssText =
            `position:fixed;left:${bx}px;top:${by}px;width:${bw}px;height:${bh}px;` +
            'border:2px solid #6366f1;box-shadow:0 0 0 4px rgba(99,102,241,0.22);' +
            'border-radius:6px;box-sizing:border-box;pointer-events:none!important;user-select:none!important;background:rgba(99,102,241,0.06);';
        root.appendChild(frame);

        const dotX = Number.isFinite(box.sx) ? box.sx : (bx + bw / 2);
        const dotY = Number.isFinite(box.sy) ? box.sy : (by + bh / 2);
        const dot = document.createElement('div');
        dot.setAttribute('data-jh-overlay', '1');
        dot.style.cssText =
            `position:fixed;left:${dotX}px;top:${dotY}px;width:10px;height:10px;` +
            'border-radius:9999px;background:#6366f1;box-shadow:0 0 0 4px rgba(99,102,241,0.3);' +
            'transform:translate(-50%,-50%);pointer-events:none!important;user-select:none!important;';
        root.appendChild(dot);
        try {
            if (typeof dot.animate === 'function') {
                dot.animate(
                    [
                        { transform: 'translate(-50%, -50%) scale(0.75)', opacity: 0.95 },
                        { transform: 'translate(-50%, -50%) scale(2.2)', opacity: 0 }
                    ],
                    { duration: Math.min(480, durationMs), easing: 'ease-out', fill: 'forwards' }
                );
            }
        } catch (e) {}

        if (Number.isFinite(box.ex) && Number.isFinite(box.ey)) {
            const endDot = document.createElement('div');
            endDot.setAttribute('data-jh-overlay', '1');
            endDot.style.cssText =
                `position:fixed;left:${box.ex}px;top:${box.ey}px;width:8px;height:8px;` +
                'border-radius:9999px;background:#4f46e5;border:2px solid #ffffff;' +
                'box-shadow:0 0 0 3px rgba(99,102,241,0.28);transform:translate(-50%,-50%);pointer-events:none!important;user-select:none!important;';
            root.appendChild(endDot);
        }

        const pillTop = by >= 28 ? (by - 24) : Math.min(vh - 24, by + bh + 6);
        const pillLeft = Math.max(4, Math.min(vw - 68, bx));
        const pill = document.createElement('div');
        pill.setAttribute('data-jh-overlay', '1');
        pill.textContent = label;
        pill.style.cssText =
            `position:fixed;left:${pillLeft}px;top:${pillTop}px;padding:2px 8px;` +
            'background:#4f46e5;color:#ffffff;font:600 11px/1.3 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;' +
            'border-radius:9999px;box-shadow:0 2px 6px rgba(15,23,42,0.24);white-space:nowrap;pointer-events:none!important;user-select:none!important;';
        root.appendChild(pill);

        const host = document.documentElement || document.body;
        if (!host) return false;
        host.appendChild(root);

        window[tk] = setTimeout(() => {
            try {
                const node = document.getElementById('__jh_agent_overlay__');
                if (node) node.remove();
            } catch (e) {}
            try { delete window[tk]; } catch (e) {}
        }, durationMs);
        return true;
    } catch (e) {
        return false;
    }
}"""
).replace("__SENSITIVE_HELPER__", _JS_SENSITIVE_HELPER_SRC)


from .artifact_collector import (  # noqa: E402
    LiveArtifactCollector as LiveArtifactCollector,
    _iso_now as _iso_now,
    _safe_rel_asset_path as _safe_rel_asset_path,
)
from .browser_overrides import (  # noqa: E402
    _ALLOWED_FINGERPRINT_KEYS as _ALLOWED_FINGERPRINT_KEYS,
    _BLOCKED_FIREFOX_PREF_EXACT as _BLOCKED_FIREFOX_PREF_EXACT,
    _BLOCKED_FIREFOX_PREF_PREFIXES as _BLOCKED_FIREFOX_PREF_PREFIXES,
    _MAX_OVERRIDE_ENTRIES as _MAX_OVERRIDE_ENTRIES,
    _MAX_OVERRIDE_STR_LEN as _MAX_OVERRIDE_STR_LEN,
    _is_finite_scalar as _is_finite_scalar,
    _validate_camou_config as _validate_camou_config,
    _validate_fingerprint_options as _validate_fingerprint_options,
    _validate_firefox_user_prefs as _validate_firefox_user_prefs,
    normalize_browser_launch_overrides as normalize_browser_launch_overrides,
)
from .x11_window_utils import (  # noqa: E402
    _XClientMessageEvent as _XClientMessageEvent,
    _XWindowAttributes as _XWindowAttributes,
    _activate_x11_window as _activate_x11_window,
    _find_x11_window_for_hint as _find_x11_window_for_hint,
    _get_libx11 as _get_libx11,
    _get_x11_active_window as _get_x11_active_window,
    _has_ewmh_wm as _has_ewmh_wm,
    _list_x11_client_windows as _list_x11_client_windows,
    _parse_screen_res as _parse_screen_res,
    _query_display_resolution as _query_display_resolution,
    _query_display_workarea as _query_display_workarea,
    _snap_browser_window_to_display as _snap_browser_window_to_display,
    _x11_get_string_prop as _x11_get_string_prop,
    _x11_get_ulongs_prop as _x11_get_ulongs_prop,
    _x11_get_ulongs_prop_by_atom as _x11_get_ulongs_prop_by_atom,
)

_XVFB_BOOT_LOCK = asyncio.Lock()

_EXACT_CAMOU_SCREENS: frozenset[tuple[int, int]] = frozenset(
    {
        (1280, 720),
        (1366, 768),
        (1440, 900),
        (1600, 900),
        (1680, 1050),
        (1920, 1080),
        (2560, 1440),
    }
)


class _SessionDisplay:
    """Isolated Xvfb + Fluxbox + lazy x11vnc display stack dedicated to a single browser session."""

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
        return self._xvfb_proc is not None and self._xvfb_proc.returncode is None

    @property
    def vnc_ready(self) -> bool:
        if not self.managed:
            return True
        return self._vnc_proc is not None and self._vnc_proc.returncode is None

    async def ensure_started(self, *, width: int = 0, height: int = 0) -> None:
        """Start Xvfb + Fluxbox for this session; x11vnc starts lazily via `ensure_vnc_started()`."""
        if not self.managed:
            await self._ensure_shared_display_started(width=width, height=height)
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
                for _ in range(180):
                    if sock_path.exists():
                        break
                    if self._xvfb_proc.returncode is not None:
                        raise RuntimeError(f"Xvfb failed to start on {d_str} (rc={self._xvfb_proc.returncode})")
                    await asyncio.sleep(0.025)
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
            wm_deadline = time.monotonic() + 1.0
            while time.monotonic() < wm_deadline:
                if self._wm_proc.returncode is not None:
                    break
                if await asyncio.to_thread(_has_ewmh_wm, d_str):
                    break
                await asyncio.sleep(0.03)

    async def _ensure_shared_display_started(self, *, width: int = 0, height: int = 0) -> None:
        """Self-heal the shared default display (e.g. :99) if its container Xvfb has died.

        The entrypoint starts Xvfb + Fluxbox on `:99` as background shell jobs. If Xvfb crashes or
        is killed, `/tmp/.X99-lock` and stale sockets remain while `managed=False` displays previously
        refused to restart them, causing every default browser launch to fail with 'cannot open display'.
        """
        async with self._lock:
            if shutil.which("Xvfb") is None:
                return
            if await asyncio.to_thread(_query_display_resolution, self.display_str) is not None:
                if self._wm_proc is not None and self._wm_proc.returncode is None:
                    return
                if await asyncio.to_thread(_has_ewmh_wm, self.display_str):
                    return
            base_w, base_h, depth = _parse_screen_res(os.environ.get("SCREEN_RES", "1440x900x24"))
            want_w = int(width) if int(width or 0) > 0 else base_w
            want_h = int(height) if int(height or 0) > 0 else base_h
            screen_res = f"{want_w}x{want_h}x{depth}"
            self._screen_width = want_w
            self._screen_height = want_h
            d_num = self.display_num
            d_str = self.display_str
            async with _XVFB_BOOT_LOCK:
                if await asyncio.to_thread(_query_display_resolution, d_str) is not None:
                    return
                Path("/tmp/.X11-unix").mkdir(parents=True, exist_ok=True)
                for p in (Path(f"/tmp/.X{d_num}-lock"), Path(f"/tmp/.X11-unix/X{d_num}")):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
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
                for _ in range(180):
                    if sock_path.exists() and self._xvfb_proc.returncode is None:
                        break
                    if self._xvfb_proc.returncode is not None:
                        raise RuntimeError(f"Xvfb failed to start on {d_str} (rc={self._xvfb_proc.returncode})")
                    await asyncio.sleep(0.025)
                if not sock_path.exists() or self._xvfb_proc.returncode is not None:
                    if self._xvfb_proc.returncode is None:
                        try:
                            self._xvfb_proc.kill()
                        except OSError:
                            pass
                    self._xvfb_proc = None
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
            wm_deadline = time.monotonic() + 1.0
            while time.monotonic() < wm_deadline:
                if self._wm_proc.returncode is not None:
                    break
                if await asyncio.to_thread(_has_ewmh_wm, d_str):
                    break
                await asyncio.sleep(0.03)

    async def ensure_vnc_started(self) -> int:
        """Lazily spawn x11vnc on first /websockify connection so automated runs pay zero VNC CPU."""
        if not self.managed:
            await self.ensure_started()
            if self._vnc_proc is not None and self._vnc_proc.returncode is None:
                return self.vnc_port
            async with self._lock:
                if self._vnc_proc is not None and self._vnc_proc.returncode is None:
                    return self.vnc_port
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_connection("127.0.0.1", self.vnc_port), timeout=0.3
                    )
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
                    return self.vnc_port
                except Exception:
                    pass
                d_str = self.display_str
                wm_env = dict(os.environ)
                wm_env["DISPLAY"] = d_str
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
                    "-wait",
                    "16",
                    "-defer",
                    "16",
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
                for _ in range(50):
                    if self._vnc_proc.returncode is not None:
                        break
                    try:
                        _, writer = await asyncio.wait_for(
                            asyncio.open_connection("127.0.0.1", self.vnc_port), timeout=0.2
                        )
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except Exception:
                            pass
                        break
                    except Exception:
                        await asyncio.sleep(0.05)
                return self.vnc_port
        async with self._lock:
            if self._xvfb_proc is None or self._xvfb_proc.returncode is not None:
                return 0
            if self._vnc_proc is not None and self._vnc_proc.returncode is None:
                return self.vnc_port

            d_str = self.display_str
            wm_env = dict(os.environ)
            wm_env["DISPLAY"] = d_str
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
                "-wait",
                "6",
                "-defer",
                "6",
                "-sb",
                "0",
                "-threads",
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
            for _ in range(50):
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_connection("127.0.0.1", self.vnc_port), timeout=0.3
                    )
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception as exc:
                        # The probe already succeeded; a close error cannot change that.
                        log_exception("_SessionDisplay.ensure_vnc_started: socket wait_closed", exc)
                    break
                except Exception:
                    if self._vnc_proc.returncode is not None:
                        break
                    await asyncio.sleep(0.05)
            return self.vnc_port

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
        self._last_screenshot_raw_cache: dict[str, Any] | None = None
        self._post_nav_fp_checked: bool = False
        self._static_fp_warnings: list[str] = []
        self._static_fp_mismatches: list[str] = []
        self._camoucat_cm: Any = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._tabs: dict[str, Page] = {}
        self._tab_titles: dict[str, str] = {}
        self._tab_x11_windows: dict[str, int] = {}
        self._bg_tab_tasks: set[asyncio.Task[Any]] = set()
        self._in_managed_new_page: bool = False
        self._tab_seq: int = 0
        self._active_tab_id: str = ""
        self._on_context_page_cb: Any = None
        self._collector: LiveArtifactCollector | None = None
        self._direct_http_client: httpx.AsyncClient | None = None
        self._direct_http_client_proxy: str = ""
        self._element_refs: dict[str, str] = {}
        self._sensitive_refs: set[str] = set()
        self._current_config: dict[str, Any] = {}
        self._humanize_level: int = 1
        self._last_title: str = ""
        self._tracked_pids: set[int] = set()
        self.instance_id: str = uuid.uuid4().hex
        self._created_at: float = time.time()
        self.last_active_at: float = self._created_at
        self._lifecycle_state: str = "created"
        self._starting_since: float = 0.0
        self._failed_at: float = 0.0
        self._last_error: str = ""
        self._generation: int = 1
        self._active_ops: int = 0

    def is_busy(self) -> bool:
        return bool(
            self._active_ops > 0
            or self._lock.locked()
            or self._op_lock.locked()
            or self._lifecycle_state == "closing"
            or (self._lifecycle_state == "starting" and self._lock.locked())
        )

    async def _mark_launch_failed(self, exc: BaseException) -> None:
        running = self._page is not None and not self._page.is_closed()
        if not running:
            self._lifecycle_state = "failed"
            self._starting_since = 0.0
            self._failed_at = time.time()
            self._last_error = str(exc)[:300]
            self._generation += 1
            self.touch()
            if self.display.managed:
                try:
                    await self.display.stop()
                except Exception as stop_exc:
                    log_exception("CamoucatManager._mark_launch_failed: stop display", stop_exc)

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
                    self._sensitive_refs.clear()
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
                self._tab_x11_windows.pop(closed_tid, None)
                if self._active_tab_id == closed_tid:
                    self._element_refs.clear()
                    self._sensitive_refs.clear()
                    remaining = [(k, p) for k, p in self._tabs.items() if not p.is_closed()]
                    if remaining:
                        next_tid, next_page = remaining[-1]
                        self._active_tab_id = next_tid
                        self._page = next_page
                        self._last_title = self._tab_titles.get(self._active_tab_id, "")
                        if not self._op_lock.locked() and not self._lock.locked():
                            self._schedule_bg_tab_task(self._raise_active_tab_if_unchanged(next_tid, next_page))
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
                self._sensitive_refs.clear()
            self._active_tab_id = tid
            self._page = page
            if getattr(self, "_humanize_level", 1):
                task = asyncio.ensure_future(self._install_pointer_tracker(page))
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return tid

    def _sync_tabs(self) -> list[tuple[str, Page]]:
        for tid in list(self._tabs.keys()):
            p = self._tabs.get(tid)
            if p is None or p.is_closed():
                self._tabs.pop(tid, None)
                self._tab_titles.pop(tid, None)
                self._tab_x11_windows.pop(tid, None)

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
                self._sensitive_refs.clear()
            else:
                self._active_tab_id = ""
                self._page = None
                self._last_title = ""
                self._element_refs.clear()
                self._sensitive_refs.clear()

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

    async def _collect_tab_summaries(self, *, skip_title_tids: set[str] | None = None) -> list[dict[str, Any]]:
        live = self._sync_tabs()
        skip = skip_title_tids or set()

        async def _fetch_title(tid: str, p: Page) -> str:
            cached = self._tab_titles.get(tid, "")
            if tid in skip and cached:
                return cached
            try:
                t_val = await asyncio.wait_for(p.title(), timeout=0.45)
                if isinstance(t_val, str):
                    self._tab_titles[tid] = t_val
                    if tid == self._active_tab_id:
                        self._last_title = t_val
                    return t_val
            except Exception:
                pass
            return cached

        titles = await asyncio.gather(*(_fetch_title(tid, p) for tid, p in live)) if live else []
        out: list[dict[str, Any]] = []
        for idx, ((tid, p), title) in enumerate(zip(live, titles), start=1):
            try:
                u = str(p.url or "")
            except Exception:
                u = ""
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
        raw_state = str(getattr(self, "_lifecycle_state", "") or "")
        if raw_state == "closing":
            lifecycle_state = "closing"
        elif raw_state == "failed" and not running:
            lifecycle_state = "failed"
        elif raw_state == "starting" and not running:
            lifecycle_state = "starting"
        elif raw_state == "created" and not running:
            lifecycle_state = "created"
        elif running:
            lifecycle_state = "running"
        else:
            lifecycle_state = "closed"
        cfg = self._current_config or {}
        diag = cfg.get("fingerprint_diagnostics") if isinstance(cfg.get("fingerprint_diagnostics"), dict) else {}
        public_cfg = dict(cfg)
        if "proxy_url" in public_cfg:
            public_cfg["proxy_url"] = _mask_proxy_url(str(public_cfg.get("proxy_url") or ""))
        if "direct_egress_url" in public_cfg:
            public_cfg["direct_egress_url"] = _mask_proxy_url(str(public_cfg.get("direct_egress_url") or ""))
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "browser_id": self.browser_id,
            "engine": _BROWSER_ENGINE,
            "humanize": int(getattr(self, "_humanize_level", 1)),
            "running": running,
            "instance_id": str(getattr(self, "instance_id", "") or ""),
            "lifecycle_state": lifecycle_state,
            "generation": int(getattr(self, "_generation", 1)),
            "active_ops": int(getattr(self, "_active_ops", 0)),
            "busy": bool(
                int(getattr(self, "_active_ops", 0)) > 0
                or self._lock.locked()
                or self._op_lock.locked()
            ),
            "created_at": float(getattr(self, "_created_at", self.last_active_at)),
            "starting_since": float(getattr(self, "_starting_since", 0.0)),
            "failed_at": float(getattr(self, "_failed_at", 0.0)),
            "last_error": str(getattr(self, "_last_error", "") or ""),
            "display": self.display.display_str,
            "vnc_port": self.display.vnc_port,
            "current_url": self._page.url if running else "",
            "current_title": self._last_title if running else "",
            "active_tab_id": self._active_tab_id if running else "",
            "tab_count": len(tabs) if running else 0,
            "tabs": tabs if running else [],
            "chromeless": bool(cfg.get("chromeless", True)),
            "screen_resolution": str(cfg.get("screen_resolution") or self.display.screen_resolution),
            "window_size": list(cfg["window"]) if isinstance(cfg.get("window"), list) else None,
            "screen_size": list(cfg["screen_size"]) if isinstance(cfg.get("screen_size"), list) else None,
            "fingerprint_status": str(diag.get("fingerprint_status") or ("unknown" if running else "")),
            "mismatch_fields": list(diag.get("mismatch_fields") or []),
            "geo_source": str(cfg.get("geo_source") or diag.get("geo_source") or ""),
            "profile_id": str(cfg.get("profile_id") or ""),
            "fingerprint_diagnostics": diag if running and diag else None,
            "capture_id": self._collector.capture_id if self._collector else "",
            "har_entries": len(self._collector.entries) if self._collector else 0,
            "bundle_assets": len(self._collector.saved_assets) if self._collector else 0,
            "last_active_at": self.last_active_at,
            "config": public_cfg,
        }

    async def start_or_reset_session(self, **kwargs: Any) -> dict[str, Any]:
        try:
            return await self._start_or_reset_session_impl(**kwargs)
        except BaseException as exc:
            await self._mark_launch_failed(exc)
            raise

    async def _start_or_reset_session_impl(
        self,
        *,
        proxy_url: str = "",
        geo_profile: dict[str, Any] | None = None,
        capture_id: str = "",
        block_heavy_media: bool = False,
        block_trackers: bool = False,
        direct_egress_url: str = "",
        task_id: str = "",
        browser_id: str = "",
        reset: bool = False,
        profile_id: str = "",
        storage_state: dict[str, Any] | None = None,
        firefox_user_prefs: dict[str, Any] | None = None,
        camou_config: dict[str, Any] | None = None,
        fingerprint: dict[str, Any] | None = None,
        chromeless: bool | None = None,
        humanize: Any = None,
        _reuse_any_running: bool = False,
    ) -> dict[str, Any]:
        overrides = normalize_browser_launch_overrides(
            firefox_user_prefs=firefox_user_prefs,
            camou_config=camou_config,
            fingerprint=fingerprint,
        )
        fp = overrides["fingerprint"]
        eff_humanize = humanize if humanize is not None else fp.get("humanize")
        if isinstance(eff_humanize, bool):
            self._humanize_level = 1 if eff_humanize else 0
        else:
            self._humanize_level = normalize_humanize_level(eff_humanize, default=self._humanize_level)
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
                cur_chromeless = bool(cur_cfg.get("chromeless", True))
                chromeless_ok = (chromeless is None) or (bool(chromeless) == cur_chromeless)
                prof_compatible = (not clean_prof_id and not storage_state) or (
                    bool(clean_prof_id) and clean_prof_id == cur_prof
                )
                overrides_compatible = (not overrides["has_overrides"]) or (overrides["signature"] == cur_sig)
                config_compatible = _reuse_any_running or (
                    prof_compatible
                    and overrides_compatible
                    and chromeless_ok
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
                    if isinstance(self._current_config, dict):
                        self._current_config["humanize"] = self._humanize_level
                    if self._humanize_level and self._page is not None and not self._page.is_closed():
                        try:
                            await self._install_pointer_tracker(self._page)
                        except Exception:
                            pass
                    await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
                    tabs = await self._collect_tab_summaries()
                    st = self.status()
                    st["tabs"] = tabs
                    st["tab_count"] = len(tabs)
                    st["reused"] = True
                    return st

            rt = get_camoucat_runtime_info()
            if not rt["installed"]:
                raise RuntimeError("Camoucat 浏览器尚未初始化，请先在「系统设置 → 版本与环境」点击安装或修复。")
            self._lifecycle_state = "starting"
            self._starting_since = time.time()
            self._failed_at = 0.0
            self._last_error = ""
            self._generation += 1
            self.touch()
            await self._close_unlocked()
            want_chromeless = True if chromeless is None else bool(chromeless)
            target_os = str(fp.get("os") or "windows")
            base_w, base_h, _ = _parse_screen_res(os.environ.get("SCREEN_RES", "1440x900x24"))
            win_list = fp.get("window") or [base_w, base_h]
            win_w, win_h = int(win_list[0]), int(win_list[1])
            if want_chromeless and not self.display.managed:
                actual_res = await asyncio.to_thread(_query_display_resolution, self.display.display_str)
                if actual_res is None and sys.platform == "linux" and _display_in_use(self.display.display_num):
                    actual_res = (
                        int(getattr(self.display, "_screen_width", 0) or base_w),
                        int(getattr(self.display, "_screen_height", 0) or base_h),
                    )
                if actual_res is not None and actual_res[0] >= 320 and actual_res[1] >= 240:
                    win_w, win_h = int(actual_res[0]), int(actual_res[1])
                    self.display._screen_width = win_w
                    self.display._screen_height = win_h
            await self.display.ensure_started(width=win_w, height=win_h)

            geo_res = resolve_locale_and_timezone(fp, geo, has_proxy=bool(proxy_url))
            locale = str(geo_res["locale"])
            timezone_id = str(geo_res["timezone_id"])
            geo_source = str(geo_res["geo_source"])
            exit_ip = str(geo.get("ip") or "").strip()

            accept_lang = (
                f"{locale},en"
                if locale.lower().startswith("en")
                else f"{locale},{locale.split('-', 1)[0]},en"
            )
            ff_prefs: dict[str, Any] = {
                "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
                "media.peerconnection.ice.default_address_only": True,
                "network.dns.disablePrefetch": True,
                "network.prefetch-next": False,
                "network.http.speculative-parallel-limit": 0,
                "network.predictor.enabled": False,
                "network.predictor.enable-prefetch": False,
                "browser.places.speculativeConnect.enabled": False,
                "browser.urlbar.speculativeConnect.enabled": False,
                "network.captive-portal-service.enabled": False,
                "network.connectivity-service.enabled": False,
                "app.update.enabled": False,
                "app.update.auto": False,
                "extensions.update.enabled": False,
                "extensions.blocklist.enabled": False,
                "services.settings.server": "",
                "dom.push.enabled": False,
                "intl.accept_languages": accept_lang,
                "browser.tabs.inTitlebar": 1,
                # Avoid choppy multi-frame software scroll/tab animations over VNC (internal chrome only).
                "general.smoothScroll": False,
                "browser.tabs.animate": False,
                "toolkit.cosmeticAnimations.enabled": False,
                # Keep ephemeral Camoucat sessions lean in RAM/disk while caching SPA bundles in RAM.
                "browser.cache.disk.enable": False,
                "browser.cache.memory.capacity": 131072,
                "browser.cache.memory.max_entry_size": 16384,
                "browser.sessionstore.interval": 3600000,
                "browser.sessionstore.max_tabs_undo": 0,
                "toolkit.telemetry.enabled": False,
                "toolkit.telemetry.unified": False,
                "toolkit.telemetry.server": "",
                "browser.newtabpage.activity-stream.feeds.telemetry": False,
                "browser.ping-centre.telemetry": False,
                "datareporting.healthreport.uploadEnabled": False,
                "browser.safebrowsing.malware.enabled": False,
                "browser.safebrowsing.phishing.enabled": False,
                "browser.safebrowsing.downloads.enabled": False,
                "browser.safebrowsing.downloads.remote.enabled": False,
                "browser.safebrowsing.blockedURIs.enabled": False,
                "media.autoplay.default": 5,
                "media.autoplay.blocking_policy": 2,
            }
            # Pin default CSS scale to 1:1 with the Xvfb framebuffer unless the caller explicitly
            # requests HiDPI via `window.devicePixelRatio` or `layout.css.devPixelsPerPx`. Without
            # this, Camoucat's random fingerprint occasionally picks 1.5x/1.75x scaling inside
            # 1440x900, collapsing desktop sites into 816-960px mobile layouts and causing X11 overflow.
            has_explicit_dpr = (
                "window.devicePixelRatio" in overrides["camou_config"]
                or "layout.css.devPixelsPerPx" in overrides["firefox_user_prefs"]
            )
            expected_dpr = 1.0
            if not has_explicit_dpr:
                ff_prefs["layout.css.devPixelsPerPx"] = "1"
            else:
                try:
                    raw_dpr = overrides["camou_config"].get(
                        "window.devicePixelRatio",
                        overrides["firefox_user_prefs"].get("layout.css.devPixelsPerPx", 1.0),
                    )
                    parsed_dpr = float(raw_dpr)
                    if math.isfinite(parsed_dpr) and parsed_dpr > 0:
                        expected_dpr = parsed_dpr
                except (TypeError, ValueError):
                    expected_dpr = 1.0
            if fp.get("enable_cache") is True:
                ff_prefs.pop("browser.cache.disk.enable", None)
            if want_chromeless:
                # Force window.open(..., features) popups (OAuth / 3DS / SSO) into tabs inside the single
                # kiosk window so they remain accessible and properly managed.
                ff_prefs["browser.link.open_newwindow"] = 3
                ff_prefs["browser.link.open_newwindow.restriction"] = 0
                ff_prefs["browser.link.open_newwindow.override.external"] = 3
            if overrides["firefox_user_prefs"]:
                ff_prefs.update(overrides["firefox_user_prefs"])

            camou_cfg: dict[str, Any] = {"timezone": timezone_id}
            has_geo_coords = geo.get("latitude") is not None and geo.get("longitude") is not None
            if has_geo_coords:
                camou_cfg["geolocation:latitude"] = float(geo["latitude"])
                camou_cfg["geolocation:longitude"] = float(geo["longitude"])
                camou_cfg["geolocation:accuracy"] = 50.0

            # Keep screen dimensions strictly aligned with the actual Xvfb window unless the caller
            # explicitly overrides `screen.width` / `screen.height` in `camou_config`.
            explicit_screen_override = (
                "screen.width" in overrides["camou_config"] or "screen.height" in overrides["camou_config"]
            )
            eff_screen_w = int(overrides["camou_config"].get("screen.width", win_w)) if explicit_screen_override else win_w
            eff_screen_h = int(overrides["camou_config"].get("screen.height", win_h)) if explicit_screen_override else win_h
            if not explicit_screen_override:
                camou_cfg["screen.width"] = win_w
                camou_cfg["screen.height"] = win_h
                camou_cfg["screen.availWidth"] = win_w
                camou_cfg["screen.availHeight"] = win_h
            if want_chromeless:
                if "window.outerWidth" not in overrides["camou_config"]:
                    camou_cfg["window.outerWidth"] = win_w
                if "window.outerHeight" not in overrides["camou_config"]:
                    camou_cfg["window.outerHeight"] = win_h

            # Deterministic profile-scoped seed for consistent session behavior;
            # default `canvas_noise=False` prefers real runtime rendering over high-intensity randomization.
            seed_vals = derive_profile_noise_seed(clean_prof_id, self.session_id)
            profile_seed = int(seed_vals["seed"])
            canvas_noise_enabled = bool(fp.get("canvas_noise", False))

            if overrides["camou_config"]:
                camou_cfg.update(overrides["camou_config"])

            # Disable Camoucat's built-in `myuri` Playwright wrapper unconditionally:
            # `sandbox/human_input.py` is the single unified input-humanization layer across
            # Chrome & Camoucat, preventing double-humanization when balanced/strict and ensuring
            # `humanize="off"` executes direct, zero-overhead input without hidden cursor trails.
            launch_kwargs: dict[str, Any] = {
                "os": target_os,
                "headless": False,
                "humanize": False,
                "window": (win_w, win_h),
                "firefox_user_prefs": ff_prefs,
                "locale": locale,
                "config": camou_cfg,
                "canvas_noise": canvas_noise_enabled,
                "virtual_display": self.display.display_str,
                "i_know_what_im_doing": True,
            }
            if want_chromeless:
                existing_args = launch_kwargs.get("args")
                merged_args = list(existing_args) if isinstance(existing_args, (list, tuple)) else []
                if "--kiosk" not in merged_args:
                    merged_args.append("--kiosk")
                launch_kwargs["args"] = merged_args
            if (
                _CamouScreen is not None
                and not explicit_screen_override
                and (win_w, win_h) in _EXACT_CAMOU_SCREENS
                and target_os != "macos"
            ):
                launch_kwargs["screen"] = _CamouScreen(
                    min_width=win_w, max_width=win_w, min_height=win_h, max_height=win_h
                )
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
                "enable_cache",
                "fingerprint_preset",
                "proxy_dns",
            ):
                if opt_key in fp:
                    launch_kwargs[opt_key] = fp[opt_key]
            # Single authoritative proxy source: Camoucat launch layer owns proxy; context inherits it.
            proxy_authority = "direct"
            if proxy_url:
                launch_kwargs["proxy"] = {"server": proxy_url}
                proxy_authority = "camoucat_launch"

            prior_warnings: list[str] = list(geo_res["warnings"])
            prior_mismatches: list[str] = list(geo_res["mismatch_fields"])
            font_warnings, font_mismatches = check_fonts_for_os(
                target_os,
                fp.get("fonts"),
                install_path=str(rt.get("path") or "").strip(),
            )
            prior_warnings.extend(font_warnings)
            prior_mismatches.extend(font_mismatches)

            pids_before = await asyncio.to_thread(_snapshot_browser_pids, display_str=self.display.display_str)
            cm = AsyncCamoucat(**launch_kwargs)
            launched_obj: Any = await cm.__aenter__()
            self._camoucat_cm = cm
            pids_after = await asyncio.to_thread(_snapshot_browser_pids, display_str=self.display.display_str)
            self._tracked_pids = pids_after - pids_before

            ctx_kwargs: dict[str, Any] = {
                "locale": locale,
                "timezone_id": timezone_id,
                "ignore_https_errors": True,
                "no_viewport": True,
            }
            if has_geo_coords:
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

            # Only grant geolocation permissions to explicitly requested origins when coordinates exist.
            granted_geo_origins: list[str] = []
            req_geo_origins = list(fp.get("geolocation_origins") or [])
            if has_geo_coords and req_geo_origins and hasattr(self._context, "grant_permissions"):
                for orig in req_geo_origins:
                    try:
                        await self._context.grant_permissions(["geolocation"], origin=orig)
                        granted_geo_origins.append(orig)
                    except Exception as exc:
                        log_exception("CamoucatManager.start_or_reset_session: grant_permissions", exc)
            elif req_geo_origins and not has_geo_coords:
                prior_warnings.append("请求了 geolocation_origins 权限，但当前未提供有效经纬度坐标，已跳过授权。")

            if task_id:
                self.run_id = normalize_session_id(task_id)
            if browser_id:
                self.browser_id = normalize_browser_subdir(browser_id) or "default"
            cid = capture_id or f"{self.run_id}_{self.browser_id}_{int(time.time())}"
            self._collector = LiveArtifactCollector(cid, self.run_id, browser_id=self.browser_id)
            self._collector.attach(self._context)

            eff_direct_egress = str(direct_egress_url or "").strip() if proxy_url else ""
            if block_heavy_media or block_trackers or eff_direct_egress:
                await self._install_resource_filter(
                    self._context,
                    block_heavy_media=block_heavy_media,
                    block_trackers=block_trackers,
                    direct_egress_url=eff_direct_egress,
                )

            hydrated_cookies = 0
            hydrated_origins = 0
            if isinstance(storage_state, dict):
                hydrated_cookies, hydrated_origins = await self._apply_storage_state(self._context, storage_state)

            if hasattr(self._context, "on"):
                def _on_ctx_page(new_page: Page) -> None:
                    try:
                        if new_page is not None and not new_page.is_closed():
                            # Direct human interaction inside noVNC (e.g. clicking a target="_blank"
                            # link) happens while neither lock is held; Firefox visually switches to
                            # the new tab immediately, so mirror active_tab_id and X11 focus.
                            human_triggered = not self._op_lock.locked() and not self._lock.locked()
                            prev_active_tid = self._active_tab_id
                            known_wids = set(self._tab_x11_windows.values())
                            new_tid = self._register_tab(new_page, activate=human_triggered)
                            if not self._in_managed_new_page:
                                self._schedule_bg_tab_task(
                                    self._bind_popup_tab_window(
                                        new_tid,
                                        new_page,
                                        known_wids=known_wids,
                                        fallback_tid=prev_active_tid,
                                        raise_window=human_triggered,
                                    )
                                )
                    except Exception:
                        pass

                self._on_context_page_cb = _on_ctx_page
                try:
                    self._context.on("page", _on_ctx_page)
                except Exception:
                    self._on_context_page_cb = None

            before_init_wids = await self._snapshot_x11_windows()
            self._in_managed_new_page = True
            try:
                initial_page = await self._context.new_page()
            finally:
                self._in_managed_new_page = False
            initial_tid = self._register_tab(initial_page, activate=True)
            init_wid = await self._wait_for_new_x11_window(before_init_wids, timeout=1.0)
            if init_wid is not None:
                self._tab_x11_windows[initial_tid] = init_wid
            first_snap = await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
            if not first_snap:
                await asyncio.sleep(0.15)
                await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
            if init_wid is None:
                init_wid = await self._wait_for_new_x11_window(before_init_wids, timeout=0.35)
                if init_wid is not None:
                    self._tab_x11_windows[initial_tid] = init_wid
            if init_wid is not None:
                await self._ensure_x11_window_active(init_wid)

            # Read-only post-launch fingerprint consistency self-check (never silently mutates browser state).
            observed_fp: dict[str, Any] | None = None
            if hasattr(initial_page, "evaluate"):
                try:
                    raw_obs = await asyncio.wait_for(
                        initial_page.evaluate(
                            FINGERPRINT_SELF_CHECK_JS,
                            {"checkWebrtc": bool(proxy_url) and not bool(fp.get("block_webrtc"))},
                        ),
                        timeout=2.0,
                    )
                    if isinstance(raw_obs, dict):
                        observed_fp = raw_obs
                except Exception as exc:
                    log_exception("CamoucatManager.start_or_reset_session: fingerprint self-check", exc)

            self._post_nav_fp_checked = False
            self._static_fp_warnings = list(prior_warnings)
            self._static_fp_mismatches = list(prior_mismatches)
            exp_hc = overrides["camou_config"].get("navigator.hardwareConcurrency")
            exp_hc_int = int(exp_hc) if isinstance(exp_hc, int) and not isinstance(exp_hc, bool) and exp_hc > 0 else None
            exp_webgl = (fp["webgl_config"][0], fp["webgl_config"][1]) if "webgl_config" in fp else None
            fp_diag = evaluate_fingerprint_diagnostics(
                observed_fp,
                expected_os=target_os,
                expected_window=(win_w, win_h),
                expected_screen=(eff_screen_w, eff_screen_h),
                expected_dpr=expected_dpr,
                expected_locale=locale,
                expected_timezone=timezone_id,
                expected_hardware_concurrency=exp_hc_int,
                expected_webgl=exp_webgl,
                has_proxy=bool(proxy_url),
                geo_source=geo_source,
                profile_id=clean_prof_id,
                proxy_authority=proxy_authority,
                expected_exit_ip=exit_ip,
                noise_seed=profile_seed,
                canvas_noise=canvas_noise_enabled,
                prior_warnings=prior_warnings,
                prior_mismatches=prior_mismatches,
                manual_ua_override=str(overrides["camou_config"].get("navigator.userAgent") or ""),
            )
            warnings = list(fp_diag.get("warnings") or [])

            self._element_refs.clear()
            self._sensitive_refs.clear()
            self._last_title = ""
            self._current_config = {
                "session_id": self.session_id,
                "display": self.display.display_str,
                "vnc_port": self.display.vnc_port,
                "chromeless": want_chromeless,
                "proxy_url": proxy_url,
                "proxy_authority": proxy_authority,
                "os": target_os,
                "window": [win_w, win_h],
                "screen_size": [eff_screen_w, eff_screen_h],
                "expected_dpr": expected_dpr,
                "screen_resolution": f"{win_w}x{win_h}",
                "locale": locale,
                "timezone_id": timezone_id,
                "geo_source": geo_source,
                "exit_ip": exit_ip,
                "block_heavy_media": block_heavy_media,
                "block_trackers": bool(block_trackers),
                "direct_egress_url": str(direct_egress_url or "").strip(),
                "profile_id": clean_prof_id,
                "hydrated_cookies": hydrated_cookies,
                "hydrated_origins": hydrated_origins,
                "capture_id": self._collector.capture_id,
                "artifacts_dir": str(self._collector.base_dir),
                "overrides_signature": overrides["signature"],
                "noise_seed": profile_seed,
                "canvas_noise": canvas_noise_enabled,
                "fingerprint_status": fp_diag["fingerprint_status"],
                "mismatch_fields": fp_diag["mismatch_fields"],
                "fingerprint_diagnostics": fp_diag,
                "humanize": self._humanize_level,
            }
            if granted_geo_origins:
                self._current_config["geolocation_origins"] = granted_geo_origins
            if fp:
                self._current_config["fingerprint"] = dict(fp)
            if overrides["firefox_user_prefs"]:
                self._current_config["firefox_user_prefs"] = dict(overrides["firefox_user_prefs"])
            if overrides["camou_config"]:
                self._current_config["camou_config"] = dict(overrides["camou_config"])
            if warnings:
                self._current_config["warnings"] = warnings
            self._lifecycle_state = "running"
            self._starting_since = 0.0
            self._failed_at = 0.0
            self._last_error = ""
            self._generation += 1
            self.touch()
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

    async def _get_direct_http_client(self, direct_egress_url: str) -> httpx.AsyncClient:
        clean_url = str(direct_egress_url or "").strip()
        existing = getattr(self, "_direct_http_client", None)
        existing_proxy = getattr(self, "_direct_http_client_proxy", "")
        if existing is not None and not existing.is_closed:
            if existing_proxy == clean_url:
                return existing
            try:
                await asyncio.wait_for(existing.aclose(), timeout=2.0)
            except Exception:
                pass
        client = httpx.AsyncClient(
            proxy=clean_url,
            trust_env=False,
            follow_redirects=True,
            timeout=30.0,
        )
        self._direct_http_client = client
        self._direct_http_client_proxy = clean_url
        return client

    async def _try_fulfill_via_direct_egress(
        self,
        route: Any,
        req: Any,
        url: str,
        direct_egress_url: str,
    ) -> bool:
        try:
            client = await self._get_direct_http_client(direct_egress_url)
            fwd_headers: dict[str, str] = {}
            req_headers = getattr(req, "headers", None) or {}
            for k, v in req_headers.items():
                kl = str(k).lower()
                if kl in ("user-agent", "accept", "accept-language", "referer") and v:
                    fwd_headers[kl] = str(v)
            async with client.stream("GET", url, headers=fwd_headers) as resp:
                if not (200 <= resp.status_code < 300):
                    return False
                cl_raw = resp.headers.get("content-length")
                if cl_raw:
                    try:
                        if int(cl_raw) > _DIRECT_DOWNLOAD_MAX_BYTES:
                            return False
                    except ValueError:
                        pass
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(buf) + len(chunk) > _DIRECT_DOWNLOAD_MAX_BYTES:
                        return False
                    buf.extend(chunk)
                safe_headers = {
                    k: v for k, v in resp.headers.items() if k.lower() not in _HOP_BY_HOP_HEADERS
                }
                safe_headers["content-length"] = str(len(buf))
                status_code = resp.status_code
                body_bytes = bytes(buf)
        except Exception:
            return False
        await route.fulfill(status=status_code, headers=safe_headers, body=body_bytes)
        return True

    async def _install_resource_filter(
        self,
        context: BrowserContext,
        *,
        block_heavy_media: bool = False,
        block_trackers: bool = False,
        direct_egress_url: str = "",
    ) -> None:
        if not hasattr(context, "route"):
            return
        clean_direct_url = str(direct_egress_url or "").strip()

        async def _handler(route) -> None:
            try:
                req = route.request
                url = str(getattr(req, "url", "") or "")
                if _is_challenge_url(url):
                    await route.continue_()
                    return
                res_type = str(getattr(req, "resource_type", "") or "").lower()
                if block_heavy_media and res_type in ("media", "font"):
                    await route.abort()
                    return
                host = (urlsplit(url).hostname or "").lower().rstrip(".")
                if block_trackers and res_type != "document" and host:
                    if any(host == d or host.endswith("." + d) for d in _ANALYTICS_BLOCK_HOSTS):
                        await route.abort()
                        return
                if clean_direct_url and _is_offloadable_binary_download(req, url):
                    if await self._try_fulfill_via_direct_egress(route, req, url, clean_direct_url):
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
            self._lifecycle_state = "closing"
            try:
                stats = await self._close_unlocked(
                    flush_artifacts=flush_artifacts,
                    clean_run_captcha_tmp=clean_run_captcha_tmp,
                )
                if stop_display:
                    await self.display.stop()
                return stats
            finally:
                self._lifecycle_state = "closed"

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

        for bg_task in list(self._bg_tab_tasks):
            if not bg_task.done():
                bg_task.cancel()
        self._bg_tab_tasks.clear()

        pages_to_close: list[Page] = list(self._tabs.values())
        if self._page is not None and all(p is not self._page for p in pages_to_close):
            pages_to_close.append(self._page)
        self._tabs.clear()
        self._tab_titles.clear()
        self._tab_x11_windows.clear()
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
            if hasattr(ctx_to_close, "clear_permissions"):
                try:
                    await asyncio.wait_for(ctx_to_close.clear_permissions(), timeout=2.0)
                except Exception as exc:
                    log_exception("CamoucatManager._close_unlocked: clear_permissions", exc)
            try:
                await asyncio.wait_for(ctx_to_close.close(), timeout=5.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: context.close", exc)

        self._tabs.clear()
        self._tab_titles.clear()
        self._tab_x11_windows.clear()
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

        direct_client = getattr(self, "_direct_http_client", None)
        self._direct_http_client = None
        self._direct_http_client_proxy = ""
        if direct_client is not None:
            try:
                await asyncio.wait_for(direct_client.aclose(), timeout=3.0)
            except Exception as exc:
                log_exception("CamoucatManager._close_unlocked: direct_http_client.aclose", exc)

        self._element_refs.clear()
        self._sensitive_refs.clear()
        self._last_title = ""
        self._current_config = {}
        self._last_screenshot_cache = None
        self._last_screenshot_raw_cache = None
        self._post_nav_fp_checked = False
        self._static_fp_warnings = []
        self._static_fp_mismatches = []

        # Sweep any orphaned Camoucat/Firefox child processes that survived Playwright close.
        tracked = set(self._tracked_pids)
        self._tracked_pids.clear()
        killed_orphan_pids = await _sweep_session_browser_processes(self.display.display_str, tracked)

        # Clean ephemeral captcha grid temp files when no sibling browser in this run needs them.
        if clean_run_captcha_tmp:
            try:
                captcha_dir = resolve_sandbox_path(SANDBOX_ROOT / "tmp" / self.run_id / "captcha")
                if captcha_dir.is_dir():
                    await asyncio.to_thread(shutil.rmtree, captcha_dir, True)
                    removed_captcha_tmp = not captcha_dir.exists()
            except Exception:
                pass

        removed_temp_dirs, freed_tmp_bytes = await asyncio.to_thread(_cleanup_orphan_temp_profiles)
        await asyncio.to_thread(gc.collect)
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

    def _schedule_bg_tab_task(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass
            return
        task = loop.create_task(coro)
        self._bg_tab_tasks.add(task)

        def _cleanup(t: asyncio.Task[Any]) -> None:
            self._bg_tab_tasks.discard(t)
            try:
                t.exception()
            except BaseException:
                pass

        task.add_done_callback(_cleanup)

    async def _snapshot_x11_windows(self) -> set[int]:
        if sys.platform != "linux" or not self._tracked_pids:
            return set()
        wids = await asyncio.to_thread(
            _list_x11_client_windows, self.display.display_str, pids=self._tracked_pids
        )
        return set(wids)

    async def _wait_for_new_x11_window(
        self, before_wids: set[int], *, timeout: float = 0.8
    ) -> int | None:
        if sys.platform != "linux" or not self._tracked_pids:
            return None
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            cur_wids = await asyncio.to_thread(
                _list_x11_client_windows, self.display.display_str, pids=self._tracked_pids
            )
            fresh = [w for w in cur_wids if w not in before_wids]
            if fresh:
                return fresh[-1]
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.025)

    async def _ensure_x11_window_active(self, wid: int) -> bool:
        if sys.platform != "linux" or not wid or wid <= 0:
            return False
        ok = await asyncio.to_thread(_activate_x11_window, self.display.display_str, wid)
        if not ok:
            return False
        cur = await asyncio.to_thread(_get_x11_active_window, self.display.display_str)
        if cur is not None and cur != wid:
            await asyncio.sleep(0.02)
            await asyncio.to_thread(_activate_x11_window, self.display.display_str, wid)
            cur = await asyncio.to_thread(_get_x11_active_window, self.display.display_str)
        return cur is None or cur == wid

    async def _bind_popup_tab_window(
        self,
        tid: str,
        page: Page,
        *,
        known_wids: set[int],
        fallback_tid: str = "",
        raise_window: bool = False,
    ) -> None:
        if page.is_closed() or self._tabs.get(tid) is not page:
            return
        new_wid = await self._wait_for_new_x11_window(known_wids, timeout=0.35)
        if page.is_closed() or self._tabs.get(tid) is not page:
            return
        if new_wid is not None:
            self._tab_x11_windows[tid] = new_wid
            await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
            if raise_window and self._active_tab_id == tid:
                await self._raise_tab_window(tid, page)
            return
        # Popup opened as a tab inside an existing Firefox window (e.g. target="_blank" with
        # browser.link.open_newwindow=3): inherit opener's or previously active tab's X11 window.
        inherited_wid: int | None = None
        if hasattr(page, "opener"):
            try:
                opener = await page.opener()
                opener_tid = self._find_tab_id_for_page(opener)
                if opener_tid and opener_tid in self._tab_x11_windows:
                    inherited_wid = self._tab_x11_windows[opener_tid]
            except Exception:
                pass
        if inherited_wid is None and fallback_tid and fallback_tid in self._tab_x11_windows:
            inherited_wid = self._tab_x11_windows[fallback_tid]
        if inherited_wid is not None:
            self._tab_x11_windows[tid] = inherited_wid
            if raise_window and self._active_tab_id == tid:
                await self._ensure_x11_window_active(inherited_wid)

    async def _raise_active_tab_if_unchanged(self, tid: str, page: Page) -> None:
        if self._active_tab_id != tid or self._page is not page or page.is_closed():
            return
        await self._raise_tab_window(tid, page)

    async def _raise_tab_window(self, tid: str, page: Page) -> None:
        # Fast path: activate cached X11 window FIRST before page.bring_to_front().
        # Under Fluxbox + Firefox --kiosk, calling bring_to_front() first stalls ~1000ms
        # waiting for WM focus that Fluxbox blocks; EWMH-activating first drops it to ~8ms.
        cached_wid = self._tab_x11_windows.get(tid) if (sys.platform == "linux" and self._tracked_pids) else None
        if cached_wid is not None:
            if await self._ensure_x11_window_active(cached_wid):
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
                return
            self._tab_x11_windows.pop(tid, None)

        try:
            await page.bring_to_front()
        except Exception:
            pass
        if sys.platform != "linux" or not self._tracked_pids:
            return
        live_wids = await asyncio.to_thread(
            _list_x11_client_windows, self.display.display_str, pids=self._tracked_pids
        )
        wid = self._tab_x11_windows.get(tid)
        if wid is None or (live_wids and wid not in live_wids):
            mapped_other = {
                w for k, w in self._tab_x11_windows.items() if k != tid and k in self._tabs and (not live_wids or w in live_wids)
            }
            unmapped = [w for w in live_wids if w not in mapped_other]
            resolved: int | None = None
            if not unmapped and hasattr(page, "opener"):
                try:
                    opener = await page.opener()
                    opener_tid = self._find_tab_id_for_page(opener)
                    if opener_tid and opener_tid in self._tab_x11_windows:
                        cand = self._tab_x11_windows[opener_tid]
                        if not live_wids or cand in live_wids:
                            resolved = cand
                except Exception:
                    pass
            if resolved is None:
                hint_title = self._tab_titles.get(tid, "")
                if not hint_title and hasattr(page, "title"):
                    try:
                        t_val = await asyncio.wait_for(page.title(), timeout=0.3)
                        if isinstance(t_val, str):
                            hint_title = t_val
                    except Exception:
                        pass
                resolved = await asyncio.to_thread(
                    _find_x11_window_for_hint,
                    self.display.display_str,
                    title=hint_title,
                    pids=self._tracked_pids,
                    prefer_demands_attention=True,
                    exclude_wids=mapped_other,
                )
            if resolved is None and len(live_wids) == 1:
                resolved = live_wids[0]
            if resolved is not None:
                self._tab_x11_windows[tid] = resolved
                wid = resolved
            elif live_wids:
                self._tab_x11_windows.pop(tid, None)
                wid = None
        if wid is not None:
            await self._ensure_x11_window_active(wid)

    async def _lightweight_tab_state_unlocked(self) -> dict[str, Any]:
        """Return compact tab/URL/title state for interactive human UI controls without ARIA/DOM probing."""
        page = await self._require_page()
        page_tid = self._find_tab_id_for_page(page) or self._active_tab_id
        url = str(getattr(page, "url", "") or "")
        title = self._tab_titles.get(page_tid, "")
        if hasattr(page, "title"):
            try:
                t_val = await asyncio.wait_for(page.title(), timeout=0.35)
                if isinstance(t_val, str):
                    title = t_val
            except Exception:
                pass
        if page_tid == self._active_tab_id:
            self._last_title = title or ""
        if page_tid:
            self._tab_titles[page_tid] = title or ""
        skip_tids = {tid for tid, cached in self._tab_titles.items() if cached and tid != page_tid}
        if page_tid:
            skip_tids.add(page_tid)
        tabs = await self._collect_tab_summaries(skip_title_tids=skip_tids)
        return {
            "ok": True,
            "lightweight": True,
            "session_id": self.session_id,
            "display": self.display.display_str,
            "url": url,
            "title": title,
            "active_tab_id": page_tid,
            "tab_count": len(tabs),
            "tabs": tabs,
        }

    async def _activate_tab(self, tab_id: str) -> Page:
        self.touch()
        resolved_tid = self._resolve_tab_id(tab_id)
        page = self._tabs[resolved_tid]
        if self._active_tab_id != resolved_tid:
            self._element_refs.clear()
            self._sensitive_refs.clear()
        self._active_tab_id = resolved_tid
        self._page = page
        self._last_title = self._tab_titles.get(resolved_tid, "")
        await self._raise_tab_window(resolved_tid, page)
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

    async def _on_new_managed_page(self, page: Page) -> None:
        return None

    async def new_tab(
        self,
        url: str = "",
        *,
        wait_until: str = "domcontentloaded",
        switch: bool = True,
        lightweight: bool = False,
    ) -> dict[str, Any]:
        async with self._op_lock, self._tab_lock:
            await self._require_page()
            assert self._context is not None
            prev_active_tid = self._active_tab_id
            before_wids = await self._snapshot_x11_windows()
            self._in_managed_new_page = True
            try:
                page = await self._context.new_page()
            finally:
                self._in_managed_new_page = False
            await self._on_new_managed_page(page)
            new_tid = self._register_tab(page, activate=switch)
            new_wid = await self._wait_for_new_x11_window(before_wids, timeout=0.8)
            if new_wid is not None:
                self._tab_x11_windows[new_tid] = new_wid
                await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
            elif prev_active_tid and prev_active_tid in self._tab_x11_windows:
                self._tab_x11_windows[new_tid] = self._tab_x11_windows[prev_active_tid]
            if switch:
                await self._raise_tab_window(new_tid, page)
            elif self._page is not None and not self._page.is_closed():
                # Keep noVNC visually focused on the active tab when opening a background tab.
                await self._raise_tab_window(self._active_tab_id, self._page)
            http_status: int | None = None
            clean_url = str(url or "").strip()
            if clean_url:
                resp = await page.goto(clean_url, wait_until=wait_until, timeout=45000)
                http_status = resp.status if resp else None
                if not lightweight:
                    await asyncio.sleep(0.25)
                await self._refresh_fingerprint_diagnostics(page)
                target_tid = new_tid if switch else self._active_tab_id
                target_wid = self._tab_x11_windows.get(target_tid)
                if target_wid:
                    await self._ensure_x11_window_active(target_wid)
            if switch:
                snap = (
                    await self._lightweight_tab_state_unlocked()
                    if lightweight
                    else await self._snapshot_unlocked()
                )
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

    async def switch_tab(self, tab_id: str, *, lightweight: bool = False) -> dict[str, Any]:
        async with self._op_lock, self._tab_lock:
            await self._activate_tab(tab_id)
            if lightweight:
                return await self._lightweight_tab_state_unlocked()
            return await self._snapshot_unlocked()

    async def close_tab(self, tab_id: str = "", *, lightweight: bool = False) -> dict[str, Any]:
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
            self._tab_x11_windows.pop(target_tid, None)
            if was_active:
                self._element_refs.clear()
                self._sensitive_refs.clear()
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
                self._sensitive_refs.clear()
            if self._page is not None:
                await self._raise_tab_window(self._active_tab_id, self._page)
            snap = (
                await self._lightweight_tab_state_unlocked()
                if lightweight
                else await self._snapshot_unlocked()
            )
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
        lightweight: bool = False,
    ) -> dict[str, Any]:
        if new_tab:
            return await self.new_tab(url, wait_until=wait_until, switch=True, lightweight=lightweight)
        async with self._op_lock:
            if str(tab_id or "").strip():
                page = await self._activate_tab(tab_id)
            else:
                page = await self._require_page()
            resp = await page.goto(url, wait_until=wait_until, timeout=45000)
            if lightweight:
                self._element_refs.clear()
                self._sensitive_refs.clear()
            else:
                await asyncio.sleep(0.25)
            await self._refresh_fingerprint_diagnostics(page)
            snap = (
                await self._lightweight_tab_state_unlocked()
                if lightweight
                else await self._snapshot_unlocked()
            )
            snap["http_status"] = resp.status if resp else None
            return snap

    async def go_back(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
        wu = _validate_wait_until(wait_until)
        async with self._op_lock:
            page = await self._require_page()
            before_url = str(getattr(page, "url", "") or "")
            resp = None
            nav_warning = ""
            try:
                resp = await page.go_back(wait_until=wu, timeout=20000)
            except Exception as exc:
                if _is_recoverable_nav_error(exc):
                    nav_warning = str(exc)
                    log_exception("CamoucatManager.go_back", exc)
                else:
                    raise
            if not lightweight:
                await asyncio.sleep(0.15)
            if page.is_closed():
                raise RuntimeError("当前标签页已关闭，无法执行导航")
            after_url = str(getattr(page, "url", "") or "")
            navigated = resp is not None or (bool(after_url) and after_url != before_url)
            if navigated:
                if lightweight:
                    self._element_refs.clear()
                    self._sensitive_refs.clear()
                await self._refresh_fingerprint_diagnostics(page)
            snap = (
                await self._lightweight_tab_state_unlocked()
                if lightweight
                else await self._snapshot_unlocked()
            )
            snap["ok"] = True
            snap["navigated"] = navigated
            snap["http_status"] = getattr(resp, "status", None) if resp is not None else None
            if nav_warning:
                snap["warning"] = nav_warning
            return snap

    async def go_forward(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
        wu = _validate_wait_until(wait_until)
        async with self._op_lock:
            page = await self._require_page()
            before_url = str(getattr(page, "url", "") or "")
            resp = None
            nav_warning = ""
            try:
                resp = await page.go_forward(wait_until=wu, timeout=20000)
            except Exception as exc:
                if _is_recoverable_nav_error(exc):
                    nav_warning = str(exc)
                    log_exception("CamoucatManager.go_forward", exc)
                else:
                    raise
            if not lightweight:
                await asyncio.sleep(0.15)
            if page.is_closed():
                raise RuntimeError("当前标签页已关闭，无法执行导航")
            after_url = str(getattr(page, "url", "") or "")
            navigated = resp is not None or (bool(after_url) and after_url != before_url)
            if navigated:
                if lightweight:
                    self._element_refs.clear()
                    self._sensitive_refs.clear()
                await self._refresh_fingerprint_diagnostics(page)
            snap = (
                await self._lightweight_tab_state_unlocked()
                if lightweight
                else await self._snapshot_unlocked()
            )
            snap["ok"] = True
            snap["navigated"] = navigated
            snap["http_status"] = getattr(resp, "status", None) if resp is not None else None
            if nav_warning:
                snap["warning"] = nav_warning
            return snap

    async def reload(self, *, wait_until: str = "domcontentloaded", lightweight: bool = False) -> dict[str, Any]:
        wu = _validate_wait_until(wait_until)
        async with self._op_lock:
            page = await self._require_page()
            resp = None
            nav_warning = ""
            try:
                resp = await page.reload(wait_until=wu, timeout=30000)
            except Exception as exc:
                if _is_recoverable_nav_error(exc):
                    nav_warning = str(exc)
                    log_exception("CamoucatManager.reload", exc)
                else:
                    raise
            if lightweight:
                self._element_refs.clear()
                self._sensitive_refs.clear()
            else:
                await asyncio.sleep(0.15)
            if page.is_closed():
                raise RuntimeError("当前标签页已关闭，无法执行导航")
            await self._refresh_fingerprint_diagnostics(page)
            snap = (
                await self._lightweight_tab_state_unlocked()
                if lightweight
                else await self._snapshot_unlocked()
            )
            snap["ok"] = True
            snap["http_status"] = getattr(resp, "status", None) if resp is not None else None
            if nav_warning:
                snap["warning"] = nav_warning
            return snap

    async def _refresh_fingerprint_diagnostics(self, page: Page) -> None:
        """Re-check the exposed environment ONCE on the first real http(s):// navigation."""
        if getattr(self, "_post_nav_fp_checked", False):
            return
        cfg = self._current_config or {}
        if not cfg or not hasattr(page, "evaluate"):
            return
        page_url = str(getattr(page, "url", "") or "").strip().lower()
        if not page_url.startswith(("http://", "https://")):
            return
        try:
            fp_cfg = cfg.get("fingerprint") if isinstance(cfg.get("fingerprint"), dict) else {}
            camou_cfg = cfg.get("camou_config") if isinstance(cfg.get("camou_config"), dict) else {}
            observed = await asyncio.wait_for(
                page.evaluate(
                    FINGERPRINT_SELF_CHECK_JS,
                    {"checkWebrtc": bool(cfg.get("proxy_url")) and not bool(fp_cfg.get("block_webrtc"))},
                ),
                timeout=2.0,
            )
            if not isinstance(observed, dict):
                return
            self._post_nav_fp_checked = True
            exp_hc = camou_cfg.get("navigator.hardwareConcurrency")
            if exp_hc is None:
                exp_hc = cfg.get("hardware_concurrency")
            exp_hc_int = int(exp_hc) if isinstance(exp_hc, int) and not isinstance(exp_hc, bool) and exp_hc > 0 else None
            raw_webgl = fp_cfg.get("webgl_config")
            exp_webgl = (
                (str(raw_webgl[0]), str(raw_webgl[1]))
                if isinstance(raw_webgl, (list, tuple)) and len(raw_webgl) == 2
                else None
            )
            expect_webgl_avail = (cfg.get("webgl_mode") != "disabled") if cfg.get("engine") == "chrome" else None
            raw_wa = cfg.get("work_area")
            exp_work_area = (
                (int(raw_wa[0]), int(raw_wa[1]), int(raw_wa[2]), int(raw_wa[3]))
                if isinstance(raw_wa, (list, tuple)) and len(raw_wa) == 4
                else None
            )
            diag = evaluate_fingerprint_diagnostics(
                observed,
                expected_os=str(cfg.get("os") or "windows"),
                expected_window=tuple(cfg.get("window") or (1440, 900)),
                expected_screen=tuple(cfg.get("screen_size") or cfg.get("window") or (1440, 900)),
                expected_work_area=exp_work_area,
                expected_dpr=float(cfg.get("expected_dpr") or 1.0),
                expected_locale=str(cfg.get("locale") or "en-US"),
                expected_timezone=str(cfg.get("timezone_id") or "UTC"),
                expected_hardware_concurrency=exp_hc_int,
                expected_webgl=exp_webgl,
                expect_webgl_available=expect_webgl_avail,
                has_proxy=bool(cfg.get("proxy_url")),
                expected_exit_ip=str(cfg.get("exit_ip") or ""),
                geo_source=str(cfg.get("geo_source") or ""),
                profile_id=str(cfg.get("profile_id") or ""),
                proxy_authority=str(cfg.get("proxy_authority") or "direct"),
                noise_seed=cfg.get("noise_seed"),
                canvas_noise=bool(cfg.get("canvas_noise", False)),
                prior_warnings=list(getattr(self, "_static_fp_warnings", []) or []),
                prior_mismatches=list(getattr(self, "_static_fp_mismatches", []) or []),
                manual_ua_override=str(camou_cfg.get("navigator.userAgent") or ""),
            )
            cfg["fingerprint_diagnostics"] = diag
            cfg["fingerprint_status"] = diag["fingerprint_status"]
            cfg["mismatch_fields"] = diag["mismatch_fields"]
            if diag.get("warnings"):
                cfg["warnings"] = list(diag["warnings"])
            else:
                cfg.pop("warnings", None)
        except Exception as exc:
            log_exception("CamoucatManager._refresh_fingerprint_diagnostics", exc)

    async def screenshot_raw(self, *, full_page: bool = False, quality: int = 72, max_side: int = 1600) -> dict[str, Any]:
        """Capture viewport JPEG bytes + Blake2b ETag without base64 inflation (for /browser/screenshot-raw)."""
        is_preview = not full_page and int(quality) <= 65 and int(max_side) <= 960
        acquired = False
        if is_preview and self._op_lock.locked():
            try:
                await asyncio.wait_for(self._op_lock.acquire(), timeout=0.35)
                acquired = True
            except asyncio.TimeoutError:
                if getattr(self, "_last_screenshot_raw_cache", None) is not None:
                    return {**self._last_screenshot_raw_cache, "cached": True}  # type: ignore[dict-item]
        if not acquired:
            await self._op_lock.acquire()
        try:
            page = await self._require_page()
            page_tid = self._find_tab_id_for_page(page) or self._active_tab_id
            await self._clear_action_overlay(page)
            raw = await page.screenshot(
                type="jpeg", quality=max(30, min(int(quality), 90)), full_page=full_page, animations="disabled"
            )
            cached_title = self._tab_titles.get(page_tid, "") or getattr(self, "_last_title", "")
            width, height = _jpeg_size(raw)
            etag = hashlib.blake2b(raw, digest_size=16).hexdigest()
            if is_preview and cached_title:
                title = cached_title
            else:
                try:
                    title = await page.title()
                except Exception:
                    title = cached_title
            result = {
                "session_id": self.session_id,
                "url": page.url,
                "title": title,
                "active_tab_id": page_tid,
                "raw": raw,
                "etag": etag,
                "image_mime": "image/jpeg",
                "width": width,
                "height": height,
                "bytes": len(raw),
            }
            if not full_page:
                self._last_screenshot_raw_cache = dict(result)
            return result
        finally:
            self._op_lock.release()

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
            await self._clear_action_overlay(page)
            raw = await page.screenshot(
                type="jpeg", quality=max(30, min(int(quality), 90)), full_page=full_page, animations="disabled"
            )
            cached_title = self._tab_titles.get(page_tid, "") or getattr(self, "_last_title", "")
            if is_preview and cached_title:
                image_b64, mime, width, height = await asyncio.to_thread(_encode_jpeg_b64, raw, max_side)
                title = cached_title
            else:
                async def _safe_title() -> str:
                    try:
                        return await page.title()
                    except Exception:
                        return cached_title

                (image_b64, mime, width, height), title = await asyncio.gather(
                    asyncio.to_thread(_encode_jpeg_b64, raw, max_side),
                    _safe_title(),
                )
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
        url = page.url

        # Always remove any ephemeral visual action overlay before ARIA and DOM extraction.
        await self._clear_action_overlay(page)

        # Collect visible interactive controls and document.title in one JS evaluation
        js_probe = (
            """() => {
            const isOverlayNode = (el) => {
                if (!el || typeof el.closest !== 'function') return false;
                return Boolean(el.closest('[data-jh-overlay="1"], #__jh_agent_overlay__'));
            };
            try {
                const tk = Symbol.for('__jh_ov_t');
                if (window[tk]) {
                    clearTimeout(window[tk]);
                    delete window[tk];
                }
                if ('__jhOverlayTimer' in window) {
                    try { clearTimeout(window.__jhOverlayTimer); } catch (e) {}
                    delete window.__jhOverlayTimer;
                }
                const ov = document.getElementById('__jh_agent_overlay__');
                if (ov) ov.remove();
                document.querySelectorAll('[data-jh-overlay="1"]').forEach((n) => n.remove());
            } catch (e) {}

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

            __SENSITIVE_HELPER__
            const isSensitiveInput = (el) => {
                const tag = (el.tagName || '').toLowerCase();
                if (tag !== 'input' && tag !== 'textarea' && !el.isContentEditable) return false;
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
                return sensRe.test(normSens(meta));
            };

            let seq = 1;
            for (const el of candidates) {
                if (seq > 80) break;
                if (isOverlayNode(el)) continue;
                const rect = el.getBoundingClientRect();
                const style = window.getComputedStyle(el);
                if (rect.width < 2 || rect.height < 2 || style.visibility === 'hidden' || style.display === 'none') {
                    continue;
                }
                const ref = `e${seq++}`;
                const sensitive = isSensitiveInput(el);
                const rawVal = (el.value || '').toString();
                const txt = (el.innerText || '');
                const label = (
                    txt ||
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
                    text: txt.trim().replace(/\\s+/g, ' ').slice(0, 90),
                    href: el.tagName.toLowerCase() === 'a' ? (el.getAttribute('href') || '').slice(0, 200) : '',
                    label,
                    value: sensitive ? (rawVal ? '[masked]' : '') : rawVal.slice(0, 60),
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                    selector: cssPath(el),
                });
            }

            const iframes = Array.from(document.querySelectorAll('iframe'))
                .filter(f => !isOverlayNode(f))
                .map(f => ({
                    src: f.src || '',
                    title: f.title || '',
                    visible: f.getBoundingClientRect().width > 10 && f.getBoundingClientRect().height > 10
                }));
            const bodyPreview = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 1800);
            return { title: document.title || '', interactive, iframes, bodyPreview };
        }"""
        ).replace("__SENSITIVE_HELPER__", _JS_SENSITIVE_HELPER_SRC)

        async def _get_aria() -> str:
            try:
                return await page.locator("body").aria_snapshot(timeout=5000)
            except Exception:
                return ""

        async def _get_probe() -> dict[str, Any]:
            try:
                val = await page.evaluate(js_probe)
                return val if isinstance(val, dict) else {"interactive": [], "iframes": [], "bodyPreview": ""}
            except Exception:
                return {"interactive": [], "iframes": [], "bodyPreview": ""}

        aria_tree, probed = await asyncio.gather(_get_aria(), _get_probe())

        if isinstance(probed.get("title"), str):
            title = probed["title"]
        else:
            try:
                title = await page.title()
            except Exception:
                title = getattr(self, "_last_title", "")
        if page_tid == self._active_tab_id:
            self._last_title = title or ""
        if page_tid:
            self._tab_titles[page_tid] = title or ""

        if aria_tree:
            # Redact typed values on sensitive textbox/spinbutton nodes in the aria snapshot
            _aria_val_re = re.compile(
                r'^(\s*-\s*(?:textbox|spinbutton|combobox|searchbox)\b(?:\s+"(?:[^"\\]|\\.)*")?[^:]*:\s*)(.+)$'
            )
            redacted_lines: list[str] = []
            for line in aria_tree.splitlines():
                m_val = _aria_val_re.match(line)
                if m_val and _matches_sensitive_text(m_val.group(1)):
                    redacted_lines.append(f"{m_val.group(1)}[masked]")
                else:
                    redacted_lines.append(line)
            aria_tree = "\n".join(redacted_lines)

        self._element_refs = {item["ref"]: item["selector"] for item in probed.get("interactive", [])}
        self._sensitive_refs = {
            item["ref"]
            for item in probed.get("interactive", [])
            if self._is_interactive_item_sensitive(item)
        }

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

        tabs = await self._collect_tab_summaries(skip_title_tids={page_tid} if page_tid else None)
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
    def _is_interactive_item_sensitive(item: dict[str, Any]) -> bool:
        if not isinstance(item, dict):
            return False
        if str(item.get("type") or "").strip().lower() == "password":
            return True
        if str(item.get("value") or "") == "[masked]":
            return True
        ac = str(item.get("autocomplete") or "").strip().lower()
        if ac and any(tok in ac for tok in ("cc-", "password", "one-time-code")):
            return True
        meta = " ".join(
            str(item.get(k) or "")
            for k in ("id", "name", "aria_label", "placeholder", "label", "selector")
        )
        return _matches_sensitive_text(meta)

    def _is_sensitive_target(self, target: str, selector: str = "") -> bool:
        clean_ref = str(target or "").strip().lstrip("@")
        if clean_ref and clean_ref in getattr(self, "_sensitive_refs", set()):
            return True
        combined = f"{target or ''} {selector or ''}"
        return _matches_sensitive_text(combined)

    @staticmethod
    def _should_flash_key(key: str) -> bool:
        raw = str(key or "").strip()
        if not raw or len(raw) <= 1:
            return False
        base = raw.rsplit("+", 1)[-1].strip().lower()
        return base in _SPECIAL_OVERLAY_KEYS

    @staticmethod
    def _batch_route_key(url: str) -> str:
        """Canonical route key for act_batch navigation checks.

        Includes origin+path plus SPA hash routes (fragments starting with '/' or '!/'),
        while ignoring plain in-page anchors like '#section-2'.
        """
        raw = str(url or "").strip()
        if not raw:
            return ""
        try:
            sp = urlsplit(raw)
            if sp.scheme and sp.netloc:
                base = f"{sp.scheme.lower()}://{sp.netloc.lower()}{sp.path or '/'}"
            else:
                base = raw.split("?", 1)[0].split("#", 1)[0]
            frag = sp.fragment or ""
            if frag.startswith("/") or frag.startswith("!/"):
                hash_route = frag.split("?", 1)[0]
                return f"{base}#{hash_route}"
            return base
        except Exception:
            return raw

    @staticmethod
    async def _clear_action_overlay(page: Page) -> None:
        """Best-effort removal of ephemeral visual action overlay before ARIA/DOM snapshots or screenshots."""
        if not hasattr(page, "evaluate"):
            return
        try:
            await asyncio.wait_for(page.evaluate(_CLEAR_OVERLAY_JS), timeout=0.35)
        except Exception:
            pass

    @staticmethod
    async def _clear_action_overlay_on_abort(page: Page | None) -> None:
        """Shielded, short-timeout overlay cleanup safe inside BaseException / CancelledError handlers."""
        if page is None or not hasattr(page, "evaluate"):
            return
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return
        except Exception:
            pass
        task = asyncio.create_task(page.evaluate(_CLEAR_OVERLAY_JS))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.3)
        except BaseException:
            if not task.done():
                task.cancel()
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    @staticmethod
    async def _flash_action_overlay(
        page: Page,
        *,
        label: str,
        locator: Any = None,
        rect: dict[str, float] | None = None,
        start: tuple[float, float] | None = None,
        end: tuple[float, float] | None = None,
        delta_y: int | None = None,
        check_sensitive: bool = False,
        duration_ms: int = 650,
    ) -> bool:
        """Briefly flash a non-intrusive visual highlight inside the active page.

        Strictly displays only generic action labels from `_ACTION_OVERLAY_LABELS`
        and never includes typed plaintext, secrets, or CSS selectors.
        """
        if label not in _ACTION_OVERLAY_LABELS or not hasattr(page, "evaluate"):
            return False
        resolved_rect = dict(rect) if isinstance(rect, dict) else None
        if resolved_rect is None and locator is not None:
            loc_info: Any = None
            if hasattr(locator, "evaluate"):
                try:
                    loc_info = await asyncio.wait_for(
                        locator.evaluate(_LOCATOR_RECT_AND_SENSITIVE_JS), timeout=0.25
                    )
                except Exception:
                    loc_info = None
            if isinstance(loc_info, dict):
                if check_sensitive and loc_info.get("sensitive", True):
                    return False
                try:
                    rx = float(loc_info["x"])
                    ry = float(loc_info["y"])
                    rw = float(loc_info["width"])
                    rh = float(loc_info["height"])
                    if all(math.isfinite(v) for v in (rx, ry, rw, rh)) and rw > 0 and rh > 0:
                        resolved_rect = {"x": rx, "y": ry, "width": rw, "height": rh}
                except (KeyError, TypeError, ValueError):
                    resolved_rect = None
            elif check_sensitive:
                # Fail closed: never fall back to bounding_box() or activeElement when
                # sensitivity inspection timed out, errored, or returned non-dict.
                return False
            if resolved_rect is None and not check_sensitive and hasattr(locator, "bounding_box"):
                try:
                    box = await asyncio.wait_for(locator.bounding_box(timeout=250), timeout=0.3)
                    if isinstance(box, dict):
                        rx = float(box["x"])
                        ry = float(box["y"])
                        rw = float(box["width"])
                        rh = float(box["height"])
                        if all(math.isfinite(v) for v in (rx, ry, rw, rh)) and rw > 0 and rh > 0:
                            resolved_rect = {"x": rx, "y": ry, "width": rw, "height": rh}
                except Exception:
                    resolved_rect = None

        payload: dict[str, Any] = {
            "label": label,
            "durationMs": max(150, min(int(duration_ms), 2000)),
        }
        if resolved_rect is not None:
            payload["rect"] = resolved_rect
        if start is not None:
            payload["start"] = [round(float(start[0]), 1), round(float(start[1]), 1)]
        if end is not None:
            payload["end"] = [round(float(end[0]), 1), round(float(end[1]), 1)]
        if delta_y is not None:
            payload["deltaY"] = int(delta_y)
        if check_sensitive:
            payload["checkSensitive"] = True

        try:
            res = await asyncio.wait_for(page.evaluate(_FLASH_OVERLAY_JS, payload), timeout=0.4)
            return bool(res)
        except Exception:
            return False

    @staticmethod
    async def _scroll_to_center(loc: Any) -> None:
        """Scroll target to viewport center so sticky top headers / bottom bars do not intercept pointer events."""
        try:
            await loc.evaluate("el => el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})")
        except Exception:
            await loc.scroll_into_view_if_needed(timeout=10000)

    def _humanize(self) -> tuple[HumanizeProfile, random.Random] | None:
        """Return ``(profile, rng)`` when humanization is on, else ``None``."""
        profile = humanize_profile(getattr(self, "_humanize_level", 1))
        return (profile, random.Random()) if profile else None

    async def _viewport_size(self, page: Page) -> tuple[float, float] | None:
        try:
            inner = await asyncio.wait_for(page.evaluate("() => [window.innerWidth, window.innerHeight]"), timeout=0.3)
            if isinstance(inner, (list, tuple)) and len(inner) >= 2 and inner[0] and inner[1]:
                return float(inner[0]), float(inner[1])
        except Exception:
            pass
        viewport = getattr(page, "viewport_size", None)
        if viewport and viewport.get("width") and viewport.get("height"):
            return float(viewport["width"]), float(viewport["height"])
        return None

    @staticmethod
    async def _install_pointer_tracker(page: Page) -> None:
        """Record the last real pointer position so curved moves start from where the cursor is."""
        script = (
            "(() => { if (window.__jhPointerTracker) return; window.__jhPointerTracker = 1; "
            "window.addEventListener('mousemove', (e) => { window.__jhLastPointer = {x: e.clientX, y: e.clientY}; }, "
            "{passive: true, capture: true}); })()"
        )
        for attempt in range(3):
            try:
                await asyncio.wait_for(page.evaluate(script), timeout=0.5)
                return
            except Exception:
                await asyncio.sleep(0.1)

    async def _click_unlocked(self, page: Page, target: str, *, skip_overlay: bool = False) -> None:
        selector = self._resolve_selector(target)
        loc = page.locator(selector).first
        await self._scroll_to_center(loc)
        overlay_ok = False
        if skip_overlay or self._is_sensitive_target(target, selector):
            await self._clear_action_overlay(page)
        else:
            flashed = await self._flash_action_overlay(page, label="点击", locator=loc, check_sensitive=True)
            overlay_ok = bool(flashed)
            if not flashed:
                await self._clear_action_overlay(page)
        human = self._humanize()
        clicked = False
        # Curved pointer paths need a bounding box; only take that path when the overlay
        # positively confirmed the element. Sensitive / fail-closed clicks stay on the
        # plain locator click so the no-bounding_box-on-overlay-failure contract holds.
        if human is not None and overlay_ok:
            profile, rng = human
            box = None
            try:
                box = await loc.bounding_box(timeout=5000)
            except Exception:
                box = None
            if box:
                viewport = await self._viewport_size(page)
                target_x, target_y = click_offset_in_box(box, aim_sigma=profile.aim_sigma, rng=rng)
                if viewport is not None:
                    target_x = max(0.0, min(viewport[0] - 1.0, target_x))
                    target_y = max(0.0, min(viewport[1] - 1.0, target_y))
                # Move the real pointer along a curved path first, then let the locator
                # dispatch the click at that exact position so navigation/close/popup
                # semantics of locator.click() are preserved.
                await human_move(page, None, (target_x, target_y), profile=profile, rng=rng, viewport=viewport)
                await asyncio.sleep(rng.uniform(profile.dwell_min_ms, profile.dwell_max_ms) / 1000.0)
                try:
                    await loc.click(
                        timeout=15000,
                        position={"x": max(0.0, target_x - float(box["x"])), "y": max(0.0, target_y - float(box["y"]))},
                    )
                except TypeError:
                    await loc.click(timeout=15000)
                clicked = True
        if not clicked:
            await loc.click(timeout=15000)
            if human is not None:
                profile, rng = human
                await asyncio.sleep(rng.uniform(profile.after_click_min_ms, profile.after_click_max_ms) / 1000.0)
            else:
                await asyncio.sleep(0.25)

    async def _type_text_unlocked(
        self,
        page: Page,
        target: str,
        text: str,
        *,
        clear: bool = True,
        sequential: bool = True,
        press_enter: bool = False,
        skip_overlay: bool = False,
    ) -> None:
        selector = self._resolve_selector(target)
        loc = page.locator(selector).first
        if hasattr(loc, "evaluate"):
            edit_check: Any = None
            try:
                edit_check = await asyncio.wait_for(loc.evaluate(_CHECK_EDITABLE_TARGET_JS), timeout=0.4)
            except Exception:
                edit_check = None
            if isinstance(edit_check, dict) and edit_check.get("nonEditable") is True:
                raise ValueError("target element is not an editable input")

        try:
            await self._scroll_to_center(loc)
            if skip_overlay or self._is_sensitive_target(target, selector):
                await self._clear_action_overlay(page)
            else:
                flashed = await self._flash_action_overlay(page, label="输入", locator=loc, check_sensitive=True)
                if not flashed:
                    await self._clear_action_overlay(page)
            try:
                await loc.click(timeout=6000)
            except Exception:
                # Sticky headers or decorative wrappers can intercept pointer click on an editable input
                await loc.focus(timeout=4000)
            if clear:
                await loc.fill("")
            if sequential:
                human = self._humanize()
                if human is not None:
                    await human_type(loc, text, profile=human[0], rng=human[1])
                else:
                    await loc.press_sequentially(text, delay=30)
            else:
                await loc.fill(text)

            # Readback verification for React controlled inputs
            try:
                current_val = await loc.input_value(timeout=2000)
                if clear and current_val != text:
                    await loc.fill("")
                    human = self._humanize()
                    if human is not None:
                        await human_type(loc, text, profile=human[0], rng=human[1])
                    else:
                        await loc.press_sequentially(text, delay=45)
            except Exception:
                # Best-effort readback for React controlled inputs; the fill above already
                # happened, and a failed verify must not fail the type action.
                pass

            if press_enter:
                await loc.press("Enter")
                await asyncio.sleep(0.25)
        except Exception as exc:
            # Humanized typing goes char-by-char, so a mid-way failure may echo a single
            # character; scrub those too (the scrubber is single-char safe).
            secrets = [text] + ([ch for ch in text if ch.strip()] if self._humanize() else [])
            rebuilt = _build_scrubbed_exception(exc, secrets)
            if rebuilt is not exc:
                raise rebuilt from None
            raise

    async def _press_key_unlocked(self, page: Page, key: str, *, skip_overlay: bool = False) -> None:
        is_special = self._should_flash_key(key)
        if skip_overlay or not is_special:
            await self._clear_action_overlay(page)
        else:
            flashed = await self._flash_action_overlay(page, label="按键", check_sensitive=True)
            if not flashed:
                await self._clear_action_overlay(page)
        try:
            human = self._humanize()
            if human is not None:
                await human_press_key(page, key, profile=human[0], rng=human[1])
            else:
                await page.keyboard.press(key)
        except Exception as exc:
            if not is_special:
                rebuilt = _build_scrubbed_exception(exc, [key])
                if rebuilt is not exc:
                    raise rebuilt from None
            raise
        human = self._humanize()
        if human is not None:
            await asyncio.sleep(human[1].uniform(120, 260) / 1000.0)
        else:
            await asyncio.sleep(0.15)

    async def _scroll_unlocked(self, page: Page, delta_y: int = 500, *, skip_overlay: bool = False) -> None:
        if not skip_overlay:
            await self._flash_action_overlay(page, label="滚动", delta_y=delta_y)
        human = self._humanize()
        scrolled = False
        if human is not None:
            scrolled = await human_scroll(page, delta_y, profile=human[0], rng=human[1])
        if not scrolled:
            await page.mouse.wheel(0, delta_y)
            if human is None:
                await asyncio.sleep(0.12)

    async def click(self, target: str) -> dict[str, Any]:
        async with self._op_lock:
            page = await self._require_page()
            try:
                before_ids = {tid for tid, _ in self._sync_tabs()}
                await self._click_unlocked(page, target)
                after_ids = [tid for tid, _ in self._sync_tabs()]
                opened_ids = [tid for tid in after_ids if tid not in before_ids]
                snap = await self._snapshot_unlocked()
                if opened_ids:
                    snap["new_tabs_opened"] = opened_ids
                return snap
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

    async def type_text(
        self,
        target: str,
        text: str,
        *,
        clear: bool = True,
        sequential: bool = True,
        press_enter: bool = False,
        skip_overlay: bool = False,
    ) -> dict[str, Any]:
        """Type into standard or React/Vue controlled inputs with readback verification."""
        async with self._op_lock:
            page = await self._require_page()
            try:
                await self._type_text_unlocked(
                    page,
                    target,
                    text,
                    clear=clear,
                    sequential=sequential,
                    press_enter=press_enter,
                    skip_overlay=skip_overlay,
                )
                return await self._snapshot_unlocked()
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

    async def press_key(self, key: str) -> dict[str, Any]:
        async with self._op_lock:
            page = await self._require_page()
            try:
                await self._press_key_unlocked(page, key)
                return await self._snapshot_unlocked()
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

    async def scroll(self, delta_y: int = 500) -> dict[str, Any]:
        async with self._op_lock:
            page = await self._require_page()
            try:
                await self._scroll_unlocked(page, delta_y)
                return await self._snapshot_unlocked()
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

    async def act_batch(
        self,
        steps: list[dict[str, Any]],
        *,
        skip_overlay_steps: set[int] | None = None,
    ) -> dict[str, Any]:
        """Execute 1..10 ordered browser actions under a single lock with one final snapshot."""
        if not isinstance(steps, list) or not (1 <= len(steps) <= 10):
            raise ValueError("steps 必须是包含 1..10 个步骤的数组")

        normalized_steps: list[dict[str, Any]] = []
        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                raise ValueError(f"steps[{idx}] 必须是对象")
            action = str(raw_step.get("action") or "").strip().lower()
            if action not in _ACT_BATCH_ALLOWED_ACTIONS:
                raise ValueError(
                    f"steps[{idx}].action 不支持 {action!r}（仅支持：{', '.join(sorted(_ACT_BATCH_ALLOWED_ACTIONS))}）"
                )
            norm: dict[str, Any] = {
                "action": action,
                "skip_overlay": bool(raw_step.get("skip_overlay", False)),
            }
            if action == "click":
                target = str(raw_step.get("target") or "").strip()
                if not target:
                    raise ValueError(f"steps[{idx}] (click) 缺少 target")
                norm["target"] = target
            elif action == "type":
                target = str(raw_step.get("target") or "").strip()
                if not target:
                    raise ValueError(f"steps[{idx}] (type) 缺少 target")
                raw_text = raw_step.get("text")
                if raw_text is None or not isinstance(raw_text, str):
                    raise ValueError(f"steps[{idx}] (type) 的 text 必须是字符串")
                norm["target"] = target
                norm["text"] = raw_text
                norm["clear"] = bool(raw_step.get("clear", True))
                norm["sequential"] = bool(raw_step.get("sequential", True))
                norm["press_enter"] = bool(raw_step.get("press_enter", False))
            elif action == "press_key":
                key = str(raw_step.get("key") or "").strip()
                if not key:
                    raise ValueError(f"steps[{idx}] (press_key) 缺少 key")
                norm["key"] = key
            elif action == "scroll":
                raw_dy = raw_step.get("delta_y", 500)
                if isinstance(raw_dy, bool):
                    raise ValueError(f"steps[{idx}] (scroll) 的 delta_y 不能是布尔值")
                try:
                    dy_f = float(raw_dy)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"steps[{idx}] (scroll) 的 delta_y 必须是整数") from exc
                if not math.isfinite(dy_f):
                    raise ValueError(f"steps[{idx}] (scroll) 的 delta_y 不能是 NaN 或 Infinity")
                norm["delta_y"] = max(-50000, min(int(dy_f), 50000))
            elif action == "wait":
                raw_ms = raw_step.get("ms", 300)
                if isinstance(raw_ms, bool):
                    raise ValueError(f"steps[{idx}] (wait) 的 ms 不能是布尔值")
                try:
                    ms_f = float(raw_ms)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"steps[{idx}] (wait) 的 ms 必须是数字") from exc
                if not math.isfinite(ms_f):
                    raise ValueError(f"steps[{idx}] (wait) 的 ms 不能是 NaN 或 Infinity")
                norm["ms"] = max(50, min(int(ms_f), 5000))
            normalized_steps.append(norm)

        skip_set: set[int] = {int(i) for i in skip_overlay_steps} if skip_overlay_steps else set()

        async with self._op_lock:
            page = await self._require_page()
            try:
                initial_route_key = self._batch_route_key(str(getattr(page, "url", "") or ""))
                before_tab_ids = {tid for tid, _ in self._sync_tabs()}
                step_results: list[dict[str, Any]] = []
                stopped_reason = ""
                error_count = 0
                opened_ids: list[str] = []

                for idx, step in enumerate(normalized_steps):
                    action = step["action"]
                    step_skip = (idx in skip_set) or bool(step.get("skip_overlay", False))
                    entry: dict[str, Any] = {"index": idx, "action": action, "ok": True}
                    if "target" in step:
                        entry["target"] = step["target"]
                    if action == "scroll":
                        entry["delta_y"] = step["delta_y"]
                    elif action == "wait":
                        entry["ms"] = step["ms"]
                    elif action == "press_key" and self._should_flash_key(step["key"]):
                        entry["key"] = step["key"]

                    try:
                        if action == "click":
                            await self._click_unlocked(page, step["target"], skip_overlay=step_skip)
                        elif action == "type":
                            await self._type_text_unlocked(
                                page,
                                step["target"],
                                step["text"],
                                clear=step["clear"],
                                sequential=step["sequential"],
                                press_enter=step["press_enter"],
                                skip_overlay=step_skip,
                            )
                        elif action == "press_key":
                            await self._press_key_unlocked(page, step["key"], skip_overlay=step_skip)
                        elif action == "scroll":
                            await self._scroll_unlocked(page, step["delta_y"], skip_overlay=step_skip)
                        elif action == "wait":
                            await asyncio.sleep(step["ms"] / 1000.0)
                    except Exception as exc:
                        error_count += 1
                        entry["ok"] = False
                        secrets: list[str] = []
                        if action == "type":
                            secrets.append(step["text"])
                        elif action == "press_key" and not self._should_flash_key(step["key"]):
                            secrets.append(step["key"])
                        entry["error"] = _scrub_step_error(str(exc), secrets)
                        step_results.append(entry)
                        await self._clear_action_overlay_on_abort(page)
                        stopped_reason = "step_error"
                        break

                    step_results.append(entry)

                    if page.is_closed():
                        after_ids = [tid for tid, _ in self._sync_tabs()]
                        newly_opened = [tid for tid in after_ids if tid not in before_tab_ids]
                        if newly_opened:
                            opened_ids.extend(tid for tid in newly_opened if tid not in opened_ids)
                            entry["new_tabs_opened"] = newly_opened
                        stopped_reason = "tab_closed"
                        break

                    after_ids = [tid for tid, _ in self._sync_tabs()]
                    newly_opened = [tid for tid in after_ids if tid not in before_tab_ids]
                    if newly_opened:
                        opened_ids.extend(tid for tid in newly_opened if tid not in opened_ids)
                        entry["new_tabs_opened"] = newly_opened
                        stopped_reason = "new_tab_opened"
                        break

                    cur_route_key = self._batch_route_key(str(getattr(page, "url", "") or ""))
                    if cur_route_key != initial_route_key:
                        entry["navigated_to"] = str(getattr(page, "url", "") or "")
                        stopped_reason = "navigated"
                        break

                if stopped_reason == "navigated" and not page.is_closed():
                    await self._refresh_fingerprint_diagnostics(page)

                if page.is_closed():
                    live_tabs = self._sync_tabs()
                    if live_tabs:
                        snap = await self._snapshot_unlocked()
                    else:
                        snap = {
                            "session_id": self.session_id,
                            "display": self.display.display_str,
                            "url": "",
                            "title": "",
                            "active_tab_id": "",
                            "tab_count": 0,
                            "tabs": [],
                            "human_verification_required": False,
                            "verification_reason": "",
                            "aria_snapshot": "",
                            "interactive_elements": [],
                            "text_preview": "",
                            "har_entries": len(self._collector.entries) if self._collector else 0,
                            "bundle_assets": len(self._collector.saved_assets) if self._collector else 0,
                        }
                else:
                    snap = await self._snapshot_unlocked()

                if opened_ids:
                    snap["new_tabs_opened"] = opened_ids
                return {
                    **snap,
                    "human_verification_required": bool(snap.get("human_verification_required", False)),
                    "ok": error_count == 0,
                    "executed_steps": len(step_results),
                    "total_steps": len(normalized_steps),
                    "stopped_reason": stopped_reason,
                    "step_results": step_results,
                }
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

    async def drag(
        self,
        *,
        target: str = "",
        end_target: str = "",
        start_x: float | None = None,
        start_y: float | None = None,
        end_x: float | None = None,
        end_y: float | None = None,
        delta_x: float | None = None,
        delta_y: float | None = None,
        duration_ms: int = 600,
        steps: int = 24,
    ) -> dict[str, Any]:
        """Controlled pointer drag with human-like trajectory and bounded coordinates.

        Start point comes from `target` (snapshot ref / CSS selector center) or explicit
        viewport coordinates `(start_x, start_y)`. End point comes from `end_target`,
        explicit `(end_x, end_y)`, or `delta_x`/`delta_y` offsets relative to the start.
        Every point is clamped inside the viewport so a hallucinated coordinate cannot
        drag outside the window.
        """
        def _num(value: Any, label: str) -> float:
            if isinstance(value, bool) or value is None:
                raise ValueError(f"{label} 必须是数字")
            try:
                result = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{label} 必须是数字") from exc
            if not math.isfinite(result):
                raise ValueError(f"{label} 不能是 NaN 或 Infinity")
            return result

        def _opt_num(value: Any, label: str) -> float | None:
            return None if value is None else _num(value, label)

        s_x = _opt_num(start_x, "start_x")
        s_y = _opt_num(start_y, "start_y")
        e_x = _opt_num(end_x, "end_x")
        e_y = _opt_num(end_y, "end_y")
        d_x = _opt_num(delta_x, "delta_x")
        d_y = _opt_num(delta_y, "delta_y")
        if isinstance(duration_ms, bool) or isinstance(steps, bool):
            raise ValueError("duration_ms / steps 不能是布尔值")
        duration_ms_f = _num(duration_ms, "duration_ms") if duration_ms is not None else 600.0
        steps_f = _num(steps, "steps") if steps is not None else 24.0

        async with self._op_lock:
            page = await self._require_page()
            try:
                vw, vh = 1440.0, 900.0
                try:
                    inner = await page.evaluate("() => [window.innerWidth, window.innerHeight]")
                    if isinstance(inner, (list, tuple)) and len(inner) >= 2 and inner[0] and inner[1]:
                        vw, vh = float(inner[0]), float(inner[1])
                except Exception:
                    inner = None
                if not vw or not vh or inner is None:
                    viewport = page.viewport_size
                    if viewport and viewport.get("width") and viewport.get("height"):
                        vw, vh = float(viewport["width"]), float(viewport["height"])
                    else:
                        cfg = self._current_config or {}
                        display = getattr(self, "display", None)
                        disp_w = getattr(display, "_screen_width", 0) or 0
                        disp_h = getattr(display, "_screen_height", 0) or 0
                        vw = float(disp_w or cfg.get("width") or cfg.get("screen_width") or vw or 1440)
                        vh = float(disp_h or cfg.get("height") or cfg.get("screen_height") or vh or 900)
                vw = max(1.0, vw)
                vh = max(1.0, vh)

                async def _center_of(selector_target: str) -> tuple[float, float]:
                    selector = self._resolve_selector(selector_target)
                    loc = page.locator(selector).first
                    await self._scroll_to_center(loc)
                    box = await loc.bounding_box(timeout=5000)
                    if not box:
                        raise ValueError(f"元素不可见或没有尺寸: {selector_target}")
                    return float(box["x"]) + float(box["width"]) / 2, float(box["y"]) + float(box["height"]) / 2

                if target.strip():
                    sx, sy = await _center_of(target.strip())
                elif s_x is not None and s_y is not None:
                    sx, sy = s_x, s_y
                else:
                    raise ValueError("必须提供 target 或 (start_x, start_y) 作为拖拽起点")

                if end_target.strip():
                    ex, ey = await _center_of(end_target.strip())
                else:
                    # Relative offset mode: supplying only delta_x or only delta_y defaults the other to 0.
                    if d_x is not None or d_y is not None:
                        ex = sx + (d_x if d_x is not None else 0.0)
                        ey = sy + (d_y if d_y is not None else 0.0)
                    elif e_x is not None and e_y is not None:
                        ex, ey = e_x, e_y
                    elif e_x is not None and e_y is None:
                        ex, ey = e_x, sy
                    elif e_y is not None and e_x is None:
                        ex, ey = sx, e_y
                    else:
                        raise ValueError("必须提供 end_target、end_x/end_y 或 delta_x/delta_y 作为拖拽终点")

                def _clamp(x: float, y: float) -> tuple[float, float]:
                    return max(0.0, min(vw - 1, x)), max(0.0, min(vh - 1, y))

                sx, sy = _clamp(sx, sy)
                ex, ey = _clamp(ex, ey)
                await self._flash_action_overlay(page, label="拖拽", start=(sx, sy), end=(ex, ey))
                steps = max(6, min(int(steps_f or 24), 80))
                duration_ms = max(150, min(int(duration_ms_f or 600), 4000))
                per_step_ms = duration_ms / steps

                rng = random.Random()
                await page.mouse.move(sx, sy)
                await asyncio.sleep(0.09)
                button_down = False
                await page.mouse.down()
                button_down = True
                try:
                    await asyncio.sleep(0.06)

                    profile = humanize_profile(getattr(self, "_humanize_level", 1))
                    amplitude = min(6.0, math.hypot(ex - sx, ey - sy) * 0.02)
                    phase = rng.uniform(0, math.pi)
                    step_sleep_s = max(4, int(per_step_ms)) / 1000.0
                    if profile is not None:
                        path = bezier_path(
                            (sx, sy),
                            (ex, ey),
                            steps=steps,
                            curvature=profile.curvature,
                            jitter_px=max(profile.jitter_px, amplitude * 0.35),
                            rng=rng,
                        )
                    else:
                        path = []
                        for i in range(1, steps + 1):
                            t = i / steps
                            # Ease-in-out cubic curve, plus tiny decaying lateral jitter (zero at both ends).
                            eased = 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2
                            jitter = math.sin(math.pi * t) * amplitude * math.sin(2 * math.pi * t + phase) * 0.35
                            path.append((sx + (ex - sx) * eased, sy + (ey - sy) * eased + jitter))
                    for x, y in path:
                        cx, cy = _clamp(x, y)
                        await page.mouse.move(round(cx, 1), round(cy, 1))
                        await asyncio.sleep(step_sleep_s)
                    await page.mouse.move(round(ex, 1), round(ey, 1))
                    await asyncio.sleep(0.07)
                finally:
                    if button_down:
                        try:
                            await page.mouse.up()
                        except Exception:
                            pass
                        button_down = False
                await asyncio.sleep(0.25)
                snap = await self._snapshot_unlocked()
                snap["drag"] = {
                    "from": [round(sx, 1), round(sy, 1)],
                    "to": [round(ex, 1), round(ey, 1)],
                    "distance": round(math.hypot(ex - sx, ey - sy), 1),
                    "steps": steps,
                    "duration_ms": duration_ms,
                }
                return snap
            except BaseException:
                await self._clear_action_overlay_on_abort(page)
                raise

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
            "timezone_id": str(cfg.get("timezone_id") or "UTC"),
            "fingerprint": extract_pinnable_fingerprint(cfg),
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
        self._in_flight_check: Callable[[str], int] | None = None

    def set_in_flight_check(self, check: Callable[[str], int] | None) -> None:
        self._in_flight_check = check

    def _is_session_busy(
        self,
        sid: str,
        mgr: Any,
        in_flight_check: Callable[[str], int] | None = None,
    ) -> bool:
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

    async def _get_or_create_unlocked(
        self, session_id: str = "", *, run_id: str = "", browser_id: str = ""
    ) -> CamoucatManager:
        sid = normalize_session_key(session_id)
        existing = self.sessions.get(sid)
        if existing is not None:
            if (run_id or "").strip():
                existing.run_id = normalize_session_id(run_id)
            if (browser_id or "").strip():
                existing.browser_id = normalize_browser_subdir(browser_id) or "default"
            existing.touch()
            return existing

        # Evict the oldest IDLE session if we reached max concurrent browser processes; never evict busy sessions.
        if len(self.sessions) >= self.max_sessions:
            evictable = [
                k for k, m in self.sessions.items() if not self._is_session_busy(k, m)
            ]
            if not evictable:
                raise RuntimeError(
                    f"并发浏览器实例已达上限（{self.max_sessions} 个会话均处于活跃执行中，请稍后重试或关闭空闲会话）"
                )
            oldest_sid = min(evictable, key=lambda k: self.sessions[k].last_active_at)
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

    async def get_or_create(
        self, session_id: str = "", *, run_id: str = "", browser_id: str = ""
    ) -> CamoucatManager:
        async with self._pool_lock:
            return await self._get_or_create_unlocked(session_id, run_id=run_id, browser_id=browser_id)

    @asynccontextmanager
    async def acquire_session(
        self,
        session_id: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        create: bool = True,
        require_running: bool = False,
    ):
        """Atomically fetch/create a manager and hold an operation lease (`_active_ops`) under `_pool_lock`.

        Prevents reclaim, idle reaper, or max-session eviction from detaching/closing the manager
        between lookup and action execution.
        """
        sid = normalize_session_key(session_id)
        mgr: Any = None
        leased = False
        if create and "get_or_create" in self.__dict__:
            kw: dict[str, Any] = {}
            if run_id:
                kw["run_id"] = run_id
            if browser_id:
                kw["browser_id"] = browser_id
            mgr = await self.get_or_create(sid, **kw)
            if mgr is not None and hasattr(mgr, "_active_ops"):
                mgr._active_ops = int(getattr(mgr, "_active_ops", 0) or 0) + 1
                leased = True
        elif not create and "get_existing" in self.__dict__:
            cand = self.get_existing(sid)
            if cand is not None and (not require_running or bool(cand.status().get("running"))):
                mgr = cand
                if hasattr(mgr, "_active_ops"):
                    mgr._active_ops = int(getattr(mgr, "_active_ops", 0) or 0) + 1
                    leased = True
        else:
            async with self._pool_lock:
                if create:
                    mgr = await self._get_or_create_unlocked(sid, run_id=run_id, browser_id=browser_id)
                else:
                    cand = self.sessions.get(sid)
                    if cand is not None and (not require_running or bool(cand.status().get("running"))):
                        mgr = cand
                if mgr is not None:
                    mgr._active_ops = int(getattr(mgr, "_active_ops", 0) or 0) + 1
                    mgr.touch()
                    leased = True
        try:
            yield mgr
        finally:
            if leased and mgr is not None:
                mgr._active_ops = max(0, int(getattr(mgr, "_active_ops", 1) or 1) - 1)
                if hasattr(mgr, "touch"):
                    mgr.touch()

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

    async def ensure_vnc_started(self, session_id: str = "") -> int:
        """Ensure x11vnc is running for `session_id`'s virtual display before bridging /websockify."""
        sid = normalize_session_key(session_id)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            port = await mgr.display.ensure_vnc_started()
            if port:
                return port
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
            "chromeless": True,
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
        expected_instance_id: str | None = None,
        expected_generation: int | None = None,
        skip_if_busy: bool = False,
        in_flight_check: Callable[[str], int] | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        sid = normalize_session_key(session_id)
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
            mgrs = []
            for k in target_keys:
                cand = self.sessions.get(k)
                if cand is None:
                    continue
                if expected_instance_id is not None and str(getattr(cand, "instance_id", "") or "") != str(expected_instance_id):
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
            finally:
                try:
                    await mgr.display.stop()
                except Exception:
                    pass
                self._release_display(mgr.display)
            closed_keys.append(k)
        # Even if session was already evicted, sweep orphaned /tmp browser profiles if pool is empty.
        if not mgrs and not self.sessions:
            rem_dirs, freed_b = await asyncio.to_thread(_cleanup_orphan_temp_profiles)
            totals["removed_temp_dirs"] += rem_dirs
            totals["freed_tmp_bytes"] += freed_b
            await asyncio.to_thread(gc.collect)
        return closed_keys, totals

    async def reap_idle_sessions(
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
        stale: list[tuple[str, CamoucatManager]] = []
        async with self._pool_lock:
            for k, mgr in list(self.sessions.items()):
                if mgr.last_active_at >= cutoff:
                    continue
                if self._is_session_busy(k, mgr, in_flight_check):
                    mgr.touch()
                    continue
                popped = self.sessions.pop(k, None)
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
                try:
                    await mgr.close(stop_display=True, flush_artifacts=False)
                except TypeError:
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

"""Validation and canonicalization of controlled browser launch overrides."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from .browser_fingerprint import normalize_geolocation_origins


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
        "geolocation_origins",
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
            or not all(
                isinstance(f, str)
                and 0 < len(f.strip()) <= 128
                and not re.search(r"[\x00-\x1f\x7f]", f)
                for f in fonts
            )
        ):
            raise ValueError(f"fingerprint.fonts 必须是最多 {_MAX_OVERRIDE_ENTRIES} 个字体名称的字符串数组")
        cleaned["fonts"] = [f.strip() for f in fonts]
    if "geolocation_origins" in raw and raw["geolocation_origins"] is not None:
        cleaned["geolocation_origins"] = normalize_geolocation_origins(raw["geolocation_origins"])
    for bkey in (
        "block_webrtc",
        "block_webgl",
        "block_images",
        "disable_coop",
        "canvas_noise",
        "enable_cache",
        "fingerprint_preset",
    ):
        if bkey in raw and raw[bkey] is not None:
            if not isinstance(raw[bkey], bool):
                raise ValueError(f"fingerprint.{bkey} 必须是布尔值")
            cleaned[bkey] = raw[bkey]
    if "humanize" in raw and raw["humanize"] is not None:
        raw_hz = raw["humanize"]
        if isinstance(raw_hz, bool):
            cleaned["humanize"] = raw_hz
        elif isinstance(raw_hz, str) and raw_hz.strip().lower() in ("off", "balanced", "strict"):
            cleaned["humanize"] = raw_hz.strip().lower()
        else:
            raise ValueError("fingerprint.humanize 必须是布尔值或 off / balanced / strict")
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


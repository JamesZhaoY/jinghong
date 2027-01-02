"""Chrome 159 + Patchright stealth browser driver and dual-engine session pool.

Reuses the mature Playwright tab/snapshot/click/HAR/collector implementation from
`CamoucatManager` while launching Google's official Chrome binary via Patchright's
patched Playwright driver instead of Firefox/Camoucat.
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape


from .browser_fingerprint import (
    FINGERPRINT_SELF_CHECK_JS,
    check_fonts_for_os,
    derive_profile_noise_seed,
    evaluate_fingerprint_diagnostics,
    resolve_locale_and_timezone,
)
from .camoucat_driver import (
    CamoucatManager,
    LiveArtifactCollector,
    _SessionDisplay,
    _cleanup_orphan_temp_profiles,
    _display_in_use,
    _parse_screen_res,
    _query_display_resolution,
    _query_display_workarea,
    _snap_browser_window_to_display,
    normalize_browser_launch_overrides,
    normalize_humanize_level,
    normalize_session_id,
    normalize_browser_subdir,
    normalize_session_key,
    parse_session_key,
    session_matches_scope,
)
from .log_utils import log_exception

SANDBOX_CHROME_CACHE = "/opt/chrome-cache"
CHROME_ENGINE = "chrome"
FIREFOX_ENGINE = "firefox"
DEFAULT_CHROME_OS = "windows"
CHROME_OS_VALUES = ("windows", "linux", "macos")
_DESKTOP_HARDWARE_CONCURRENCY_POOL = (4, 8, 8, 12, 16)
_CHROME_TMP_PREFIX = "jh-chrome-"
_CHROME_ORPHAN_MARKERS = ("--user-data-dir=/tmp/jh-chrome-", "/google-chrome/chrome")
_CLEAN_FONT_DIR_LOCK = threading.Lock()
_FONT_EXTS = (".ttf", ".otf", ".ttc", ".otc")
_INTERNAL_TARGET_URL_PREFIXES = ("chrome-extension://", "chrome://", "devtools://")
_CACHEDIR_TAG_RE = re.compile(r"<cachedir\b[^>]*>.*?</cachedir>", re.IGNORECASE | re.DOTALL)


def normalize_chrome_os(raw: Any, *, default: str = "") -> str:
    value = str(raw or "").strip().lower()
    if value in ("windows", "win", "win32", "win64"):
        return "windows"
    if value in ("macos", "mac", "darwin", "osx"):
        return "macos"
    if value in ("linux", "ubuntu", "debian"):
        return "linux"
    if value in ("", "auto", "default"):
        fallback = (
            str(default or "").strip().lower()
            or os.environ.get("JINGHONG_DEFAULT_CHROME_OS", DEFAULT_CHROME_OS).strip().lower()
        )
        return fallback if fallback in CHROME_OS_VALUES else DEFAULT_CHROME_OS
    raise ValueError(f"不支持的 Chrome 指纹系统：{raw!r}（可选：windows、linux、macos）")


def normalize_browser_engine(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value in ("chrome", "chromium", "chrome_patchright", "google-chrome"):
        return CHROME_ENGINE
    if value in ("firefox", "camoucat", "camoufox"):
        return FIREFOX_ENGINE
    if value in ("", "auto", "default"):
        default_val = os.environ.get("JINGHONG_DEFAULT_BROWSER_ENGINE", "firefox").strip().lower()
        return CHROME_ENGINE if default_val == CHROME_ENGINE else FIREFOX_ENGINE
    raise ValueError(f"不支持的浏览器引擎：{raw!r}（可选：chrome、firefox）")


def get_chrome_runtime_info() -> dict[str, Any]:
    cache_root = Path(SANDBOX_CHROME_CACHE)
    active_file = cache_root / "active.json"
    version = ""
    resolved = ""
    if active_file.is_file():
        try:
            data = json.loads(active_file.read_text(encoding="utf-8"))
            binary_rel = str(data.get("binary_rel") or "").strip()
            candidate = (cache_root / binary_rel).resolve()
            if (
                binary_rel
                and str(candidate).startswith(str(cache_root.resolve()) + os.sep)
                and candidate.is_file()
                and candidate.parent.name == "google-chrome"
            ):
                resolved = str(candidate)
                version = str(data.get("version") or "")
        except Exception:
            pass
    if not resolved and (cache_root / "chrome").is_dir():
        for candidate in sorted((cache_root / "chrome").glob("*/google-chrome/chrome"), reverse=True):
            if candidate.is_file():
                resolved = str(candidate.resolve())
                m = re.match(r"^(\d+\.\d+\.\d+\.\d+)", candidate.parent.parent.name)
                version = m.group(1) if m else candidate.parent.parent.name.split("-")[0]
                break
    return {
        "installed": bool(resolved),
        "path": resolved,
        "version": version,
        "engine": CHROME_ENGINE,
        "driver": "patchright",
        "distribution": "google-chrome-stable",
    }


def _clean_chrome_temp_profiles(min_age_sec: float = 3.0) -> tuple[int, int]:
    removed, freed = _cleanup_orphan_temp_profiles()
    root = Path(tempfile.gettempdir())
    if not root.is_dir():
        return removed, freed
    active = ""
    proc_root = Path("/proc")
    if proc_root.is_dir():
        chunks: list[str] = []
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                if raw:
                    chunks.append(raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
            except OSError:
                pass
        active = "\n".join(chunks)
    now = time.time()
    for item in root.iterdir():
        if not item.name.startswith(_CHROME_TMP_PREFIX) or not item.is_dir() or item.is_symlink():
            continue
        try:
            if (now - item.stat().st_mtime) < min_age_sec:
                continue
            if str(item) in active:
                continue
            size = sum(f.stat().st_size for f in item.rglob("*") if f.is_file())
            shutil.rmtree(item, ignore_errors=True)
            if not item.exists():
                removed += 1
                freed += size
        except OSError:
            continue
    return removed, freed


def _kill_tracked_pids(tracked: set[int]) -> int:
    killed = 0
    for pid in tracked:
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed


def _chrome_major_version(version: str) -> str:
    m = re.match(r"^(\d+)", str(version or "").strip())
    return m.group(1) if m else "159"


def _chrome_navigator_platform(target_os: str) -> str:
    os_key = normalize_chrome_os(target_os)
    if os_key == "windows":
        return "Win32"
    if os_key == "macos":
        return "MacIntel"
    return "Linux x86_64"


def _build_chrome_ua_metadata(
    target_os: str,
    version: str,
    ua: str,
    *,
    cpu_arch: str = "",
) -> dict[str, Any]:
    os_key = normalize_chrome_os(target_os)
    major = _chrome_major_version(version)
    full_ver = str(version or "").strip() or f"{major}.0.0.0"
    req_arch = str(cpu_arch or "").strip().lower()
    if os_key == "windows":
        platform_name = "Windows"
        platform_version = "15.0.0"
        arch = req_arch if req_arch in ("x86", "arm") else "x86"
    elif os_key == "macos":
        platform_name = "macOS"
        platform_version = "15.2.0"
        arch = req_arch if req_arch in ("x86", "arm") else "arm"
    else:
        platform_name = "Linux"
        platform_version = ""
        # Match Chrome's frozen desktop Linux x86_64 UA/platform unless caller explicitly requests ARM.
        arch = req_arch if req_arch in ("x86", "arm") else "x86"
    return {
        "brands": [
            {"brand": "Google Chrome", "version": major},
            {"brand": "Chromium", "version": major},
            {"brand": "Not/A)Brand", "version": "8"},
        ],
        "fullVersion": full_ver,
        "fullVersionList": [
            {"brand": "Google Chrome", "version": full_ver},
            {"brand": "Chromium", "version": full_ver},
            {"brand": "Not/A)Brand", "version": "8.0.0.0"},
        ],
        "platform": platform_name,
        "platformVersion": platform_version,
        "architecture": arch,
        "bitness": "64",
        "model": "",
        "mobile": False,
        "wow64": False,
        "formFactors": ["Desktop"],
    }


def _build_chrome_user_agent(target_os: str, version: str = "") -> str:
    os_key = normalize_chrome_os(target_os)
    major = _chrome_major_version(version)
    if os_key == "windows":
        return f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    if os_key == "macos":
        return f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    # Desktop Chrome freezes Linux UA to X11; Linux x86_64 even on ARM64 hosts (UA Reduction).
    return f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"


def _build_chrome_ua_override_payload(
    target_os: str,
    version: str,
    ua: str,
    accept_lang: str,
    *,
    cpu_arch: str = "",
) -> dict[str, Any]:
    os_key = normalize_chrome_os(target_os)
    return {
        "userAgent": ua,
        "acceptLanguage": accept_lang,
        "platform": _chrome_navigator_platform(os_key),
        "userAgentMetadata": _build_chrome_ua_metadata(os_key, version, ua, cpu_arch=cpu_arch),
    }


def _build_chrome_accept_language(locale: str) -> str:
    clean = (str(locale or "en-US").strip() or "en-US").replace("_", "-")
    base = clean.split("-", 1)[0].lower()
    if base == "en":
        return f"{clean},en" if "-" in clean else "en-US,en"
    if clean.lower() == base:
        return f"{base},en-US,en"
    return f"{clean},{base},en-US,en"


def _resolve_chrome_ui_language(locale: str, executable_path: str) -> str:
    """Pick `--lang` matching an installed Chromium locale pak (e.g. `ja-JP` -> `ja` when only `ja.pak` exists)."""
    clean = (str(locale or "en-US").strip() or "en-US").replace("_", "-")
    base = clean.split("-", 1)[0].lower()
    locales_dir = Path(executable_path).resolve().parent / "locales" if executable_path else None
    if locales_dir and locales_dir.is_dir():
        if clean.lower() in ("en", "en-us") and (locales_dir / "en-US.pak").is_file():
            return "en-US"
        if (locales_dir / f"{clean}.pak").is_file():
            return clean
        if (locales_dir / f"{base}.pak").is_file():
            return base
        return clean
    base_only_locales = {
        "ja", "ko", "ms", "fr", "de", "es", "it", "ru", "ar", "hi", "th", "vi", "tr",
        "nl", "pl", "cs", "sv", "da", "fi", "nb", "el", "he", "id", "uk", "ro", "hu",
        "bg", "sk", "ca", "hr", "sr",
    }
    return base if base in base_only_locales else clean


def _chrome_taskbar_insets(target_os: str) -> tuple[int, int]:
    """Return realistic OS `(top, bottom)` desktop panel/taskbar insets in CSS pixels."""
    os_key = normalize_chrome_os(target_os)
    if os_key == "windows":
        return (0, 40)
    if os_key == "macos":
        return (25, 0)
    return (27, 0)


def _write_chrome_default_preferences(
    udd: Path,
    *,
    accept_lang: str,
    disable_non_proxied_udp: bool = False,
) -> None:
    """Pre-seed Chrome Default/Preferences before launch.

    Seeds `intl.accept_languages` / `intl.selected_languages` so Chrome's baseline HTTP
    `Accept-Language` matches `navigator.languages` from the very first request, and writes
    `webrtc.ip_handling_policy` when non-proxied UDP must be disabled (Chrome 159+ reads
    the Preferences key instead of the legacy `--force-webrtc-ip-handling-policy` switch).
    Intentionally leaves notification permission at Chrome's native default (`default`/`prompt`)
    so CreepJS `notificationIsDenied` is not triggered.
    """
    try:
        def_dir = udd / "Default"
        def_dir.mkdir(parents=True, exist_ok=True)
        prefs_path = def_dir / "Preferences"
        prefs: dict[str, Any] = {}
        if prefs_path.is_file():
            try:
                loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    prefs = loaded
            except Exception:
                prefs = {}
        if not isinstance(prefs.get("intl"), dict):
            prefs["intl"] = {}
        intl_cfg = prefs["intl"]
        if accept_lang:
            intl_cfg["accept_languages"] = accept_lang
            intl_cfg["selected_languages"] = accept_lang
        if disable_non_proxied_udp:
            if not isinstance(prefs.get("webrtc"), dict):
                prefs["webrtc"] = {}
            prefs["webrtc"]["ip_handling_policy"] = "disable_non_proxied_udp"
        prefs_path.write_text(json.dumps(prefs, separators=(",", ":")), encoding="utf-8")
    except OSError as exc:
        log_exception("ChromeManager._write_chrome_default_preferences", exc)


def _derive_chrome_hardware_concurrency(seed: int) -> int:
    return _DESKTOP_HARDWARE_CONCURRENCY_POOL[int(seed) % len(_DESKTOP_HARDWARE_CONCURRENCY_POOL)]


_FALLBACK_WIN11_BASE_FONTS: frozenset[str] = frozenset(
    {
        "Arial",
        "Arial Black",
        "Bahnschrift",
        "Calibri",
        "Calibri Light",
        "Cambria",
        "Cambria Math",
        "Candara",
        "Candara Light",
        "Comic Sans MS",
        "Consolas",
        "Constantia",
        "Corbel",
        "Corbel Light",
        "Courier New",
        "Ebrima",
        "Franklin Gothic Medium",
        "Gabriola",
        "Gadugi",
        "Georgia",
        "Impact",
        "Ink Free",
        "Javanese Text",
        "Leelawadee UI",
        "Leelawadee UI Semilight",
        "Lucida Console",
        "Lucida Sans Unicode",
        "Malgun Gothic",
        "Malgun Gothic Semilight",
        "Marlett",
        "Microsoft Himalaya",
        "Microsoft JhengHei",
        "Microsoft JhengHei Light",
        "Microsoft JhengHei UI",
        "Microsoft JhengHei UI Light",
        "Microsoft New Tai Lue",
        "Microsoft PhagsPa",
        "Microsoft Sans Serif",
        "Microsoft Tai Le",
        "Microsoft YaHei",
        "Microsoft YaHei Light",
        "Microsoft YaHei UI",
        "Microsoft YaHei UI Light",
        "Microsoft Yi Baiti",
        "MingLiU-ExtB",
        "MingLiU_HKSCS-ExtB",
        "MingLiU_MSCS-ExtB",
        "Mongolian Baiti",
        "MS Gothic",
        "MS PGothic",
        "MS UI Gothic",
        "MV Boli",
        "Myanmar Text",
        "Nirmala Text",
        "Nirmala Text Semilight",
        "Nirmala UI",
        "Nirmala UI Semilight",
        "NSimSun",
        "Palatino Linotype",
        "PMingLiU-ExtB",
        "Sans Serif Collection",
        "Segoe Fluent Icons",
        "Segoe MDL2 Assets",
        "Segoe Print",
        "Segoe Script",
        "Segoe UI",
        "Segoe UI Black",
        "Segoe UI Emoji",
        "Segoe UI Historic",
        "Segoe UI Light",
        "Segoe UI Semibold",
        "Segoe UI Semilight",
        "Segoe UI Symbol",
        "Segoe UI Variable",
        "SimSun",
        "SimSun-ExtB",
        "SimSun-ExtG",
        "Sitka",
        "Sylfaen",
        "Symbol",
        "Tahoma",
        "Times New Roman",
        "Trebuchet MS",
        "Verdana",
        "Webdings",
        "Wingdings",
        "Yu Gothic",
        "Yu Gothic Light",
        "Yu Gothic Medium",
        "Yu Gothic UI",
        "Yu Gothic UI Light",
        "Yu Gothic UI Semibold",
        "Yu Gothic UI Semilight",
    }
)


def _load_clean_os_font_allowlist(os_key: str) -> frozenset[str]:
    """Load clean base OS font families (e.g. stock Windows 11) excluding Linux/LibreOffice/HoloLens packs."""
    groups_key = "win" if os_key == "windows" else ("mac" if os_key == "macos" else "lin")
    try:
        import camoucore

        fb_path = Path(camoucore.__file__).parent / "camoucat" / "font-bases.json"
        if fb_path.is_file():
            data = json.loads(fb_path.read_text(encoding="utf-8"))
            entries = data.get(groups_key) if isinstance(data, dict) else None
            if isinstance(entries, list) and entries:
                first = entries[0]
                fonts = first.get("fonts") if isinstance(first, dict) else None
                if isinstance(fonts, list) and fonts:
                    allowed = {str(f).strip() for f in fonts if str(f).strip()}
                    # Keep bare variable-font roots so `fontconfig/windows/fonts.conf` scan rules
                    # can append their optical-size families (`Sitka *`, `Segoe UI Variable *`).
                    if os_key == "windows":
                        allowed.update({"Sitka", "Segoe UI Variable"})
                    return frozenset(allowed)
    except Exception:
        pass
    return _FALLBACK_WIN11_BASE_FONTS if os_key == "windows" else frozenset()


def _build_clean_chrome_font_dir(
    os_key: str,
    bundle: Path,
    font_dirs: list[Path],
    work_dir: Path,
    *,
    allowlist: frozenset[str] | None = None,
) -> Path | None:
    """Create or reuse a symlink directory containing ONLY clean base-OS font files.

    Camoucat (Firefox) exposes all ~800 bundled faces to Fontconfig and filters them in C++
    via `font.system.whitelist`. Stock Chrome reads every face exposed by Fontconfig, which
    previously mixed Windows fonts (`HoloLens MDL2 Assets`, `Segoe Fluent Icons`) with Linux
    LibreOffice fonts (`DejaVu Sans`, `OpenSymbol`, `Gentium Book Basic`) and exposed 347 faces.
    Filtering at the Fontconfig directory layer removes cross-OS leakage natively via FreeType/Skia.
    """
    fc_query = shutil.which("fc-query")
    if not fc_query:
        return None
    allowed = allowlist if allowlist is not None else _load_clean_os_font_allowlist(os_key)
    if not allowed:
        return None

    all_files = sorted(
        p.resolve()
        for d in font_dirs
        if d.is_dir()
        for p in d.iterdir()
        if p.is_file() and p.suffix.lower() in _FONT_EXTS
    )
    if not all_files:
        return None

    # Build a content-addressed directory key (bundle path + allowlist + file sizes/mtimes)
    # so cache invalidation is exact (even within the same Linux coarse-timer tick) and
    # we never race on an in-place directory swap.
    try:
        file_sigs = [(str(p), st.st_size, st.st_mtime_ns) for p in all_files for st in (p.stat(),)]
    except OSError:
        file_sigs = [(str(p), 0, 0) for p in all_files]
    digest_payload = json.dumps(
        {
            "os": os_key,
            "bundle": str(bundle.resolve()),
            "allowed": sorted(allowed),
            "files": file_sigs,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(digest_payload).hexdigest()

    # Prefer a shared persistent cache under XDG_CACHE_HOME so we run fc-query once per bundle.
    safe_bundle_name = re.sub(r"[^A-Za-z0-9._-]+", "_", bundle.name or "bundle")
    xdg_cache = os.environ.get("XDG_CACHE_HOME") or "/opt/camoucat-cache"
    cache_root = Path(xdg_cache) / "chrome-clean-fonts"
    dir_name = f"{os_key}-{safe_bundle_name}-{digest[:12]}"
    target_dir = cache_root / dir_name
    use_shared = False
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        use_shared = os.access(cache_root, os.W_OK)
    except OSError:
        use_shared = False
    if not use_shared:
        target_dir = work_dir / f"chrome-clean-fonts-{os_key}-{digest[:12]}"

    def _is_valid_manifest(dir_path: Path) -> bool:
        mp = dir_path / ".manifest.json"
        if not mp.is_file():
            return False
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("digest") != digest:
                return False
            expected_count = int(meta.get("count") or 0)
            if expected_count <= 0:
                return False
            # Follow symlinks via is_file() so dangling symlinks are rejected immediately.
            live_count = sum(
                1 for f in dir_path.iterdir() if f.suffix.lower() in _FONT_EXTS and f.is_file()
            )
            return live_count == expected_count
        except Exception:
            return False

    if _is_valid_manifest(target_dir):
        return target_dir

    with _CLEAN_FONT_DIR_LOCK:
        if _is_valid_manifest(target_dir):
            return target_dir

        matched_files: set[Path] = set()
        # Query in chunks to stay safely below ARG_MAX; fail cleanly if any chunk errors.
        chunk_size = 200
        for idx in range(0, len(all_files), chunk_size):
            chunk = [str(p) for p in all_files[idx : idx + chunk_size]]
            try:
                proc = subprocess.run(
                    [fc_query, "--format=%{file}\t%{family}\n", *chunk],
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
                if proc.returncode != 0:
                    return None
                for line in proc.stdout.splitlines():
                    if "\t" not in line:
                        continue
                    fpath_str, fams_raw = line.split("\t", 1)
                    fams = [f.strip() for f in fams_raw.split(",") if f.strip()]
                    if any(f in allowed for f in fams):
                        matched_files.add(Path(fpath_str).resolve())
            except Exception as exc:
                log_exception("ChromeManager._build_clean_chrome_font_dir", exc)
                return None

        if not matched_files:
            return None

        tmp_dir: Path | None = None
        try:
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            tmp_dir = Path(tempfile.mkdtemp(prefix=f".{dir_name}.tmp-", dir=str(target_dir.parent)))
            for i, src in enumerate(sorted(matched_files)):
                resolved_src = src.resolve()
                dst = tmp_dir / resolved_src.name
                if dst.exists() or dst.is_symlink():
                    dst = tmp_dir / f"{i}_{resolved_src.name}"
                dst.symlink_to(resolved_src)
            (tmp_dir / ".manifest.json").write_text(
                json.dumps({"digest": digest, "count": len(matched_files)}),
                encoding="utf-8",
            )
            if _is_valid_manifest(target_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return target_dir
            if target_dir.exists():
                # Content-addressed dir existed in broken/partial state (e.g. dangling symlinks);
                # move aside then publish atomically.
                stale_dir = Path(tempfile.mkdtemp(prefix=f".{dir_name}.stale-", dir=str(target_dir.parent)))
                shutil.rmtree(stale_dir, ignore_errors=True)
                try:
                    target_dir.rename(stale_dir)
                except OSError:
                    shutil.rmtree(target_dir, ignore_errors=True)
                    stale_dir = None
            else:
                stale_dir = None
            tmp_dir.rename(target_dir)
            tmp_dir = None
            if stale_dir is not None and stale_dir.exists():
                shutil.rmtree(stale_dir, ignore_errors=True)
            return target_dir
        except OSError as exc:
            log_exception("ChromeManager._build_clean_chrome_font_dir.atomic_swap", exc)
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return target_dir if _is_valid_manifest(target_dir) else None


def _find_camoucat_bundle_dir() -> Path | None:
    candidates: list[Path] = []
    try:
        from camoucat.pkgman import camoucat_path

        resolved = camoucat_path(download_if_missing=False)
        if resolved:
            candidates.append(Path(resolved))
    except Exception:
        pass
    xdg_cache = os.environ.get("XDG_CACHE_HOME") or "/opt/camoucat-cache"
    cache_base = Path(xdg_cache) / "camoucat" / "browsers" / "official"
    if cache_base.is_dir():
        candidates.extend(sorted((p for p in cache_base.iterdir() if p.is_dir()), reverse=True))
    for cand in candidates:
        if (cand / "fonts").is_dir() and (cand / "fontconfig").is_dir():
            return cand
    return None


_LINUX_CORE_FONTS: tuple[str, ...] = (
    "Abyssinica SIL",
    "Ani",
    "AnjaliOldLipi",
    "Chandas",
    "Chilanka",
    "DejaVu Sans",
    "DejaVu Sans Mono",
    "DejaVu Serif",
    "Droid Sans Fallback",
    "Dyuthi",
    "FreeMono",
    "FreeSans",
    "FreeSerif",
    "Gargi",
    "Garuda",
    "Gubbi",
    "Jamrul",
    "KacstBook",
    "KacstDecorative",
    "KacstDigital",
    "KacstFarsi",
    "KacstLetter",
    "KacstNaskh",
    "KacstOffice",
    "KacstOne",
    "KacstPen",
    "KacstPoster",
    "KacstQurn",
    "KacstScreen",
    "KacstTitle",
    "KacstTitleL",
    "Kalapi",
    "Kalimati",
    "Karumbi",
    "Keraleeyam",
    "Kinnari",
    "LKLUG",
    "Laksaman",
    "Liberation Mono",
    "Liberation Sans",
    "Liberation Sans Narrow",
    "Liberation Serif",
    "Likhan",
    "Lohit Assamese",
    "Lohit Devanagari",
    "Lohit Gujarati",
    "Lohit Gurmukhi",
    "Lohit Kannada",
    "Lohit Malayalam",
    "Lohit Odia",
    "Lohit Tamil",
    "Lohit Telugu",
    "Loma",
    "Manjari",
    "Meera",
    "Nakula",
    "Navilu",
    "Norasi",
    "Noto Color Emoji",
    "Noto Mono",
    "Noto Sans CJK HK",
    "Noto Sans CJK KR",
    "Noto Sans Mono CJK JP",
    "Noto Sans Mono CJK SC",
    "Noto Serif CJK JP",
    "Noto Serif CJK SC",
    "OpenSymbol",
    "Padauk",
    "Padauk Book",
    "Pagul",
    "Phetsarath OT",
    "Pothana2000",
    "Purisa",
    "Rachana",
    "Rekha",
    "Saab",
    "Sahadeva",
    "Samanata",
    "Samyak Devanagari",
    "Samyak Gujarati",
    "Samyak Tamil",
    "Sarai",
    "Sawasdee",
    "Suruma",
    "Tibetan Machine Uni",
    "Tlwg Mono",
    "Tlwg Typewriter",
    "Tlwg Typist",
    "Tlwg Typo",
    "Ubuntu",
    "Umpush",
    "Uroob",
    "Vemana2000",
    "Waree",
    "mry_KacstQurn",
    "ori1Uni",
    "padmaa",
)

# Authentic optional Ubuntu/GNOME/CJK/URW desktop fonts sampled per profile seed so
# different profiles get distinct font hashes while staying in a realistic ~115-145 count
# and excluding obscure server/script fonts (e.g. aakar, Gunjala Gondi, Cuneiform).
_LINUX_OPTIONAL_DESKTOP_FONTS: tuple[str, ...] = (
    "Ubuntu Mono",
    "Ubuntu Condensed",
    "Ubuntu Light",
    "Ubuntu Thin",
    "Cantarell",
    "Cantarell Light",
    "Cantarell Extra Bold",
    "DejaVu Sans Condensed",
    "DejaVu Sans Light",
    "DejaVu Serif Condensed",
    "DejaVu Math TeX Gyre",
    "Noto Sans",
    "Noto Serif",
    "Noto Sans Mono",
    "Noto Sans CJK JP",
    "Noto Sans CJK SC",
    "Noto Sans CJK TC",
    "Noto Serif CJK HK",
    "Noto Serif CJK KR",
    "Noto Serif CJK TC",
    "Noto Sans Mono CJK HK",
    "Noto Sans Mono CJK KR",
    "Noto Sans Mono CJK TC",
    "Nimbus Sans",
    "Nimbus Sans Narrow",
    "Nimbus Roman",
    "Nimbus Mono PS",
    "URW Bookman",
    "URW Gothic",
    "C059",
    "P052",
    "Z003",
    "D050000L",
    "Standard Symbols PS",
    "Khmer OS",
    "Khmer OS System",
    "WenQuanYi Micro Hei",
    "WenQuanYi Micro Hei Mono",
    "Lohit Bengali",
    "KacstArt",
)


def _select_linux_profile_fonts(
    seed: int,
    extra_fonts: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return deterministic curated Ubuntu desktop font families for a profile seed.

    Always preserves all 97 core Linux families so OS-font consistency checks stay green,
    plus a deterministic subset (10-22 families) of common Ubuntu desktop fonts.
    """
    rng = random.Random(int(seed) ^ 0x4C494E46)
    pick_count = rng.randint(10, min(22, len(_LINUX_OPTIONAL_DESKTOP_FONTS)))
    picked = sorted(rng.sample(_LINUX_OPTIONAL_DESKTOP_FONTS, pick_count))
    seen: set[str] = set()
    ordered: list[str] = []
    for name in (*_LINUX_CORE_FONTS, *picked, *(extra_fonts or ())):
        clean = re.sub(r"[\x00-\x1f\x7f]+", "", str(name or "")).strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered.append(clean)
    return ordered


def _prepare_chrome_fontconfig(
    target_os: str,
    work_dir: Path,
    *,
    camoucat_dir: Path | None = None,
    seed: int = 0,
    extra_fonts: list[str] | tuple[str, ...] | None = None,
    system_fonts_conf: Path | None = None,
) -> tuple[str, str, list[str]]:
    """Build a per-session fontconfig XML for Chrome so OS fonts load natively via FreeType/Skia.

    Returns `(fontconfig_file, font_source, warnings)`.
    """
    os_key = normalize_chrome_os(target_os)
    if os_key == "linux":
        sys_conf = system_fonts_conf if system_fonts_conf is not None else Path("/etc/fonts/fonts.conf")
        if sys_conf.is_file():
            try:
                allowed_families = _select_linux_profile_fonts(seed, extra_fonts=extra_fonts)
                accept_xml = "\n".join(
                    f'      <pattern><patelt name="family"><string>{_xml_escape(f)}</string></patelt></pattern>'
                    for f in allowed_families
                )
                fc_xml = (
                    '<?xml version="1.0"?>\n'
                    '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
                    "<fontconfig>\n"
                    f'  <include ignore_missing="yes">{_xml_escape(str(sys_conf))}</include>\n'
                    "  <selectfont>\n"
                    "    <acceptfont>\n"
                    f"{accept_xml}\n"
                    "    </acceptfont>\n"
                    "    <rejectfont>\n"
                    "      <pattern/>\n"
                    "    </rejectfont>\n"
                    "  </selectfont>\n"
                    "</fontconfig>\n"
                )
                out_path = work_dir / "chrome-fonts.conf"
                out_path.write_text(fc_xml, encoding="utf-8")
                return str(out_path), "linux_curated_profile", []
            except OSError as exc:
                log_exception("ChromeManager._prepare_chrome_fontconfig.linux", exc)
        return "", "system_fontconfig", []

    bundle = camoucat_dir if camoucat_dir is not None else _find_camoucat_bundle_dir()
    if bundle is not None:
        fonts_root = bundle / "fonts"
        tpl_path = bundle / "fontconfig" / os_key / "fonts.conf"
        required_group = "W" if os_key == "windows" else "M"
        if tpl_path.is_file() and (fonts_root / required_group).is_dir():
            groups_key = "win" if os_key == "windows" else "mac"
            default_groups = ["LMW", "LW", "MW", "W"] if os_key == "windows" else ["LM", "LMW", "M", "MW"]
            groups = default_groups
            groups_json = fonts_root / "groups.json"
            if groups_json.is_file():
                try:
                    parsed = json.loads(groups_json.read_text(encoding="utf-8"))
                    read_by = parsed.get("readBy") if isinstance(parsed, dict) else None
                    if isinstance(read_by, dict) and isinstance(read_by.get(groups_key), list):
                        groups = [str(g) for g in read_by[groups_key] if str(g).strip()]
                except Exception:
                    pass
            font_dirs = [fonts_root / g for g in groups if (fonts_root / g).is_dir()]
            if font_dirs:
                try:
                    clean_dir = _build_clean_chrome_font_dir(os_key, bundle, font_dirs, work_dir)
                    active_dirs = [clean_dir] if clean_dir is not None else font_dirs
                    source_tag = f"camoucat_{os_key}_clean" if clean_dir is not None else f"camoucat_{os_key}_pack"
                    # Strip any template <cachedir> pointing at Camoucat's unfiltered cache before inserting ours.
                    tpl_text = _CACHEDIR_TAG_RE.sub("", tpl_path.read_text(encoding="utf-8"))
                    dirs_xml = "\n".join(f"\t<dir>{_xml_escape(str(d.resolve()))}</dir>" for d in active_dirs)
                    # Use a Chrome-dedicated cache dir so it never collides with Camoucat's full-pack cache.
                    xdg_cache = os.environ.get("XDG_CACHE_HOME") or "/opt/camoucat-cache"
                    shared_cache = Path(xdg_cache) / f"fontconfig-chrome-{os_key}"
                    use_shared_cache = False
                    try:
                        shared_cache.mkdir(parents=True, exist_ok=True)
                        use_shared_cache = os.access(shared_cache, os.W_OK)
                    except OSError:
                        use_shared_cache = False
                    if use_shared_cache:
                        cache_xml = f"\t<cachedir>{_xml_escape(str(shared_cache.resolve()))}</cachedir>"
                    else:
                        local_cache = work_dir / "fc-cache"
                        local_cache.mkdir(parents=True, exist_ok=True)
                        cache_xml = f"\t<cachedir>{_xml_escape(str(local_cache.resolve()))}</cachedir>"
                    marker = '<dir prefix="cwd">fonts</dir>'
                    if marker in tpl_text:
                        fc_xml = tpl_text.replace(marker, f"{dirs_xml}\n{cache_xml}", 1)
                    else:
                        fc_xml = tpl_text.replace("<fontconfig>", f"<fontconfig>\n{dirs_xml}\n{cache_xml}", 1)
                    out_path = work_dir / "chrome-fonts.conf"
                    out_path.write_text(fc_xml, encoding="utf-8")
                    return str(out_path), source_tag, []
                except OSError as exc:
                    log_exception("ChromeManager._prepare_chrome_fontconfig", exc)

    if os_key == "windows":
        return (
            "",
            "system_fontconfig",
            [
                "未检测到 Camoucat Windows 字体包，Chrome(Windows) 当前使用系统通用字体；安装 Camoucat 后将自动复用原生 Windows 字体集。"
            ],
        )
    return (
        "",
        "system_fontconfig",
        [
            "沙盒内未包含 macOS 专属系统字体（如 SF Pro / PingFang SC），Chrome(macOS) 当前仅对齐 UA、Client Hints 与 navigator.platform。"
        ],
    )


class ChromeManager(CamoucatManager):
    """Drives an isolated Chrome 159 instance via Patchright on its own virtual display."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pw_cm: Any = None
        self._pw: Any = None
        self._chrome_udd: Path | None = None
        self._chrome_version = ""
        self._ua_override_payload: dict[str, Any] | None = None
        self._locale_override: str = ""
        self._timezone_override: str = ""
        self._hardware_concurrency: int = 8
        self._page_cdp_sessions: dict[int, Any] = {}
        self._page_cdp_attached: set[int] = set()
        self._page_cdp_listeners: set[int] = set()
        self._page_cdp_locks: dict[int, asyncio.Lock] = {}
        self._browser_cdp_watch: Any = None
        self._browser_cdp_ctrl: Any = None
        self._worker_cdp_sessions: dict[str, str] = {}
        self._worker_cdp_attaching: set[str] = set()
        self._cdp_pending_acks: dict[int, asyncio.Future[Any]] = {}
        self._cdp_tasks: set[asyncio.Task[Any]] = set()
        self._cdp_msg_seq: int = 1000
        self._taskbar_strut_proc: asyncio.subprocess.Process | None = None

    async def _stop_taskbar_strut(self) -> None:
        proc = getattr(self, "_taskbar_strut_proc", None)
        self._taskbar_strut_proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        pass
        except Exception:
            pass

    async def _start_taskbar_strut(
        self,
        *,
        target_os: str,
        width: int,
        height: int,
    ) -> tuple[int, int, int, int]:
        """Reserve an EWMH taskbar/menu-bar strut on Xvfb so Chrome exposes realistic `screen.availHeight`."""
        await self._stop_taskbar_strut()
        top, bottom = _chrome_taskbar_insets(target_os)
        fallback = (0, 0, width, height)
        if sys.platform != "linux" or (top == 0 and bottom == 0) or height - top - bottom < 240:
            return fallback
        helper_path = Path(__file__).resolve().with_name("_x11_strut.py")
        if not helper_path.is_file():
            return fallback
        disp_str = str(getattr(self.display, "display_str", "") or "")
        if not disp_str:
            return fallback
        expected_wa = (0, top, width, height - top - bottom)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-S",
                str(helper_path),
                disp_str,
                str(width),
                str(height),
                str(top),
                str(bottom),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            self._taskbar_strut_proc = proc
            if proc.stdout is not None:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
                    if not line.strip():
                        await self._stop_taskbar_strut()
                        return fallback
                except asyncio.TimeoutError:
                    await self._stop_taskbar_strut()
                    return fallback
            # Wait briefly for Fluxbox to process _NET_WM_STRUT_PARTIAL and publish _NET_WORKAREA.
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    await self._stop_taskbar_strut()
                    return fallback
                wa = await asyncio.to_thread(_query_display_workarea, disp_str)
                if wa == expected_wa:
                    return expected_wa
                await asyncio.sleep(0.04)
            wa_final = await asyncio.to_thread(_query_display_workarea, disp_str)
            if wa_final == expected_wa:
                return expected_wa
            await self._stop_taskbar_strut()
        except Exception as exc:
            log_exception("ChromeManager._start_taskbar_strut", exc)
            await self._stop_taskbar_strut()
        except BaseException:
            await self._stop_taskbar_strut()
            raise
        return fallback

    def _schedule_cdp_task(self, coro: Any) -> asyncio.Task[Any] | None:
        try:
            task: asyncio.Task[Any] = asyncio.create_task(coro)
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass
            return None
        self._cdp_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._cdp_tasks.discard(t)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)
        return task

    def _next_cdp_msg_id(self) -> int:
        self._cdp_msg_seq += 1
        return self._cdp_msg_seq

    def _handle_ctrl_target_message(self, ev: dict[str, Any]) -> None:
        raw = ev.get("message")
        if not isinstance(raw, str) or not raw:
            return
        try:
            payload = json.loads(raw)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        msg_id = payload.get("id")
        if isinstance(msg_id, int):
            fut = self._cdp_pending_acks.pop(msg_id, None)
            if fut is not None and not fut.done():
                fut.set_result(payload)

    async def _send_child_target_cdp(
        self,
        cdp: Any,
        child_sid: str,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 0.8,
        track_ack: bool = False,
    ) -> tuple[int, asyncio.Future[Any] | None]:
        msg_id = self._next_cdp_msg_id()
        ack_fut: asyncio.Future[Any] | None = None
        if track_ack:
            ack_fut = asyncio.get_running_loop().create_future()
            self._cdp_pending_acks[msg_id] = ack_fut
        try:
            await asyncio.wait_for(
                cdp.send(
                    "Target.sendMessageToTarget",
                    {
                        "sessionId": child_sid,
                        "message": json.dumps(
                            {"id": msg_id, "method": method, "params": params},
                            separators=(",", ":"),
                        ),
                    },
                ),
                timeout=max(0.05, timeout),
            )
            return msg_id, ack_fut
        except BaseException:
            if ack_fut is not None:
                self._cdp_pending_acks.pop(msg_id, None)
                if not ack_fut.done():
                    ack_fut.cancel()
            raise

    async def _apply_overrides_to_child_target(
        self,
        cdp: Any,
        child_sid: str,
        target_type: str,
        *,
        await_acks: bool = False,
        total_budget: float = 1.2,
    ) -> None:
        cmds: list[tuple[str, dict[str, Any]]] = []
        if self._ua_override_payload:
            cmds.append(("Emulation.setUserAgentOverride", self._ua_override_payload))
            cmds.append(("Network.setUserAgentOverride", self._ua_override_payload))
        if self._locale_override:
            cmds.append(("Emulation.setLocaleOverride", {"locale": self._locale_override}))
        if self._timezone_override:
            cmds.append(("Emulation.setTimezoneOverride", {"timezoneId": self._timezone_override}))
        if self._hardware_concurrency > 0:
            cmds.append(
                (
                    "Emulation.setHardwareConcurrencyOverride",
                    {"hardwareConcurrency": int(self._hardware_concurrency)},
                )
            )
        if not cmds:
            return

        deadline = time.monotonic() + total_budget
        ack_entries: list[tuple[int, asyncio.Future[Any]]] = []
        try:
            for method, params in cmds:
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                try:
                    mid, fut = await self._send_child_target_cdp(
                        cdp,
                        child_sid,
                        method,
                        params,
                        timeout=min(0.6, remaining),
                        track_ack=await_acks,
                    )
                    if fut is not None:
                        ack_entries.append((mid, fut))
                except asyncio.TimeoutError:
                    break
                except Exception:
                    pass

            if await_acks and ack_entries:
                remaining = deadline - time.monotonic()
                futs = [f for _, f in ack_entries if not f.done()]
                if futs and remaining > 0.02:
                    try:
                        await asyncio.wait(futs, timeout=remaining)
                    except Exception:
                        pass
        finally:
            for mid, f in ack_entries:
                self._cdp_pending_acks.pop(mid, None)
                if not f.done():
                    f.cancel()

    async def _handle_child_target_attached(self, cdp: Any, params: dict[str, Any]) -> None:
        child_sid = str(params.get("sessionId") or "")
        waiting = bool(params.get("waitingForDebugger"))
        target_info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
        target_type = str(target_info.get("type") or "")
        target_url = str(target_info.get("url") or "")
        try:
            if not child_sid or target_url.startswith(_INTERNAL_TARGET_URL_PREFIXES):
                return
            # When browser-level worker CDP is active, let `_browser_cdp_ctrl` own shared/service
            # workers exclusively so page close/navigation never causes locale/tz reversion.
            if self._browser_cdp_ctrl is not None and target_type in ("shared_worker", "service_worker"):
                return
            if target_type in ("page", "iframe", "worker", "shared_worker", "service_worker"):
                await self._apply_overrides_to_child_target(cdp, child_sid, target_type)
        finally:
            if waiting and child_sid:
                try:
                    await self._send_child_target_cdp(cdp, child_sid, "Runtime.runIfWaitingForDebugger", {}, timeout=0.6)
                except Exception:
                    pass

    async def _handle_browser_worker_attached(self, ev: dict[str, Any]) -> None:
        """Intercept Browser-level SharedWorker / ServiceWorker targets before user script runs.

        Chromium requires `flatten=True` for browser-level `Target.setAutoAttach`, while
        Patchright's `CDPSession` only routes non-flat `Target.sendMessageToTarget` commands.
        We bridge the two cleanly with a watcher browser CDP session (`flatten=True`,
        `waitForDebuggerOnStart=True`) and a controller browser CDP session that opens a
        persistent non-flat attachment, applies overrides, and awaits target-side completion
        acks before releasing the flat debugger pause.
        """
        flat_sid = str(ev.get("sessionId") or "")
        target_info = ev.get("targetInfo") if isinstance(ev.get("targetInfo"), dict) else {}
        target_type = str(target_info.get("type") or "")
        target_id = str(target_info.get("targetId") or "")
        target_url = str(target_info.get("url") or "")
        ctrl = self._browser_cdp_ctrl
        watch = self._browser_cdp_watch
        attaching_claimed = False
        try:
            if (
                ctrl is not None
                and target_id
                and not target_url.startswith(_INTERNAL_TARGET_URL_PREFIXES)
                and target_type in ("shared_worker", "service_worker")
                and target_id not in self._worker_cdp_sessions
                and target_id not in self._worker_cdp_attaching
            ):
                self._worker_cdp_attaching.add(target_id)
                attaching_claimed = True
                att = await asyncio.wait_for(
                    ctrl.send("Target.attachToTarget", {"targetId": target_id, "flatten": False}),
                    timeout=1.5,
                )
                nf_sid = str(att.get("sessionId") or "")
                # Abort if manager closed/reset while we were awaiting attachToTarget.
                if nf_sid and self._browser_cdp_ctrl is ctrl:
                    # Keep the non-flat session alive for the worker's lifetime because Chromium
                    # reverts Emulation overrides when the owning CDP session detaches.
                    self._worker_cdp_sessions[target_id] = nf_sid
                    await self._apply_overrides_to_child_target(
                        ctrl, nf_sid, target_type, await_acks=True, total_budget=0.8
                    )
        except Exception:
            pass
        finally:
            if attaching_claimed:
                self._worker_cdp_attaching.discard(target_id)
            if watch is not None and flat_sid:
                try:
                    await asyncio.wait_for(
                        watch.send("Target.detachFromTarget", {"sessionId": flat_sid}),
                        timeout=1.0,
                    )
                except Exception:
                    pass

    def _handle_browser_worker_detached(self, ev: dict[str, Any]) -> None:
        sid = str(ev.get("sessionId") or "")
        tid = str(ev.get("targetId") or "")
        if tid and sid:
            if self._worker_cdp_sessions.get(tid) == sid:
                self._worker_cdp_sessions.pop(tid, None)
        elif tid:
            self._worker_cdp_sessions.pop(tid, None)
        elif sid:
            for k, v in list(self._worker_cdp_sessions.items()):
                if v == sid:
                    self._worker_cdp_sessions.pop(k, None)

    async def _setup_browser_cdp_worker_overrides(self) -> None:
        if self._context is None or self._context.browser is None or not self._ua_override_payload:
            return
        if self._browser_cdp_watch is not None:
            return
        watch: Any = None
        ctrl: Any = None
        try:
            watch = await self._context.browser.new_browser_cdp_session()
            ctrl = await self._context.browser.new_browser_cdp_session()
            self._browser_cdp_watch = watch
            self._browser_cdp_ctrl = ctrl
            ctrl.on("Target.detachedFromTarget", self._handle_browser_worker_detached)
            ctrl.on("Target.receivedMessageFromTarget", self._handle_ctrl_target_message)
            watch.on(
                "Target.attachedToTarget",
                lambda ev: self._schedule_cdp_task(self._handle_browser_worker_attached(ev)),
            )
            await watch.send(
                "Target.setAutoAttach",
                {
                    "autoAttach": True,
                    "waitForDebuggerOnStart": True,
                    "flatten": True,
                    "filter": [
                        {"type": "shared_worker", "exclude": False},
                        {"type": "service_worker", "exclude": False},
                    ],
                },
            )
        except Exception as exc:
            log_exception("ChromeManager._setup_browser_cdp_worker_overrides", exc)
            self._browser_cdp_watch = None
            self._browser_cdp_ctrl = None
            for s in (watch, ctrl):
                if s is not None:
                    try:
                        await asyncio.wait_for(s.detach(), timeout=1.0)
                    except Exception:
                        pass

    async def _on_new_managed_page(self, page: Any) -> None:
        await self._apply_ua_override(page)

    async def _apply_ua_override(self, page: Any) -> None:
        if page is None or page.is_closed() or not self._ua_override_payload or self._context is None:
            return
        pid = id(page)
        lock = self._page_cdp_locks.setdefault(pid, asyncio.Lock())
        async with lock:
            if page.is_closed() or not self._ua_override_payload or self._context is None:
                if page.is_closed():
                    self._page_cdp_locks.pop(pid, None)
                return
            try:
                cdp = self._page_cdp_sessions.get(pid)
                if cdp is None:
                    cdp = await self._context.new_cdp_session(page)
                    self._page_cdp_sessions[pid] = cdp

                    def _cleanup_page_cdp(*_a: Any, page_key: int = pid) -> None:
                        self._page_cdp_sessions.pop(page_key, None)
                        self._page_cdp_attached.discard(page_key)
                        self._page_cdp_listeners.discard(page_key)
                        self._page_cdp_locks.pop(page_key, None)

                    try:
                        page.on("close", _cleanup_page_cdp)
                    except Exception:
                        pass
                await cdp.send("Emulation.setUserAgentOverride", self._ua_override_payload)
                try:
                    await cdp.send("Network.setUserAgentOverride", self._ua_override_payload)
                except Exception:
                    pass
                if self._locale_override and pid not in self._page_cdp_attached:
                    try:
                        await cdp.send("Emulation.setLocaleOverride", {"locale": self._locale_override})
                    except Exception:
                        pass
                if self._hardware_concurrency > 0:
                    try:
                        await cdp.send(
                            "Emulation.setHardwareConcurrencyOverride",
                            {"hardwareConcurrency": int(self._hardware_concurrency)},
                        )
                    except Exception:
                        pass
                if pid not in self._page_cdp_attached:
                    self._page_cdp_attached.add(pid)
                    try:
                        if pid not in self._page_cdp_listeners:
                            self._page_cdp_listeners.add(pid)
                            cdp.on(
                                "Target.attachedToTarget",
                                lambda ev, sess=cdp: self._schedule_cdp_task(
                                    self._handle_child_target_attached(sess, ev)
                                ),
                            )
                        await cdp.send(
                            "Target.setAutoAttach",
                            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": False},
                        )
                    except Exception:
                        self._page_cdp_attached.discard(pid)
            except Exception as exc:
                self._page_cdp_sessions.pop(pid, None)
                self._page_cdp_attached.discard(pid)
                self._page_cdp_listeners.discard(pid)
                self._page_cdp_locks.pop(pid, None)
                log_exception("ChromeManager._apply_ua_override", exc)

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
        block_trackers: bool = True,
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
        clean_camou = dict(camou_config or {})
        ua_only_camou = (
            {"navigator.userAgent": str(clean_camou["navigator.userAgent"]).strip()}
            if clean_camou.get("navigator.userAgent")
            else {}
        )
        overrides = normalize_browser_launch_overrides(
            firefox_user_prefs={},
            camou_config=ua_only_camou,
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
            geo = geo_profile or {}
            clean_prof_id = (profile_id or "").strip()
            if self._context is not None and not reset:
                self._sync_tabs()
            if self._context is not None and self._page is not None and not self._page.is_closed() and not reset:
                want_proxy = str(proxy_url or "")
                want_exit_ip = str(geo.get("ip") or "").strip()
                want_locale = str(fp.get("locale") or geo.get("locale") or "").strip()
                want_tz = str(fp.get("timezone") or geo.get("timezone") or "").strip()
                cur_cfg = self._current_config or {}
                want_os = normalize_chrome_os(fp.get("os")) if fp.get("os") else ""
                overrides_compatible = (not overrides["has_overrides"]) or (
                    overrides["signature"] == str(cur_cfg.get("overrides_signature") or "")
                )
                os_compatible = (not want_os) or (want_os == str(cur_cfg.get("os") or ""))
                chromeless_compatible = chromeless is None or bool(chromeless) == bool(cur_cfg.get("chromeless", True))
                want_hz_level = (
                    (1 if eff_humanize else 0)
                    if isinstance(eff_humanize, bool)
                    else (normalize_humanize_level(eff_humanize) if eff_humanize is not None else None)
                )
                humanize_compatible = want_hz_level is None or want_hz_level == int(
                    cur_cfg.get("humanize", 1)
                )
                cur_locale = str(cur_cfg.get("locale") or "").strip()
                config_compatible = _reuse_any_running or (
                    overrides_compatible
                    and os_compatible
                    and want_proxy == str(cur_cfg.get("proxy_url") or "")
                    and (not want_exit_ip or want_exit_ip == str(cur_cfg.get("exit_ip") or "").strip())
                    and (not want_locale or want_locale.lower() == cur_locale.lower())
                    and (not want_tz or want_tz == str(cur_cfg.get("timezone_id") or "").strip())
                    and chromeless_compatible
                    and humanize_compatible
                    and ((not clean_prof_id and not storage_state) or (bool(clean_prof_id) and clean_prof_id == str(cur_cfg.get("profile_id") or "")))
                )
                if config_compatible:
                    if task_id:
                        self.run_id = normalize_session_id(task_id)
                    if browser_id:
                        self.browser_id = normalize_browser_subdir(browser_id) or "default"
                    await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
                    tabs = await self._collect_tab_summaries()
                    st = self.status()
                    st["tabs"] = tabs
                    st["tab_count"] = len(tabs)
                    st["reused"] = True
                    st["engine"] = CHROME_ENGINE
                    return st

            rt = get_chrome_runtime_info()
            if not rt["installed"]:
                raise RuntimeError(
                    "Chrome 运行时尚未安装，请先在「系统设置 → 版本与环境」安装 Chrome 159（Chrome + Patchright）。"
                )
            self._lifecycle_state = "starting"
            self._starting_since = time.time()
            self._failed_at = 0.0
            self._last_error = ""
            self._generation += 1
            self.touch()
            await self._close_unlocked()

            want_chromeless = True if chromeless is None else bool(chromeless)
            target_os = normalize_chrome_os(fp.get("os"))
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
            root_res = (
                (win_w, win_h)
                if self.display.managed
                else (await asyncio.to_thread(_query_display_resolution, self.display.display_str) or (win_w, win_h))
            )
            apply_strut = want_chromeless or (win_w == root_res[0] and win_h == root_res[1])
            if apply_strut:
                work_x, work_y, work_w, work_h = await self._start_taskbar_strut(
                    target_os=target_os,
                    width=win_w,
                    height=win_h,
                )
            else:
                work_x, work_y, work_w, work_h = (0, 0, win_w, win_h)

            udd: Path | None = None
            try:
                geo_res = resolve_locale_and_timezone(fp, geo, has_proxy=bool(proxy_url))
                locale = str(geo_res["locale"])
                timezone_id = str(geo_res["timezone_id"])
                geo_source = str(geo_res["geo_source"])
                exit_ip = str(geo.get("ip") or "").strip()
                ui_lang = _resolve_chrome_ui_language(locale, str(rt.get("path") or ""))
                accept_lang = _build_chrome_accept_language(ui_lang)
                has_geo_coords = geo.get("latitude") is not None and geo.get("longitude") is not None
                expected_dpr = 1.0
                seed_scope = self.session_id if clean_prof_id or not exit_ip else f"{self.session_id}:{exit_ip}"
                seed_vals = derive_profile_noise_seed(clean_prof_id, seed_scope)
                self._hardware_concurrency = _derive_chrome_hardware_concurrency(seed_vals["seed"])
                # Use native navigator.languages from Preferences + `--lang` instead of CDP locale overrides.
                self._locale_override = ""
                self._timezone_override = timezone_id

                prior_warnings: list[str] = list(geo_res.get("warnings") or [])
                prior_mismatches: list[str] = list(geo_res.get("mismatch_fields") or [])
                font_warnings, font_mismatches = check_fonts_for_os(target_os, fp.get("fonts"))
                prior_warnings.extend(font_warnings)
                prior_mismatches.extend(font_mismatches)

                cpu_cfg = fp.get("cpu") if isinstance(fp.get("cpu"), dict) else {}
                req_cpu_arch = str(cpu_cfg.get("arch") or "").strip().lower()
                manual_ua = str(clean_camou.get("navigator.userAgent") or "").strip()
                ua_str = manual_ua or _build_chrome_user_agent(target_os, rt["version"])
                block_webgl = bool(fp.get("block_webgl", False))
                launch_args = [
                    f"--window-size={work_w},{work_h}",
                    f"--window-position={work_x},{work_y}",
                    f"--lang={ui_lang}",
                    # Suppress the `--no-sandbox` BadFlags infobar so outerHeight-innerHeight stays native (~87px).
                    "--test-type",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "--disable-domain-reliability",
                ]
                # Linux target keeps native UA/Client Hints; cross-OS emulation or manual UA uses override payload.
                if manual_ua or target_os != "linux":
                    launch_args.append(f"--user-agent={manual_ua or _build_chrome_user_agent(target_os, rt['version'])}")
                if block_webgl:
                    launch_args.extend(["--disable-webgl", "--disable-webgl2"])
                else:
                    # Chrome 137+ disables SwiftShader fallback by default; restore WebGL/WebGL2 in GPU-less sandbox.
                    # On ARM64 Linux Google Chrome, ANGLE defaults to GLX/Vulkan probe that fails without
                    # a libGL device; pinning ANGLE->SwiftShader Vulkan keeps WebGL1/2 available and consistent.
                    launch_args.extend(["--enable-unsafe-swiftshader", "--use-gl=angle", "--use-angle=swiftshader"])
                block_webrtc = bool(fp.get("block_webrtc", bool(proxy_url)))
                disable_non_proxied_udp = bool(proxy_url or block_webrtc)
                if fp.get("block_images"):
                    launch_args.append("--blink-settings=imagesEnabled=false")

                proxy_arg: dict[str, str] | None = None
                proxy_authority = "direct"
                if proxy_url:
                    proxy_arg = {"server": proxy_url}
                    proxy_authority = "chrome_launch"

                safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "_", self.session_id)[:48]
                udd = Path(tempfile.mkdtemp(prefix=f"{_CHROME_TMP_PREFIX}{safe_sid}-"))
                self._chrome_udd = udd
                await asyncio.to_thread(
                    _write_chrome_default_preferences,
                    udd,
                    accept_lang=accept_lang,
                    disable_non_proxied_udp=disable_non_proxied_udp,
                )
                fc_file, font_source, fc_warnings = await asyncio.to_thread(
                    _prepare_chrome_fontconfig,
                    target_os,
                    udd,
                    seed=seed_vals["seed"],
                    extra_fonts=fp.get("fonts") if isinstance(fp.get("fonts"), list) else None,
                )
                prior_warnings.extend(fc_warnings)

                env_extra = dict(os.environ)
                env_extra.pop("LC_ALL", None)
                env_extra.pop("LANGUAGE", None)
                env_extra["DISPLAY"] = self.display.display_str
                env_extra["TZ"] = timezone_id
                env_extra["LANG"] = f"{locale.replace('-', '_')}.UTF-8"
                if fc_file:
                    env_extra["FONTCONFIG_FILE"] = fc_file
                else:
                    env_extra.pop("FONTCONFIG_FILE", None)

                pids_before = await asyncio.to_thread(self._snapshot_chrome_pids, self.display.display_str)
                from patchright.async_api import async_playwright as async_patchright_playwright
                self._pw_cm = async_patchright_playwright()
                self._pw = await self._pw_cm.__aenter__()
                # Intentionally omit Playwright's `locale` and `user_agent` kwargs:
                # - Playwright `locale` injects bare single-tag `Accept-Language` on fetch/XHR (trips BrowserScan -10%).
                # - Playwright `user_agent` sends bare `Emulation.setUserAgentOverride` without platform/Client Hints.
                # Instead we drive both via Preferences + CLI (--lang/--accept-lang/--user-agent) + full CDP overrides.
                ctx_kwargs: dict[str, Any] = {
                    "executable_path": rt["path"],
                    "headless": False,
                    "args": launch_args,
                    # Keep native Finch field trials while hiding automation banner; keep Patchright's
                    # `--disable-blink-features=AutomationControlled` active so `navigator.webdriver === false`.
                    "ignore_default_args": [
                        "--enable-automation",
                        "--disable-field-trial-config",
                    ],
                    "timezone_id": timezone_id,
                    "ignore_https_errors": True,
                    "no_viewport": True,
                    "accept_downloads": True,
                    "env": env_extra,
                    "chromium_sandbox": False,
                }
                if proxy_arg:
                    ctx_kwargs["proxy"] = proxy_arg
                if has_geo_coords:
                    ctx_kwargs["geolocation"] = {
                        "latitude": float(geo["latitude"]),
                        "longitude": float(geo["longitude"]),
                    }
                self._context = await self._pw.chromium.launch_persistent_context(str(udd), **ctx_kwargs)
                self._browser = None
                self._chrome_version = str(self._context.browser.version or "") if self._context.browser else ""

                pids_after = await asyncio.to_thread(self._snapshot_chrome_pids, self.display.display_str)
                self._tracked_pids = (pids_after - pids_before) | self._snapshot_udd_pids(udd)

                granted_geo_origins: list[str] = []
                req_geo_origins = list(fp.get("geolocation_origins") or [])
                if has_geo_coords and req_geo_origins and self._context is not None:
                    for orig in req_geo_origins:
                        try:
                            await self._context.grant_permissions(["geolocation"], origin=orig)
                            granted_geo_origins.append(orig)
                        except Exception as exc:
                            log_exception("ChromeManager.grant_permissions", exc)

                # Only install CDP UA/Client Hints overrides when emulating a non-Linux OS or when a manual UA
                # was explicitly requested. Native Linux runs with zero extra per-page CDP sessions.
                eff_version = self._chrome_version or rt["version"]
                self._ua_override_payload = {}
                if manual_ua or target_os != "linux":
                    if not manual_ua:
                        ua_str = _build_chrome_user_agent(target_os, eff_version)
                    self._ua_override_payload = _build_chrome_ua_override_payload(
                        target_os,
                        eff_version,
                        ua_str,
                        accept_lang,
                        cpu_arch=req_cpu_arch,
                    )
                    await self._setup_browser_cdp_worker_overrides()
                    for pg in list(self._context.pages):
                        await self._apply_ua_override(pg)

                if task_id:
                    self.run_id = normalize_session_id(task_id)
                if browser_id:
                    self.browser_id = normalize_browser_subdir(browser_id) or "default"
                cid = capture_id or f"{self.run_id}_{self.browser_id}_{int(time.time())}"
                self._collector = LiveArtifactCollector(cid, self.run_id, browser_id=self.browser_id)
                self._collector.attach(self._context)

                eff_direct_egress = str(direct_egress_url or "").strip() if proxy_url else ""
                # Only register Playwright context.route (CDP Fetch.enable + Network.setCacheDisabled)
                # when strictly necessary inside Chromium:
                # - block_heavy_media needs resource_type inspection ("media"/"font").
                # - When proxy_url is set, tracker domain blocking is enforced at proxy-gateway so
                #   Chrome keeps its native HTTP cache and never injects Cache-Control/Pragma: no-cache.
                if block_heavy_media or (block_trackers and not proxy_url):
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

                def _on_ctx_page(new_page: Any) -> None:
                    try:
                        if new_page is not None and not new_page.is_closed():
                            self._schedule_cdp_task(self._apply_ua_override(new_page))
                            human_triggered = not self._op_lock.locked() and not self._lock.locked()
                            prev_active_tid = self._active_tab_id
                            known_wids = set(self._tab_x11_windows.values())
                            new_tid = self._register_tab(new_page, activate=human_triggered)
                            if not self._in_managed_new_page:
                                self._schedule_bg_tab_task(
                                    self._bind_popup_tab_window(
                                        new_tid, new_page, known_wids=known_wids,
                                        fallback_tid=prev_active_tid, raise_window=human_triggered,
                                    )
                                )
                    except Exception:
                        pass

                self._on_context_page_cb = _on_ctx_page
                try:
                    self._context.on("page", _on_ctx_page)
                except Exception:
                    self._on_context_page_cb = None

                initial_page: Any = None
                for p in list(self._context.pages):
                    if not p.is_closed() and p.url in ("about:blank", ""):
                        initial_page = p
                        break
                if initial_page is None:
                    self._in_managed_new_page = True
                    try:
                        initial_page = await self._context.new_page()
                    finally:
                        self._in_managed_new_page = False
                initial_tid = self._register_tab(initial_page, activate=True)
                # Close extra blank tabs that Chromium may open on first run.
                for extra in list(self._context.pages):
                    if extra is not initial_page and not extra.is_closed() and extra.url in ("about:blank", ""):
                        try:
                            await extra.close()
                        except Exception:
                            pass
                first_snap = await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
                if not first_snap:
                    await asyncio.sleep(0.15)
                    await asyncio.to_thread(_snap_browser_window_to_display, self.display.display_str)
                # Ensure initial tab is the active tab for browser snapshot methods.
                self._page = initial_page
                self._active_tab_id = initial_tid
                await self._apply_ua_override(initial_page)

                observed_fp: dict[str, Any] | None = None
                try:
                    raw_obs = await asyncio.wait_for(
                        initial_page.evaluate(
                            FINGERPRINT_SELF_CHECK_JS,
                            {"checkWebrtc": bool(proxy_url) and not bool(fp.get("block_webrtc"))},
                        ),
                        timeout=3.0,
                    )
                    if isinstance(raw_obs, dict):
                        observed_fp = raw_obs
                except Exception as exc:
                    log_exception("ChromeManager: fingerprint self-check", exc)

                self._post_nav_fp_checked = False
                self._static_fp_warnings = list(dict.fromkeys(prior_warnings))
                self._static_fp_mismatches = list(dict.fromkeys(prior_mismatches))
                exp_webgl = (fp["webgl_config"][0], fp["webgl_config"][1]) if "webgl_config" in fp else None
                # Native official Chrome reports host CPU count; only expect a fixed pool value when overridden.
                expected_hc = int(self._hardware_concurrency)
                if isinstance(observed_fp, dict) and int(observed_fp.get("hardware_concurrency") or 0) > 0:
                    expected_hc = int(observed_fp["hardware_concurrency"])
                    self._hardware_concurrency = expected_hc
                fp_diag = evaluate_fingerprint_diagnostics(
                    observed_fp,
                    expected_os=target_os,
                    expected_window=(work_w, work_h),
                    expected_screen=(win_w, win_h),
                    expected_work_area=(work_x, work_y, work_w, work_h),
                    expected_dpr=expected_dpr,
                    expected_locale=locale,
                    expected_timezone=timezone_id,
                    expected_hardware_concurrency=expected_hc,
                    expected_webgl=exp_webgl,
                    expect_webgl_available=(not block_webgl),
                    has_proxy=bool(proxy_url),
                    geo_source=geo_source,
                    profile_id=clean_prof_id,
                    proxy_authority=proxy_authority,
                    expected_exit_ip=exit_ip,
                    noise_seed=seed_vals["seed"],
                    canvas_noise=False,
                    prior_warnings=self._static_fp_warnings,
                    prior_mismatches=self._static_fp_mismatches,
                    manual_ua_override=manual_ua,
                )
            except BaseException:
                await self._close_unlocked(flush_artifacts=False, clean_run_captcha_tmp=False)
                if udd is not None:
                    shutil.rmtree(udd, ignore_errors=True)
                raise
            warnings = list(fp_diag.get("warnings") or [])
            self._element_refs.clear()
            self._sensitive_refs.clear()
            self._last_title = ""
            self._current_config = {
                "session_id": self.session_id,
                "engine": CHROME_ENGINE,
                "runtime": "patchright",
                "browser_version": self._chrome_version or rt["version"],
                "chrome_version": self._chrome_version or rt["version"],
                "display": self.display.display_str,
                "vnc_port": self.display.vnc_port,
                "chromeless": want_chromeless,
                "proxy_url": proxy_url,
                "proxy_authority": proxy_authority,
                "os": target_os,
                "font_source": font_source,
                "hardware_concurrency": self._hardware_concurrency,
                "webgl_mode": "disabled" if block_webgl else "swiftshader",
                "noise_seed": seed_vals["seed"],
                "window": [work_w, work_h],
                "work_area": [work_x, work_y, work_w, work_h],
                "screen_size": [win_w, win_h],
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
                "fingerprint_status": fp_diag["fingerprint_status"],
                "mismatch_fields": fp_diag["mismatch_fields"],
                "fingerprint_diagnostics": fp_diag,
                "humanize": self._humanize_level,
            }
            if granted_geo_origins:
                self._current_config["geolocation_origins"] = granted_geo_origins
            if fp:
                self._current_config["fingerprint"] = dict(fp)
            if warnings:
                self._current_config["warnings"] = warnings
            self._lifecycle_state = "running"
            self._starting_since = 0.0
            self._failed_at = 0.0
            self._last_error = ""
            self._generation += 1
            self.touch()
            out = {**self.status(), "reused": False, "browser_version": self._chrome_version or rt["version"]}
            if warnings:
                out["warnings"] = warnings
            return out

    @staticmethod
    def _snapshot_chrome_pids(display_str: str) -> set[int]:
        proc_root = Path("/proc")
        found: set[int] = set()
        disp_marker = f"DISPLAY={display_str}".encode("utf-8")
        if not proc_root.is_dir():
            return found
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
                if "chrome" not in cmdline and "jh-chrome-" not in cmdline:
                    continue
                environ = (entry / "environ").read_bytes().split(b"\x00")
                if disp_marker in environ:
                    found.add(int(entry.name))
            except OSError:
                continue
        return found

    @staticmethod
    def _snapshot_udd_pids(udd: Path) -> set[int]:
        found: set[int] = set()
        marker = str(udd).encode("utf-8")
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return found
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if marker in (entry / "cmdline").read_bytes():
                    found.add(int(entry.name))
            except OSError:
                continue
        return found

    def status(self) -> dict[str, Any]:
        base = super().status()
        cfg = self._current_config or {}
        base["engine"] = CHROME_ENGINE
        base["runtime"] = "patchright"
        base["browser_version"] = cfg.get("browser_version") or (getattr(self, "_chrome_version", "") if base.get("running") else "")
        return base

    async def _close_unlocked(
        self,
        *,
        flush_artifacts: bool = True,
        clean_run_captcha_tmp: bool = True,
    ) -> dict[str, Any]:
        # Clear override state first so no in-flight popup/worker handler can spawn new CDP sessions.
        self._ua_override_payload = None
        self._locale_override = ""
        self._timezone_override = ""
        pending_tasks = list(getattr(self, "_cdp_tasks", ()))
        self._cdp_tasks.clear()
        for t in pending_tasks:
            if not t.done():
                t.cancel()
        if pending_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*pending_tasks, return_exceptions=True), timeout=0.5)
            except Exception:
                pass
        for fut in list(getattr(self, "_cdp_pending_acks", {}).values()):
            if not fut.done():
                fut.cancel()
        self._cdp_pending_acks.clear()
        cdp_sessions = list(getattr(self, "_page_cdp_sessions", {}).values())
        self._page_cdp_sessions.clear()
        self._page_cdp_attached.clear()
        self._page_cdp_listeners.clear()
        self._page_cdp_locks.clear()
        self._worker_cdp_sessions.clear()
        self._worker_cdp_attaching.clear()
        browser_cdps = [
            s
            for s in (getattr(self, "_browser_cdp_watch", None), getattr(self, "_browser_cdp_ctrl", None))
            if s is not None
        ]
        self._browser_cdp_watch = None
        self._browser_cdp_ctrl = None
        for cdp in (*cdp_sessions, *browser_cdps):
            try:
                await asyncio.wait_for(cdp.detach(), timeout=1.0)
            except Exception:
                pass
        stats: dict[str, Any] = {}
        try:
            stats = await super()._close_unlocked(
                flush_artifacts=flush_artifacts,
                clean_run_captcha_tmp=clean_run_captcha_tmp,
            )
        finally:
            await self._stop_taskbar_strut()
        pw_cm = getattr(self, "_pw_cm", None)
        self._pw_cm = None
        self._pw = None
        if pw_cm is not None:
            try:
                await asyncio.wait_for(pw_cm.__aexit__(None, None, None), timeout=5.0)
            except Exception:
                pass
        tracked = set(self._tracked_pids)
        self._tracked_pids.clear()
        udd = getattr(self, "_chrome_udd", None)
        self._chrome_udd = None
        if udd:
            tracked |= await asyncio.to_thread(self._snapshot_udd_pids, Path(udd))
        if tracked:
            killed = await asyncio.to_thread(_kill_tracked_pids, tracked)
            stats["killed_orphan_pids"] = int(stats.get("killed_orphan_pids") or 0) + killed
        if udd:
            shutil.rmtree(udd, ignore_errors=True)
        rem, freed = await asyncio.to_thread(_clean_chrome_temp_profiles)
        stats["removed_temp_dirs"] = int(stats.get("removed_temp_dirs") or 0) + rem
        stats["freed_tmp_bytes"] = int(stats.get("freed_tmp_bytes") or 0) + freed
        await asyncio.to_thread(gc.collect)
        return stats


class BrowserSessionPool:
    """Unified dual-engine browser session pool (Chrome 159 + Camoucat Firefox).

    Shares Xvfb display allocation so `camoucat_pool` endpoints, VNC live view, and
    clipboard integration work identically for either engine.
    """

    def __init__(self, *, max_sessions: int | None = None) -> None:
        from .camoucat_driver import CamoucatSessionPool

        self.max_sessions = max(1, min(int(max_sessions or os.environ.get("SANDBOX_MAX_BROWSERS", "8")), 16))
        self._camou_pool = CamoucatSessionPool(max_sessions=self.max_sessions)
        self.sessions: dict[str, Any] = {}
        self._pool_lock = asyncio.Lock()
        self._default_display = _SessionDisplay(99, 5900, managed=False)
        self._display_pool = list(range(100, 116))
        self._used_displays: set[int] = set()
        self._session_engine: dict[str, str] = {}
        self._last_requested_engine: dict[str, str] = {}
        self._in_flight_check: Any = None

    def set_in_flight_check(self, check: Any) -> None:
        self._in_flight_check = check
        if hasattr(self._camou_pool, "set_in_flight_check"):
            self._camou_pool.set_in_flight_check(check)

    def _is_session_busy(self, sid: str, mgr: Any, in_flight_check: Any = None) -> bool:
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
            if d not in self._used_displays and not _display_in_use(d):
                self._used_displays.add(d)
                return _SessionDisplay(d, 5900 + (d - 99), managed=True)
        raise RuntimeError(f"并发浏览器实例已达上限（最多 {len(self._display_pool)} 个独立会话显示槽位）")

    def _release_display(self, disp: _SessionDisplay) -> None:
        if disp.managed:
            self._used_displays.discard(disp.display_num)

    def remember_engine(self, session_key: str, engine: Any) -> str:
        sid = normalize_session_key(session_key)
        eng = normalize_browser_engine(engine)
        self._last_requested_engine[sid] = eng
        return eng

    async def _get_or_create_unlocked(
        self,
        session_key: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
    ) -> Any:
        sid = normalize_session_key(session_key)
        raw_engine = browser_engine or self._last_requested_engine.get(sid) or self._session_engine.get(sid) or ""
        eng = normalize_browser_engine(raw_engine)
        self._last_requested_engine[sid] = eng
        existing = self.sessions.get(sid)
        if existing is not None and self._session_engine.get(sid) == eng:
            if run_id:
                existing.run_id = normalize_session_id(run_id)
            if browser_id:
                existing.browser_id = normalize_browser_subdir(browser_id) or "default"
            existing.touch()
            return existing
        if existing is not None:
            if self._is_session_busy(sid, existing):
                raise RuntimeError("当前浏览器会话正在执行操作，无法在此时切换引擎，请稍后重试")
            # Engine switch on the same session_key: close old process, reuse its display.
            self.sessions.pop(sid, None)
            try:
                await existing.close(stop_display=False)
            except Exception as exc:
                log_exception("BrowserSessionPool: close engine before switch", exc)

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
            self._session_engine.pop(oldest_sid, None)
            if victim is not None:
                try:
                    await victim.close(stop_display=True)
                finally:
                    self._release_display(victim.display)

        if existing is not None and existing.display is not None:
            disp = existing.display
        else:
            disp = self._allocate_display_for(sid)
        mgr: Any
        if eng == CHROME_ENGINE:
            mgr = ChromeManager(session_id=sid, display=disp, run_id=run_id, browser_id=browser_id)
        else:
            mgr = CamoucatManager(session_id=sid, display=disp, run_id=run_id, browser_id=browser_id)
        self.sessions[sid] = mgr
        self._session_engine[sid] = eng
        return mgr

    async def get_or_create(
        self,
        session_key: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
    ) -> Any:
        async with self._pool_lock:
            return await self._get_or_create_unlocked(
                session_key,
                run_id=run_id,
                browser_id=browser_id,
                browser_engine=browser_engine,
            )

    @asynccontextmanager
    async def acquire_session(
        self,
        session_key: str = "",
        *,
        run_id: str = "",
        browser_id: str = "",
        browser_engine: str = "",
        create: bool = True,
        require_running: bool = False,
    ):
        """Atomically fetch/create a manager and hold an operation lease (`_active_ops`) under `_pool_lock`."""
        sid = normalize_session_key(session_key)
        mgr: Any = None
        leased = False
        if create and "get_or_create" in self.__dict__:
            kw: dict[str, Any] = {}
            if run_id:
                kw["run_id"] = run_id
            if browser_id:
                kw["browser_id"] = browser_id
            if browser_engine:
                kw["browser_engine"] = browser_engine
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
                    mgr = await self._get_or_create_unlocked(
                        sid,
                        run_id=run_id,
                        browser_id=browser_id,
                        browser_engine=browser_engine,
                    )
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

    def get_existing(self, session_key: str = "") -> Any | None:
        sid = normalize_session_key(session_key)
        return self.sessions.get(sid)

    def engine_of(self, session_key: str = "") -> str:
        sid = normalize_session_key(session_key)
        return self._session_engine.get(sid, FIREFOX_ENGINE)

    @asynccontextmanager
    async def clipboard_display(self, session_key: str, expires_at: float):
        manager = self.get_existing(session_key)
        if not manager:
            yield None
            return
        display = manager.display
        async with asyncio.timeout(expires_at - time.time()), display._lock:
            if time.time() >= expires_at:
                raise TimeoutError
            if self.get_existing(session_key) is not manager or not display.is_ready:
                yield None
                return
            manager.touch()
            yield display.display_str

    def get_vnc_port(self, session_key: str = "") -> int:
        sid = normalize_session_key(session_key)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            return mgr.display.vnc_port
        return 5900

    async def ensure_vnc_started(self, session_key: str = "") -> int:
        sid = normalize_session_key(session_key)
        mgr = self.sessions.get(sid)
        if mgr is not None and mgr.display.is_ready:
            port = await mgr.display.ensure_vnc_started()
            if port:
                return port
        return 5900

    def status(self, session_key: str = "") -> dict[str, Any]:
        sid = normalize_session_key(session_key)
        mgr = self.sessions.get(sid)
        if mgr is not None:
            st = mgr.status()
            st["engine"] = self._session_engine.get(sid, st.get("engine") or FIREFOX_ENGINE)
            return st
        parsed_run, parsed_bid = parse_session_key(sid)
        return {
            "session_id": sid,
            "run_id": parsed_run,
            "browser_id": parsed_bid,
            "engine": self._last_requested_engine.get(sid, FIREFOX_ENGINE),
            "running": False,
            "display": self._default_display.display_str if sid in ("default", "default::default") else "",
            "vnc_port": 5900,
            "current_url": "",
            "current_title": "",
            "active_tab_id": "",
            "tab_count": 0,
            "tabs": [],
            "chromeless": True,
            "screen_resolution": os.environ.get("SCREEN_RES", "1440x900x24").split("x24")[0],
            "window_size": None,
            "screen_size": None,
            "fingerprint_status": "",
            "mismatch_fields": [],
            "geo_source": "",
            "profile_id": "",
            "fingerprint_diagnostics": None,
            "capture_id": "",
            "har_entries": 0,
            "bundle_assets": 0,
            "last_active_at": 0,
            "config": {},
        }

    def all_sessions_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k, mgr in self.sessions.items():
            st = mgr.status()
            st["engine"] = self._session_engine.get(k, st.get("engine") or FIREFOX_ENGINE)
            out[k] = st
        return out

    def summary_status(self) -> dict[str, Any]:
        running = sum(1 for mgr in self.sessions.values() if mgr.status().get("running"))
        return {
            "running_count": running,
            "total_sessions": len(self.sessions),
            "max_sessions": self.max_sessions,
            "engines": {
                "firefox": sum(1 for v in self._session_engine.values() if v == FIREFOX_ENGINE),
                "chrome": sum(1 for v in self._session_engine.values() if v == CHROME_ENGINE),
            },
        }

    async def close_session(
        self, session_key: str = "", *, run_id: str = "", include_children: bool = False
    ) -> list[str]:
        closed, _ = await self.close_session_detailed(session_key, run_id=run_id, include_children=include_children)
        return closed

    async def close_session_detailed(
        self,
        session_key: str = "",
        *,
        run_id: str = "",
        include_children: bool = False,
        flush_artifacts: bool = True,
        expected_instance_id: str | None = None,
        expected_generation: int | None = None,
        skip_if_busy: bool = False,
        in_flight_check: Any = None,
    ) -> tuple[list[str], dict[str, Any]]:
        sid = normalize_session_key(session_key)
        target_run = normalize_session_id(run_id) if (run_id or "").strip() else parse_session_key(sid)[0]
        skipped_state_changed: list[str] = []
        async with self._pool_lock:
            if include_children:
                target_keys = [
                    k for k, mgr in list(self.sessions.items())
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
                self._session_engine.pop(k, None)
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
                st = await mgr.close(
                    stop_display=True,
                    flush_artifacts=flush_artifacts,
                    clean_run_captcha_tmp=not has_sibling_for_run,
                )
                if isinstance(st, dict):
                    totals["cleared_har_entries"] += int(st.get("cleared_har_entries") or 0)
                    totals["killed_orphan_pids"] += int(st.get("killed_orphan_pids") or 0)
                    totals["removed_temp_dirs"] += int(st.get("removed_temp_dirs") or 0)
                    totals["freed_tmp_bytes"] += int(st.get("freed_tmp_bytes") or 0)
                    if st.get("removed_empty_capture_dir"):
                        totals["removed_empty_capture_dirs"] += 1
                    if st.get("removed_captcha_tmp"):
                        totals["removed_captcha_tmp_dirs"] += 1
            except Exception as exc:
                log_exception("BrowserSessionPool.close_session", exc)
            finally:
                self._release_display(mgr.display)
            closed_keys.append(k)
        if not mgrs and not self.sessions:
            rem_dirs, freed_b = await asyncio.to_thread(_clean_chrome_temp_profiles)
            rem2, freed2 = await asyncio.to_thread(_cleanup_orphan_temp_profiles)
            totals["removed_temp_dirs"] += rem_dirs + rem2
            totals["freed_tmp_bytes"] += freed_b + freed2
            await asyncio.to_thread(gc.collect)
        return closed_keys, totals

    async def reap_idle_sessions(
        self,
        idle_ttl_sec: float = 900.0,
        *,
        in_flight_check: Any = None,
    ) -> list[str]:
        if idle_ttl_sec <= 0:
            return []
        cutoff = time.time() - idle_ttl_sec
        stale: list[tuple[str, Any]] = []
        async with self._pool_lock:
            for k, mgr in list(self.sessions.items()):
                if mgr.last_active_at >= cutoff:
                    continue
                if self._is_session_busy(k, mgr, in_flight_check):
                    mgr.touch()
                    continue
                popped = self.sessions.pop(k, None)
                self._session_engine.pop(k, None)
                if popped is not None:
                    stale.append((k, popped))
        reaped: list[str] = []
        for k, mgr in stale:
            try:
                has_sibling = any(m.run_id == mgr.run_id for m in self.sessions.values())
                try:
                    await mgr.close(
                        stop_display=True,
                        flush_artifacts=False,
                        clean_run_captcha_tmp=not has_sibling,
                    )
                except TypeError:
                    await mgr.close(stop_display=True)
            except Exception as exc:
                log_exception("BrowserSessionPool.reap_idle_sessions", exc)
            finally:
                self._release_display(mgr.display)
            reaped.append(k)
        return reaped

    async def close_all(self) -> None:
        async with self._pool_lock:
            mgrs = list(self.sessions.values())
            self.sessions.clear()
            self._session_engine.clear()
        for mgr in mgrs:
            try:
                try:
                    await mgr.close(stop_display=True, flush_artifacts=False)
                except TypeError:
                    await mgr.close(stop_display=True)
            except Exception as exc:
                log_exception("BrowserSessionPool.close_all", exc)
            finally:
                self._release_display(mgr.display)

    async def abort_inflight_navigation(self, session_key: str = "", *, run_id: str = "") -> bool:
        raw_run = (run_id or "").strip()
        raw_sid = (session_key or "").strip()
        if raw_run:
            target_run = normalize_session_id(raw_run)
            stopped = False
            for k, mgr in list(self.sessions.items()):
                if mgr.run_id == target_run or session_matches_scope(k, target_run):
                    if await mgr.abort_inflight_navigation():
                        stopped = True
            return stopped
        if raw_sid:
            sid_has_browser = "::" in raw_sid
            target_sid = normalize_session_key(raw_sid)
            scope_run = normalize_session_id(raw_sid) if not sid_has_browser else ""
            stopped = False
            for k, mgr in list(self.sessions.items()):
                matched = (k == target_sid) if sid_has_browser else (mgr.run_id == scope_run or session_matches_scope(k, scope_run))
                if matched and await mgr.abort_inflight_navigation():
                    stopped = True
            return stopped
        stopped = False
        for mgr in list(self.sessions.values()):
            if await mgr.abort_inflight_navigation():
                stopped = True
        return stopped

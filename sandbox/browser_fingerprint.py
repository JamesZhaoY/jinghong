"""Browser environment consistency, font validation, and post-launch fingerprint diagnostics.

Focuses strictly on runtime environment alignment, reproducibility, and observability:
- Screen/window/DPR consistency
- GeoIP / locale / timezone / geolocation permission alignment
- OS-scoped font whitelist & installed-font verification
- Deterministic profile-scoped noise seeding
- Read-only post-launch self-check (never silently mutates browser values)
- UA / navigator.platform / Client Hints consistency check
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

_SAFE_LOCALE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}$")
_SAFE_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_./+-]{1,64}$")

# Curated per-OS standard font whitelists to prevent cross-OS font / UA mismatches.
OS_FONT_WHITELIST: dict[str, frozenset[str]] = {
    "windows": frozenset(
        {
            "arial",
            "arial black",
            "bahnschrift",
            "calibri",
            "cambria",
            "cambria math",
            "candara",
            "comic sans ms",
            "consolas",
            "constantia",
            "corbel",
            "courier new",
            "ebrima",
            "franklin gothic medium",
            "gabriola",
            "gadugi",
            "georgia",
            "impact",
            "ink free",
            "javanese text",
            "leelawadee ui",
            "lucida console",
            "lucida sans unicode",
            "malgun gothic",
            "marlett",
            "meiryo",
            "microsoft himalaya",
            "microsoft jhenghei",
            "microsoft new tai lue",
            "microsoft phagspa",
            "microsoft sans serif",
            "microsoft tai le",
            "microsoft yahei",
            "microsoft yi baiti",
            "mingliu-extb",
            "mongolian baiti",
            "ms gothic",
            "mv boli",
            "myanmar text",
            "nirmala ui",
            "palatino linotype",
            "segoe mdl2 assets",
            "segoe print",
            "segoe script",
            "segoe ui",
            "segoe ui emoji",
            "segoe ui historic",
            "segoe ui symbol",
            "simsun",
            "sitka text",
            "sylfaen",
            "symbol",
            "tahoma",
            "times new roman",
            "trebuchet ms",
            "verdana",
            "webdings",
            "wingdings",
            "yu gothic",
        }
    ),
    "macos": frozenset(
        {
            "american typewriter",
            "andale mono",
            "arial",
            "arial black",
            "arial narrow",
            "avenir",
            "avenir next",
            "baskerville",
            "big caslon",
            "brush script mt",
            "chalkboard",
            "chalkboard se",
            "chalkduster",
            "charter",
            "cochin",
            "comic sans ms",
            "copperplate",
            "courier",
            "courier new",
            "didot",
            "futura",
            "geneva",
            "georgia",
            "gill sans",
            "helvetica",
            "helvetica neue",
            "herculanum",
            "hiragino sans",
            "hoefler text",
            "impact",
            "lucida grande",
            "marker felt",
            "menlo",
            "monaco",
            "noteworthy",
            "optima",
            "palatino",
            "papyrus",
            "pingfang sc",
            "pingfang tc",
            "san francisco",
            "sf pro",
            "sf pro display",
            "sf pro text",
            "sf mono",
            "skia",
            "snell roundhand",
            "tahoma",
            "times",
            "times new roman",
            "trebuchet ms",
            "verdana",
            "zapfino",
        }
    ),
    "linux": frozenset(
        {
            "abyssinica sil",
            "ani",
            "anjalioldlipi",
            "arimo",
            "bitstream vera sans",
            "bitstream vera serif",
            "c059",
            "cantarell",
            "cantarell extra bold",
            "cantarell light",
            "chandas",
            "chilanka",
            "cousine",
            "d050000l",
            "dejavu math tex gyre",
            "dejavu sans",
            "dejavu sans condensed",
            "dejavu sans light",
            "dejavu sans mono",
            "dejavu serif",
            "dejavu serif condensed",
            "droid sans",
            "droid sans fallback",
            "dyuthi",
            "fira sans",
            "free mono",
            "freemono",
            "freesans",
            "freeserif",
            "gargi",
            "garuda",
            "gayathri",
            "gubbi",
            "ibm plex sans",
            "inter",
            "jamrul",
            "kacstart",
            "kacstbook",
            "kacstdecorative",
            "kacstdigital",
            "kacstfarsi",
            "kacstletter",
            "kacstnaskh",
            "kacstoffice",
            "kacstone",
            "kacstpen",
            "kacstposter",
            "kacstqurn",
            "kacstscreen",
            "kacsttitle",
            "kacsttitlel",
            "kalapi",
            "kalimati",
            "karumbi",
            "keraleeyam",
            "khmer os",
            "khmer os system",
            "kinnari",
            "laksaman",
            "liberation mono",
            "liberation sans",
            "liberation sans narrow",
            "liberation serif",
            "likhan",
            "lklug",
            "lohit assamese",
            "lohit bengali",
            "lohit devanagari",
            "lohit gujarati",
            "lohit gurmukhi",
            "lohit kannada",
            "lohit malayalam",
            "lohit odia",
            "lohit tamil",
            "lohit tamil classical",
            "lohit telugu",
            "loma",
            "manjari",
            "meera",
            "mitra mono",
            "mry_kacstqurn",
            "mukti narrow",
            "nakula",
            "navilu",
            "nimbus mono ps",
            "nimbus roman",
            "nimbus sans",
            "nimbus sans narrow",
            "norasi",
            "noto color emoji",
            "noto mono",
            "noto sans",
            "noto sans cjk hk",
            "noto sans cjk jp",
            "noto sans cjk kr",
            "noto sans cjk sc",
            "noto sans cjk tc",
            "noto sans mono",
            "noto sans mono cjk hk",
            "noto sans mono cjk jp",
            "noto sans mono cjk kr",
            "noto sans mono cjk sc",
            "noto sans mono cjk tc",
            "noto serif",
            "noto serif cjk hk",
            "noto serif cjk jp",
            "noto serif cjk kr",
            "noto serif cjk sc",
            "noto serif cjk tc",
            "open sans",
            "opensymbol",
            "ori1uni",
            "p052",
            "padauk",
            "padauk book",
            "padmaa",
            "pagul",
            "phetsarath ot",
            "pothana2000",
            "purisa",
            "rachana",
            "raghumalayalamsans",
            "rekha",
            "roboto",
            "saab",
            "sahadeva",
            "samanata",
            "samyak devanagari",
            "samyak gujarati",
            "samyak malayalam",
            "samyak tamil",
            "sarai",
            "sawasdee",
            "standard symbols ps",
            "suruma",
            "tibetan machine uni",
            "tinos",
            "tlwg mono",
            "tlwg typewriter",
            "tlwg typist",
            "tlwg typo",
            "ubuntu",
            "ubuntu condensed",
            "ubuntu light",
            "ubuntu mono",
            "ubuntu thin",
            "umpush",
            "uroob",
            "urw bookman",
            "urw gothic",
            "utkal",
            "vemana2000",
            "waree",
            "wenquanyi micro hei",
            "wenquanyi micro hei mono",
            "z003",
        }
    ),
}

_INSTALLED_FONTS_CACHE: dict[str, frozenset[str]] = {}

# Stable profile-pinned hardware/environment fields (excludes network/proxy fields).
PINNABLE_FINGERPRINT_KEYS: frozenset[str] = frozenset(
    {
        "os",
        "window",
        "webgl_config",
        "cpu",
        "fonts",
        "fingerprint_preset",
        "canvas_noise",
        "block_webrtc",
        "block_webgl",
        "disable_coop",
    }
)


def extract_pinnable_fingerprint(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract immutable per-profile environment fields (never proxy/network fields)."""
    if not isinstance(config, Mapping):
        return {}
    raw_fp = config.get("fingerprint") if isinstance(config.get("fingerprint"), Mapping) else {}
    pinned: dict[str, Any] = {}
    if config.get("os") in ("windows", "macos", "linux"):
        pinned["os"] = str(config["os"])
    elif raw_fp.get("os") in ("windows", "macos", "linux"):
        pinned["os"] = str(raw_fp["os"])
    win = raw_fp.get("window") or config.get("window")
    if isinstance(win, (list, tuple)) and len(win) == 2:
        try:
            w, h = int(win[0]), int(win[1])
            if 320 <= w <= 3840 and 320 <= h <= 2160:
                pinned["window"] = [w, h]
        except (TypeError, ValueError):
            pass
    for key in PINNABLE_FINGERPRINT_KEYS - {"os", "window"}:
        if key in raw_fp and raw_fp[key] is not None:
            val = raw_fp[key]
            pinned[key] = list(val) if isinstance(val, (list, tuple)) else (dict(val) if isinstance(val, Mapping) else val)
    return pinned


def derive_profile_noise_seed(profile_id: str, session_id: str) -> dict[str, int]:
    """Derive a deterministic, per-profile/per-session integer seed for session consistency."""
    key = (profile_id or "").strip() or (session_id or "default").strip()
    digest = hashlib.sha256(f"jinghong-fp-seed:{key}".encode("utf-8")).digest()
    raw_int = int.from_bytes(digest[:4], "big")
    return {
        "seed": 1000 + (raw_int % 2_000_000_000),
        "canvas_aa_offset": 1 + (raw_int % 3),
        "fonts_spacing_seed": 1000 + (raw_int % 900_000),
    }


def _normalize_env_locale(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    clean = clean.split(".", 1)[0].split("@", 1)[0].strip()
    if clean.upper() in ("C", "POSIX"):
        return ""
    clean = clean.replace("_", "-")
    parts = [p for p in clean.split("-") if p]
    if not parts:
        return ""
    norm = parts[0].lower()
    if len(parts) >= 2:
        if len(parts[1]) == 2:
            norm = f"{norm}-{parts[1].upper()}"
        elif len(parts[1]) == 4:
            norm = f"{norm}-{parts[1].title()}"
            if len(parts) >= 3 and len(parts[2]) == 2:
                norm = f"{norm}-{parts[2].upper()}"
        else:
            norm = f"{norm}-{parts[1]}"
    return norm if _SAFE_LOCALE_RE.match(norm) else ""


def _normalize_env_timezone(raw: str) -> str:
    clean = str(raw or "").strip().lstrip(":")
    if not clean or clean.startswith("/"):
        return ""
    return clean if _SAFE_TIMEZONE_RE.match(clean) else ""


def resolve_locale_and_timezone(
    fp: Mapping[str, Any] | None,
    geo: Mapping[str, Any] | None,
    *,
    has_proxy: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve locale & timezone without silently pretending fallback US defaults match a proxy.

    Priority:
      1. Explicit `fingerprint.locale` / `fingerprint.timezone`
      2. Live GeoIP (`geo` with `ip` or `source == 'geoip'`)
      3. Saved browser profile (`geo` without `ip` or `source == 'profile'`)
      4. Host/runtime environment (`JINGHONG_DEFAULT_LOCALE` / `LC_ALL` / `LANG`, `JINGHONG_DEFAULT_TIMEZONE` / `TZ`)
      5. Stable fallback (`en-US` / `UTC`, explicitly marked unaligned)
    """
    fp_d = fp or {}
    geo_d = geo or {}
    env_d = env if env is not None else os.environ

    exp_locale = str(fp_d.get("locale") or "").strip()
    exp_tz = str(fp_d.get("timezone") or "").strip()
    geo_locale = str(geo_d.get("locale") or "").strip()
    geo_tz = str(geo_d.get("timezone") or "").strip()
    geo_ip = str(geo_d.get("ip") or "").strip()
    raw_geo_src = str(geo_d.get("source") or "").strip().lower()
    has_live_geo = bool((geo_locale or geo_tz) and (geo_ip or raw_geo_src == "geoip"))
    has_profile_geo = bool((geo_locale or geo_tz) and not has_live_geo)

    env_locale = (
        _normalize_env_locale(env_d.get("JINGHONG_DEFAULT_LOCALE", ""))
        or _normalize_env_locale(env_d.get("LC_ALL", ""))
        or _normalize_env_locale(env_d.get("LANG", ""))
    )
    env_tz = _normalize_env_timezone(env_d.get("JINGHONG_DEFAULT_TIMEZONE", "")) or _normalize_env_timezone(
        env_d.get("TZ", "")
    )

    warnings: list[str] = []
    mismatch_fields: list[str] = []

    if exp_locale or exp_tz:
        geo_source = "explicit"
        locale = exp_locale or geo_locale or env_locale or "en-US"
        timezone_id = exp_tz or geo_tz or env_tz or "UTC"
        geo_aligned = not has_proxy
        if has_proxy and not has_live_geo:
            warnings.append(
                "已显式指定 locale/timezone，但代理出口没有实时 GeoIP；当前仅能确认配置一致，不能确认区域一致。"
            )
            mismatch_fields.append("geo_alignment")
        if has_live_geo:
            if exp_locale and geo_locale and exp_locale.lower() != geo_locale.lower():
                warnings.append(
                    f"显式 fingerprint.locale={exp_locale!r} 与代理出口 GeoIP locale={geo_locale!r} 不一致。"
                )
                mismatch_fields.append("geo_alignment")
                geo_aligned = False
            if exp_tz and geo_tz and exp_tz != geo_tz:
                warnings.append(
                    f"显式 fingerprint.timezone={exp_tz!r} 与代理出口 GeoIP timezone={geo_tz!r} 不一致。"
                )
                mismatch_fields.append("geo_alignment")
                geo_aligned = False
    elif has_live_geo:
        geo_source = "geoip"
        locale = geo_locale or env_locale or "en-US"
        timezone_id = geo_tz or env_tz or "UTC"
        geo_aligned = bool(geo_locale and geo_tz)
        if not geo_aligned:
            warnings.append("GeoIP 仅返回了部分区域信息（缺少 locale 或 timezone），其余字段已回退默认。")
            mismatch_fields.append("geo_alignment")
    elif has_profile_geo:
        geo_source = "profile"
        locale = geo_locale or env_locale or "en-US"
        timezone_id = geo_tz or env_tz or "UTC"
        geo_aligned = not has_proxy
        if has_proxy:
            warnings.append("代理出口未提供 GeoIP，当前沿用档案记录的 locale/timezone，未确认与出口 IP 区域对齐。")
            mismatch_fields.append("geo_alignment")
    elif env_locale or env_tz:
        geo_source = "host_env"
        locale = env_locale or "en-US"
        timezone_id = env_tz or "UTC"
        geo_aligned = not has_proxy
        if has_proxy:
            warnings.append(
                f"未获取到代理出口 GeoIP，已回退宿主环境配置（{locale} / {timezone_id}），当前标记为区域未对齐。"
            )
            mismatch_fields.append("geo_alignment")
    else:
        geo_source = "default_fallback"
        locale = "en-US"
        timezone_id = "UTC"
        geo_aligned = False
        warnings.append(
            "未获取到 GeoIP 且未配置宿主默认区域，已使用稳定默认值（en-US / UTC），当前标记为未对齐。"
        )
        mismatch_fields.append("geo_alignment")

    return {
        "locale": locale,
        "timezone_id": timezone_id,
        "geo_source": geo_source,
        "geo_aligned": geo_aligned,
        "warnings": warnings,
        "mismatch_fields": sorted(set(mismatch_fields)),
    }


def normalize_geolocation_origins(raw: Any) -> list[str]:
    """Validate optional `geolocation_origins` (list of http/https origin strings)."""
    if not raw:
        return []
    if not isinstance(raw, (list, tuple)) or len(raw) > 16:
        raise ValueError("geolocation_origins 必须是最多 16 个 http(s) origin 的数组")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"非法的 geolocation origin：{item!r}")
        sp = urlsplit(item.strip())
        if sp.scheme not in ("http", "https") or not sp.hostname:
            raise ValueError(f"geolocation_origins 仅支持 http/https origin：{item!r}")
        port_part = f":{sp.port}" if sp.port else ""
        origin = f"{sp.scheme.lower()}://{sp.hostname.lower()}{port_part}"
        if origin not in seen:
            seen.add(origin)
            out.append(origin)
    return out


def _discover_installed_fonts(install_path: str = "", target_os: str = "windows") -> frozenset[str]:
    """Discover installed font family names (Camoucat bundled fonts + system fc-list), cached."""
    cache_key = f"{install_path}|{target_os}"
    cached = _INSTALLED_FONTS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    found: set[str] = set()
    # 1. Camoucat bundled font files (filename stems normalized as approximate family names)
    if install_path:
        font_dir = Path(install_path) / "fontconfig" / "fonts" / target_os
        if font_dir.is_dir():
            try:
                for p in font_dir.rglob("*"):
                    if p.suffix.lower() in (".ttf", ".otf", ".ttc", ".woff", ".woff2"):
                        stem = re.sub(r"[-_](?:regular|bold|italic|light|medium|semibold|black|bd|bi|i)$", "", p.stem, flags=re.I)
                        found.add(stem.replace("_", " ").replace("-", " ").strip().lower())
            except OSError:
                pass
    # 2. System fontconfig `fc-list` (fast when available)
    fc_list = shutil.which("fc-list")
    if fc_list:
        try:
            proc = subprocess.run(
                [fc_list, ":", "family"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    for fam in line.split(","):
                        clean = fam.strip().lower()
                        if clean:
                            found.add(clean)
        except Exception:
            pass

    frozen = frozenset(found)
    _INSTALLED_FONTS_CACHE[cache_key] = frozen
    return frozen


def check_fonts_for_os(
    target_os: str,
    requested_fonts: list[str] | None,
    *,
    install_path: str = "",
    installed_fonts: frozenset[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Validate requested fonts against the OS whitelist and actually installed fonts.

    Returns `(warnings, mismatch_fields)`.
    """
    warnings: list[str] = []
    mismatch_fields: list[str] = []
    os_key = str(target_os or "windows").strip().lower()

    if os_key != "windows" and install_path:
        if not (Path(install_path) / "fontconfig" / "fonts" / os_key).is_dir():
            warnings.append(
                f"本地 Camoucat 安装时已裁剪非 Windows 字体组，当前 os={os_key!r} 可能缺少对应系统字体。"
            )
            mismatch_fields.append("fonts")

    if not requested_fonts:
        return warnings, sorted(set(mismatch_fields))

    whitelist = OS_FONT_WHITELIST.get(os_key, frozenset())
    off_os = [f for f in requested_fonts if f.strip().lower() not in whitelist]
    if off_os:
        warnings.append(
            f"请求的字体不在 os={os_key!r} 标准字体白名单内：{', '.join(off_os[:6])}（可能与 UA/平台不一致）。"
        )
        mismatch_fields.append("fonts")

    avail = installed_fonts if installed_fonts is not None else _discover_installed_fonts(install_path, os_key)
    if avail:
        missing = [
            f
            for f in requested_fonts
            if f.strip().lower() not in avail
            and not any(f.strip().lower() in item for item in avail)
        ]
        if missing:
            warnings.append(
                f"请求的字体在当前运行环境中未检测到安装：{', '.join(missing[:6])}。"
            )
            mismatch_fields.append("fonts")
    return warnings, sorted(set(mismatch_fields))


# Read-only post-launch browser self-check probe (never modifies any property).
FINGERPRINT_SELF_CHECK_JS = """async ({ checkWebrtc }) => {
    const out = {
        language: navigator.language || '',
        languages: Array.isArray(navigator.languages) ? navigator.languages.slice(0, 8) : [],
        timezone: '',
        screen_width: Number(screen.width || 0),
        screen_height: Number(screen.height || 0),
        avail_width: Number(screen.availWidth || 0),
        avail_height: Number(screen.availHeight || 0),
        inner_width: Number(window.innerWidth || 0),
        inner_height: Number(window.innerHeight || 0),
        outer_width: Number(window.outerWidth || 0),
        outer_height: Number(window.outerHeight || 0),
        device_pixel_ratio: Number(window.devicePixelRatio || 1),
        hardware_concurrency: Number(navigator.hardwareConcurrency || 0),
        user_agent: String(navigator.userAgent || ''),
        platform: String(navigator.platform || ''),
        ua_data_platform: '',
        ua_data_platform_version: '',
        ua_data_architecture: '',
        ua_data_bitness: '',
        ua_data_brands: [],
        webgl_available: false,
        webgl2_available: false,
        webgl_vendor: '',
        webgl_renderer: '',
        webrtc_leaked_ips: [],
    };
    try {
        out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
    } catch (e) {}
    try {
        if (navigator.userAgentData) {
            out.ua_data_platform = String(navigator.userAgentData.platform || '');
            if (Array.isArray(navigator.userAgentData.brands)) {
                out.ua_data_brands = navigator.userAgentData.brands.map((b) => ({
                    brand: String(b.brand || ''),
                    version: String(b.version || ''),
                }));
            }
            if (typeof navigator.userAgentData.getHighEntropyValues === 'function') {
                const he = await navigator.userAgentData.getHighEntropyValues([
                    'architecture', 'bitness', 'platformVersion',
                ]);
                if (he && typeof he === 'object') {
                    out.ua_data_architecture = String(he.architecture || '');
                    out.ua_data_bitness = String(he.bitness || '');
                    out.ua_data_platform_version = String(he.platformVersion || '');
                }
            }
        }
    } catch (e) {}
    try {
        const canvas = document.createElement('canvas');
        const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
        out.webgl_available = Boolean(gl);
        const canvas2 = document.createElement('canvas');
        out.webgl2_available = Boolean(canvas2.getContext('webgl2'));
        if (gl) {
            const dbg = gl.getExtension('WEBGL_debug_renderer_info');
            if (dbg) {
                out.webgl_vendor = String(gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) || '');
                out.webgl_renderer = String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || '');
            } else {
                out.webgl_vendor = String(gl.getParameter(gl.VENDOR) || '');
                out.webgl_renderer = String(gl.getParameter(gl.RENDERER) || '');
            }
        }
    } catch (e) {}
    if (checkWebrtc && typeof RTCPeerConnection === 'function') {
        try {
            const ips = new Set();
            const pc = new RTCPeerConnection({ iceServers: [] });
            pc.createDataChannel('diag');
            await new Promise((resolve) => {
                const timer = setTimeout(resolve, 300);
                pc.onicecandidate = (ev) => {
                    if (!ev || !ev.candidate) {
                        clearTimeout(timer);
                        resolve();
                        return;
                    }
                    const cand = String(ev.candidate.candidate || '');
                    const matches = cand.match(/(?:[0-9]{1,3}\\.){3}[0-9]{1,3}|[a-f0-9:]+:[a-f0-9:]+/gi) || [];
                    for (const ip of matches) {
                        if (ip && !ip.endsWith('.local')) ips.add(ip);
                    }
                };
                pc.createOffer().then((offer) => pc.setLocalDescription(offer)).catch(() => {
                    clearTimeout(timer);
                    resolve();
                });
            });
            pc.close();
            out.webrtc_leaked_ips = Array.from(ips).slice(0, 8);
        } catch (e) {}
    }
    return out;
}"""


def _is_leaked_host_ip(raw_ip: str, *, allowed_ips: set[str] | None = None) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip.strip())
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return False
    if allowed_ips and str(ip) in allowed_ips:
        return False
    return ip.is_private or ip.is_link_local


def _expected_os_tokens(target_os: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return `(ua_markers, navigator_platform_markers, ch_platform_markers)` for `target_os`."""
    os_key = str(target_os or "windows").strip().lower()
    if os_key == "macos":
        return (("macintosh", "mac os x"), ("macintel", "macppc", "mac68k", "darwin"), ("macos", "mac os x"))
    if os_key == "linux":
        return (("linux", "x11"), ("linux",), ("linux",))
    return (("windows nt", "win64", "wow64"), ("win32", "win64"), ("windows",))


def _extract_ua_major_version(ua: str) -> tuple[str, str]:
    """Return `(family, major_version)` from a User-Agent string."""
    for family, pat in (
        ("firefox", r"Firefox/(\d+)"),
        ("chrome", r"(?:Chrome|Chromium)/(\d+)"),
        ("edge", r"Edg/(\d+)"),
    ):
        m = re.search(pat, ua or "", re.I)
        if m:
            return family, m.group(1)
    return "", ""


def evaluate_fingerprint_diagnostics(
    observed: Mapping[str, Any] | None,
    *,
    expected_os: str = "windows",
    expected_window: tuple[int, int] = (1440, 900),
    expected_screen: tuple[int, int] | None = None,
    expected_work_area: tuple[int, int, int, int] | None = None,
    expected_dpr: float = 1.0,
    expected_locale: str = "en-US",
    expected_timezone: str = "UTC",
    expected_hardware_concurrency: int | None = None,
    expected_webgl: tuple[str, str] | None = None,
    expect_webgl_available: bool | None = None,
    has_proxy: bool = False,
    geo_source: str = "default_fallback",
    profile_id: str = "",
    proxy_authority: str = "direct",
    expected_exit_ip: str = "",
    noise_seed: int | None = None,
    canvas_noise: bool = False,
    prior_warnings: list[str] | None = None,
    prior_mismatches: list[str] | None = None,
    manual_ua_override: str = "",
) -> dict[str, Any]:
    """Compare browser-exposed runtime values against expected config without mutating anything."""
    warnings: list[str] = list(prior_warnings or [])
    mismatches: list[str] = list(prior_mismatches or [])
    exp_screen = expected_screen or expected_window

    expected_summary: dict[str, Any] = {
        "os": expected_os,
        "window": [int(expected_window[0]), int(expected_window[1])],
        "screen": [int(exp_screen[0]), int(exp_screen[1])],
        "device_pixel_ratio": round(float(expected_dpr), 3),
        "locale": expected_locale,
        "timezone": expected_timezone,
        "canvas_noise": bool(canvas_noise),
    }
    if expected_work_area is not None and len(expected_work_area) == 4:
        expected_summary["work_area"] = [int(v) for v in expected_work_area]
    if noise_seed is not None:
        expected_summary["noise_seed"] = int(noise_seed)
    if expected_hardware_concurrency is not None:
        expected_summary["hardware_concurrency"] = int(expected_hardware_concurrency)
    if expected_webgl is not None:
        expected_summary["webgl"] = [expected_webgl[0], expected_webgl[1]]

    if manual_ua_override:
        ua_markers, _, _ = _expected_os_tokens(expected_os)
        if not any(tok in manual_ua_override.lower() for tok in ua_markers):
            warnings.append(
                f"手工指定的 navigator.userAgent 与目标 os={expected_os!r} 平台不一致，建议改由 Camoucat 按 OS 自动生成。"
            )
            mismatches.append("ua_platform")

    if not isinstance(observed, Mapping) or not observed:
        dedup_warnings = list(dict.fromkeys(w for w in warnings if w))
        return {
            "fingerprint_status": "partial" if mismatches else "unknown",
            "mismatch_fields": sorted(set(mismatches)),
            "warnings": dedup_warnings,
            "geo_source": geo_source,
            "profile_id": profile_id,
            "proxy_authority": proxy_authority,
            "observed": {},
            "expected": expected_summary,
        }

    obs = dict(observed)

    # 1. Locale alignment
    obs_lang = str(obs.get("language") or "").strip()
    if obs_lang and expected_locale:
        if obs_lang.lower() != expected_locale.lower() and obs_lang.split("-", 1)[0].lower() != expected_locale.split("-", 1)[0].lower():
            warnings.append(f"浏览器实际 navigator.language={obs_lang!r} 与期望 locale={expected_locale!r} 不一致。")
            mismatches.append("locale")

    # 2. Timezone alignment
    obs_tz = str(obs.get("timezone") or "").strip()
    if obs_tz and expected_timezone and obs_tz != expected_timezone:
        # Treat UTC aliases and V8/CLDR legacy canonical zone links as equivalent
        # (e.g. Chromium V8 reports Asia/Saigon for Asia/Ho_Chi_Minh, Asia/Calcutta for Asia/Kolkata).
        tz_equiv_groups = (
            {"UTC", "Etc/UTC", "Etc/GMT", "GMT"},
            {"Asia/Ho_Chi_Minh", "Asia/Saigon"},
            {"Asia/Kolkata", "Asia/Calcutta"},
            {"Asia/Kathmandu", "Asia/Katmandu"},
            {"Asia/Yangon", "Asia/Rangoon"},
            {"Asia/Macau", "Asia/Macao"},
            {"Europe/Kyiv", "Europe/Kiev"},
            {"America/Argentina/Buenos_Aires", "America/Buenos_Aires"},
            {"America/Nuuk", "America/Godthab"},
        )
        if not any(obs_tz in grp and expected_timezone in grp for grp in tz_equiv_groups):
            warnings.append(f"浏览器实际时区 {obs_tz!r} 与期望 timezone={expected_timezone!r} 不一致。")
            mismatches.append("timezone")

    # 3. Screen / Window / DPR consistency
    obs_sw = int(obs.get("screen_width") or 0)
    obs_sh = int(obs.get("screen_height") or 0)
    if obs_sw > 0 and obs_sh > 0 and (obs_sw != exp_screen[0] or obs_sh != exp_screen[1]):
        warnings.append(
            f"浏览器实际 screen={obs_sw}x{obs_sh} 与期望屏幕尺寸 {exp_screen[0]}x{exp_screen[1]} 不一致。"
        )
        mismatches.append("screen")
    has_valid_work_area = (
        expected_work_area is not None
        and len(expected_work_area) == 4
        and int(expected_work_area[0]) >= 0
        and int(expected_work_area[1]) >= 0
        and int(expected_work_area[2]) > 0
        and int(expected_work_area[3]) > 0
        and int(expected_work_area[0]) + int(expected_work_area[2]) <= int(exp_screen[0])
        and int(expected_work_area[1]) + int(expected_work_area[3]) <= int(exp_screen[1])
        and (int(expected_work_area[2]), int(expected_work_area[3]))
        == (int(expected_window[0]), int(expected_window[1]))
    )
    if exp_screen != expected_window and not has_valid_work_area:
        warnings.append(
            f"配置的屏幕尺寸 {exp_screen[0]}x{exp_screen[1]} 与 Xvfb 窗口尺寸 {expected_window[0]}x{expected_window[1]} 不同。"
        )
        mismatches.append("window_screen_mismatch")
    obs_ow = int(obs.get("outer_width") or 0)
    obs_oh = int(obs.get("outer_height") or 0)
    if obs_ow > 0 and obs_oh > 0:
        if abs(obs_ow - expected_window[0]) > 40 or abs(obs_oh - expected_window[1]) > 40:
            warnings.append(
                f"浏览器实际窗口 outer={obs_ow}x{obs_oh} 与目标窗口 {expected_window[0]}x{expected_window[1]} 偏差较大。"
            )
            mismatches.append("window")
    obs_iw = int(obs.get("inner_width") or 0)
    obs_ih = int(obs.get("inner_height") or 0)
    if (obs_ow > 0 and obs_iw > obs_ow) or (obs_oh > 0 and obs_ih > obs_oh):
        warnings.append(
            f"浏览器实际视口 inner={obs_iw}x{obs_ih} 大于窗口 outer={obs_ow}x{obs_oh}（可能存在窗口/全屏尺寸错配）。"
        )
        mismatches.append("window_inner_exceeds_outer")

    obs_dpr = float(obs.get("device_pixel_ratio") or 0.0)
    if obs_dpr > 0 and abs(obs_dpr - float(expected_dpr)) > 0.05:
        warnings.append(
            f"浏览器实际 devicePixelRatio={obs_dpr:g} 与期望值 {float(expected_dpr):g} 不一致。"
        )
        mismatches.append("device_pixel_ratio")

    # 4. Hardware concurrency (checked when explicitly configured)
    obs_hc = int(obs.get("hardware_concurrency") or 0)
    if expected_hardware_concurrency is not None and obs_hc > 0 and obs_hc != int(expected_hardware_concurrency):
        warnings.append(
            f"浏览器实际 hardwareConcurrency={obs_hc} 与期望值 {expected_hardware_concurrency} 不一致。"
        )
        mismatches.append("hardware_concurrency")

    # 5. WebGL availability & vendor/renderer
    obs_gl_v = str(obs.get("webgl_vendor") or "").strip()
    obs_gl_r = str(obs.get("webgl_renderer") or "").strip()
    if expect_webgl_available is True and obs.get("webgl_available") is False:
        warnings.append("浏览器当前 WebGL 上下文不可用（返回 null），可能影响页面渲染或被识别为异常环境。")
        mismatches.append("webgl_unavailable")
    if expected_webgl is not None and (obs_gl_v or obs_gl_r):
        if expected_webgl[0].lower() not in obs_gl_v.lower() or expected_webgl[1].lower() not in obs_gl_r.lower():
            warnings.append(
                f"浏览器实际 WebGL ({obs_gl_v!r} / {obs_gl_r!r}) 与配置 ({expected_webgl[0]!r} / {expected_webgl[1]!r}) 不一致。"
            )
            mismatches.append("webgl")

    # 6. UA / navigator.platform / Client Hints consistency
    obs_ua = str(obs.get("user_agent") or "").strip()
    obs_plat = str(obs.get("platform") or "").strip()
    obs_ch_plat = str(obs.get("ua_data_platform") or "").strip()
    obs_ch_arch = str(obs.get("ua_data_architecture") or "").strip().lower()
    ua_markers, plat_markers, ch_markers = _expected_os_tokens(expected_os)
    if obs_ua and not any(tok in obs_ua.lower() for tok in ua_markers):
        warnings.append(f"UA 平台标识与目标 os={expected_os!r} 不一致（UA={obs_ua[:80]!r}）。")
        mismatches.append("ua_platform")
    if obs_plat and not any(tok in obs_plat.lower() for tok in plat_markers):
        warnings.append(f"navigator.platform={obs_plat!r} 与目标 os={expected_os!r} 不一致。")
        mismatches.append("navigator_platform")
    if obs_ch_plat and not any(tok in obs_ch_plat.lower() for tok in ch_markers):
        warnings.append(f"Sec-CH-UA-Platform={obs_ch_plat!r} 与目标 os={expected_os!r} 不一致。")
        mismatches.append("client_hints_platform")
    if obs_ch_arch and obs_ua:
        ua_l = obs_ua.lower()
        if ("x86_64" in ua_l or "win64" in ua_l) and obs_ch_arch not in ("x86", "x86_64"):
            warnings.append(f"Client Hints 架构 ({obs_ch_arch!r}) 与 x86_64/Win64 UA 不一致。")
            mismatches.append("client_hints_arch")

    ua_family, ua_major = _extract_ua_major_version(obs_ua)
    raw_brands = obs.get("ua_data_brands")
    if ua_family and ua_major and isinstance(raw_brands, list) and raw_brands:
        matched_brand_versions = [
            str(b.get("version") or "").split(".", 1)[0]
            for b in raw_brands
            if isinstance(b, dict) and ua_family in str(b.get("brand") or "").lower()
        ]
        if matched_brand_versions and ua_major not in matched_brand_versions:
            warnings.append(
                f"Client Hints 浏览器主版本 ({matched_brand_versions[0]}) 与 UA 主版本 ({ua_major}) 不一致。"
            )
            mismatches.append("client_hints_version")

    # 7. WebRTC local/host IP leak check behind proxy
    raw_ips = obs.get("webrtc_leaked_ips")
    if has_proxy and isinstance(raw_ips, list):
        allowed_ips: set[str] = set()
        try:
            if expected_exit_ip:
                allowed_ips.add(str(ipaddress.ip_address(str(expected_exit_ip).strip())))
        except ValueError:
            pass
        leaked = [
            str(ip)
            for ip in raw_ips
            if isinstance(ip, str) and _is_leaked_host_ip(ip, allowed_ips=allowed_ips)
        ]
        if leaked:
            warnings.append(
                f"代理模式下检测到 WebRTC ICE 候选地址暴露：{', '.join(leaked[:4])}（建议开启 block_webrtc）。"
            )
            mismatches.append("webrtc_leak")

    dedup_mismatches = sorted(set(mismatches))
    dedup_warnings = list(dict.fromkeys(w for w in warnings if w))
    status = "aligned" if not dedup_mismatches else "partial"
    return {
        "fingerprint_status": status,
        "mismatch_fields": dedup_mismatches,
        "warnings": dedup_warnings,
        "geo_source": geo_source,
        "profile_id": profile_id,
        "proxy_authority": proxy_authority,
        "observed": obs,
        "expected": expected_summary,
    }

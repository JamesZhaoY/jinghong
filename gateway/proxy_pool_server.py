"""Async Local HTTP/CONNECT-to-SOCKS5h Proxy Broker with SSRF protection & GeoIP probing."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import re
import socket
import ssl
import time
import urllib.parse
from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx
from python_socks import ProxyType
from python_socks._connectors.factory_async import create_connector
from python_socks._errors import (
    IncompleteReadError as SocksIncompleteReadError,
    ProxyConnectionError as SocksProxyConnectionError,
    ProxyError as SocksProxyError,
    ProxyTimeoutError as SocksProxyTimeoutError,
)
from python_socks._protocols.errors import ReplyError as SocksReplyError
from python_socks.async_.asyncio import Proxy
from python_socks.async_.asyncio._resolver import Resolver as SocksResolver

from .network_health import (
    FAKE_RANGE,
    PROBE_BUDGET,
    NetworkFailure,
    error_code,
    mask_proxy_url,
    resolve_chain_via_url,
    should_skip_via_proxy,
)


class SlotBusyError(RuntimeError):
    """Raised when an exclusive slot operation (e.g. `test_slot`) targets a busy/assigned slot."""


class SlotStateChangedError(RuntimeError):
    """Raised when conditional slot release fails because the slot generation or owner changed."""


class _StreamReaderWriterAdapter:
    """Expose asyncio (StreamReader, StreamWriter) as a python_socks AsyncSocketStream."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def write(self, data: bytes) -> None:
        self._writer.write(data)
        await self._writer.drain()

    async def read(self, max_bytes: int = 65536) -> bytes:
        return await self._reader.read(max_bytes)

    async def read_exactly(self, n: int) -> bytes:
        try:
            return await self._reader.readexactly(n)
        except asyncio.IncompleteReadError as exc:
            raise SocksIncompleteReadError("Connection closed unexpectedly") from exc

    async def close(self) -> None:
        if not self._writer.is_closing():
            self._writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._writer.wait_closed(), timeout=0.5)


def _format_authority(host: str, port: int) -> str:
    clean = host.strip("[]")
    return f"[{clean}]:{port}" if ":" in clean else f"{clean}:{port}"


def _is_auth_socks_error(exc: Exception) -> bool:
    code = getattr(exc, "error_code", None)
    msg_low = str(exc).lower()
    return code == 407 or "407" in msg_low or "auth" in msg_low

# Country code -> primary BCP-47 locale mapping for browser GeoIP alignment.
# Covers major residential/datacenter exit countries so we never fabricate invalid tags like "en-VN".
_COUNTRY_LOCALE_MAP: dict[str, str] = {
    "US": "en-US",
    "GB": "en-GB",
    "UK": "en-GB",
    "CA": "en-CA",
    "AU": "en-AU",
    "NZ": "en-NZ",
    "IE": "en-IE",
    "SG": "en-SG",
    "IN": "en-IN",
    "PH": "en-PH",
    "ZA": "en-ZA",
    "NG": "en-NG",
    "KE": "en-KE",
    "GH": "en-GH",
    "MT": "en-MT",
    "DE": "de-DE",
    "AT": "de-AT",
    "CH": "de-CH",
    "FR": "fr-FR",
    "LU": "fr-LU",
    "BE": "nl-BE",
    "NL": "nl-NL",
    "ES": "es-ES",
    "MX": "es-MX",
    "AR": "es-AR",
    "CL": "es-CL",
    "CO": "es-CO",
    "PE": "es-PE",
    "VE": "es-VE",
    "EC": "es-EC",
    "UY": "es-UY",
    "CR": "es-CR",
    "PA": "es-PA",
    "IT": "it-IT",
    "PT": "pt-PT",
    "BR": "pt-BR",
    "JP": "ja-JP",
    "KR": "ko-KR",
    "TW": "zh-TW",
    "HK": "zh-HK",
    "MO": "zh-MO",
    "CN": "zh-CN",
    "VN": "vi-VN",
    "TH": "th-TH",
    "ID": "id-ID",
    "MY": "ms-MY",
    "KH": "km-KH",
    "LA": "lo-LA",
    "MM": "my-MM",
    "LK": "si-LK",
    "NP": "ne-NP",
    "BD": "bn-BD",
    "PK": "ur-PK",
    "AE": "ar-AE",
    "SA": "ar-SA",
    "EG": "ar-EG",
    "QA": "ar-QA",
    "KW": "ar-KW",
    "BH": "ar-BH",
    "OM": "ar-OM",
    "JO": "ar-JO",
    "MA": "ar-MA",
    "TN": "ar-TN",
    "DZ": "ar-DZ",
    "IL": "he-IL",
    "TR": "tr-TR",
    "PL": "pl-PL",
    "RU": "ru-RU",
    "KZ": "ru-KZ",
    "UA": "uk-UA",
    "CZ": "cs-CZ",
    "SK": "sk-SK",
    "HU": "hu-HU",
    "RO": "ro-RO",
    "BG": "bg-BG",
    "GR": "el-GR",
    "CY": "el-CY",
    "SE": "sv-SE",
    "NO": "nb-NO",
    "FI": "fi-FI",
    "DK": "da-DK",
    "IS": "is-IS",
    "HR": "hr-HR",
    "RS": "sr-RS",
    "SI": "sl-SI",
    "LT": "lt-LT",
    "LV": "lv-LV",
    "EE": "et-EE",
}

# Legacy/deprecated IANA timezone aliases -> modern canonical IANA IDs expected by MaxMind / BrowserScan.
_TIMEZONE_ALIAS_MAP: dict[str, str] = {
    "Asia/Saigon": "Asia/Ho_Chi_Minh",
    "Asia/Calcutta": "Asia/Kolkata",
    "Asia/Katmandu": "Asia/Kathmandu",
    "Asia/Rangoon": "Asia/Yangon",
    "Asia/Macao": "Asia/Macau",
    "Asia/Chongqing": "Asia/Shanghai",
    "Asia/Chungking": "Asia/Shanghai",
    "Asia/Harbin": "Asia/Shanghai",
    "Asia/Ujung_Pandang": "Asia/Makassar",
    "Europe/Kiev": "Europe/Kyiv",
    "Europe/Uzhgorod": "Europe/Kyiv",
    "Europe/Zaporozhye": "Europe/Kyiv",
    "America/Buenos_Aires": "America/Argentina/Buenos_Aires",
    "America/Cordoba": "America/Argentina/Cordoba",
    "America/Mendoza": "America/Argentina/Mendoza",
    "America/Catamarca": "America/Argentina/Catamarca",
    "America/Jujuy": "America/Argentina/Jujuy",
    "America/Indianapolis": "America/Indiana/Indianapolis",
    "America/Louisville": "America/Kentucky/Louisville",
    "America/Montreal": "America/Toronto",
    "America/Santa_Isabel": "America/Tijuana",
    "America/Godthab": "America/Nuuk",
    "Pacific/Enderbury": "Pacific/Kanton",
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
    "US/Arizona": "America/Phoenix",
    "Canada/Eastern": "America/Toronto",
    "Canada/Central": "America/Winnipeg",
    "Canada/Mountain": "America/Edmonton",
    "Canada/Pacific": "America/Vancouver",
    "Canada/Atlantic": "America/Halifax",
    "Canada/Newfoundland": "America/St_Johns",
    "Brazil/East": "America/Sao_Paulo",
    "Brazil/West": "America/Manaus",
    "Brazil/Acre": "America/Rio_Branco",
    "Brazil/DeNoronha": "America/Noronha",
    "Mexico/General": "America/Mexico_City",
    "Mexico/BajaNorte": "America/Tijuana",
    "Mexico/BajaSur": "America/Mazatlan",
    "Australia/NSW": "Australia/Sydney",
    "Australia/Victoria": "Australia/Melbourne",
    "Australia/Queensland": "Australia/Brisbane",
    "Australia/Tasmania": "Australia/Hobart",
    "Australia/West": "Australia/Perth",
    "Australia/South": "Australia/Adelaide",
    "Australia/North": "Australia/Darwin",
}

# Single-timezone countries where third-party GeoIP feeds (e.g. ipwho.is) sometimes emit a neighbor's
# same-offset zone (most notoriously VN -> Asia/Bangkok instead of Asia/Ho_Chi_Minh).
# Multi-timezone / multi-offset countries (US, CA, BR, RU, AU, MX, ID, KZ, ES, PT, EC, CL, UA, CN, etc.)
# are intentionally excluded so distinct regional UTC offsets are preserved.
_SINGLE_TZ_COUNTRY_MAP: dict[str, str] = {
    "VN": "Asia/Ho_Chi_Minh",
    "TH": "Asia/Bangkok",
    "SG": "Asia/Singapore",
    "MY": "Asia/Kuala_Lumpur",
    "PH": "Asia/Manila",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
    "TW": "Asia/Taipei",
    "HK": "Asia/Hong_Kong",
    "MO": "Asia/Macau",
    "IN": "Asia/Kolkata",
    "PK": "Asia/Karachi",
    "BD": "Asia/Dhaka",
    "LK": "Asia/Colombo",
    "NP": "Asia/Kathmandu",
    "KH": "Asia/Phnom_Penh",
    "LA": "Asia/Vientiane",
    "MM": "Asia/Yangon",
    "AE": "Asia/Dubai",
    "SA": "Asia/Riyadh",
    "QA": "Asia/Qatar",
    "KW": "Asia/Kuwait",
    "BH": "Asia/Bahrain",
    "OM": "Asia/Muscat",
    "JO": "Asia/Amman",
    "IL": "Asia/Jerusalem",
    "EG": "Africa/Cairo",
    "ZA": "Africa/Johannesburg",
    "NG": "Africa/Lagos",
    "KE": "Africa/Nairobi",
    "GH": "Africa/Accra",
    "MA": "Africa/Casablanca",
    "DZ": "Africa/Algiers",
    "TN": "Africa/Tunis",
    "GB": "Europe/London",
    "UK": "Europe/London",
    "IE": "Europe/Dublin",
    "DE": "Europe/Berlin",
    "FR": "Europe/Paris",
    "NL": "Europe/Amsterdam",
    "BE": "Europe/Brussels",
    "LU": "Europe/Luxembourg",
    "CH": "Europe/Zurich",
    "AT": "Europe/Vienna",
    "IT": "Europe/Rome",
    "MT": "Europe/Malta",
    "PL": "Europe/Warsaw",
    "CZ": "Europe/Prague",
    "SK": "Europe/Bratislava",
    "HU": "Europe/Budapest",
    "RO": "Europe/Bucharest",
    "BG": "Europe/Sofia",
    "GR": "Europe/Athens",
    "SE": "Europe/Stockholm",
    "NO": "Europe/Oslo",
    "FI": "Europe/Helsinki",
    "DK": "Europe/Copenhagen",
    "IS": "Atlantic/Reykjavik",
    "HR": "Europe/Zagreb",
    "RS": "Europe/Belgrade",
    "SI": "Europe/Ljubljana",
    "LT": "Europe/Vilnius",
    "LV": "Europe/Riga",
    "EE": "Europe/Tallinn",
    "TR": "Europe/Istanbul",
    "CO": "America/Bogota",
    "PE": "America/Lima",
    "VE": "America/Caracas",
    "UY": "America/Montevideo",
    "CR": "America/Costa_Rica",
    "PA": "America/Panama",
}

_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "host.docker.internal",
    "gateway.docker.internal",
    "sandbox",
    "proxy-gateway",
    "jinghong-sandbox",
    "jinghong-gateway",
    "jinghong-web",
    "autoworkbench-sandbox",
    "autoworkbench-gateway",
    "metadata.google.internal",
}

_BLOCKED_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)

# Strictly public, non-auth static libraries / fonts / release downloads.
# NEVER include auth, captcha, payment, or IP-check hosts here.
DEFAULT_DIRECT_STATIC_CDN_HOSTS: frozenset[str] = frozenset(
    {
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "cdnjs.cloudflare.com",
        "cdn.jsdelivr.net",
        "unpkg.com",
        "ajax.googleapis.com",
        "code.jquery.com",
        "stackpath.bootstrapcdn.com",
        "cdn.bootcdn.net",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "files.pythonhosted.org",
        "registry.npmjs.org",
    }
)

# Captcha, challenge, payment, and IP/fingerprint checker hosts are NEVER bypassed
# to host direct egress, even if misconfigured in user `direct_domains`.
_NEVER_BYPASS_DIRECT_HOSTS: frozenset[str] = frozenset(
    {
        "challenges.cloudflare.com",
        "hcaptcha.com",
        "recaptcha.net",
        "ipwho.is",
        "ipinfo.io",
        "ipify.org",
        "api.ipify.org",
        "icanhazip.com",
        "ifconfig.me",
        "whoer.net",
        "browserleaks.com",
        "pixelscan.net",
        "stripe.com",
        "paypal.com",
    }
)

# Challenge, captcha, payment, and IP-check hosts are NEVER blocked by tracker filtering.
_NEVER_BLOCK_TRACKER_HOSTS: frozenset[str] = _NEVER_BYPASS_DIRECT_HOSTS | frozenset(
    {
        "arkoselabs.com",
        "funcaptcha.com",
        "geetest.com",
        "captcha-delivery.com",
        "datadome.co",
    }
)

# Third-party analytics, ad-tracking, and browser telemetry domains blocked at the
# proxy-gateway layer when `block_trackers` is enabled (avoids Chromium context.route
# / CDP Network.setCacheDisabled side effects).
DEFAULT_TRACKER_BLOCK_HOSTS: frozenset[str] = frozenset(
    {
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
    }
)

_VALID_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_MAX_DIRECT_BYPASS_DOMAINS = 256


def _host_matches_any(host: str, patterns: Iterable[str]) -> bool:
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if not h:
        return False
    return any(h == p or h.endswith("." + p) for p in patterns if p)


def _normalize_direct_domain(raw: str) -> str:
    text = str(raw or "").strip()
    if not text or len(text) > 255 or any(ord(ch) < 32 or ch.isspace() for ch in text):
        return ""
    if "://" in text:
        try:
            host = (urllib.parse.urlsplit(text).hostname or "").strip()
        except ValueError:
            return ""
    else:
        host = text.split("/", 1)[0].split(":", 1)[0].strip()
    host = host.strip("[]").lower().rstrip(".")
    if host.startswith("*."):
        host = host[2:]
    host = host.lstrip(".")
    if not host or not _VALID_DOMAIN_RE.match(host):
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    if is_ssrf_blocked_host(host) or _host_matches_any(host, _NEVER_BYPASS_DIRECT_HOSTS):
        return ""
    return host


def is_ssrf_blocked_ip(ip_str: str) -> bool:
    """Return True if IP is loopback, private, link-local, multicast, or unspecified."""
    try:
        addr = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    )


def is_ssrf_blocked_host(host: str) -> bool:
    """Reject local/internal hostnames and non-public IP literals."""
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if not h:
        return True
    if h in _BLOCKED_HOSTNAMES or any(h.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(h)
        return is_ssrf_blocked_ip(h)
    except ValueError:
        return False


def _set_tcp_nodelay(writer: asyncio.StreamWriter | None) -> None:
    if writer is None:
        return
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


@dataclass(frozen=True)
class _ParsedProxySpec:
    raw_url: str
    scheme: str
    host: str
    port: int
    username: str | None
    password: str | None
    basic_auth_header: str
    use_tls: bool
    is_socks: bool
    proxy_type: ProxyType | None
    rdns: bool


_VALID_SLOT_MODES = frozenset({"disabled", "custom_proxy", "direct_egress"})
_VALID_VIA_MODES = frozenset({"auto", "always", "off"})
_VALID_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})


def _parse_proxy_spec(raw_url: str) -> _ParsedProxySpec | None:
    clean = str(raw_url or "").strip()
    if not clean:
        return None
    try:
        parsed = urllib.parse.urlsplit(clean)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        raw_port = parsed.port
    except ValueError:
        return None
    if scheme not in _VALID_PROXY_SCHEMES or not host:
        return None
    is_socks = scheme in ("socks5", "socks5h", "socks4", "socks4a")
    use_tls = scheme == "https"
    if raw_port is not None and not (1 <= raw_port <= 65535):
        return None
    if is_socks:
        port = raw_port or 1080
        ptype: ProxyType | None = ProxyType.SOCKS5 if scheme.startswith("socks5") else ProxyType.SOCKS4
        rdns = scheme in ("socks5h", "socks4a")
        user = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
        pwd = urllib.parse.unquote(parsed.password or "") if parsed.username is not None else None
        basic_hdr = ""
    else:
        port = raw_port or (443 if use_tls else 80)
        ptype = None
        rdns = False
        if parsed.username is not None or parsed.password is not None:
            user = urllib.parse.unquote(parsed.username or "")
            pwd = urllib.parse.unquote(parsed.password or "")
            token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
            basic_hdr = f"Proxy-Authorization: Basic {token}"
        else:
            user = None
            pwd = None
            basic_hdr = ""
    return _ParsedProxySpec(
        raw_url=clean,
        scheme=scheme,
        host=host,
        port=port,
        username=user,
        password=pwd,
        basic_auth_header=basic_hdr,
        use_tls=use_tls,
        is_socks=is_socks,
        proxy_type=ptype,
        rdns=rdns,
    )


def validate_proxy_url(
    raw_url: str, *, field_name: str = "upstream_url", required: bool = False
) -> _ParsedProxySpec | None:
    clean = str(raw_url or "").strip()
    if not clean:
        if required:
            raise ValueError(f"{field_name} is required")
        return None
    spec = _parse_proxy_spec(clean)
    if spec is None:
        raise ValueError(
            f"Invalid {field_name}: must use http/https/socks4/socks4a/socks5/socks5h with valid host and port"
        )
    return spec


_GEO_IP_CACHE_TTL_SEC = 86400.0
_GEO_IP_CACHE_MAX_ENTRIES = 2048
_GEO_PROVIDER_COOLDOWN_SEC = 60.0
_IPWHOIS_COMPACT_FIELDS = "ip,success,country,country_code,city,latitude,longitude,timezone.id,connection.isp"
_GEO_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("ipwhois", "https://ipwho.is/"),
    ("ipinfo", "https://ipinfo.io/json"),
    ("ipify", "https://api.ipify.org?format=json"),
)
_RELAY_CHUNK_BYTES = 65536
_RELAY_DRAIN_HIGH_WATER = 65536


@dataclass
class DirectEgressStats:
    bytes_up: int = 0
    bytes_down: int = 0
    total_requests: int = 0
    active_connections: int = 0
    direct_requests: int = 0
    direct_bytes: int = 0
    bypass_requests: int = 0
    bypass_bytes_saved: int = 0
    blocked_tracker_requests: int = 0
    last_error: str = ""


def _infer_locale(country_code: Any) -> str:
    cc = str(country_code or "").strip().upper()
    return _COUNTRY_LOCALE_MAP.get(cc, "en-US")


def _normalize_geo_timezone(country_code: Any, raw_tz: Any) -> str:
    cc = str(country_code or "").strip().upper()
    tz = str(raw_tz or "").strip()
    if tz in _TIMEZONE_ALIAS_MAP:
        tz = _TIMEZONE_ALIAS_MAP[tz]
    if cc == "CN":
        return tz if tz == "Asia/Urumqi" else "Asia/Shanghai"
    canonical = _SINGLE_TZ_COUNTRY_MAP.get(cc)
    if canonical:
        # For single-timezone countries, always prefer the country's canonical IANA timezone
        # (prevents ipwho.is returning neighbor zones like VN -> Asia/Bangkok).
        return canonical
    # Never fabricate "America/New_York" when a multi-TZ country's timezone is missing.
    return tz


@dataclass
class ProxySlot:
    slot_id: int
    port: int
    advertise_host: str = "proxy-gateway"
    mode: str = "disabled"  # disabled | custom_proxy | direct_egress
    upstream_url: str = ""
    via_proxy_url: str = ""
    label: str = ""
    region: str = "any"
    session_id: str = ""
    owner_run_id: str = ""
    owner_exec_id: str = ""
    key_id: str = ""
    quota_limit_bytes: int = 0  # 0 = unlimited
    bytes_up: int = 0
    bytes_down: int = 0
    bytes_saved_direct: int = 0
    bypass_requests: int = 0
    blocked_tracker_requests: int = 0
    total_requests: int = 0
    active_connections: int = 0
    failed_connects: int = 0
    total_connect_ms: float = 0.0
    connect_samples: int = 0
    generation: int = 0
    last_error: str = ""
    recent_errors: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=10))
    updated_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    activity_seq: int = 0
    geo_profile: dict[str, Any] = field(default_factory=dict)
    _parsed_upstream: _ParsedProxySpec | None = field(default=None, repr=False, compare=False)
    _parsed_via: _ParsedProxySpec | None = field(default=None, repr=False, compare=False)

    def record_connect_timing(self, elapsed_ms: float) -> None:
        self.total_connect_ms += max(0.0, float(elapsed_ms))
        self.connect_samples += 1

    def record_error(self, message: str) -> None:
        clean = str(message or "").strip()[:240]
        self.last_error = clean
        self.failed_connects += 1
        self.recent_errors.append({"at": time.time(), "error": clean})

    @property
    def local_proxy_url(self) -> str:
        return f"http://{self.advertise_host}:{self.port}"

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize slot status without exposing raw upstream credentials."""
        masked_upstream = mask_proxy_url(self.upstream_url) if self.upstream_url else ""
        masked_via = mask_proxy_url(self.via_proxy_url) if self.via_proxy_url else ""
        return {
            "slot_id": self.slot_id,
            "port": self.port,
            "proxy_url": self.local_proxy_url,
            "mode": self.mode,
            "masked_upstream": masked_upstream,
            "masked_via_proxy": masked_via,
            "chained": bool(self.via_proxy_url),
            "label": self.label,
            "region": self.region,
            "session_id": self.session_id,
            "owner_run_id": self.owner_run_id,
            "owner_exec_id": self.owner_exec_id,
            "generation": self.generation,
            "key_id": self.key_id,
            "quota_limit_bytes": self.quota_limit_bytes,
            "bytes_up": self.bytes_up,
            "bytes_down": self.bytes_down,
            "bytes_total": self.bytes_up + self.bytes_down,
            "bytes_saved_direct": self.bytes_saved_direct,
            "bypass_requests": self.bypass_requests,
            "blocked_tracker_requests": self.blocked_tracker_requests,
            "total_requests": self.total_requests,
            "active_connections": self.active_connections,
            "failed_connects": self.failed_connects,
            "avg_connect_ms": round(self.total_connect_ms / self.connect_samples, 1) if self.connect_samples else 0.0,
            "last_error": self.last_error,
            "recent_errors": list(self.recent_errors),
            "updated_at": self.updated_at,
            "last_activity_at": self.last_activity_at,
            "activity_seq": self.activity_seq,
            "geo_profile": self.geo_profile,
        }


class LocalProxyPoolServer:
    """Manages local HTTP CONNECT listener ports bridging to SOCKS5h / HTTP / Direct upstreams."""

    def __init__(
        self,
        bind_host: str = "0.0.0.0",
        advertise_host: str = "proxy-gateway",
        base_port: int = 19001,
        slot_count: int = 16,
        direct_port: int | None = None,
    ) -> None:
        self.bind_host = bind_host
        self.advertise_host = advertise_host
        self.base_port = base_port
        self.slot_count = slot_count
        self._direct_port_configured: bool = direct_port is not None and int(direct_port) >= 0
        self.direct_port: int = int(direct_port) if self._direct_port_configured else 0
        self.slots: dict[int, ProxySlot] = {
            i: ProxySlot(
                slot_id=i,
                port=(0 if base_port == 0 else base_port + i - 1),
                advertise_host=advertise_host,
            )
            for i in range(1, slot_count + 1)
        }
        self._servers: list[asyncio.AbstractServer] = []
        self._slot_writers: dict[int, set[asyncio.StreamWriter]] = {
            i: set() for i in range(1, slot_count + 1)
        }
        self._direct_stats = DirectEgressStats()
        self._direct_writers: set[asyncio.StreamWriter] = set()
        self.direct_static_cdns_enabled: bool = True
        self.direct_bypass_domains: tuple[str, ...] = ()
        self.block_trackers_enabled: bool = False
        self.direct_via_mode: str = "auto"
        self.direct_via_url: str = ""
        self._geo_ip_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._geo_provider_cooldown_until: dict[str, float] = {}

    def _get_cached_geo(self, ip: str) -> dict[str, Any] | None:
        key = str(ip or "").strip()
        if not key:
            return None
        hit = self._geo_ip_cache.get(key)
        if hit is None:
            return None
        ts, profile = hit
        if (time.monotonic() - ts) >= _GEO_IP_CACHE_TTL_SEC:
            self._geo_ip_cache.pop(key, None)
            return None
        self._geo_ip_cache.move_to_end(key)
        return dict(profile)

    def _put_cached_geo(self, ip: str, profile: dict[str, Any]) -> None:
        key = str(ip or "").strip()
        if not key:
            return
        stored = {k: v for k, v in profile.items() if k not in ("latency_ms", "geo_cache_hit")}
        self._geo_ip_cache[key] = (time.monotonic(), stored)
        self._geo_ip_cache.move_to_end(key)
        while len(self._geo_ip_cache) > _GEO_IP_CACHE_MAX_ENTRIES:
            self._geo_ip_cache.popitem(last=False)

    async def start(self) -> None:
        for slot_id, slot in self.slots.items():
            srv = await asyncio.start_server(
                lambda r, w, sid=slot_id: self._handle_client(sid, r, w),
                host=self.bind_host,
                port=slot.port,
            )
            if slot.port == 0 and srv.sockets:
                slot.port = int(srv.sockets[0].getsockname()[1])
            self._servers.append(srv)
        if self._direct_port_configured:
            direct_srv = await asyncio.start_server(
                self._handle_direct_client,
                host=self.bind_host,
                port=self.direct_port,
            )
            if direct_srv.sockets:
                self.direct_port = int(direct_srv.sockets[0].getsockname()[1])
            self._servers.append(direct_srv)

    async def stop(self) -> None:
        for slot_id in list(self._slot_writers.keys()):
            self._close_slot_connections(slot_id)
        self._close_direct_connections()
        for srv in self._servers:
            srv.close()
        if self._servers:
            await asyncio.gather(*(s.wait_closed() for s in self._servers), return_exceptions=True)
        self._servers.clear()

    def _close_direct_connections(self) -> int:
        writers = list(self._direct_writers)
        closed = 0
        for w in writers:
            try:
                if not w.is_closing():
                    w.close()
                transport = getattr(w, "transport", None)
                if transport is not None and not transport.is_closing():
                    transport.abort()
                closed += 1
            except Exception:
                pass
        self._direct_writers.clear()
        return closed

    def configure_traffic_policy(
        self,
        *,
        direct_static_cdns: bool | None = None,
        direct_domains: list[str] | tuple[str, ...] | None = None,
        block_trackers: bool | None = None,
        via_proxy_mode: str | None = None,
        via_proxy_url: str | None = None,
    ) -> dict[str, Any]:
        # Validate all fields before mutating policy state.
        next_via_mode: str | None = None
        if via_proxy_mode is not None:
            mode_clean = str(via_proxy_mode or "").strip().lower()
            if mode_clean not in _VALID_VIA_MODES:
                raise ValueError(f"Invalid via_proxy_mode: {via_proxy_mode!r}")
            next_via_mode = mode_clean
        next_via_url: str | None = None
        if via_proxy_url is not None:
            clean_via = str(via_proxy_url or "").strip()
            if clean_via:
                validate_proxy_url(clean_via, field_name="via_proxy_url", required=True)
            next_via_url = clean_via

        if direct_static_cdns is not None:
            self.direct_static_cdns_enabled = bool(direct_static_cdns)
        if direct_domains is not None:
            seen: set[str] = set()
            normalized: list[str] = []
            for raw in direct_domains:
                dom = _normalize_direct_domain(str(raw or ""))
                if dom and dom not in seen:
                    seen.add(dom)
                    normalized.append(dom)
                    if len(normalized) >= _MAX_DIRECT_BYPASS_DOMAINS:
                        break
            self.direct_bypass_domains = tuple(normalized)
        if block_trackers is not None:
            self.block_trackers_enabled = bool(block_trackers)
        if next_via_mode is not None:
            self.direct_via_mode = next_via_mode
        if next_via_url is not None:
            self.direct_via_url = next_via_url
        return self.direct_egress_public_dict()

    def should_block_tracker(self, dest_host: str) -> bool:
        if not self.block_trackers_enabled:
            return False
        clean = (dest_host or "").strip().strip("[]").lower().rstrip(".")
        if not clean:
            return False
        if _host_matches_any(clean, _NEVER_BLOCK_TRACKER_HOSTS):
            return False
        return _host_matches_any(clean, DEFAULT_TRACKER_BLOCK_HOSTS)

    def should_bypass_to_direct(self, dest_host: str) -> bool:
        clean = (dest_host or "").strip().strip("[]").lower().rstrip(".")
        if not clean:
            return False
        if is_ssrf_blocked_host(clean):
            return False
        if _host_matches_any(clean, _NEVER_BYPASS_DIRECT_HOSTS):
            return False
        if self.direct_static_cdns_enabled and _host_matches_any(clean, DEFAULT_DIRECT_STATIC_CDN_HOSTS):
            return True
        if self.direct_bypass_domains and _host_matches_any(clean, self.direct_bypass_domains):
            return True
        return False

    def direct_egress_public_dict(self) -> dict[str, Any]:
        stats = self._direct_stats
        return {
            "port": self.direct_port,
            "proxy_url": f"http://{self.advertise_host}:{self.direct_port}" if self.direct_port > 0 else "",
            "bytes_up": stats.bytes_up,
            "bytes_down": stats.bytes_down,
            "bytes_total": stats.bytes_up + stats.bytes_down,
            "total_requests": stats.total_requests,
            "active_connections": stats.active_connections,
            "direct_requests": stats.direct_requests,
            "direct_bytes": stats.direct_bytes,
            "bypass_requests": stats.bypass_requests,
            "bypass_bytes_saved": stats.bypass_bytes_saved,
            "blocked_tracker_requests": stats.blocked_tracker_requests,
            "saved_proxy_bytes": stats.direct_bytes + stats.bypass_bytes_saved,
            "direct_static_cdns": self.direct_static_cdns_enabled,
            "direct_domains": list(self.direct_bypass_domains),
            "block_trackers": self.block_trackers_enabled,
            "last_error": stats.last_error,
        }

    def _close_slot_connections(self, slot_id: int) -> int:
        """Force-close all active client/upstream TCP relay streams bound to `slot_id`."""
        writers = list(self._slot_writers.get(slot_id) or ())
        closed = 0
        for w in writers:
            try:
                if not w.is_closing():
                    w.close()
                transport = getattr(w, "transport", None)
                if transport is not None and not transport.is_closing():
                    transport.abort()
                closed += 1
            except Exception:
                pass
        if slot_id in self._slot_writers:
            self._slot_writers[slot_id].clear()
        return closed

    def configure_slot(
        self,
        slot_id: int,
        *,
        mode: str,
        upstream_url: str = "",
        via_proxy_url: str = "",
        label: str = "",
        region: str = "any",
        session_id: str = "",
        owner_run_id: str = "",
        owner_exec_id: str = "",
        key_id: str = "",
        quota_limit_bytes: int = 0,
        reset_counters: bool = False,
    ) -> ProxySlot:
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        clean_mode = str(mode or "").strip()
        if clean_mode not in _VALID_SLOT_MODES:
            raise ValueError(
                f"Invalid slot mode {mode!r}; expected one of: disabled, custom_proxy, direct_egress"
            )

        # Validate upstream_url and via_proxy_url completely before mutating slot state or closing connections.
        next_upstream = "" if clean_mode in ("disabled", "direct_egress") else str(upstream_url or "").strip()
        next_via = "" if clean_mode in ("disabled", "direct_egress") else str(via_proxy_url or "").strip()
        parsed_upstream = validate_proxy_url(
            next_upstream, field_name="upstream_url", required=(clean_mode == "custom_proxy")
        )
        parsed_via = validate_proxy_url(next_via, field_name="via_proxy_url", required=False)
        if next_via and should_skip_via_proxy(next_upstream, next_via):
            next_via = ""
            parsed_via = None

        clean_session = str(session_id or "").strip()
        clean_owner_run = str(owner_run_id or "").strip()
        clean_owner_exec = str(owner_exec_id or "").strip()
        slot = self.slots[slot_id]
        if (
            slot.mode != clean_mode
            or slot.upstream_url != next_upstream
            or slot.via_proxy_url != next_via
            or slot.session_id != clean_session
            or slot.owner_run_id != clean_owner_run
            or slot.owner_exec_id != clean_owner_exec
            or clean_mode == "disabled"
        ):
            slot.generation += 1
            self._close_slot_connections(slot_id)
        slot.mode = clean_mode
        slot.upstream_url = next_upstream
        slot.via_proxy_url = next_via
        slot._parsed_upstream = parsed_upstream
        slot._parsed_via = parsed_via
        slot.label = label
        slot.region = region
        slot.session_id = clean_session
        slot.owner_run_id = clean_owner_run
        slot.owner_exec_id = clean_owner_exec
        slot.key_id = key_id
        slot.quota_limit_bytes = max(0, int(quota_limit_bytes))
        slot.last_error = ""
        now_ts = time.time()
        slot.updated_at = now_ts
        slot.last_activity_at = now_ts
        slot.activity_seq += 1
        slot.geo_profile = {}
        if reset_counters:
            slot.bytes_up = 0
            slot.bytes_down = 0
            slot.bytes_saved_direct = 0
            slot.bypass_requests = 0
            slot.blocked_tracker_requests = 0
            slot.total_requests = 0
            slot.failed_connects = 0
            slot.total_connect_ms = 0.0
            slot.connect_samples = 0
            slot.recent_errors.clear()
        return slot

    def release_slot(self, slot_id: int) -> ProxySlot:
        slot, _ = self.release_slot_with_stats(slot_id)
        return slot

    def release_slot_with_stats(
        self,
        slot_id: int,
        *,
        expected_generation: int | None = None,
        expected_session_id: str | None = None,
        expected_owner_run_id: str | None = None,
        expected_owner_exec_id: str | None = None,
        expected_activity_seq: int | None = None,
        require_idle: bool = False,
    ) -> tuple[ProxySlot, int]:
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        slot = self.slots[slot_id]
        if expected_generation is not None and slot.generation != int(expected_generation):
            raise SlotStateChangedError(
                f"Slot {slot_id} generation changed ({expected_generation} -> {slot.generation})"
            )
        if expected_session_id is not None and slot.session_id != str(expected_session_id):
            raise SlotStateChangedError(
                f"Slot {slot_id} session_id changed ({expected_session_id!r} -> {slot.session_id!r})"
            )
        if expected_owner_run_id is not None and slot.owner_run_id != str(expected_owner_run_id):
            raise SlotStateChangedError(
                f"Slot {slot_id} owner_run_id changed ({expected_owner_run_id!r} -> {slot.owner_run_id!r})"
            )
        if expected_owner_exec_id is not None and slot.owner_exec_id != str(expected_owner_exec_id):
            raise SlotStateChangedError(
                f"Slot {slot_id} owner_exec_id changed ({expected_owner_exec_id!r} -> {slot.owner_exec_id!r})"
            )
        if expected_activity_seq is not None and slot.activity_seq != int(expected_activity_seq):
            raise SlotStateChangedError(
                f"Slot {slot_id} activity_seq changed ({expected_activity_seq} -> {slot.activity_seq})"
            )
        if require_idle and (slot.active_connections > 0 or bool(self._slot_writers.get(slot_id))):
            raise SlotStateChangedError(
                f"Slot {slot_id} is currently active (connections={slot.active_connections})"
            )
        slot.generation += 1
        slot.mode = "disabled"
        slot.upstream_url = ""
        slot.via_proxy_url = ""
        slot._parsed_upstream = None
        slot._parsed_via = None
        slot.label = ""
        slot.session_id = ""
        slot.owner_run_id = ""
        slot.owner_exec_id = ""
        slot.key_id = ""
        slot.last_error = ""
        slot.geo_profile = {}
        slot.bytes_saved_direct = 0
        slot.bypass_requests = 0
        slot.blocked_tracker_requests = 0
        slot.failed_connects = 0
        slot.total_connect_ms = 0.0
        slot.connect_samples = 0
        slot.recent_errors.clear()
        now_ts = time.time()
        slot.updated_at = now_ts
        slot.last_activity_at = now_ts
        slot.activity_seq += 1
        closed_conns = self._close_slot_connections(slot_id)
        return slot, closed_conns

    async def test_slot(
        self,
        slot_id: int,
        *,
        mode: str,
        upstream_url: str = "",
        via_proxy_url: str = "",
        label: str = "",
        region: str = "any",
        session_id: str = "",
        key_id: str = "",
        quota_limit_bytes: int = 0,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Single-RPC helper combining configure + GeoIP probe + guaranteed slot release."""
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        cur_slot = self.slots[slot_id]
        if (
            cur_slot.mode != "disabled"
            or bool(cur_slot.session_id)
            or cur_slot.active_connections > 0
            or bool(self._slot_writers.get(slot_id))
        ):
            raise SlotBusyError(f"Slot {slot_id} is currently busy")
        if mode == "disabled":
            raise ValueError("test_slot requires an active proxy mode")
        slot = self.configure_slot(
            slot_id,
            mode=mode,
            upstream_url=upstream_url,
            via_proxy_url=via_proxy_url,
            label=label,
            region=region,
            session_id=session_id,
            key_id=key_id,
            quota_limit_bytes=quota_limit_bytes,
            reset_counters=True,
        )
        test_gen = slot.generation
        try:
            geo = await self.probe_slot_geoip(slot_id, timeout=timeout)
            return {"ok": True, "geo_profile": geo, "slot": slot.to_public_dict()}
        finally:
            if self.slots[slot_id].generation == test_gen:
                self.release_slot_with_stats(slot_id)

    async def probe_slot_geoip(self, slot_id: int, *, timeout: float | None = None) -> dict[str, Any]:
        """Verify tunnel connectivity and resolve exit IP, timezone, coordinates, and locale."""
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        slot = self.slots[slot_id]
        if slot.mode == "disabled":
            raise ValueError(f"Slot {slot_id} is disabled")

        local_proxy = f"http://127.0.0.1:{slot.port}"
        generation = slot.generation
        failure = "probe_failed"
        connected_ms = None
        budget = min(max(float(timeout), 1.0), 60.0) if (timeout is not None and timeout > 0) else PROBE_BUDGET
        now_mono = time.monotonic()
        ordered_probes = [
            item
            for _, item in sorted(
                enumerate(_GEO_PROVIDERS),
                key=lambda pair: (
                    1 if now_mono < self._geo_provider_cooldown_until.get(pair[1][0], 0.0) else 0,
                    pair[0],
                ),
            )
        ]
        _PROXY_LEVEL_ERRORS = frozenset(
            {
                "auth_required",
                "policy_blocked",
                "virtual_dns",
                "via_unreachable",
                "via_timeout",
                "via_auth_required",
                "via_handshake_failed",
            }
        )
        try:
            async with asyncio.timeout(budget), httpx.AsyncClient(
                proxy=local_proxy, timeout=min(10.0, budget), trust_env=False, verify=True
            ) as client:
                for kind, url in ordered_probes:
                    if slot.generation != generation:
                        raise NetworkFailure("slot_changed")
                    previous = slot.failed_connects
                    t_attempt = time.perf_counter()
                    try:
                        req_kwargs: dict[str, Any] = {
                            "headers": {"User-Agent": "curl/8.5.0", "Accept-Encoding": "gzip"}
                        }
                        if kind == "ipwhois":
                            req_kwargs["params"] = {"fields": _IPWHOIS_COMPACT_FIELDS}
                        resp = await client.get(url, **req_kwargs)
                    except httpx.HTTPError as exc:
                        failure = slot.last_error if slot.failed_connects > previous else error_code(exc)
                        if failure in _PROXY_LEVEL_ERRORS:
                            break
                        if slot.failed_connects == previous:
                            self._geo_provider_cooldown_until[kind] = time.monotonic() + _GEO_PROVIDER_COOLDOWN_SEC
                        continue
                    if slot.generation != generation:
                        raise NetworkFailure("slot_changed")
                    if resp.status_code == 407:
                        failure = "auth_required"
                        break
                    latency_ms = round((time.perf_counter() - t_attempt) * 1000, 1)
                    if connected_ms is None:
                        connected_ms = latency_ms
                    if resp.status_code != 200:
                        if resp.status_code == 429 or resp.status_code >= 400:
                            self._geo_provider_cooldown_until[kind] = time.monotonic() + _GEO_PROVIDER_COOLDOWN_SEC
                        continue
                    try:
                        profile = self._normalize_geo_payload(kind, resp.json(), latency_ms)
                        ip_str = str(profile.get("ip") or "").strip()
                        if not ipaddress.ip_address(ip_str).is_global:
                            self._geo_provider_cooldown_until[kind] = time.monotonic() + _GEO_PROVIDER_COOLDOWN_SEC
                            continue
                    except (ValueError, AttributeError, TypeError, OverflowError):
                        self._geo_provider_cooldown_until[kind] = time.monotonic() + _GEO_PROVIDER_COOLDOWN_SEC
                        continue
                    self._geo_provider_cooldown_until.pop(kind, None)
                    if profile.get("geo_available") is False:
                        cached_geo = self._get_cached_geo(ip_str)
                        if cached_geo is not None:
                            profile = {
                                **cached_geo,
                                "ip": ip_str,
                                "latency_ms": latency_ms,
                                "geo_cache_hit": True,
                            }
                    elif profile.get("country_code"):
                        self._put_cached_geo(ip_str, profile)
                    slot.geo_profile = profile
                    slot.last_error = ""
                    return profile
        except TimeoutError:
            failure = "timeout"
        if slot.generation != generation:
            raise NetworkFailure("slot_changed")
        if connected_ms is not None:
            slot.last_error = "geo_unavailable"
            slot.geo_profile = {"latency_ms": connected_ms, "geo_available": False}
            return slot.geo_profile
        slot.last_error = failure
        raise NetworkFailure(failure)

    @staticmethod
    def _normalize_geo_payload(kind: str, data: dict[str, Any], latency_ms: float) -> dict[str, Any]:
        if kind == "ipwhois" and data.get("success", True) is not False and data.get("ip"):
            cc = str(data.get("country_code") or "").strip().upper()
            tz = (data.get("timezone") or {}).get("id") if isinstance(data.get("timezone"), dict) else data.get("timezone")
            conn = data.get("connection") or {}
            return {
                "ip": data.get("ip", ""),
                "country": data.get("country", ""),
                "country_code": cc,
                "city": data.get("city", ""),
                "timezone": _normalize_geo_timezone(cc, tz),
                "latitude": float(data.get("latitude") or 37.7749),
                "longitude": float(data.get("longitude") or -122.4194),
                "locale": _infer_locale(cc) if cc else "",
                "isp": conn.get("isp") or conn.get("org") or "",
                "latency_ms": latency_ms,
                "source": "ipwho.is",
            }
        if kind == "ipinfo" and data.get("ip"):
            cc = str(data.get("country") or "").strip().upper()
            loc_parts = str(data.get("loc") or "37.7749,-122.4194").split(",")
            lat = float(loc_parts[0]) if len(loc_parts) == 2 else 37.7749
            lon = float(loc_parts[1]) if len(loc_parts) == 2 else -122.4194
            return {
                "ip": data["ip"],
                "country": cc,
                "country_code": cc,
                "city": data.get("city", ""),
                "timezone": _normalize_geo_timezone(cc, data.get("timezone")),
                "latitude": lat,
                "longitude": lon,
                "locale": _infer_locale(cc) if cc else "",
                "isp": data.get("org", ""),
                "latency_ms": latency_ms,
                "source": "ipinfo.io",
            }
        if kind == "ipify" and data.get("ip"):
            return {
                "ip": data["ip"],
                "geo_available": False,
                "latency_ms": latency_ms,
                "source": "ipify.org",
            }
        return {}

    async def _open_via_tunnel(
        self,
        via_url: str,
        target_host: str,
        target_port: int,
        *,
        parsed_spec: _ParsedProxySpec | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Establish a transparent TCP tunnel to Hop-2 `(target_host, target_port)` via Hop-1 `via_url`."""
        spec = parsed_spec if (parsed_spec is not None and parsed_spec.raw_url == via_url) else _parse_proxy_spec(via_url)
        if spec is None or not spec.host:
            raise NetworkFailure("via_unreachable")
        scheme = spec.scheme
        v_host = spec.host

        if scheme in ("http", "https"):
            v_port = spec.port
            ssl_ctx = True if spec.use_tls else None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(v_host, v_port, ssl=ssl_ctx),
                    timeout=10.0,
                )
            except TimeoutError as exc:
                raise NetworkFailure("via_timeout") from exc
            except OSError as exc:
                raise NetworkFailure("via_unreachable") from exc
            _set_tcp_nodelay(writer)

            authority = _format_authority(target_host, target_port)
            connect_lines = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
            ]
            if spec.basic_auth_header:
                connect_lines.append(spec.basic_auth_header)
            connect_req = "\r\n".join(connect_lines) + "\r\n\r\n"
            try:
                writer.write(connect_req.encode("latin-1"))
                await writer.drain()
                resp_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=9.0)
                status = resp_head.split(b"\r\n", 1)[0].split()
                if len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
                    if len(status) >= 2 and status[1] == b"407":
                        raise NetworkFailure("via_auth_required")
                    raise NetworkFailure("via_handshake_failed")
                return reader, writer
            except NetworkFailure:
                writer.close()
                raise
            except TimeoutError as exc:
                writer.close()
                raise NetworkFailure("via_timeout") from exc
            except BaseException as exc:
                writer.close()
                if isinstance(exc, Exception):
                    raise NetworkFailure("via_handshake_failed") from exc
                raise

        if spec.is_socks and spec.proxy_type is not None:
            rdns = scheme != "socks4"
            via_proxy = Proxy(
                proxy_type=spec.proxy_type,
                host=v_host,
                port=spec.port,
                username=spec.username,
                password=spec.password,
                rdns=rdns,
            )
            try:
                sock = await via_proxy.connect(dest_host=target_host, dest_port=target_port, timeout=12.0)
                reader, writer = await asyncio.open_connection(sock=sock)
                _set_tcp_nodelay(writer)
                return reader, writer
            except (SocksProxyTimeoutError, TimeoutError) as exc:
                raise NetworkFailure("via_timeout") from exc
            except (SocksProxyError, SocksReplyError) as exc:
                if _is_auth_socks_error(exc):
                    raise NetworkFailure("via_auth_required") from exc
                raise NetworkFailure("via_handshake_failed") from exc
            except (SocksProxyConnectionError, ConnectionRefusedError, OSError) as exc:
                raise NetworkFailure("via_unreachable") from exc

        raise NetworkFailure("via_handshake_failed")

    async def _dial_http_proxy_endpoint(
        self,
        p_host: str,
        p_port: int,
        *,
        use_tls: bool,
        effective_via: str,
        parsed_via: _ParsedProxySpec | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if effective_via:
            reader, writer = await self._open_via_tunnel(effective_via, p_host, p_port, parsed_spec=parsed_via)
            if use_tls:
                try:
                    await asyncio.wait_for(
                        writer.start_tls(ssl.create_default_context(), server_hostname=p_host),
                        timeout=10.0,
                    )
                except BaseException:
                    writer.close()
                    raise
            _set_tcp_nodelay(writer)
            return reader, writer
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(p_host, p_port, ssl=(True if use_tls else None)),
            timeout=15.0,
        )
        _set_tcp_nodelay(writer)
        return reader, writer

    async def _open_host_direct(self, dest_host: str, dest_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if is_ssrf_blocked_host(dest_host):
            raise PermissionError(f"SSRF Guard blocked target host: {dest_host}")

        upstream_hint = f"https://{_format_authority(dest_host, dest_port)}"
        if self.direct_via_mode == "always":
            relay = await resolve_chain_via_url(
                mode="always",
                custom_url=self.direct_via_url,
                upstream_url=upstream_hint,
            )
            if relay:
                return await self._open_via_tunnel(relay, dest_host, dest_port)

        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(dest_host, dest_port, type=socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"Unable to resolve {dest_host}")
        has_fake_ip = False
        for info in infos:
            resolved_ip = info[4][0]
            if ipaddress.ip_address(resolved_ip) in FAKE_RANGE:
                has_fake_ip = True
            elif is_ssrf_blocked_ip(resolved_ip):
                raise PermissionError(f"SSRF Guard blocked resolved private IP {resolved_ip} for {dest_host}")

        if has_fake_ip:
            if self.direct_via_mode != "off":
                relay = await resolve_chain_via_url(
                    mode=self.direct_via_mode,
                    custom_url=self.direct_via_url,
                    upstream_url=upstream_hint,
                )
                if not relay:
                    relay = await resolve_chain_via_url(
                        mode="always",
                        custom_url=self.direct_via_url,
                        upstream_url=upstream_hint,
                    )
                if relay:
                    return await self._open_via_tunnel(relay, dest_host, dest_port)
            raise NetworkFailure("virtual_dns")

        target_ip = infos[0][4][0]
        reader, writer = await asyncio.wait_for(asyncio.open_connection(target_ip, dest_port), timeout=15.0)
        _set_tcp_nodelay(writer)
        return reader, writer

    async def _handle_direct_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        self._direct_writers.add(client_writer)
        self._direct_stats.active_connections += 1
        _set_tcp_nodelay(client_writer)
        try:
            raw_head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            if len(raw_head) > 65536:
                client_writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                await client_writer.drain()
                return

            lines = raw_head[:-4].decode("latin-1").split("\r\n")
            req_line = lines[0]
            parts = req_line.split(" ")
            if len(parts) < 3:
                client_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                await client_writer.drain()
                return

            method, target, version = parts[0].upper(), parts[1], parts[2]
            self._direct_stats.total_requests += 1

            if method == "CONNECT":
                if ":" in target and not target.endswith("]"):
                    host, port_s = target.rsplit(":", 1)
                    port = int(port_s)
                else:
                    host, port = target, 443
                host = host.strip("[]")
                if is_ssrf_blocked_host(host):
                    raise PermissionError(f"SSRF Guard blocked target host: {host}")
                if self.should_block_tracker(host):
                    self._direct_stats.blocked_tracker_requests += 1
                    client_writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\ntracker_blocked\r\n")
                    await client_writer.drain()
                    return
                self._direct_stats.direct_requests += 1
                up_reader, upstream_writer = await self._open_host_direct(host, port)
                self._direct_writers.add(upstream_writer)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await self._relay_direct_bidirectional(client_reader, client_writer, up_reader, upstream_writer)
            else:
                parsed_url = urllib.parse.urlsplit(target)
                if not parsed_url.scheme or not parsed_url.hostname:
                    client_writer.write(b"HTTP/1.1 400 Absolute URI Required\r\n\r\n")
                    await client_writer.drain()
                    return
                host = parsed_url.hostname
                port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
                if is_ssrf_blocked_host(host):
                    raise PermissionError(f"SSRF Guard blocked target host: {host}")
                if self.should_block_tracker(host):
                    self._direct_stats.blocked_tracker_requests += 1
                    client_writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\ntracker_blocked\r\n")
                    await client_writer.drain()
                    return
                self._direct_stats.direct_requests += 1
                rel_path = urllib.parse.urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))
                up_reader, upstream_writer = await self._open_host_direct(host, port)
                self._direct_writers.add(upstream_writer)
                filtered_headers = [f"{method} {rel_path} {version}"]
                has_upgrade = False
                for hline in lines[1:]:
                    low = hline.lower()
                    if low.startswith("proxy-connection:") or low.startswith("proxy-authorization:"):
                        continue
                    if low.startswith("connection:"):
                        if "upgrade" in low:
                            has_upgrade = True
                            filtered_headers.append(hline)
                        continue
                    filtered_headers.append(hline)
                if not has_upgrade:
                    filtered_headers.append("Connection: close")
                rebuilt = ("\r\n".join(filtered_headers) + "\r\n\r\n").encode("latin-1")
                upstream_writer.write(rebuilt)
                self._direct_stats.bytes_up += len(rebuilt)
                self._direct_stats.direct_bytes += len(rebuilt)
                await upstream_writer.drain()
                await self._relay_direct_bidirectional(client_reader, client_writer, up_reader, upstream_writer)
        except PermissionError as exc:
            self._direct_stats.last_error = error_code(exc)
            try:
                msg = f"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\n{error_code(exc)}\r\n".encode()
                client_writer.write(msg)
                await client_writer.drain()
            except Exception:
                pass
        except Exception as exc:
            self._direct_stats.last_error = error_code(exc)
            try:
                msg = f"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n\r\nProxy Error: {error_code(exc)}\r\n".encode()
                client_writer.write(msg)
                await client_writer.drain()
            except Exception:
                pass
        finally:
            self._direct_stats.active_connections = max(0, self._direct_stats.active_connections - 1)
            self._direct_writers.discard(client_writer)
            if upstream_writer is not None:
                self._direct_writers.discard(upstream_writer)
                try:
                    upstream_writer.close()
                    await asyncio.wait_for(upstream_writer.wait_closed(), timeout=0.5)
                except Exception:
                    pass
            try:
                client_writer.close()
                await asyncio.wait_for(client_writer.wait_closed(), timeout=0.5)
            except Exception:
                pass

    async def _relay_direct_bidirectional(
        self,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        u_reader: asyncio.StreamReader,
        u_writer: asyncio.StreamWriter,
    ) -> None:
        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, direction: str) -> None:
            try:
                while True:
                    if dst.is_closing():
                        break
                    chunk = await asyncio.wait_for(src.read(_RELAY_CHUNK_BYTES), timeout=300.0)
                    if not chunk:
                        break
                    if dst.is_closing():
                        break
                    dst.write(chunk)
                    n = len(chunk)
                    if direction == "up":
                        self._direct_stats.bytes_up += n
                    else:
                        self._direct_stats.bytes_down += n
                    self._direct_stats.direct_bytes += n
                    transport = getattr(dst, "transport", None)
                    if dst.is_closing() or transport is None or transport.get_write_buffer_size() > _RELAY_DRAIN_HIGH_WATER:
                        await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    transport = getattr(dst, "transport", None)
                    if not dst.is_closing() and transport is not None and transport.get_write_buffer_size() > 0:
                        await asyncio.wait_for(dst.drain(), timeout=5.0)
                except Exception:
                    pass
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        await asyncio.gather(
            pipe(c_reader, u_writer, "up"),
            pipe(u_reader, c_writer, "down"),
            return_exceptions=True,
        )

    async def _open_upstream(self, slot: ProxySlot, dest_host: str, dest_port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if slot.mode == "disabled":
            raise PermissionError("Proxy slot is disabled")
        if slot.quota_limit_bytes > 0 and (slot.bytes_up + slot.bytes_down) >= slot.quota_limit_bytes:
            raise PermissionError("Proxy slot bandwidth quota exceeded")
        if is_ssrf_blocked_host(dest_host):
            raise PermissionError(f"SSRF Guard blocked target host: {dest_host}")

        if slot.mode == "direct_egress":
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(dest_host, dest_port, type=socket.SOCK_STREAM)
            if not infos:
                raise OSError(f"Unable to resolve {dest_host}")
            for info in infos:
                resolved_ip = info[4][0]
                if ipaddress.ip_address(resolved_ip) in FAKE_RANGE:
                    raise NetworkFailure("virtual_dns")
                if is_ssrf_blocked_ip(resolved_ip):
                    raise PermissionError(f"SSRF Guard blocked resolved private IP {resolved_ip} for {dest_host}")
            target_ip = infos[0][4][0]
            reader, writer = await asyncio.wait_for(asyncio.open_connection(target_ip, dest_port), timeout=15.0)
            _set_tcp_nodelay(writer)
            return reader, writer

        upstream = slot.upstream_url
        if not upstream:
            raise ValueError("Missing upstream_url on proxy slot")

        up_spec = (
            slot._parsed_upstream
            if (slot._parsed_upstream is not None and slot._parsed_upstream.raw_url == upstream)
            else _parse_proxy_spec(upstream)
        )
        if up_spec is None:
            raise ValueError(f"Unsupported upstream proxy URL: {upstream}")

        effective_via = "" if should_skip_via_proxy(upstream, slot.via_proxy_url) else slot.via_proxy_url
        via_spec = (
            slot._parsed_via
            if (effective_via and slot._parsed_via is not None and slot._parsed_via.raw_url == effective_via)
            else None
        )
        scheme = up_spec.scheme

        if up_spec.is_socks and up_spec.proxy_type is not None:
            rdns = up_spec.rdns
            ptype = up_spec.proxy_type
            p_host = up_spec.host
            p_port = up_spec.port
            user = up_spec.username
            pwd = up_spec.password

            if effective_via:
                reader, writer = await self._open_via_tunnel(effective_via, p_host, p_port, parsed_spec=via_spec)
                # Force remote DNS on Hop-2 when chaining so container Fake-IP DNS never leaks into Hop-2.
                chained_rdns = True if scheme != "socks4" else rdns
                connector = create_connector(
                    proxy_type=ptype,
                    username=user,
                    password=pwd,
                    rdns=chained_rdns,
                    resolver=SocksResolver(loop=asyncio.get_running_loop()),
                )
                stream = _StreamReaderWriterAdapter(reader, writer)
                try:
                    await asyncio.wait_for(
                        connector.connect(stream=stream, host=dest_host, port=dest_port),
                        timeout=15.0,
                    )
                    _set_tcp_nodelay(writer)
                    return reader, writer
                except SocksReplyError as exc:
                    writer.close()
                    if _is_auth_socks_error(exc):
                        raise NetworkFailure("auth_required") from exc
                    raise NetworkFailure("handshake_rejected") from exc
                except SocksIncompleteReadError as exc:
                    writer.close()
                    raise NetworkFailure("handshake_closed") from exc
                except TimeoutError as exc:
                    writer.close()
                    raise NetworkFailure("timeout") from exc
                except BaseException:
                    writer.close()
                    raise

            proxy = Proxy(
                proxy_type=ptype,
                host=p_host,
                port=p_port,
                username=user,
                password=pwd,
                rdns=rdns,
            )
            sock = await proxy.connect(dest_host=dest_host, dest_port=dest_port, timeout=15.0)
            reader, writer = await asyncio.open_connection(sock=sock)
            _set_tcp_nodelay(writer)
            return reader, writer

        if scheme in ("http", "https"):
            reader, writer = await self._dial_http_proxy_endpoint(
                up_spec.host,
                up_spec.port,
                use_tls=up_spec.use_tls,
                effective_via=effective_via,
                parsed_via=via_spec,
            )
            authority = _format_authority(dest_host, dest_port)
            connect_lines = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
            ]
            if up_spec.basic_auth_header:
                connect_lines.append(up_spec.basic_auth_header)
            connect_req = "\r\n".join(connect_lines) + "\r\n\r\n"
            try:
                writer.write(connect_req.encode("latin-1"))
                await writer.drain()
                resp_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=9.0)
                status = resp_head.split(b"\r\n", 1)[0].split()
                if len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
                    if len(status) >= 2 and status[1] == b"407":
                        raise NetworkFailure("auth_required")
                    raise NetworkFailure("handshake_rejected")
                return reader, writer
            except BaseException:
                writer.close()
                raise

        raise ValueError(f"Unsupported upstream proxy scheme: {scheme}")

    async def _handle_client(
        self,
        slot_id: int,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        slot = self.slots[slot_id]
        slot_gen = slot.generation
        upstream_writer: asyncio.StreamWriter | None = None
        slot_writers = self._slot_writers[slot_id]
        slot_writers.add(client_writer)
        slot.active_connections += 1
        slot.last_activity_at = time.time()
        slot.activity_seq += 1
        _set_tcp_nodelay(client_writer)
        try:
            raw_head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            if len(raw_head) > 65536:
                client_writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                await client_writer.drain()
                return

            lines = raw_head[:-4].decode("latin-1").split("\r\n")
            req_line = lines[0]
            parts = req_line.split(" ")
            if len(parts) < 3:
                client_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                await client_writer.drain()
                return

            method, target, version = parts[0].upper(), parts[1], parts[2]
            slot.total_requests += 1

            if method == "CONNECT":
                if ":" in target and not target.endswith("]"):
                    host, port_s = target.rsplit(":", 1)
                    port = int(port_s)
                else:
                    host, port = target, 443
                host = host.strip("[]")
                if slot.mode == "disabled":
                    raise PermissionError("Proxy slot is disabled")
                if is_ssrf_blocked_host(host):
                    raise PermissionError(f"SSRF Guard blocked target host: {host}")
                if self.should_block_tracker(host):
                    slot.blocked_tracker_requests += 1
                    self._direct_stats.blocked_tracker_requests += 1
                    client_writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\ntracker_blocked\r\n")
                    await client_writer.drain()
                    return
                t_conn = time.perf_counter()
                bypassed = False
                if slot.mode == "custom_proxy" and self.should_bypass_to_direct(host):
                    if slot.quota_limit_bytes > 0 and (slot.bytes_up + slot.bytes_down) >= slot.quota_limit_bytes:
                        raise PermissionError("Proxy slot bandwidth quota exceeded")
                    try:
                        up_reader, upstream_writer = await self._open_host_direct(host, port)
                        bypassed = True
                    except PermissionError:
                        raise
                    except (NetworkFailure, OSError, TimeoutError):
                        up_reader, upstream_writer = await self._open_upstream(slot, host, port)
                else:
                    up_reader, upstream_writer = await self._open_upstream(slot, host, port)
                slot.record_connect_timing((time.perf_counter() - t_conn) * 1000.0)
                if slot.mode == "disabled" or slot.generation != slot_gen:
                    return
                if bypassed:
                    slot.bypass_requests += 1
                    self._direct_stats.bypass_requests += 1
                    self._direct_stats.total_requests += 1
                slot_writers.add(upstream_writer)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await self._relay_bidirectional(
                    slot,
                    slot_gen,
                    client_reader,
                    client_writer,
                    up_reader,
                    upstream_writer,
                    count_as_bypass=bypassed,
                )
            else:
                parsed_url = urllib.parse.urlsplit(target)
                if not parsed_url.scheme or not parsed_url.hostname:
                    client_writer.write(b"HTTP/1.1 400 Absolute URI Required\r\n\r\n")
                    await client_writer.drain()
                    return
                host = parsed_url.hostname
                port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
                if slot.mode == "disabled":
                    raise PermissionError("Proxy slot is disabled")
                if is_ssrf_blocked_host(host):
                    raise PermissionError(f"SSRF Guard blocked target host: {host}")
                if self.should_block_tracker(host):
                    slot.blocked_tracker_requests += 1
                    self._direct_stats.blocked_tracker_requests += 1
                    client_writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\ntracker_blocked\r\n")
                    await client_writer.drain()
                    return

                bypassed = False
                bypass_reader: asyncio.StreamReader | None = None
                if slot.mode == "custom_proxy" and self.should_bypass_to_direct(host):
                    if slot.quota_limit_bytes > 0 and (slot.bytes_up + slot.bytes_down) >= slot.quota_limit_bytes:
                        raise PermissionError("Proxy slot bandwidth quota exceeded")
                    t_conn = time.perf_counter()
                    try:
                        bypass_reader, upstream_writer = await self._open_host_direct(host, port)
                        bypassed = True
                        slot.record_connect_timing((time.perf_counter() - t_conn) * 1000.0)
                    except PermissionError:
                        raise
                    except (NetworkFailure, OSError, TimeoutError):
                        bypass_reader = None
                        upstream_writer = None

                if bypassed and bypass_reader is not None and upstream_writer is not None:
                    if slot.mode == "disabled" or slot.generation != slot_gen:
                        return
                    slot.bypass_requests += 1
                    self._direct_stats.bypass_requests += 1
                    self._direct_stats.total_requests += 1
                    slot_writers.add(upstream_writer)
                    rel_path = urllib.parse.urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))
                    filtered_headers = [f"{method} {rel_path} {version}"]
                    has_upgrade = False
                    for hline in lines[1:]:
                        low = hline.lower()
                        if low.startswith("proxy-connection:") or low.startswith("proxy-authorization:"):
                            continue
                        if low.startswith("connection:"):
                            if "upgrade" in low:
                                has_upgrade = True
                                filtered_headers.append(hline)
                            continue
                        filtered_headers.append(hline)
                    if not has_upgrade:
                        filtered_headers.append("Connection: close")
                    rebuilt = ("\r\n".join(filtered_headers) + "\r\n\r\n").encode("latin-1")
                    upstream_writer.write(rebuilt)
                    slot.bytes_saved_direct += len(rebuilt)
                    self._direct_stats.bypass_bytes_saved += len(rebuilt)
                    await upstream_writer.drain()
                    await self._relay_bidirectional(
                        slot,
                        slot_gen,
                        client_reader,
                        client_writer,
                        bypass_reader,
                        upstream_writer,
                        count_as_bypass=True,
                    )
                else:
                    up_spec = (
                        slot._parsed_upstream
                        if (slot._parsed_upstream is not None and slot._parsed_upstream.raw_url == slot.upstream_url)
                        else (_parse_proxy_spec(slot.upstream_url) if slot.upstream_url else None)
                    )

                    # Standard HTTP/HTTPS upstream proxy: forward absolute-URI HTTP request directly
                    if slot.mode not in ("disabled", "direct_egress") and up_spec and up_spec.scheme in ("http", "https"):
                        effective_via = (
                            "" if should_skip_via_proxy(slot.upstream_url, slot.via_proxy_url) else slot.via_proxy_url
                        )
                        via_spec = (
                            slot._parsed_via
                            if (effective_via and slot._parsed_via is not None and slot._parsed_via.raw_url == effective_via)
                            else None
                        )
                        t_conn = time.perf_counter()
                        up_reader, upstream_writer = await self._dial_http_proxy_endpoint(
                            up_spec.host,
                            up_spec.port,
                            use_tls=up_spec.use_tls,
                            effective_via=effective_via,
                            parsed_via=via_spec,
                        )
                        slot.record_connect_timing((time.perf_counter() - t_conn) * 1000.0)
                        if slot.mode == "disabled" or slot.generation != slot_gen:
                            return
                        slot_writers.add(upstream_writer)
                        forwarded_headers = [f"{method} {target} {version}"]
                        for hline in lines[1:]:
                            low = hline.lower()
                            if low.startswith("proxy-connection:") or low.startswith("proxy-authorization:"):
                                continue
                            forwarded_headers.append(hline)
                        if up_spec.basic_auth_header:
                            forwarded_headers.append(up_spec.basic_auth_header)
                        forwarded_headers.append("Connection: close")
                        rebuilt = ("\r\n".join(forwarded_headers) + "\r\n\r\n").encode("latin-1")
                        upstream_writer.write(rebuilt)
                        slot.bytes_up += len(rebuilt)
                        await upstream_writer.drain()
                        await self._relay_bidirectional(slot, slot_gen, client_reader, client_writer, up_reader, upstream_writer)
                    else:
                        rel_path = urllib.parse.urlunsplit(("", "", parsed_url.path or "/", parsed_url.query, ""))
                        t_conn = time.perf_counter()
                        up_reader, upstream_writer = await self._open_upstream(slot, host, port)
                        slot.record_connect_timing((time.perf_counter() - t_conn) * 1000.0)
                        if slot.mode == "disabled" or slot.generation != slot_gen:
                            return
                        slot_writers.add(upstream_writer)
                        filtered_headers = [f"{method} {rel_path} {version}"]
                        for hline in lines[1:]:
                            low = hline.lower()
                            if low.startswith("proxy-connection:") or low.startswith("proxy-authorization:"):
                                continue
                            filtered_headers.append(hline)
                        rebuilt = ("\r\n".join(filtered_headers) + "\r\n\r\n").encode("latin-1")
                        upstream_writer.write(rebuilt)
                        slot.bytes_up += len(rebuilt)
                        await upstream_writer.drain()
                        await self._relay_bidirectional(slot, slot_gen, client_reader, client_writer, up_reader, upstream_writer)

        except PermissionError as exc:
            if slot.generation == slot_gen:
                slot.record_error(error_code(exc))
            try:
                msg = f"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n\r\n{error_code(exc)}\r\n".encode()
                client_writer.write(msg)
                await client_writer.drain()
            except Exception:
                pass
        except Exception as exc:
            if slot.generation == slot_gen:
                slot.record_error(error_code(exc))
            try:
                msg = f"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\n\r\nProxy Error: {error_code(exc)}\r\n".encode()
                client_writer.write(msg)
                await client_writer.drain()
            except Exception:
                pass
        finally:
            slot.active_connections = max(0, slot.active_connections - 1)
            slot.last_activity_at = time.time()
            slot.activity_seq += 1
            slot_writers.discard(client_writer)
            if upstream_writer is not None:
                slot_writers.discard(upstream_writer)
                try:
                    upstream_writer.close()
                    await asyncio.wait_for(upstream_writer.wait_closed(), timeout=0.5)
                except Exception:
                    pass
            try:
                client_writer.close()
                await asyncio.wait_for(client_writer.wait_closed(), timeout=0.5)
            except Exception:
                pass

    async def _relay_bidirectional(
        self,
        slot: ProxySlot,
        slot_gen: int,
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        u_reader: asyncio.StreamReader,
        u_writer: asyncio.StreamWriter,
        *,
        count_as_bypass: bool = False,
    ) -> None:
        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, direction: str) -> None:
            try:
                while True:
                    if slot.mode == "disabled" or slot.generation != slot_gen or dst.is_closing():
                        break
                    chunk = await asyncio.wait_for(src.read(_RELAY_CHUNK_BYTES), timeout=300.0)
                    if not chunk:
                        break
                    if slot.mode == "disabled" or slot.generation != slot_gen or dst.is_closing():
                        break
                    if (
                        not count_as_bypass
                        and slot.quota_limit_bytes > 0
                        and (slot.bytes_up + slot.bytes_down) >= slot.quota_limit_bytes
                    ):
                        break
                    dst.write(chunk)
                    n = len(chunk)
                    if count_as_bypass:
                        slot.bytes_saved_direct += n
                        self._direct_stats.bypass_bytes_saved += n
                    elif direction == "up":
                        slot.bytes_up += n
                    else:
                        slot.bytes_down += n
                    transport = getattr(dst, "transport", None)
                    if dst.is_closing() or transport is None or transport.get_write_buffer_size() > _RELAY_DRAIN_HIGH_WATER:
                        await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    transport = getattr(dst, "transport", None)
                    if not dst.is_closing() and transport is not None and transport.get_write_buffer_size() > 0:
                        await asyncio.wait_for(dst.drain(), timeout=5.0)
                except Exception:
                    pass
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        await asyncio.gather(
            pipe(c_reader, u_writer, "up"),
            pipe(u_reader, c_writer, "down"),
            return_exceptions=True,
        )

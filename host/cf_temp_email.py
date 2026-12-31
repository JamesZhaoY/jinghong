"""Async client for self-hosted ``dreamhunter2333/cloudflare_temp_email`` Workers.

Implements strict SSRF protection (``https://`` public domains only, no redirects,
DNS-pinned global IP verification when direct), dual-layer header authentication
(``x-admin-auth`` + optional ``x-custom-auth`` for admin mode, ``Authorization:
Bearer <jwt>`` + optional ``x-custom-auth`` for standalone JWT mode), and strict
error sanitization so credentials or untrusted upstream bodies are never reflected.

Uses only the Python standard library and ``httpx`` (zero new dependencies).
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

import httpcore
import httpx

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient


class _NoOpCookieJar(http.cookiejar.CookieJar):
    def extract_cookies(self, response: Any, request: Any) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: Any) -> None:  # type: ignore[override]
        return None

DEFAULT_TIMEOUT_SEC = 15.0
ALLOWED_CF_HTTPS_PORTS: frozenset[int] = frozenset({443, 2053, 2083, 2087, 2096, 8443})
MAX_RAW_EMAIL_CHARS = 512_000
MAX_MAIL_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_META_RESPONSE_BYTES = 512 * 1024
MAX_ERROR_RESPONSE_BYTES = 64 * 1024
DEFAULT_LOCAL_PART_LEN = 10
LOCAL_PART_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

_INTERNAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "sandbox",
        "proxy-gateway",
        "workbench",
        "caddy",
        "redis",
        "postgres",
        "host.docker.internal",
    }
)
_INTERNAL_SUFFIXES = (".local", ".internal", ".localhost")
_VALID_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_VALID_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")

# Known cloudflare_temp_email API/UI suffixes users might accidentally paste into base_url.
_STRIP_PATH_SUFFIXES: tuple[str, ...] = (
    "/open_api/settings",
    "/admin/new_address",
    "/admin/address",
    "/admin/mails",
    "/api/new_address",
    "/api/mails",
    "/health_check",
    "/admin",
)

DNSResolver = Callable[[str, int], Awaitable[list[str]]]


class CfTempEmailError(RuntimeError):
    """Sanitized error raised when communicating with cloudflare_temp_email."""

    def __init__(self, message: str, *, code: str = "", status_code: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


_TUN_FAKE_IP_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("198.18.0.0/15"),       # RFC 2544 / Clash, Mihomo, Surge, Sing-box IPv4 TUN Fake-IP
    ipaddress.ip_network("fc00::/18"),           # Clash/Mihomo IPv6 Fake-IP (strictly inside unassigned fc00::/8, never fd00::/8 LAN ULA)
    ipaddress.ip_network("fdfe:dcba:9876::/48"), # Surge, Shadowrocket IPv6 TUN Fake-IP
)


def _is_tun_fake_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_tun_fake_ip(ip.ipv4_mapped)
    return any(ip in net for net in _TUN_FAKE_IP_NETWORKS)


def _is_non_global_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_non_global_ip(ip.ipv4_mapped)
    return False


def normalize_domain_name(raw: str) -> str:
    """Validate and normalize a mail domain (e.g. ``example.com``)."""
    dom = (raw or "").strip().lower().rstrip(".")
    if not dom or len(dom) > 253 or "." not in dom:
        return ""
    labels = dom.split(".")
    if any(not _VALID_LABEL_RE.fullmatch(label) for label in labels):
        return ""
    if not _VALID_TLD_RE.fullmatch(labels[-1]):
        return ""
    return dom


def normalize_cf_email_base_url(raw: str) -> str:
    """Validate and normalize a public ``https://`` cloudflare_temp_email Worker base URL."""
    url = (raw or "").strip()
    if not url:
        raise CfTempEmailError("域名邮箱服务地址不能为空", code="INVALID_URL")
    if _CONTROL_OR_SPACE_RE.search(url):
        raise CfTempEmailError("域名邮箱服务地址不能包含空白或控制字符", code="INVALID_URL")
    if "#" in url or "?" in url:
        raise CfTempEmailError("域名邮箱服务地址不能包含查询参数或锚点", code="INVALID_URL")

    try:
        parsed = urlsplit(url)
    except ValueError:
        raise CfTempEmailError("域名邮箱服务地址格式无效", code="INVALID_URL") from None

    if parsed.scheme.lower() != "https":
        raise CfTempEmailError("域名邮箱服务地址必须使用 https:// 协议", code="INVALID_SCHEME")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise CfTempEmailError("域名邮箱服务地址不能包含用户名或密码", code="INVALID_URL")
    if parsed.query or parsed.fragment:
        raise CfTempEmailError("域名邮箱服务地址不能包含查询参数或锚点", code="INVALID_URL")

    try:
        port = parsed.port
    except ValueError:
        raise CfTempEmailError("域名邮箱服务地址端口无效", code="INVALID_URL") from None
    if port is not None and port not in ALLOWED_CF_HTTPS_PORTS:
        raise CfTempEmailError("域名邮箱服务地址仅允许使用标准 HTTPS 端口（443/8443 等）", code="INVALID_PORT")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host:
        raise CfTempEmailError("域名邮箱服务地址缺少有效主机名", code="INVALID_HOST")
    if host in _INTERNAL_HOSTNAMES or host.endswith(_INTERNAL_SUFFIXES):
        raise CfTempEmailError("域名邮箱服务地址禁止指向本机或内网服务", code="SSRF_BLOCKED")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise CfTempEmailError("域名邮箱服务地址必须使用公网 HTTPS 域名", code="SSRF_BLOCKED") from None
        labels = host.split(".")
        if any(not _VALID_LABEL_RE.fullmatch(label) for label in labels) or not _VALID_TLD_RE.fullmatch(labels[-1]):
            raise CfTempEmailError("域名邮箱服务主机名格式无效", code="INVALID_HOST") from None
        host_for_netloc = host
    else:
        if _is_non_global_ip(ip):
            raise CfTempEmailError("域名邮箱服务地址禁止指向私有、回环或非公网 IP", code="SSRF_BLOCKED")
        host_for_netloc = f"[{host}]" if ":" in host else host

    clean_path = (parsed.path or "").rstrip("/")
    low_path = clean_path.lower()
    for suffix in _STRIP_PATH_SUFFIXES:
        if low_path.endswith(suffix):
            clean_path = clean_path[: -len(suffix)].rstrip("/")
            break

    netloc = f"{host_for_netloc}:{port}" if (port is not None and port != 443) else host_for_netloc
    return urlunsplit(("https", netloc, clean_path, "", "")).rstrip("/")


def extract_base_url_host(base_url: str) -> str:
    """Return a concise display hostname from a normalized base URL."""
    try:
        parsed = urlsplit(base_url)
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return base_url
        port = parsed.port
        return f"{host}:{port}" if (port and port != 443) else host
    except ValueError:
        return base_url


def generate_local_part(
    *,
    prefix: str = "",
    length: int = DEFAULT_LOCAL_PART_LEN,
    min_len: int = 1,
    max_len: int = 30,
) -> str:
    """Generate a non-empty ``[a-z0-9]`` local part compatible with ``/admin/new_address``."""
    clean_prefix = _NON_ALNUM_RE.sub("", (prefix or "").strip().lower())
    lo = max(1, min(int(min_len or 1), 30))
    hi = max(lo, min(int(max_len or 30), 30))
    target = max(lo, min(int(length or DEFAULT_LOCAL_PART_LEN), hi))
    if len(clean_prefix) >= hi:
        # Leave at least 4 random chars when possible to avoid constant collisions.
        keep = max(0, hi - 4)
        clean_prefix = clean_prefix[:keep]
    rand_len = max(4 if (hi - len(clean_prefix)) >= 4 else max(1, hi - len(clean_prefix)), target - len(clean_prefix))
    rand_len = min(rand_len, max(1, hi - len(clean_prefix)))
    rand_part = "".join(secrets.choice(LOCAL_PART_ALPHABET) for _ in range(rand_len))
    return f"{clean_prefix}{rand_part}"[:hi]


def parse_cf_timestamp(raw: Any) -> tuple[float, str]:
    """Parse D1 ``created_at`` (UTC ``YYYY-MM-DD HH:MM:SS`` or ISO-8601) into ``(epoch, iso_z)``."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if not math.isfinite(ts):
            return 0.0, ""
        if ts > 1e12:
            ts /= 1000.0
        if 0 < ts < 4_102_444_800:
            try:
                iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                return ts, iso
            except (OverflowError, OSError, ValueError):
                return 0.0, ""
        return 0.0, ""
    text = str(raw or "").strip()
    if not text:
        return 0.0, ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return dt_utc.timestamp(), dt_utc.isoformat().replace("+00:00", "Z")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            dt_utc = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt_utc.timestamp(), dt_utc.isoformat().replace("+00:00", "Z")
        except ValueError:
            continue
    return 0.0, text


def _has_env_https_proxy() -> bool:
    for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        if (os.environ.get(key) or "").strip():
            return True
    return False


async def resolve_public_ips(
    host: str,
    port: int,
    *,
    dns_resolver: DNSResolver | None = None,
) -> list[str]:
    """Resolve ``host`` and ensure every returned IP is globally routable."""
    clean_host = (host or "").strip().lower().rstrip(".")
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    if not clean_host or "%" in clean_host:
        raise CfTempEmailError("域名邮箱服务地址缺少有效主机名", code="INVALID_HOST")
    if clean_host in _INTERNAL_HOSTNAMES or clean_host.endswith(_INTERNAL_SUFFIXES):
        raise CfTempEmailError("域名邮箱服务地址禁止指向本机或内网服务", code="SSRF_BLOCKED")

    try:
        literal_ip = ipaddress.ip_address(clean_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_non_global_ip(literal_ip):
            raise CfTempEmailError("域名邮箱服务地址禁止指向私有、回环或非公网 IP", code="SSRF_BLOCKED")
        return [str(literal_ip)]

    if dns_resolver is not None:
        try:
            raw_ips = list(await dns_resolver(clean_host, port))
        except CfTempEmailError:
            raise
        except Exception:
            raise CfTempEmailError("域名邮箱主机名解析失败", code="DNS_FAILED") from None
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise CfTempEmailError("域名邮箱主机名解析失败", code="DNS_FAILED") from None
        raw_ips = [str(info[4][0]) for info in infos if info and len(info) >= 5 and info[4]]

    if not raw_ips:
        raise CfTempEmailError("域名邮箱主机名未解析到有效公网地址", code="DNS_FAILED")

    validated: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        cand = str(raw_ip or "").strip()
        if "%" in cand:
            raise CfTempEmailError("域名邮箱地址解析到非公网 IP，已拒绝连接", code="SSRF_BLOCKED")
        try:
            ip_obj = ipaddress.ip_address(cand)
        except ValueError:
            raise CfTempEmailError("域名邮箱主机名解析结果无效", code="DNS_FAILED") from None
        if _is_non_global_ip(ip_obj) and not _is_tun_fake_ip(ip_obj):
            raise CfTempEmailError("域名邮箱地址解析到非公网 IP，已拒绝连接", code="SSRF_BLOCKED")
        canonical = str(ip_obj)
        if canonical not in seen:
            seen.add(canonical)
            validated.append(canonical)
    return validated


class _PublicIPPinningBackend(httpcore.AnyIOBackend):
    """AnyIO backend that verifies DNS resolves only to global IPs and pins the socket target."""

    def __init__(self, dns_resolver: DNSResolver | None = None) -> None:
        super().__init__()
        self._dns_resolver = dns_resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        if port not in ALLOWED_CF_HTTPS_PORTS:
            raise CfTempEmailError("域名邮箱服务仅允许连接标准 HTTPS 端口", code="INVALID_PORT")
        ips = await resolve_public_ips(host, port, dns_resolver=self._dns_resolver)
        last_exc: Exception | None = None
        for pinned_ip in ips:
            try:
                return await super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise CfTempEmailError("无法连接域名邮箱服务，请检查网络连通性", code="CONNECT_FAILED")


def _build_safe_transport(*, dns_resolver: DNSResolver | None = None) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    if isinstance(pool, httpcore.AsyncConnectionPool):
        pool._network_backend = _PublicIPPinningBackend(dns_resolver=dns_resolver)
    return transport


def _extract_error_code(raw_body: bytes) -> tuple[str, str]:
    """Return ``(json_code, safe_lower_text)`` without ever exposing raw text to callers."""
    code = ""
    text = raw_body.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            raw_code = data.get("code")
            if isinstance(raw_code, str):
                code = raw_code.strip()
            msg = data.get("message") or data.get("error") or ""
            return code, str(msg).lower()
    except ValueError:
        pass
    return code, text[:300].lower()


def _raise_for_upstream_error(status: int, raw_body: bytes, *, context: str) -> None:
    err_code, low_msg = _extract_error_code(raw_body)

    if 300 <= status < 400:
        raise CfTempEmailError(
            "域名邮箱服务返回了重定向响应，已拒绝跟随，请填入最终 Worker HTTPS 地址",
            code="REDIRECT_BLOCKED",
            status_code=status,
        )
    if status == 401:
        if err_code == "AUTH_SITE_PASSWORD_INVALID":
            raise CfTempEmailError("站点访问密码（x-custom-auth）无效或未填写", code="SITE_AUTH_INVALID", status_code=401)
        if err_code == "AUTH_ADMIN_CREDENTIAL_INVALID" or context == "admin":
            raise CfTempEmailError("管理员密码（x-admin-auth）无效或未填写", code="ADMIN_AUTH_INVALID", status_code=401)
        if context == "jwt":
            raise CfTempEmailError("邮箱 JWT 凭证无效、已过期或地址已被删除", code="JWT_INVALID", status_code=401)
        raise CfTempEmailError("域名邮箱鉴权失败（HTTP 401）", code="UNAUTHORIZED", status_code=401)
    if status == 403:
        if "whitelist" in low_msg or "ip" in low_msg:
            raise CfTempEmailError("当前出口 IP 未在服务端 ADMIN_API_IP_WHITELIST 白名单中（HTTP 403）", code="IP_FORBIDDEN", status_code=403)
        if "expiry" in low_msg or "expire" in low_msg:
            raise CfTempEmailError("服务端未启用地址过期时间配置（HTTP 403）", code="EXPIRY_DISABLED", status_code=403)
        raise CfTempEmailError("域名邮箱服务端拒绝访问（HTTP 403），请检查服务端权限或白名单配置", code="FORBIDDEN", status_code=403)
    if status == 404:
        raise CfTempEmailError("域名邮箱接口不存在（HTTP 404），请确认地址指向 cloudflare_temp_email Worker", code="NOT_FOUND", status_code=404)
    if status == 429:
        raise CfTempEmailError("域名邮箱服务端触发频率限制（HTTP 429），请稍后重试", code="RATE_LIMITED", status_code=429)
    if status == 400:
        if "already exists" in low_msg or "unique" in low_msg or "已存在" in low_msg:
            raise CfTempEmailError("该邮箱地址已存在", code="ADDRESS_EXISTS", status_code=400)
        if "subdomain" in low_msg or "子域名" in low_msg:
            raise CfTempEmailError(
                "当前域名未在 Cloudflare 服务端启用随机二级域名（RANDOM_SUBDOMAIN_DOMAINS），请关闭「随机二级域名」开关或先在服务端配置",
                code="RANDOM_SUBDOMAIN_NOT_ALLOWED",
                status_code=400,
            )
        if "invalid domain" in low_msg or "无效的域名" in low_msg or "域名列表未设置" in low_msg:
            raise CfTempEmailError("所选域名不在服务端允许的域名列表中", code="INVALID_DOMAIN", status_code=400)
        if "db" in low_msg or "jwt_secret" in low_msg:
            raise CfTempEmailError("远端 cloudflare_temp_email Worker 缺少 D1 或 JWT_SECRET 配置", code="REMOTE_MISCONFIGURED", status_code=400)
        raise CfTempEmailError("域名邮箱服务端参数校验失败（HTTP 400）", code="BAD_REQUEST", status_code=400)
    raise CfTempEmailError(f"域名邮箱服务请求失败（HTTP {status}）", code="UPSTREAM_ERROR", status_code=status)


def _normalize_domains_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        dom = normalize_domain_name(str(item or ""))
        if dom and dom not in seen:
            seen.add(dom)
            out.append(dom)
    return out


class CfTempEmailClient:
    """Async client for ``cloudflare_temp_email`` with persistent connection pooling and injectable transport/DNS."""

    def __init__(
        self,
        *,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: DNSResolver | None = None,
    ) -> None:
        self.timeout_sec = max(3.0, float(timeout_sec or DEFAULT_TIMEOUT_SEC))
        self._transport = transport
        self._dns_resolver = dns_resolver
        self._pooled_clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[bool, httpx.AsyncClient]
        ] = weakref.WeakKeyDictionary()
        self._pool_last_used: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[bool, float]
        ] = weakref.WeakKeyDictionary()
        self._pool_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()

    def _build_client(self, *, use_env_proxy: bool | None = None) -> httpx.AsyncClient:
        limits = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0)
        if self._transport is not None:
            return httpx.AsyncClient(
                transport=self._transport,
                timeout=self.timeout_sec,
                follow_redirects=False,
                cookies=_NoOpCookieJar(),
            )
        env_proxy = _has_env_https_proxy() if use_env_proxy is None else use_env_proxy
        if self._dns_resolver is not None or not env_proxy:
            return httpx.AsyncClient(
                transport=_build_safe_transport(dns_resolver=self._dns_resolver),
                timeout=self.timeout_sec,
                follow_redirects=False,
                trust_env=False,
                cookies=_NoOpCookieJar(),
            )
        # Explicit proxy env (e.g. HTTPS_PROXY for workers.dev): keep strict URL + no-redirect checks.
        return httpx.AsyncClient(
            timeout=self.timeout_sec,
            follow_redirects=False,
            trust_env=True,
            cookies=_NoOpCookieJar(),
            limits=limits,
        )

    @asynccontextmanager
    async def _acquire_client(self):
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with self._build_client() as ephemeral:
                yield ephemeral
            return
        loop = asyncio.get_running_loop()
        pool_lock = self._pool_locks.get(loop)
        if pool_lock is None:
            pool_lock = asyncio.Lock()
            self._pool_locks[loop] = pool_lock
        use_env_proxy = False if (self._transport is not None or self._dns_resolver is not None) else _has_env_https_proxy()
        async with pool_lock:
            loop_map = self._pooled_clients.get(loop)
            if loop_map is None:
                loop_map = {}
                self._pooled_clients[loop] = loop_map
            client = loop_map.get(use_env_proxy)
            if client is None or client.is_closed:
                client = self._build_client(use_env_proxy=use_env_proxy)
                loop_map[use_env_proxy] = client
            used_map = self._pool_last_used.get(loop)
            if used_map is None:
                used_map = {}
                self._pool_last_used[loop] = used_map
            used_map[use_env_proxy] = time.monotonic()
        try:
            yield client
        finally:
            used_map = self._pool_last_used.get(loop)
            if used_map is not None:
                used_map[use_env_proxy] = time.monotonic()

    @staticmethod
    def _pool_entry_id(client: Any) -> str:
        eid = getattr(client, "_jh_pool_entry_id", "")
        if not eid:
            eid = f"cf_temp_email:{uuid.uuid4().hex[:12]}"
            try:
                setattr(client, "_jh_pool_entry_id", eid)
            except Exception:
                eid = f"cf_temp_email:id{id(client)}"
        return eid

    def http_pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        """Inspect pooled Cloudflare temp-email HTTP clients."""
        now_mono = time.monotonic()
        threshold = max(30.0, float(idle_sec))
        total = 0
        open_count = 0
        idle_stale = 0
        closed_loop_leaks = 0
        reclaimable_entries: list[dict[str, Any]] = []
        for loop, loop_map in list(self._pooled_clients.items()):
            used_map = self._pool_last_used.get(loop) or {}
            loop_closed = loop.is_closed()
            for key, client in list(loop_map.items()):
                total += 1
                is_open = not client.is_closed
                if is_open:
                    open_count += 1
                last_used = float(used_map.get(key, now_mono))
                reason = ""
                if loop_closed and is_open:
                    closed_loop_leaks += 1
                    reason = "closed_loop_leak"
                elif is_open and (now_mono - last_used) >= threshold:
                    idle_stale += 1
                    reason = "idle_stale"
                if reason:
                    reclaimable_entries.append(
                        {
                            "entry_id": self._pool_entry_id(client),
                            "last_used": last_used,
                            "reason": reason,
                        }
                    )
        return {
            "pool": "cf_temp_email",
            "total": total,
            "open": open_count,
            "idle_stale": idle_stale,
            "closed_loop_leaks": closed_loop_leaks,
            "reclaimable_entries": reclaimable_entries,
        }

    async def reclaim_idle_clients(
        self,
        *,
        max_idle_sec: float = 600.0,
        target_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Close idle pooled Cloudflare temp-email HTTP clients."""
        now_mono = time.monotonic()
        threshold = max(30.0, float(max_idle_sec))
        target_map: dict[str, dict[str, Any]] | None = (
            {str(e["entry_id"]): e for e in target_entries if isinstance(e, dict) and e.get("entry_id")}
            if target_entries is not None
            else None
        )
        seen_targets: set[str] = set()
        skipped_state_changed: list[str] = []
        to_close: list[httpx.AsyncClient] = []
        pruned = 0
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for loop, loop_map in list(self._pooled_clients.items()):
            used_map = self._pool_last_used.get(loop) or {}
            if loop.is_closed():
                for key, client in list(loop_map.items()):
                    eid = self._pool_entry_id(client)
                    if target_map is not None:
                        if eid not in target_map:
                            continue
                        seen_targets.add(eid)
                    loop_map.pop(key, None)
                    used_map.pop(key, None)
                    if not client.is_closed:
                        to_close.append(client)
                    pruned += 1
                if not loop_map:
                    self._pooled_clients.pop(loop, None)
                    self._pool_last_used.pop(loop, None)
                    self._pool_locks.pop(loop, None)
                continue
            lock = self._pool_locks.get(loop)
            if running is loop and lock is not None:
                async with lock:
                    for key, client in list(loop_map.items()):
                        eid = self._pool_entry_id(client)
                        cur_last = float(used_map.get(key, 0.0))
                        if target_map is not None:
                            spec = target_map.get(eid)
                            if spec is None:
                                continue
                            seen_targets.add(eid)
                            if client.is_closed:
                                loop_map.pop(key, None)
                                used_map.pop(key, None)
                                pruned += 1
                                continue
                            exp_last = float(spec.get("last_used") or 0.0)
                            if (exp_last <= 0.0 or cur_last <= exp_last + 1e-6) and (now_mono - cur_last) >= threshold:
                                loop_map.pop(key, None)
                                used_map.pop(key, None)
                                to_close.append(client)
                            else:
                                skipped_state_changed.append(eid)
                            continue
                        if client.is_closed:
                            loop_map.pop(key, None)
                            used_map.pop(key, None)
                            pruned += 1
                        elif (now_mono - cur_last) >= threshold:
                            loop_map.pop(key, None)
                            used_map.pop(key, None)
                            to_close.append(client)
        if target_map is not None:
            for eid in target_map:
                if eid not in seen_targets:
                    skipped_state_changed.append(eid)
        closed = 0
        for client in to_close:
            try:
                if not client.is_closed:
                    await client.aclose()
                    closed += 1
            except Exception:
                pass
        return {
            "closed": closed,
            "pruned": pruned,
            "skipped_state_changed": skipped_state_changed,
        }

    async def aclose(self) -> None:
        clients: list[httpx.AsyncClient] = []
        for loop_map in list(self._pooled_clients.values()):
            clients.extend(loop_map.values())
        self._pooled_clients.clear()
        self._pool_last_used.clear()
        self._pool_locks.clear()
        for client in clients:
            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                pass

    @staticmethod
    def _validate_header_secret(value: str, *, label: str) -> str:
        clean = (value or "").strip()
        if not clean:
            return ""
        if not clean.isascii() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
            raise CfTempEmailError(
                f"{label}包含非法控制字符或非 ASCII 字符",
                code="INVALID_CREDENTIAL",
            )
        return clean

    @classmethod
    def _headers(
        cls,
        *,
        admin_password: str = "",
        site_password: str = "",
        jwt: str = "",
        json_body: bool = False,
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "jinghong-mail/1.0",
        }
        if json_body:
            hdrs["Content-Type"] = "application/json"
        clean_site = cls._validate_header_secret(site_password, label="站点访问密码")
        clean_admin = cls._validate_header_secret(admin_password, label="管理员密码")
        clean_jwt = cls._validate_header_secret(jwt, label="邮箱 JWT 凭证")
        if clean_site:
            hdrs["x-custom-auth"] = clean_site
        if clean_admin:
            hdrs["x-admin-auth"] = clean_admin
        if clean_jwt:
            hdrs["Authorization"] = f"Bearer {clean_jwt}"
        return hdrs

    async def _request_json(
        self,
        method: str,
        base_url: str,
        path: str,
        *,
        context: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        admin_password: str = "",
        site_password: str = "",
        jwt: str = "",
        max_response_bytes: int = MAX_META_RESPONSE_BYTES,
    ) -> Any:
        norm_base = normalize_cf_email_base_url(base_url)
        url = f"{norm_base}{path}"
        headers = self._headers(
            admin_password=admin_password,
            site_password=site_password,
            jwt=jwt,
            json_body=json_body is not None,
        )
        byte_cap = max(1024, int(max_response_bytes or MAX_META_RESPONSE_BYTES))
        try:
            async with self._acquire_client() as client:
                async with client.stream(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                ) as resp:
                    status = resp.status_code
                    is_ok = 200 <= status < 300
                    read_limit = byte_cap if is_ok else min(byte_cap, MAX_ERROR_RESPONSE_BYTES)
                    cl_hdr = resp.headers.get("content-length")
                    if is_ok and cl_hdr and cl_hdr.strip().isdigit() and int(cl_hdr.strip()) > read_limit:
                        raise CfTempEmailError(
                            "域名邮箱服务端响应体积超出安全上限",
                            code="RESPONSE_TOO_LARGE",
                            status_code=status,
                        )
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if is_ok:
                            if len(buf) + len(chunk) > read_limit:
                                raise CfTempEmailError(
                                    "域名邮箱服务端响应体积超出安全上限",
                                    code="RESPONSE_TOO_LARGE",
                                    status_code=status,
                                )
                            buf.extend(chunk)
                        else:
                            remaining = read_limit - len(buf)
                            if remaining > 0:
                                buf.extend(chunk[:remaining])
                            if len(buf) >= read_limit:
                                break
        except CfTempEmailError:
            raise
        except httpx.TimeoutException:
            raise CfTempEmailError("连接域名邮箱服务超时，请检查网络或 Worker 地址", code="TIMEOUT") from None
        except httpx.HTTPError as exc:
            raise CfTempEmailError(f"连接域名邮箱服务失败（{type(exc).__name__}）", code="NETWORK_ERROR") from None

        raw_bytes = bytes(buf)
        if not (200 <= status < 300):
            _raise_for_upstream_error(status, raw_bytes, context=context)

        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise CfTempEmailError(
                "域名邮箱服务返回了非 JSON 内容，请确认填写的是 Worker API 地址而非静态前端页",
                code="INVALID_RESPONSE",
            ) from None

    async def fetch_open_settings(self, base_url: str, *, site_password: str = "") -> dict[str, Any]:
        """Probe ``GET /open_api/settings`` to discover domains, auth mode, and server capabilities."""
        data = await self._request_json(
            "GET",
            base_url,
            "/open_api/settings",
            context="open",
            site_password=site_password,
        )
        if not isinstance(data, dict):
            raise CfTempEmailError("域名邮箱 /open_api/settings 返回格式无效", code="INVALID_RESPONSE")

        domains = _normalize_domains_list(data.get("domains"))
        default_domains = _normalize_domains_list(data.get("defaultDomains"))
        random_sub_domains = _normalize_domains_list(data.get("randomSubdomainDomains"))
        if not domains and default_domains:
            domains = list(default_domains)
        if not domains:
            raise CfTempEmailError(
                "远端服务未返回任何可用邮箱域名（DOMAINS 为空），请确认指向正确的 cloudflare_temp_email Worker",
                code="NO_DOMAINS",
            )

        def _safe_int(val: Any, default: int, lo: int, hi: int) -> int:
            try:
                if isinstance(val, bool):
                    return default
                n = int(val)
                return max(lo, min(n, hi))
            except (TypeError, ValueError):
                return default

        return {
            "domains": domains,
            "default_domains": default_domains or [domains[0]],
            "random_subdomain_domains": random_sub_domains,
            "prefix": str(data.get("prefix") or "").strip(),
            "min_address_len": _safe_int(data.get("minAddressLen"), 1, 1, 30),
            "max_address_len": _safe_int(data.get("maxAddressLen"), 30, 1, 30),
            "need_auth": bool(data.get("needAuth")),
            "disable_admin_password_check": bool(data.get("disableAdminPasswordCheck")),
            "enable_address_expiry": bool(data.get("enableAddressExpiry")),
            "enable_address_password": bool(data.get("enableAddressPassword")),
            "address_password_login_only": bool(data.get("addressPasswordLoginOnly")),
            "version": str(data.get("version") or "").strip()[:40],
            "title": str(data.get("title") or "").strip()[:80],
        }

    async def test_connection(
        self,
        base_url: str,
        *,
        admin_password: str = "",
        site_password: str = "",
    ) -> dict[str, Any]:
        """Validate URL, site password (``x-custom-auth``), and admin access (``x-admin-auth``)."""
        norm_base = normalize_cf_email_base_url(base_url)
        settings = await self.fetch_open_settings(norm_base, site_password=site_password)
        if settings["need_auth"]:
            raise CfTempEmailError(
                "该站点已启用访问密码保护，请填写正确的站点访问密码（x-custom-auth）",
                code="SITE_AUTH_INVALID",
                status_code=401,
            )

        admin_verified = False
        address_count: int | None = None
        if admin_password.strip() or settings["disable_admin_password_check"]:
            addr_res = await self._request_json(
                "GET",
                norm_base,
                "/admin/address",
                context="admin",
                params={"limit": "1", "offset": "0"},
                admin_password=admin_password,
                site_password=site_password,
            )
            if not isinstance(addr_res, dict) or not isinstance(addr_res.get("results"), list):
                raise CfTempEmailError("管理接口 /admin/address 返回格式无效", code="INVALID_RESPONSE")
            admin_verified = True
            raw_cnt = addr_res.get("count")
            if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
                address_count = raw_cnt
        else:
            raise CfTempEmailError(
                "服务端已启用管理员鉴权，请填写管理员密码（x-admin-auth）",
                code="ADMIN_AUTH_REQUIRED",
                status_code=401,
            )

        return {
            "ok": True,
            "base_url": norm_base,
            "version": settings["version"],
            "title": settings["title"],
            "domains": settings["domains"],
            "default_domains": settings["default_domains"],
            "random_subdomain_domains": settings["random_subdomain_domains"],
            "prefix": settings["prefix"],
            "min_address_len": settings["min_address_len"],
            "max_address_len": settings["max_address_len"],
            "enable_address_expiry": settings["enable_address_expiry"],
            "disable_admin_password_check": settings["disable_admin_password_check"],
            "admin_verified": admin_verified,
            "address_count": address_count,
        }

    async def create_address(
        self,
        base_url: str,
        *,
        admin_password: str = "",
        site_password: str = "",
        name: str = "",
        domain: str = "",
        enable_prefix: bool = True,
        enable_random_subdomain: bool = False,
        name_prefix: str = "",
        name_length: int = DEFAULT_LOCAL_PART_LEN,
        min_address_len: int = 1,
        max_address_len: int = 30,
        expires_at: str | int | None = None,
    ) -> dict[str, Any]:
        """Create a new address via ``POST /admin/new_address`` (auto-generates non-empty name & retries collisions)."""
        norm_base = normalize_cf_email_base_url(base_url)
        clean_domain = normalize_domain_name(domain) if domain else ""
        explicit_name = _NON_ALNUM_RE.sub("", (name or "").strip().lower())
        max_attempts = 1 if explicit_name else 3

        last_err: CfTempEmailError | None = None
        for _ in range(max_attempts):
            chosen_name = explicit_name or generate_local_part(
                prefix=name_prefix,
                length=name_length,
                min_len=min_address_len,
                max_len=max_address_len,
            )
            body: dict[str, Any] = {
                "name": chosen_name,
                "enablePrefix": bool(enable_prefix),
                "enableRandomSubdomain": bool(enable_random_subdomain),
            }
            if clean_domain:
                body["domain"] = clean_domain
            if expires_at is not None and expires_at != "":
                body["expiresAt"] = expires_at

            try:
                data = await self._request_json(
                    "POST",
                    norm_base,
                    "/admin/new_address",
                    context="admin",
                    json_body=body,
                    admin_password=admin_password,
                    site_password=site_password,
                )
            except CfTempEmailError as exc:
                last_err = exc
                if exc.code == "ADDRESS_EXISTS" and not explicit_name:
                    continue
                raise

            if not isinstance(data, dict):
                raise CfTempEmailError("创建邮箱返回格式无效", code="INVALID_RESPONSE")
            addr = str(data.get("address") or "").strip().lower()
            if not addr or "@" not in addr:
                raise CfTempEmailError("创建邮箱响应缺少有效的 address 字段", code="INVALID_RESPONSE")
            raw_id = data.get("address_id")
            address_id = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
            return {
                "address": addr,
                "address_id": address_id,
                "jwt": str(data.get("jwt") or "").strip(),
                "password": str(data.get("password") or "").strip() if data.get("password") else "",
            }

        assert last_err is not None
        raise last_err

    async def list_addresses(
        self,
        base_url: str,
        *,
        admin_password: str = "",
        site_password: str = "",
        limit: int = 100,
        offset: int = 0,
        query: str = "",
    ) -> dict[str, Any]:
        """List remote addresses via ``GET /admin/address`` with strict ``limit``/``offset`` bounds."""
        norm_base = normalize_cf_email_base_url(base_url)
        safe_limit = max(1, min(int(limit or 100), 100))
        safe_offset = max(0, int(offset or 0))
        params: dict[str, str] = {"limit": str(safe_limit), "offset": str(safe_offset)}
        if query.strip():
            params["query"] = query.strip()[:80]
        data = await self._request_json(
            "GET",
            norm_base,
            "/admin/address",
            context="admin",
            params=params,
            admin_password=admin_password,
            site_password=site_password,
        )
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise CfTempEmailError("获取远端地址列表返回格式无效", code="INVALID_RESPONSE")
        raw_cnt = data.get("count")
        count = int(raw_cnt) if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0 else 0
        return {"results": data["results"], "count": count}

    async def fetch_mails_admin(
        self,
        base_url: str,
        *,
        address: str,
        admin_password: str = "",
        site_password: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Read raw emails for ``address`` via ``GET /admin/mails``."""
        norm_base = normalize_cf_email_base_url(base_url)
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_offset = max(0, int(offset or 0))
        data = await self._request_json(
            "GET",
            norm_base,
            "/admin/mails",
            context="admin",
            params={
                "address": address.strip().lower(),
                "limit": str(safe_limit),
                "offset": str(safe_offset),
            },
            admin_password=admin_password,
            site_password=site_password,
            max_response_bytes=MAX_MAIL_RESPONSE_BYTES,
        )
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise CfTempEmailError("域名邮箱管理取件返回格式无效", code="INVALID_RESPONSE")
        return [row for row in data["results"] if isinstance(row, dict)]

    async def fetch_mails_jwt(
        self,
        base_url: str,
        *,
        jwt: str,
        site_password: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Read raw emails for a single address via ``GET /api/mails`` using its Bearer JWT."""
        norm_base = normalize_cf_email_base_url(base_url)
        clean_jwt = (jwt or "").strip()
        if not clean_jwt:
            raise CfTempEmailError("缺少该域名邮箱的 JWT 凭证", code="JWT_MISSING", status_code=401)
        safe_limit = max(1, min(int(limit or 20), 100))
        safe_offset = max(0, int(offset or 0))
        data = await self._request_json(
            "GET",
            norm_base,
            "/api/mails",
            context="jwt",
            params={"limit": str(safe_limit), "offset": str(safe_offset)},
            jwt=clean_jwt,
            site_password=site_password,
            max_response_bytes=MAX_MAIL_RESPONSE_BYTES,
        )
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise CfTempEmailError("域名邮箱 JWT 取件返回格式无效", code="INVALID_RESPONSE")
        return [row for row in data["results"] if isinstance(row, dict)]

    async def delete_address_admin(
        self,
        base_url: str,
        *,
        address_id: int,
        admin_password: str = "",
        site_password: str = "",
    ) -> bool:
        """Delete a remote address and its messages via ``DELETE /admin/delete_address/:id``."""
        norm_base = normalize_cf_email_base_url(base_url)
        if not isinstance(address_id, int) or isinstance(address_id, bool) or address_id <= 0:
            raise CfTempEmailError("远端地址 ID 无效", code="INVALID_ADDRESS_ID")
        data = await self._request_json(
            "DELETE",
            norm_base,
            f"/admin/delete_address/{address_id}",
            context="admin",
            admin_password=admin_password,
            site_password=site_password,
        )
        return bool(isinstance(data, dict) and data.get("success", True))

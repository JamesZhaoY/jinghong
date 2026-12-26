import asyncio
import errno
import ipaddress
import os
import socket
import ssl
import time
import urllib.parse
import weakref

import httpx
from python_socks._errors import (
    IncompleteReadError as SocksIncompleteReadError,
    ProxyConnectionError as SocksProxyConnectionError,
    ProxyError as SocksProxyError,
)
from python_socks._protocols.errors import ReplyError as SocksReplyError

PROBE_BUDGET = 16.0
HOST_NAME = "host.docker.internal"
FAKE_RANGE = ipaddress.ip_network("198.18.0.0/15")
HEALTH_CACHE_TTL = 15.0

SUPPORTED_CHAIN_SCHEMES = frozenset({"http", "https", "socks5", "socks5h", "socks4", "socks4a"})
_LOCAL_HOST_NAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "127.0.0.1",
        "::1",
        "host.docker.internal",
        "gateway.docker.internal",
    }
)
_FORBIDDEN_CHAIN_HOSTS = frozenset(
    {
        "sandbox",
        "proxy-gateway",
        "jinghong-sandbox",
        "jinghong-gateway",
        "jinghong-web",
        "autoworkbench-sandbox",
        "autoworkbench-gateway",
        "metadata.google.internal",
    }
)

_HEALTH_CACHE: dict[tuple[int, str, int], tuple[float, dict]] = {}
_HEALTH_CACHE_GEN: int = 0
_HEALTH_INFLIGHT: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[int, str, int], asyncio.Task[dict]]
] = weakref.WeakKeyDictionary()


class NetworkFailure(Exception):
    pass


def default_host_proxy_port() -> int:
    raw = os.getenv("HOST_PROXY_PORT", "7897")
    port = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 5 else 0
    return port if 1 <= port <= 65535 else 0


def _default_port_for_scheme(scheme: str) -> int:
    s = scheme.lower()
    if s == "https":
        return 443
    if s == "http":
        return 80
    return 1080


def _format_host_port(host: str, port: int) -> str:
    h = host.strip("[]")
    return f"[{h}]:{port}" if ":" in h else f"{h}:{port}"


def validate_chain_proxy_url(raw: str) -> str:
    """Validate optional Hop-1 chain relay URL (empty string means auto-detect host port)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) > 512 or any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise ValueError("前置代理地址包含非法空白或控制字符")
    parsed = urllib.parse.urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in SUPPORTED_CHAIN_SCHEMES:
        raise ValueError("前置代理协议仅支持 http / https / socks5 / socks5h / socks4 / socks4a")
    host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        raise ValueError("前置代理缺少主机名")
    if host in _FORBIDDEN_CHAIN_HOSTS:
        raise ValueError(f"禁止将容器内部服务 {host} 设为前置代理")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("前置代理端口无效") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("前置代理必须指定有效端口（1-65535）")
    return text


def to_container_proxy_url(raw: str) -> str:
    """Rewrite localhost/127.0.0.1/::1 hostnames to host.docker.internal for container dialing."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1", "localhost.localdomain"):
        return text
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        userinfo = f"{userinfo}@"
    netloc = f"{userinfo}{HOST_NAME}"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def mask_proxy_url(raw: str) -> str:
    """Return scheme://host:port with credentials stripped."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        p = urllib.parse.urlsplit(text)
        if not p.scheme or not p.hostname:
            return "<configured>"
        host_part = _format_host_port(p.hostname, p.port) if p.port else p.hostname
        return f"{p.scheme.lower()}://{host_part}"
    except Exception:
        return "<configured>"


def should_skip_via_proxy(upstream_url: str, via_url: str) -> bool:
    """Prevent self-loops when Hop-2 already points to local host/loopback or matches Hop-1."""
    up_text = str(upstream_url or "").strip()
    via_text = str(via_url or "").strip()
    if not up_text or not via_text:
        return True
    try:
        up = urllib.parse.urlsplit(up_text)
        via = urllib.parse.urlsplit(via_text)
    except ValueError:
        return True
    up_host = (up.hostname or "").strip().strip("[]").lower().rstrip(".")
    via_host = (via.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not up_host or not via_host:
        return True
    if up_host in _LOCAL_HOST_NAMES:
        return True
    try:
        addr = ipaddress.ip_address(up_host)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if addr.is_loopback or addr.is_unspecified:
            return True
    except ValueError:
        pass
    up_port = up.port or _default_port_for_scheme(up.scheme)
    via_port = via.port or _default_port_for_scheme(via.scheme)
    return up_host == via_host and up_port == via_port


def error_code(error: Exception) -> str:
    if isinstance(error, NetworkFailure):
        return str(error)
    if isinstance(error, socket.gaierror):
        return "dns_failed"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, ssl.SSLError):
        return "tls_failed"
    if isinstance(error, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(error, (asyncio.IncompleteReadError, ConnectionResetError, SocksIncompleteReadError)):
        return "handshake_closed"
    if isinstance(error, PermissionError):
        return "policy_blocked"
    if isinstance(error, SocksProxyConnectionError):
        cause = error.__cause__
        if isinstance(cause, socket.gaierror):
            return "dns_failed"
        if isinstance(cause, ConnectionRefusedError) or getattr(error, "errno", None) == errno.ECONNREFUSED:
            return "connection_refused"
        return "connection_failed"
    if isinstance(error, (SocksProxyError, SocksReplyError)):
        code = getattr(error, "error_code", None)
        msg_low = str(error).lower()
        if code == 407 or "407" in msg_low or "auth" in msg_low:
            return "auth_required"
        return "handshake_rejected"
    if isinstance(error, httpx.ProxyError):
        return "handshake_failed"
    return "connection_failed"


def invalidate_health_cache() -> None:
    global _HEALTH_CACHE_GEN
    _HEALTH_CACHE_GEN += 1
    _HEALTH_CACHE.clear()
    _HEALTH_INFLIGHT.clear()


async def _run_network_health_probe(
    default_port: int, target_host: str, target_port: int, cache_key: tuple[int, str, int]
) -> dict:
    start_gen = _HEALTH_CACHE_GEN

    async def dns_check():
        try:
            async with asyncio.timeout(2):
                infos = await asyncio.get_running_loop().getaddrinfo("ipwho.is", 443, type=socket.SOCK_STREAM)
                addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
                if any(address in FAKE_RANGE for address in addresses):
                    return "fake_ip"
                if addresses and all(address.is_global for address in addresses):
                    return "public"
                return "non_public"
        except (OSError, ValueError):
            return "dns_failed"

    async def host_check():
        if not target_port:
            return "disabled", None
        start = time.monotonic()
        try:
            async with asyncio.timeout(2):
                _, writer = await asyncio.open_connection(target_host, target_port)
                writer.close()
                await writer.wait_closed()
                return "reachable", round((time.monotonic() - start) * 1000, 1)
        except OSError as exc:
            return error_code(exc), None

    dns, (status, elapsed) = await asyncio.gather(dns_check(), host_check())
    result = {
        "dns": dns,
        "host_port": target_port,
        "host_target": _format_host_port(target_host, target_port) if target_port else "",
        "host_tcp": status,
        "tcp_ms": elapsed,
        "budget_s": PROBE_BUDGET,
        "default_chain_url": f"http://{HOST_NAME}:{default_port}" if default_port else "",
        "chain_recommended": dns == "fake_ip" and status == "reachable",
    }
    if _HEALTH_CACHE_GEN == start_gen:
        _HEALTH_CACHE[cache_key] = (time.monotonic(), dict(result))
    return result


async def network_health(*, use_cache: bool = False, probe_url: str = "") -> dict:
    default_port = default_host_proxy_port()
    target_host = HOST_NAME
    target_port = default_port
    if probe_url and probe_url.strip():
        try:
            clean = to_container_proxy_url(validate_chain_proxy_url(probe_url))
            parsed = urllib.parse.urlsplit(clean)
            if parsed.hostname and parsed.port:
                target_host = parsed.hostname
                target_port = parsed.port
        except ValueError:
            pass

    cache_key = (default_port, target_host, target_port)
    now = time.monotonic()
    if use_cache:
        cached = _HEALTH_CACHE.get(cache_key)
        if cached and (now - cached[0]) < HEALTH_CACHE_TTL:
            return dict(cached[1])
        loop = asyncio.get_running_loop()
        loop_inflight = _HEALTH_INFLIGHT.get(loop)
        if loop_inflight is None:
            loop_inflight = {}
            _HEALTH_INFLIGHT[loop] = loop_inflight
        existing = loop_inflight.get(cache_key)
        if existing is not None and not existing.done():
            return dict(await asyncio.shield(existing))
        task = asyncio.create_task(_run_network_health_probe(default_port, target_host, target_port, cache_key))
        loop_inflight[cache_key] = task
        try:
            return dict(await asyncio.shield(task))
        finally:
            if loop_inflight.get(cache_key) is task:
                loop_inflight.pop(cache_key, None)

    return dict(await _run_network_health_probe(default_port, target_host, target_port, cache_key))


async def resolve_chain_via_url(*, mode: str = "auto", custom_url: str = "", upstream_url: str = "") -> str:
    """Resolve effective Hop-1 relay URL for a pool proxy slot (`auto` triggers on Fake-IP + reachable host)."""
    clean_mode = str(mode or "auto").strip().lower()
    if clean_mode == "off":
        return ""
    custom_clean = str(custom_url or "").strip()
    if custom_clean:
        try:
            candidate = to_container_proxy_url(validate_chain_proxy_url(custom_clean))
        except ValueError:
            return ""
    else:
        port = default_host_proxy_port()
        candidate = f"http://{HOST_NAME}:{port}" if port else ""

    if not candidate or should_skip_via_proxy(upstream_url, candidate):
        return ""
    if clean_mode == "always":
        return candidate
    if clean_mode == "auto":
        health = await network_health(use_cache=True, probe_url=candidate if custom_clean else "")
        if health.get("dns") == "fake_ip" and health.get("host_tcp") == "reachable":
            return candidate
    return ""

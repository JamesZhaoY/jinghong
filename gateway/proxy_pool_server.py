"""Async Local HTTP/CONNECT-to-SOCKS5h Proxy Broker with SSRF protection & GeoIP probing."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import socket
import ssl
import time
import urllib.parse
from collections import deque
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
    should_skip_via_proxy,
)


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

# Country code -> primary BCP-47 locale mapping for Camoucat alignment
_COUNTRY_LOCALE_MAP: dict[str, str] = {
    "US": "en-US",
    "GB": "en-GB",
    "CA": "en-CA",
    "AU": "en-AU",
    "SG": "en-SG",
    "DE": "de-DE",
    "FR": "fr-FR",
    "JP": "ja-JP",
    "KR": "ko-KR",
    "TW": "zh-TW",
    "HK": "zh-HK",
    "CN": "zh-CN",
    "NL": "nl-NL",
    "ES": "es-ES",
    "IT": "it-IT",
    "BR": "pt-BR",
    "IN": "en-IN",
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


def _infer_locale(country_code: str) -> str:
    cc = (country_code or "").upper().strip()
    return _COUNTRY_LOCALE_MAP.get(cc, f"en-{cc}" if len(cc) == 2 else "en-US")


@dataclass
class ProxySlot:
    slot_id: int
    port: int
    advertise_host: str = "proxy-gateway"
    mode: str = "disabled"  # disabled | ghostproxies | custom_proxy | direct_egress
    upstream_url: str = ""
    via_proxy_url: str = ""
    label: str = ""
    region: str = "any"
    session_id: str = ""
    key_id: str = ""
    quota_limit_bytes: int = 0  # 0 = unlimited
    bytes_up: int = 0
    bytes_down: int = 0
    total_requests: int = 0
    active_connections: int = 0
    failed_connects: int = 0
    total_connect_ms: float = 0.0
    connect_samples: int = 0
    generation: int = 0
    last_error: str = ""
    recent_errors: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=10))
    updated_at: float = field(default_factory=time.time)
    geo_profile: dict[str, Any] = field(default_factory=dict)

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
            "key_id": self.key_id,
            "quota_limit_bytes": self.quota_limit_bytes,
            "bytes_up": self.bytes_up,
            "bytes_down": self.bytes_down,
            "bytes_total": self.bytes_up + self.bytes_down,
            "total_requests": self.total_requests,
            "active_connections": self.active_connections,
            "failed_connects": self.failed_connects,
            "avg_connect_ms": round(self.total_connect_ms / self.connect_samples, 1) if self.connect_samples else 0.0,
            "last_error": self.last_error,
            "recent_errors": list(self.recent_errors),
            "updated_at": self.updated_at,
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
    ) -> None:
        self.bind_host = bind_host
        self.advertise_host = advertise_host
        self.base_port = base_port
        self.slot_count = slot_count
        self.slots: dict[int, ProxySlot] = {
            i: ProxySlot(
                slot_id=i,
                port=base_port + i - 1,
                advertise_host=advertise_host,
            )
            for i in range(1, slot_count + 1)
        }
        self._servers: list[asyncio.AbstractServer] = []
        self._slot_writers: dict[int, set[asyncio.StreamWriter]] = {
            i: set() for i in range(1, slot_count + 1)
        }

    async def start(self) -> None:
        for slot_id, slot in self.slots.items():
            srv = await asyncio.start_server(
                lambda r, w, sid=slot_id: self._handle_client(sid, r, w),
                host=self.bind_host,
                port=slot.port,
            )
            self._servers.append(srv)

    async def stop(self) -> None:
        for slot_id in list(self._slot_writers.keys()):
            self._close_slot_connections(slot_id)
        for srv in self._servers:
            srv.close()
        if self._servers:
            await asyncio.gather(*(s.wait_closed() for s in self._servers), return_exceptions=True)
        self._servers.clear()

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
        key_id: str = "",
        quota_limit_bytes: int = 0,
        reset_counters: bool = False,
    ) -> ProxySlot:
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        slot = self.slots[slot_id]
        next_upstream = upstream_url.strip()
        next_via = "" if mode in ("disabled", "direct_egress") else via_proxy_url.strip()
        if next_via and should_skip_via_proxy(next_upstream, next_via):
            next_via = ""
        if (
            slot.mode != mode
            or slot.upstream_url != next_upstream
            or slot.via_proxy_url != next_via
            or mode == "disabled"
        ):
            slot.generation += 1
            self._close_slot_connections(slot_id)
        slot.mode = mode
        slot.upstream_url = next_upstream
        slot.via_proxy_url = next_via
        slot.label = label
        slot.region = region
        slot.session_id = session_id
        slot.key_id = key_id
        slot.quota_limit_bytes = max(0, int(quota_limit_bytes))
        slot.last_error = ""
        slot.updated_at = time.time()
        slot.geo_profile = {}
        if reset_counters:
            slot.bytes_up = 0
            slot.bytes_down = 0
            slot.total_requests = 0
            slot.failed_connects = 0
            slot.total_connect_ms = 0.0
            slot.connect_samples = 0
            slot.recent_errors.clear()
        return slot

    def release_slot(self, slot_id: int) -> ProxySlot:
        slot, _ = self.release_slot_with_stats(slot_id)
        return slot

    def release_slot_with_stats(self, slot_id: int) -> tuple[ProxySlot, int]:
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        slot = self.slots[slot_id]
        slot.generation += 1
        slot.mode = "disabled"
        slot.upstream_url = ""
        slot.via_proxy_url = ""
        slot.label = ""
        slot.session_id = ""
        slot.key_id = ""
        slot.last_error = ""
        slot.geo_profile = {}
        slot.failed_connects = 0
        slot.total_connect_ms = 0.0
        slot.connect_samples = 0
        slot.recent_errors.clear()
        slot.updated_at = time.time()
        closed_conns = self._close_slot_connections(slot_id)
        return slot, closed_conns

    async def probe_slot_geoip(self, slot_id: int) -> dict[str, Any]:
        """Verify tunnel connectivity and resolve exit IP, timezone, coordinates, and locale."""
        if slot_id not in self.slots:
            raise KeyError(f"Invalid slot_id {slot_id}")
        slot = self.slots[slot_id]
        if slot.mode == "disabled":
            raise ValueError(f"Slot {slot_id} is disabled")

        local_proxy = f"http://127.0.0.1:{slot.port}"
        t0 = time.perf_counter()
        generation = slot.generation
        failure = "probe_failed"
        connected_ms = None
        probes = [
            ("ipwhois", "https://ipwho.is/"),
            ("ipinfo", "https://ipinfo.io/json"),
            ("ipify", "https://api.ipify.org?format=json"),
        ]
        try:
            async with asyncio.timeout(PROBE_BUDGET), httpx.AsyncClient(
                proxy=local_proxy, timeout=10, trust_env=False, verify=True
            ) as client:
                for kind, url in probes:
                    if slot.generation != generation:
                        raise NetworkFailure("slot_changed")
                    previous = slot.failed_connects
                    try:
                        resp = await client.get(url, headers={"User-Agent": "curl/8.5.0"})
                    except httpx.HTTPError as exc:
                        failure = slot.last_error if slot.failed_connects > previous else error_code(exc)
                        if failure in (
                            "auth_required",
                            "policy_blocked",
                            "virtual_dns",
                            "via_unreachable",
                            "via_timeout",
                            "via_auth_required",
                            "via_handshake_failed",
                        ):
                            break
                        continue
                    if slot.generation != generation:
                        raise NetworkFailure("slot_changed")
                    if resp.status_code == 407:
                        failure = "auth_required"
                        break
                    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                    if connected_ms is None:
                        connected_ms = latency_ms
                    if resp.status_code != 200:
                        continue
                    try:
                        profile = self._normalize_geo_payload(kind, resp.json(), latency_ms)
                        if not ipaddress.ip_address(profile.get("ip", "")).is_global:
                            continue
                    except (ValueError, AttributeError, TypeError, OverflowError):
                        continue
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
            cc = str(data.get("country_code") or "US").upper()
            tz = (data.get("timezone") or {}).get("id") if isinstance(data.get("timezone"), dict) else data.get("timezone")
            conn = data.get("connection") or {}
            return {
                "ip": data.get("ip", ""),
                "country": data.get("country", ""),
                "country_code": cc,
                "city": data.get("city", ""),
                "timezone": tz or "America/New_York",
                "latitude": float(data.get("latitude") or 37.7749),
                "longitude": float(data.get("longitude") or -122.4194),
                "locale": _infer_locale(cc),
                "isp": conn.get("isp") or conn.get("org") or "",
                "latency_ms": latency_ms,
                "source": "ipwho.is",
            }
        if kind == "ipinfo" and data.get("ip"):
            cc = str(data.get("country") or "US").upper()
            loc_parts = str(data.get("loc") or "37.7749,-122.4194").split(",")
            lat = float(loc_parts[0]) if len(loc_parts) == 2 else 37.7749
            lon = float(loc_parts[1]) if len(loc_parts) == 2 else -122.4194
            return {
                "ip": data["ip"],
                "country": cc,
                "country_code": cc,
                "city": data.get("city", ""),
                "timezone": data.get("timezone") or "America/New_York",
                "latitude": lat,
                "longitude": lon,
                "locale": _infer_locale(cc),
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
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Establish a transparent TCP tunnel to Hop-2 `(target_host, target_port)` via Hop-1 `via_url`."""
        parsed = urllib.parse.urlsplit(via_url)
        scheme = (parsed.scheme or "").lower()
        v_host = parsed.hostname or ""
        if not v_host:
            raise NetworkFailure("via_unreachable")

        if scheme in ("http", "https"):
            v_port = parsed.port or (443 if scheme == "https" else 80)
            ssl_ctx = True if scheme == "https" else None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(v_host, v_port, ssl=ssl_ctx),
                    timeout=10.0,
                )
            except TimeoutError as exc:
                raise NetworkFailure("via_timeout") from exc
            except OSError as exc:
                raise NetworkFailure("via_unreachable") from exc

            authority = _format_authority(target_host, target_port)
            connect_lines = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
            ]
            if parsed.username is not None or parsed.password is not None:
                user = urllib.parse.unquote(parsed.username or "")
                pwd = urllib.parse.unquote(parsed.password or "")
                token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
                connect_lines.append(f"Proxy-Authorization: Basic {token}")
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

        if scheme in ("socks5", "socks5h", "socks4", "socks4a"):
            ptype = ProxyType.SOCKS5 if scheme.startswith("socks5") else ProxyType.SOCKS4
            v_port = parsed.port or 1080
            user = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
            pwd = urllib.parse.unquote(parsed.password or "") if parsed.username is not None else None
            rdns = scheme != "socks4"
            via_proxy = Proxy(
                proxy_type=ptype,
                host=v_host,
                port=v_port,
                username=user,
                password=pwd,
                rdns=rdns,
            )
            try:
                sock = await via_proxy.connect(dest_host=target_host, dest_port=target_port, timeout=12.0)
                return await asyncio.open_connection(sock=sock)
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
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if effective_via:
            reader, writer = await self._open_via_tunnel(effective_via, p_host, p_port)
            if use_tls:
                try:
                    await asyncio.wait_for(
                        writer.start_tls(ssl.create_default_context(), server_hostname=p_host),
                        timeout=10.0,
                    )
                except BaseException:
                    writer.close()
                    raise
            return reader, writer
        return await asyncio.wait_for(
            asyncio.open_connection(p_host, p_port, ssl=(True if use_tls else None)),
            timeout=15.0,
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
            return await asyncio.wait_for(asyncio.open_connection(target_ip, dest_port), timeout=15.0)

        upstream = slot.upstream_url
        if not upstream:
            raise ValueError("Missing upstream_url on proxy slot")

        effective_via = "" if should_skip_via_proxy(upstream, slot.via_proxy_url) else slot.via_proxy_url
        parsed = urllib.parse.urlsplit(upstream)
        scheme = parsed.scheme.lower()

        if scheme in ("socks5", "socks5h", "socks4", "socks4a"):
            rdns = scheme in ("socks5h", "socks4a")
            ptype = ProxyType.SOCKS5 if scheme.startswith("socks5") else ProxyType.SOCKS4
            p_host = parsed.hostname or ""
            p_port = parsed.port or 1080
            user = urllib.parse.unquote(parsed.username) if parsed.username is not None else None
            pwd = urllib.parse.unquote(parsed.password or "") if parsed.username is not None else None

            if effective_via:
                reader, writer = await self._open_via_tunnel(effective_via, p_host, p_port)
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
            return await asyncio.open_connection(sock=sock)

        if scheme in ("http", "https"):
            p_host = parsed.hostname or ""
            p_port = parsed.port or (443 if scheme == "https" else 80)
            reader, writer = await self._dial_http_proxy_endpoint(
                p_host,
                p_port,
                use_tls=(scheme == "https"),
                effective_via=effective_via,
            )
            authority = _format_authority(dest_host, dest_port)
            connect_lines = [
                f"CONNECT {authority} HTTP/1.1",
                f"Host: {authority}",
            ]
            if parsed.username is not None or parsed.password is not None:
                user = urllib.parse.unquote(parsed.username or "")
                pwd = urllib.parse.unquote(parsed.password or "")
                token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
                connect_lines.append(f"Proxy-Authorization: Basic {token}")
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
                t_conn = time.perf_counter()
                up_reader, upstream_writer = await self._open_upstream(slot, host, port)
                slot.record_connect_timing((time.perf_counter() - t_conn) * 1000.0)
                if slot.mode == "disabled" or slot.generation != slot_gen:
                    return
                slot_writers.add(upstream_writer)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await self._relay_bidirectional(slot, slot_gen, client_reader, client_writer, up_reader, upstream_writer)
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

                up_parsed = urllib.parse.urlsplit(slot.upstream_url) if slot.upstream_url else None
                up_scheme = up_parsed.scheme.lower() if up_parsed else ""

                # Standard HTTP/HTTPS upstream proxy: forward absolute-URI HTTP request directly
                if slot.mode not in ("disabled", "direct_egress") and up_parsed and up_scheme in ("http", "https"):
                    p_host = up_parsed.hostname or ""
                    p_port = up_parsed.port or (443 if up_scheme == "https" else 80)
                    effective_via = (
                        "" if should_skip_via_proxy(slot.upstream_url, slot.via_proxy_url) else slot.via_proxy_url
                    )
                    t_conn = time.perf_counter()
                    up_reader, upstream_writer = await self._dial_http_proxy_endpoint(
                        p_host,
                        p_port,
                        use_tls=(up_scheme == "https"),
                        effective_via=effective_via,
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
                    if up_parsed.username is not None or up_parsed.password is not None:
                        u_str = urllib.parse.unquote(up_parsed.username or "")
                        p_str = urllib.parse.unquote(up_parsed.password or "")
                        b64_tok = base64.b64encode(f"{u_str}:{p_str}".encode()).decode()
                        forwarded_headers.append(f"Proxy-Authorization: Basic {b64_tok}")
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
    ) -> None:
        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, direction: str) -> None:
            try:
                while True:
                    if slot.mode == "disabled" or slot.generation != slot_gen:
                        break
                    chunk = await asyncio.wait_for(src.read(32768), timeout=300.0)
                    if not chunk:
                        break
                    if slot.mode == "disabled" or slot.generation != slot_gen:
                        break
                    if slot.quota_limit_bytes > 0 and (slot.bytes_up + slot.bytes_down) >= slot.quota_limit_bytes:
                        break
                    dst.write(chunk)
                    if direction == "up":
                        slot.bytes_up += len(chunk)
                    else:
                        slot.bytes_down += len(chunk)
                    await dst.drain()
            except Exception:
                pass
            finally:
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

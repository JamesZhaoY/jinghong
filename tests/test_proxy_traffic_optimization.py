"""Unit & real-TCP integration tests for Gateway & Sandbox Proxy Traffic Optimizations."""

from __future__ import annotations

import asyncio
import socket
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import gateway.app as gw_app
import gateway.network_health as nh
import gateway.proxy_pool_server as broker
from gateway.network_health import NetworkFailure


def _ensure_browser_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda download_if_missing=False: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {
                "Browser": object,
                "BrowserContext": object,
                "Page": object,
                "Request": object,
                "Response": object,
                "Locator": object,
            },
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)


async def _start_origin_servers() -> tuple[asyncio.AbstractServer, int, list[bytes]]:
    """Start a local mock origin server that handles both raw CONNECT payloads and HTTP GET requests."""
    received: list[bytes] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await asyncio.wait_for(reader.read(4096), timeout=5.0)
            received.append(data)
            if data.startswith(b"GET "):
                body = b"DIRECT_ORIGIN_HTTP_PAYLOAD_1234567890"
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/octet-stream\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("ascii")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                writer.write(resp)
            else:
                writer.write(b"ORIGIN_TUNNEL_ACK:" + data)
            await writer.drain()
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass

    srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return srv, int(srv.sockets[0].getsockname()[1]), received


async def _start_mock_http_proxy(tag: bytes = b"PAID_PROXY") -> tuple[asyncio.AbstractServer, int, list[str]]:
    """Start a local mock HTTP proxy accepting both CONNECT and absolute-URI GET requests."""
    seen_req_lines: list[str] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            req_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            seen_req_lines.append(req_line)
            if req_line.startswith("CONNECT "):
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                payload = await asyncio.wait_for(reader.read(4096), timeout=5.0)
                writer.write(tag + b":CONNECT:" + payload)
                await writer.drain()
            else:
                body = tag + b":HTTP:" + req_line.encode("latin-1")
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("ascii")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                writer.write(resp)
                await writer.drain()
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass

    srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return srv, int(srv.sockets[0].getsockname()[1]), seen_req_lines


async def _send_connect_via_proxy(proxy_port: int, target: str, payload: bytes) -> tuple[bytes, bytes]:
    r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        w.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("latin-1"))
        await w.drain()
        head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=5.0)
        if b" 200 " not in head.split(b"\r\n", 1)[0]:
            return head, b""
        w.write(payload)
        await w.drain()
        body = await asyncio.wait_for(r.read(4096), timeout=5.0)
        return head, body
    finally:
        w.close()
        try:
            await asyncio.wait_for(w.wait_closed(), timeout=0.5)
        except Exception:
            pass


async def _send_http_via_proxy(proxy_port: int, url: str, extra_headers: list[str] | None = None) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        host = url.split("://", 1)[1].split("/", 1)[0]
        lines = [f"GET {url} HTTP/1.1", f"Host: {host}", *(extra_headers or [])]
        w.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        await w.drain()
        return await asyncio.wait_for(r.read(8192), timeout=5.0)
    finally:
        w.close()
        try:
            await asyncio.wait_for(w.wait_closed(), timeout=0.5)
        except Exception:
            pass


# ============================================================================
# 1. Dedicated Host Direct-Egress Listener + SSRF Guard
# ============================================================================


@pytest.mark.asyncio
async def test_direct_port_connect_http_and_ssrf_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default LocalProxyPoolServer leaves direct_port disabled (0) so existing unit tests never collide.
    default_pool = broker.LocalProxyPoolServer(slot_count=1)
    assert default_pool.direct_port == 0
    assert default_pool.direct_egress_public_dict()["proxy_url"] == ""

    origin_srv, origin_port, origin_received = await _start_origin_servers()
    pool = broker.LocalProxyPoolServer(
        bind_host="127.0.0.1",
        advertise_host="127.0.0.1",
        base_port=0,
        slot_count=1,
        direct_port=0,
    )

    loop = asyncio.get_running_loop()
    orig_getaddrinfo = loop.getaddrinfo
    orig_open_conn = asyncio.open_connection
    fake_public_ip = "93.184.216.34"

    async def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "public.origin.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (fake_public_ip, int(port)))]
        if host == "rebind.private.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", int(port)))]
        return await orig_getaddrinfo(host, port, *args, **kwargs)

    async def _fake_open_conn(host: Any = None, port: Any = None, *args: Any, **kwargs: Any) -> Any:
        if host == fake_public_ip:
            return await orig_open_conn("127.0.0.1", origin_port, *args, **kwargs)
        return await orig_open_conn(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(asyncio, "open_connection", _fake_open_conn)

    await pool.start()
    try:
        assert pool.direct_port > 0
        # 1. HTTPS CONNECT via direct_port
        head, body = await _send_connect_via_proxy(pool.direct_port, "public.origin.test:443", b"HELLO_DIRECT_TLS")
        assert head.startswith(b"HTTP/1.1 200 ")
        assert body == b"ORIGIN_TUNNEL_ACK:HELLO_DIRECT_TLS"

        # 2. Plain HTTP absolute-URI via direct_port rewrites to relative path and strips Proxy-* headers
        http_resp = await _send_http_via_proxy(
            pool.direct_port,
            "http://public.origin.test/files/app.zip?v=1",
            extra_headers=["Proxy-Authorization: Basic c2VjcmV0", "Proxy-Connection: keep-alive"],
        )
        assert b"200 OK" in http_resp
        assert b"DIRECT_ORIGIN_HTTP_PAYLOAD_1234567890" in http_resp
        raw_http_req = origin_received[-1].decode("latin-1")
        assert raw_http_req.startswith("GET /files/app.zip?v=1 HTTP/1.1\r\n")
        assert "Proxy-Authorization" not in raw_http_req
        assert "Proxy-Connection" not in raw_http_req

        # 3. Direct egress stats updated accurately
        pub = pool.direct_egress_public_dict()
        assert pub["port"] == pool.direct_port
        assert pub["proxy_url"] == f"http://127.0.0.1:{pool.direct_port}"
        assert pub["direct_requests"] == 2
        assert pub["total_requests"] == 2
        assert pub["bytes_up"] > 0 and pub["bytes_down"] > 0
        assert pub["bytes_total"] == pub["bytes_up"] + pub["bytes_down"]
        assert pub["direct_bytes"] == pub["bytes_total"]
        assert pub["saved_proxy_bytes"] == pub["direct_bytes"]

        # 4. SSRF guard rejects loopback, private IP literals, internal hostnames, and private DNS resolution
        for bad_target in ("localhost:80", "127.0.0.1:8080", "10.0.0.1:443", "192.168.1.1:80", "rebind.private.test:443"):
            bad_head, _ = await _send_connect_via_proxy(pool.direct_port, bad_target, b"NOPE")
            assert bad_head.startswith(b"HTTP/1.1 403 Forbidden"), f"expected 403 for {bad_target}, got {bad_head!r}"
        bad_http = await _send_http_via_proxy(pool.direct_port, "http://127.0.0.1:8080/secret")
        assert bad_http.startswith(b"HTTP/1.1 403 Forbidden")
    finally:
        await pool.stop()
        origin_srv.close()
        await origin_srv.wait_closed()


# ============================================================================
# 2. Fake-IP Auto-Tunneling on _open_host_direct vs slot.mode == "direct_egress"
# ============================================================================


@pytest.mark.asyncio
async def test_fake_ip_open_host_direct_tunnels_via_relay_while_slot_direct_preserves_virtual_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nh.invalidate_health_cache()
    relay_srv, relay_port, relay_reqs = await _start_mock_http_proxy(tag=b"HOST_RELAY")
    loop = asyncio.get_running_loop()
    orig_getaddrinfo = loop.getaddrinfo

    async def _fake_dns(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host in ("cdn.jsdelivr.net", "example.org", "ipwho.is"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.42", int(port)))]
        return await orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _fake_dns)
    monkeypatch.setattr(nh, "HOST_NAME", "127.0.0.1")

    pool = broker.LocalProxyPoolServer(slot_count=1)
    try:
        # Existing slot.mode == "direct_egress" MUST keep virtual_dns error and empty via_proxy_url
        slot = pool.configure_slot(1, mode="direct_egress", via_proxy_url=f"http://127.0.0.1:{relay_port}")
        assert slot.via_proxy_url == ""
        with pytest.raises(NetworkFailure, match="virtual_dns"):
            await pool._open_upstream(slot, "example.org", 443)
        assert relay_reqs == []

        # _open_host_direct with via_proxy_mode="auto" + configured relay auto-tunnels Fake-IP!
        pool.configure_traffic_policy(via_proxy_mode="auto", via_proxy_url=f"http://127.0.0.1:{relay_port}")
        r, w = await pool._open_host_direct("cdn.jsdelivr.net", 443)
        try:
            w.write(b"FAKEIP_DIRECT_PING")
            await w.drain()
            reply = await asyncio.wait_for(r.read(256), timeout=5.0)
        finally:
            w.close()
            try:
                await asyncio.wait_for(w.wait_closed(), timeout=0.5)
            except Exception:
                pass
        assert reply == b"HOST_RELAY:CONNECT:FAKEIP_DIRECT_PING"
        assert relay_reqs == ["CONNECT cdn.jsdelivr.net:443 HTTP/1.1"]

        # via_proxy_mode="off" refuses relay and raises virtual_dns
        pool.configure_traffic_policy(via_proxy_mode="off")
        with pytest.raises(NetworkFailure, match="virtual_dns"):
            await pool._open_host_direct("cdn.jsdelivr.net", 443)
    finally:
        relay_srv.close()
        await relay_srv.wait_closed()


# ============================================================================
# 3. Paid Slot Transparent CDN / Custom Domain Bypass, Never-Bypass Guard & Fallback
# ============================================================================


@pytest.mark.asyncio
async def test_paid_slot_bypass_never_bypass_toggle_fallback_and_ssrf_no_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin_srv, origin_port, _ = await _start_origin_servers()
    paid_srv, paid_port, paid_reqs = await _start_mock_http_proxy(tag=b"PAID_UPSTREAM")
    pool = broker.LocalProxyPoolServer(
        bind_host="127.0.0.1",
        advertise_host="127.0.0.1",
        base_port=0,
        slot_count=1,
        direct_port=0,
    )

    loop = asyncio.get_running_loop()
    orig_getaddrinfo = loop.getaddrinfo
    orig_open_conn = asyncio.open_connection
    fake_public_ip = "93.184.216.35"
    fail_direct_hosts: set[str] = set()
    private_rebind_hosts: set[str] = {"rebind.cdn.jsdelivr.net"}

    async def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host in private_rebind_hosts:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]
        if host in fail_direct_hosts:
            raise OSError("direct host network unreachable")
        if host in (
            "fonts.gstatic.com",
            "objects.githubusercontent.com",
            "assets.custom-cdn.test",
            "sub.assets.custom-cdn.test",
        ):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (fake_public_ip, int(port)))]
        return await orig_getaddrinfo(host, port, *args, **kwargs)

    async def _fake_open_conn(host: Any = None, port: Any = None, *args: Any, **kwargs: Any) -> Any:
        if host == fake_public_ip:
            return await orig_open_conn("127.0.0.1", origin_port, *args, **kwargs)
        return await orig_open_conn(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(asyncio, "open_connection", _fake_open_conn)

    await pool.start()
    try:
        slot = pool.configure_slot(
            1,
            mode="custom_proxy",
            upstream_url=f"http://user:pass@127.0.0.1:{paid_port}",
            reset_counters=True,
        )
        # Configure custom domain + attempt to sneak never-bypass & SSRF domains + parent cloudflare.com
        policy = pool.configure_traffic_policy(
            direct_static_cdns=True,
            direct_domains=[
                "*.Assets.Custom-CDN.Test",
                "challenges.cloudflare.com",
                "ipwho.is",
                "stripe.com",
                "localhost",
                "127.0.0.1",
                "cloudflare.com",
            ],
        )
        # Never-bypass & SSRF domains silently dropped from direct_domains
        assert "assets.custom-cdn.test" in policy["direct_domains"]
        assert "challenges.cloudflare.com" not in policy["direct_domains"]
        assert "ipwho.is" not in policy["direct_domains"]
        assert "stripe.com" not in policy["direct_domains"]
        assert "localhost" not in policy["direct_domains"]

        # Even with parent "cloudflare.com" configured, challenges.cloudflare.com is NEVER bypassed!
        assert pool.should_bypass_to_direct("challenges.cloudflare.com") is False
        assert pool.should_bypass_to_direct("api.stripe.com") is False
        assert pool.should_bypass_to_direct("ipwho.is") is False
        assert pool.should_bypass_to_direct("fonts.gstatic.com") is True
        assert pool.should_bypass_to_direct("objects.githubusercontent.com") is True
        assert pool.should_bypass_to_direct("sub.assets.custom-cdn.test") is True

        # 1. Default static CDN CONNECT & plain HTTP bypass paid upstream completely!
        head1, body1 = await _send_connect_via_proxy(slot.port, "fonts.gstatic.com:443", b"FONT_BYTES")
        assert head1.startswith(b"HTTP/1.1 200 ")
        assert body1 == b"ORIGIN_TUNNEL_ACK:FONT_BYTES"

        http_bypass = await _send_http_via_proxy(slot.port, "http://objects.githubusercontent.com/rel/tool.zip")
        assert b"DIRECT_ORIGIN_HTTP_PAYLOAD_1234567890" in http_bypass

        head2, body2 = await _send_connect_via_proxy(slot.port, "sub.assets.custom-cdn.test:443", b"CUSTOM_CDN")
        assert head2.startswith(b"HTTP/1.1 200 ")
        assert body2 == b"ORIGIN_TUNNEL_ACK:CUSTOM_CDN"

        assert paid_reqs == []
        assert slot.bytes_up == 0 and slot.bytes_down == 0
        assert slot.bypass_requests == 3
        assert slot.bytes_saved_direct > 0
        pub_slot = slot.to_public_dict()
        assert pub_slot["bytes_saved_direct"] == slot.bytes_saved_direct
        assert pub_slot["bypass_requests"] == 3
        de_stats = pool.direct_egress_public_dict()
        assert de_stats["bypass_requests"] == 3
        assert de_stats["bypass_bytes_saved"] == slot.bytes_saved_direct
        assert de_stats["saved_proxy_bytes"] == de_stats["bypass_bytes_saved"]

        # 2. Never-bypass hosts ALWAYS go through paid upstream proxy and charge bytes_up/bytes_down
        for guarded in ("challenges.cloudflare.com:443", "ipwho.is:443", "stripe.com:443"):
            h_g, b_g = await _send_connect_via_proxy(slot.port, guarded, b"SENSITIVE")
            assert h_g.startswith(b"HTTP/1.1 200 ")
            assert b_g == b"PAID_UPSTREAM:CONNECT:SENSITIVE"
        assert len(paid_reqs) == 3
        assert slot.bytes_up > 0 and slot.bytes_down > 0

        # 3. Seamless fallback to paid upstream when direct egress fails with OSError/NetworkFailure
        paid_reqs.clear()
        fail_direct_hosts.add("fonts.gstatic.com")
        h_fb, b_fb = await _send_connect_via_proxy(slot.port, "fonts.gstatic.com:443", b"FALLBACK_OK")
        assert h_fb.startswith(b"HTTP/1.1 200 ")
        assert b_fb == b"PAID_UPSTREAM:CONNECT:FALLBACK_OK"
        assert paid_reqs == ["CONNECT fonts.gstatic.com:443 HTTP/1.1"]
        fail_direct_hosts.clear()

        # 4. SSRF DNS rebinding (PermissionError) on bypassed CDN MUST return 403 and NEVER fall back to paid proxy!
        paid_reqs.clear()
        h_ssrf, _ = await _send_connect_via_proxy(slot.port, "rebind.cdn.jsdelivr.net:443", b"EVIL")
        assert h_ssrf.startswith(b"HTTP/1.1 403 Forbidden")
        assert paid_reqs == []

        # 5. Disabling direct_static_cdns sends CDN domains back through paid upstream proxy
        paid_reqs.clear()
        pool.configure_traffic_policy(direct_static_cdns=False)
        assert pool.should_bypass_to_direct("fonts.gstatic.com") is False
        h_off, b_off = await _send_connect_via_proxy(slot.port, "fonts.gstatic.com:443", b"VIA_PAID_NOW")
        assert h_off.startswith(b"HTTP/1.1 200 ")
        assert b_off == b"PAID_UPSTREAM:CONNECT:VIA_PAID_NOW"
        assert paid_reqs == ["CONNECT fonts.gstatic.com:443 HTTP/1.1"]

        # 6. release_slot_with_stats resets bytes_saved_direct, bypass_requests & blocked_tracker_requests
        released_slot, _ = pool.release_slot_with_stats(1)
        assert released_slot.bytes_saved_direct == 0
        assert released_slot.bypass_requests == 0
        assert released_slot.blocked_tracker_requests == 0
    finally:
        await pool.stop()
        origin_srv.close()
        paid_srv.close()
        await asyncio.gather(origin_srv.wait_closed(), paid_srv.wait_closed())


@pytest.mark.asyncio
async def test_gateway_tracker_blocking_on_slots_and_direct_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin_srv, origin_port, _ = await _start_origin_servers()
    paid_srv, paid_port, paid_reqs = await _start_mock_http_proxy(tag=b"PAID_UPSTREAM")
    pool = broker.LocalProxyPoolServer(
        bind_host="127.0.0.1",
        advertise_host="127.0.0.1",
        base_port=0,
        slot_count=1,
        direct_port=0,
    )

    loop = asyncio.get_running_loop()
    orig_getaddrinfo = loop.getaddrinfo
    orig_open_conn = asyncio.open_connection
    fake_public_ip = "93.184.216.99"

    async def _fake_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host in ("www.google-analytics.com", "challenges.cloudflare.com", "example.org"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (fake_public_ip, int(port)))]
        return await orig_getaddrinfo(host, port, *args, **kwargs)

    async def _fake_open_conn(host: Any = None, port: Any = None, *args: Any, **kwargs: Any) -> Any:
        if host == fake_public_ip:
            return await orig_open_conn("127.0.0.1", origin_port, *args, **kwargs)
        return await orig_open_conn(host, port, *args, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(asyncio, "open_connection", _fake_open_conn)

    await pool.start()
    try:
        slot = pool.configure_slot(
            1,
            mode="custom_proxy",
            upstream_url=f"http://user:pass@127.0.0.1:{paid_port}",
            reset_counters=True,
        )
        # Default: tracker blocking is OFF
        assert pool.block_trackers_enabled is False
        assert pool.should_block_tracker("www.google-analytics.com") is False

        h_allow, b_allow = await _send_connect_via_proxy(slot.port, "www.google-analytics.com:443", b"ALLOWED")
        assert h_allow.startswith(b"HTTP/1.1 200 ")
        assert b_allow == b"PAID_UPSTREAM:CONNECT:ALLOWED"

        # Enable gateway-layer tracker blocking
        pol = pool.configure_traffic_policy(block_trackers=True)
        assert pol["block_trackers"] is True
        assert pool.should_block_tracker("www.google-analytics.com") is True
        assert pool.should_block_tracker("pagead2.googlesyndication.com") is True
        # Challenge/captcha/payment hosts are NEVER blocked
        assert pool.should_block_tracker("challenges.cloudflare.com") is False
        assert pool.should_block_tracker("geo.captcha-delivery.com") is False
        assert pool.should_block_tracker("js.stripe.com") is False

        paid_reqs.clear()
        # 1. Proxy slot CONNECT + plain HTTP block tracker without hitting upstream or incrementing failed_connects
        h_blk1, _ = await _send_connect_via_proxy(slot.port, "www.google-analytics.com:443", b"NOPE")
        assert h_blk1.startswith(b"HTTP/1.1 403 Forbidden")
        http_blk = await _send_http_via_proxy(slot.port, "http://www.google-analytics.com/g/collect")
        assert http_blk.startswith(b"HTTP/1.1 403 Forbidden")
        assert b"tracker_blocked" in http_blk
        assert paid_reqs == []
        assert slot.blocked_tracker_requests == 2
        assert slot.failed_connects == 0

        # 2. Direct egress port (19000) also blocks tracker CONNECT + HTTP without polluting last_error
        h_dir_blk, _ = await _send_connect_via_proxy(pool.direct_port, "www.google-analytics.com:443", b"NOPE")
        assert h_dir_blk.startswith(b"HTTP/1.1 403 Forbidden")
        http_dir_blk = await _send_http_via_proxy(pool.direct_port, "http://www.google-analytics.com/collect")
        assert http_dir_blk.startswith(b"HTTP/1.1 403 Forbidden")
        assert pool.direct_egress_public_dict()["blocked_tracker_requests"] == 4
        assert pool.direct_egress_public_dict()["last_error"] == ""

        # 3. Non-tracker & challenge hosts still succeed normally
        h_ok, b_ok = await _send_connect_via_proxy(slot.port, "challenges.cloudflare.com:443", b"CHALLENGE")
        assert h_ok.startswith(b"HTTP/1.1 200 ")
        assert b_ok == b"PAID_UPSTREAM:CONNECT:CHALLENGE"
        h_dir_ok, b_dir_ok = await _send_connect_via_proxy(pool.direct_port, "example.org:443", b"NORMAL")
        assert h_dir_ok.startswith(b"HTTP/1.1 200 ")
        assert b_dir_ok == b"ORIGIN_TUNNEL_ACK:NORMAL"
    finally:
        await pool.stop()
        origin_srv.close()
        paid_srv.close()
        await asyncio.gather(origin_srv.wait_closed(), paid_srv.wait_closed())


# ============================================================================
# 4. Compact GeoIP Probe & Gateway FastAPI Routes (/traffic-policy, /slots, /health)
# ============================================================================


@pytest.mark.asyncio
async def test_compact_geoip_probe_and_gateway_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = broker.LocalProxyPoolServer(
        bind_host="127.0.0.1",
        advertise_host="proxy-gateway",
        base_port=19001,
        slot_count=2,
        direct_port=19000,
    )
    pool.configure_slot(1, mode="custom_proxy", upstream_url="http://u:p@proxy.test:8080")

    # Verify compact GeoIP probe sends Accept-Encoding: gzip and compact fields param for ipwho.is
    captured_reqs: list[tuple[str, dict[str, Any]]] = []

    async def _fake_get(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        captured_reqs.append((url, kwargs))
        return httpx.Response(
            200,
            json={
                "ip": "1.1.1.1",
                "success": True,
                "country": "Australia",
                "country_code": "AU",
                "city": "Sydney",
                "latitude": -33.8688,
                "longitude": 151.2093,
                "timezone": {"id": "Australia/Sydney"},
                "connection": {"isp": "Cloudflare"},
            },
        )

    orig_get = httpx.AsyncClient.get
    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)
    try:
        prof = await pool.probe_slot_geoip(1)
    finally:
        monkeypatch.setattr(httpx.AsyncClient, "get", orig_get)
    assert prof["ip"] == "1.1.1.1"
    assert captured_reqs[0][0] == "https://ipwho.is/"
    assert captured_reqs[0][1]["headers"]["Accept-Encoding"] == "gzip"
    assert "fields" in captured_reqs[0][1]["params"]
    assert "timezone.id" in captured_reqs[0][1]["params"]["fields"]
    assert "connection.isp" in captured_reqs[0][1]["params"]["fields"]

    # End-to-end Gateway FastAPI POST /traffic-policy, GET /slots, GET /health
    monkeypatch.setattr(gw_app, "proxy_pool", pool)
    monkeypatch.setattr(gw_app, "INTERNAL_TOKEN", "tok_opt_test")
    monkeypatch.setattr(gw_app, "SANDBOX_RPC_URL", "http://127.0.0.1:1")
    headers = {"X-Workbench-Token": "tok_opt_test"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw_app.app), base_url="http://testserver"
    ) as client:
        # Unauthorized rejected
        r_unauth = await client.post("/traffic-policy", json={"direct_static_cdns": False})
        assert r_unauth.status_code == 401

        r_pol = await client.post(
            "/traffic-policy",
            headers=headers,
            json={
                "direct_static_cdns": False,
                "direct_domains": ["cdn.myorg.com", "stripe.com", "localhost"],
                "block_trackers": True,
                "via_proxy_mode": "always",
                "via_proxy_url": "http://host.docker.internal:7897",
            },
        )
        assert r_pol.status_code == 200
        body = r_pol.json()
        assert body["ok"] is True
        assert body["direct_egress"]["direct_static_cdns"] is False
        assert body["direct_egress"]["direct_domains"] == ["cdn.myorg.com"]
        assert body["direct_egress"]["block_trackers"] is True
        assert body["direct_egress"]["port"] == 19000
        assert body["direct_egress"]["proxy_url"] == "http://proxy-gateway:19000"
        assert pool.direct_via_mode == "always"
        assert pool.direct_via_url == "http://host.docker.internal:7897"

        r_slots = await client.get("/slots", headers=headers)
        assert r_slots.status_code == 200
        slots_body = r_slots.json()
        assert len(slots_body["slots"]) == 2
        assert "bytes_saved_direct" in slots_body["slots"][0]
        assert "bypass_requests" in slots_body["slots"][0]
        assert slots_body["direct_egress"]["direct_domains"] == ["cdn.myorg.com"]
        assert slots_body["direct_egress"]["proxy_url"] == "http://proxy-gateway:19000"

        r_health = await client.get("/health", headers=headers)
        assert r_health.status_code == 200
        assert r_health.json()["direct_egress_url"] == "http://proxy-gateway:19000"


# ============================================================================
# 5. Camoucat Browser Traffic Optimization (ff_prefs, route filter, offload, fallback)
# ============================================================================


@pytest.mark.asyncio
async def test_camoucat_resource_filter_trackers_challenges_media_and_download_offload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd, path_guard

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    captured_handler: list[Any] = []

    class _FakeContext:
        async def route(self, pattern: str, handler: Any) -> None:
            assert pattern == "**/*"
            captured_handler.append(handler)

    class _FakeRoute:
        def __init__(
            self,
            url: str,
            *,
            resource_type: str = "script",
            method: str = "GET",
            headers: dict[str, str] | None = None,
        ) -> None:
            self.request = types.SimpleNamespace(
                url=url,
                resource_type=resource_type,
                method=method,
                headers=headers or {},
            )
            self.action: str = ""
            self.fulfilled: dict[str, Any] | None = None

        async def abort(self) -> None:
            self.action = "abort"

        async def continue_(self) -> None:
            self.action = "continue"

        async def fulfill(self, *, status: int, headers: dict[str, str], body: bytes) -> None:
            self.action = "fulfill"
            self.fulfilled = {"status": status, "headers": headers, "body": body}

    # Mock direct httpx client stream behavior
    direct_responses: dict[str, tuple[int, dict[str, str], list[bytes]]] = {
        "https://releases.example.com/pkg/app.zip": (
            200,
            {"content-type": "application/zip", "transfer-encoding": "chunked", "x-test": "1"},
            [b"PK\x03\x04", b"ZIP_PAYLOAD"],
        ),
        "https://releases.example.com/pkg/mobile.apk": (
            200,
            {"content-type": "application/vnd.android.package-archive"},
            [b"APK_BINARY_DATA"],
        ),
        "https://releases.example.com/pkg/protected.zip": (
            403,
            {"content-type": "text/plain"},
            [b"Forbidden"],
        ),
        "https://releases.example.com/pkg/huge.zip": (
            200,
            {"content-length": str(70 * 1024 * 1024)},
            [b"x"],
        ),
    }
    direct_fetch_urls: list[str] = []

    class _FakeStreamResp:
        def __init__(self, status_code: int, headers: dict[str, str], chunks: list[bytes]) -> None:
            self.status_code = status_code
            self.headers = headers
            self._chunks = chunks

        async def __aenter__(self) -> _FakeStreamResp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def aiter_bytes(self):
            for c in self._chunks:
                yield c

    class _FakeDirectClient:
        def __init__(self) -> None:
            self.is_closed = False

        def stream(self, method: str, url: str, headers: dict[str, str] | None = None) -> _FakeStreamResp:
            assert method == "GET"
            direct_fetch_urls.append(url)
            if url not in direct_responses:
                raise httpx.ConnectError("direct unreachable")
            st, hdrs, chunks = direct_responses[url]
            return _FakeStreamResp(st, hdrs, chunks)

        async def aclose(self) -> None:
            self.is_closed = True

    mgr = cd.CamoucatManager("run_opt::default")
    fake_client = _FakeDirectClient()
    mgr._direct_http_client = fake_client  # type: ignore[assignment]
    mgr._direct_http_client_proxy = "http://proxy-gateway:19000"

    await mgr._install_resource_filter(
        _FakeContext(),  # type: ignore[arg-type]
        block_heavy_media=True,
        block_trackers=True,
        direct_egress_url="http://proxy-gateway:19000",
    )
    handler = captured_handler[-1]

    # 1. Analytics & telemetry trackers aborted (non-document), document navigation preserved
    for tracker_url in (
        "https://www.google-analytics.com/g/collect",
        "https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js",
        "https://incoming.telemetry.mozilla.org/submit/telemetry",
        "https://detectportal.firefox.com/canonical.html",
    ):
        r = _FakeRoute(tracker_url, resource_type="xhr")
        await handler(r)
        assert r.action == "abort", f"expected tracker {tracker_url} to be aborted"

    r_doc = _FakeRoute("https://www.google-analytics.com/", resource_type="document")
    await handler(r_doc)
    assert r_doc.action == "continue"

    # 2. Challenge / captcha / payment URLs ALWAYS continue (even if resource_type is font/media!)
    for exempt_url in (
        "https://challenges.cloudflare.com/turnstile/v0/api.js",
        "https://assets.hcaptcha.com/captcha/v1/font.woff2",
        "https://www.google.com/recaptcha/api2/anchor?k=123",
        "https://js.stripe.com/v3/",
    ):
        r = _FakeRoute(exempt_url, resource_type="font")
        await handler(r)
        assert r.action == "continue", f"challenge/payment URL {exempt_url} must NEVER be aborted"

    # 3. Media & font aborted when block_heavy_media=True
    for rtype in ("media", "font"):
        r = _FakeRoute("https://site.example/assets/item.bin", resource_type=rtype)
        await handler(r)
        assert r.action == "abort"

    # 4. Binary downloads (.zip, .apk) offloaded to direct_egress_url with hop-by-hop headers stripped
    r_zip = _FakeRoute("https://releases.example.com/pkg/app.zip", resource_type="document")
    await handler(r_zip)
    assert r_zip.action == "fulfill"
    assert r_zip.fulfilled is not None
    assert r_zip.fulfilled["status"] == 200
    assert r_zip.fulfilled["body"] == b"PK\x03\x04ZIP_PAYLOAD"
    assert "transfer-encoding" not in {k.lower() for k in r_zip.fulfilled["headers"]}
    assert r_zip.fulfilled["headers"]["content-length"] == str(len(b"PK\x03\x04ZIP_PAYLOAD"))

    r_apk = _FakeRoute("https://releases.example.com/pkg/mobile.apk", resource_type="other")
    await handler(r_apk)
    assert r_apk.action == "fulfill"
    assert r_apk.fulfilled is not None and r_apk.fulfilled["body"] == b"APK_BINARY_DATA"

    # 5. Authenticated download (Authorization header) is NOT offloaded
    before_count = len(direct_fetch_urls)
    r_auth = _FakeRoute(
        "https://releases.example.com/pkg/app.zip",
        headers={"Authorization": "Bearer secret-tok"},
    )
    await handler(r_auth)
    assert r_auth.action == "continue"
    assert len(direct_fetch_urls) == before_count

    # 6. 403 / >64 MiB / network error cleanly fall back to route.continue_()
    for fb_url in (
        "https://releases.example.com/pkg/protected.zip",
        "https://releases.example.com/pkg/huge.zip",
        "https://releases.example.com/pkg/network-fail.zip",
    ):
        r_fb = _FakeRoute(fb_url)
        await handler(r_fb)
        assert r_fb.action == "continue", f"expected fallback continue for {fb_url}"

    # 7. _close_unlocked closes shared direct httpx client cleanly
    await mgr._close_unlocked(flush_artifacts=False, clean_run_captcha_tmp=False)
    assert fake_client.is_closed is True
    assert mgr._direct_http_client is None


@pytest.mark.asyncio
async def test_camoucat_launch_ff_prefs_and_sandbox_server_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ensure_browser_stubs(monkeypatch)
    from sandbox import camoucat_driver as cd, path_guard, server as sbx_server

    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    launches: list[dict[str, Any]] = []
    route_installed: list[str] = []

    class _Page:
        url = "about:blank"

        def set_default_timeout(self, _ms: int) -> None:
            pass

        def is_closed(self) -> bool:
            return False

        def on(self, _ev: str, _cb: Any) -> None:
            pass

        async def evaluate(self, _s: str, _a: Any = None) -> dict[str, Any]:
            return {}

        async def close(self) -> None:
            pass

    class _Ctx:
        def __init__(self) -> None:
            self.pages: list[Any] = []

        def on(self, _ev: str, _cb: Any) -> None:
            pass

        async def route(self, pattern: str, _handler: Any) -> None:
            route_installed.append(pattern)

        async def new_page(self) -> _Page:
            p = _Page()
            self.pages.append(p)
            return p

        async def close(self) -> None:
            pass

    class _CM:
        def __init__(self, **kw: Any) -> None:
            launches.append(kw)

        async def __aenter__(self) -> _Ctx:
            return _Ctx()

        async def __aexit__(self, *_a: Any) -> None:
            pass

    monkeypatch.setattr(cd, "AsyncCamoucat", _CM)
    monkeypatch.setattr(cd, "get_camoucat_runtime_info", lambda: {"installed": True, "path": str(tmp_path), "pin": {}})
    monkeypatch.setattr(cd, "_snapshot_browser_pids", lambda display_str="": set())
    monkeypatch.setattr(cd, "_sweep_session_browser_processes", AsyncMock(return_value=0))
    monkeypatch.setattr(cd, "_cleanup_orphan_temp_profiles", lambda: (0, 0))
    monkeypatch.setattr(cd, "_snap_browser_window_to_display", lambda display_str: 1)

    disp = cd._SessionDisplay(99, 5900, managed=False)
    monkeypatch.setattr(disp, "ensure_started", AsyncMock(return_value=None))
    mgr = cd.CamoucatManager("run_prefs::default", display=disp)

    st = await mgr.start_or_reset_session(
        proxy_url="http://proxy-gateway:19001",
        block_trackers=True,
        direct_egress_url="http://proxy-gateway:19000",
        task_id="run_prefs",
    )
    prefs = launches[-1]["firefox_user_prefs"]
    for key, expected in (
        ("network.prefetch-next", False),
        ("network.http.speculative-parallel-limit", 0),
        ("network.predictor.enabled", False),
        ("network.predictor.enable-prefetch", False),
        ("browser.places.speculativeConnect.enabled", False),
        ("browser.urlbar.speculativeConnect.enabled", False),
        ("network.captive-portal-service.enabled", False),
        ("network.connectivity-service.enabled", False),
        ("app.update.enabled", False),
        ("app.update.auto", False),
        ("extensions.update.enabled", False),
        ("extensions.blocklist.enabled", False),
        ("services.settings.server", ""),
        ("dom.push.enabled", False),
        ("browser.safebrowsing.downloads.enabled", False),
        ("browser.safebrowsing.downloads.remote.enabled", False),
        ("browser.safebrowsing.blockedURIs.enabled", False),
        ("toolkit.telemetry.unified", False),
        ("toolkit.telemetry.server", ""),
        ("browser.newtabpage.activity-stream.feeds.telemetry", False),
        ("browser.ping-centre.telemetry", False),
        ("media.autoplay.default", 5),
        ("media.autoplay.blocking_policy", 2),
        ("browser.cache.memory.capacity", 131072),
        ("browser.cache.memory.max_entry_size", 16384),
    ):
        assert prefs[key] == expected, f"pref {key} expected {expected!r}, got {prefs.get(key)!r}"

    assert route_installed == ["**/*"]
    assert st["config"]["block_trackers"] is True
    assert st["config"]["direct_egress_url"] == "http://proxy-gateway:19000"

    # Reusing with same proxy_url does not trigger unnecessary restart
    st_reuse = await mgr.start_or_reset_session(
        proxy_url="http://proxy-gateway:19001",
        block_trackers=False,
        direct_egress_url="",
        task_id="run_prefs",
    )
    assert st_reuse["reused"] is True
    assert len(launches) == 1
    await mgr.close()

    # Verify sandbox/server.py BrowserStartRequest & ExecPythonRequest forwarding
    forwarded_start: list[dict[str, Any]] = []

    class _StubMgr:
        async def start_or_reset_session(self, **kwargs: Any) -> dict[str, Any]:
            forwarded_start.append(kwargs)
            return {"ok": True}

    monkeypatch.setattr(sbx_server.camoucat_pool, "get_or_create", AsyncMock(return_value=_StubMgr()))
    await sbx_server.browser_start(
        sbx_server.BrowserStartRequest(
            session_id="run_srv",
            proxy_url="http://proxy-gateway:19001",
            block_trackers=False,
            direct_egress_url="http://proxy-gateway:19000",
        )
    )
    assert forwarded_start[-1]["block_trackers"] is False
    assert forwarded_start[-1]["direct_egress_url"] == "http://proxy-gateway:19000"

    forwarded_py: list[dict[str, Any]] = []

    async def _fake_run_py(**kwargs: Any) -> dict[str, Any]:
        forwarded_py.append(kwargs)
        return {"exit_code": 0}

    monkeypatch.setattr(sbx_server, "run_python_script", _fake_run_py)
    await sbx_server.exec_python(
        sbx_server.ExecPythonRequest(
            session_id="run_srv",
            code="print(1)",
            proxy_url="http://proxy-gateway:19001",
            direct_proxy_url="http://proxy-gateway:19000",
        )
    )
    assert forwarded_py[-1]["direct_proxy_url"] == "http://proxy-gateway:19000"


# ============================================================================
# 6. Sandbox Python Runner JINGHONG_DIRECT_PROXY Env Var
# ============================================================================


@pytest.mark.asyncio
async def test_code_runner_sets_and_omits_jinghong_direct_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import code_runner, path_guard

    sandbox_root = tmp_path / "sandbox"
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "SANDBOX_ROOT", sandbox_root)
    monkeypatch.setattr(code_runner, "_supports_landlock_write_in_dir", AsyncMock(return_value=True))

    captured_envs: list[dict[str, str]] = []
    real_exec = asyncio.create_subprocess_exec

    async def _capture_exec(*cmd: str, **kwargs: Any):
        captured_envs.append(dict(kwargs.get("env") or {}))
        script_arg = cmd[4]
        return await real_exec(sys.executable, script_arg, *cmd[5:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _capture_exec)

    res1 = await code_runner.run_python_script(
        code='import os; print(os.environ.get("JINGHONG_DIRECT_PROXY", "MISSING"))',
        proxy_url="http://proxy-gateway:19001",
        direct_proxy_url="http://proxy-gateway:19000",
        session_id="run_direct_env",
        task_id="run_direct_env",
    )
    assert res1["exit_code"] == 0
    assert res1["stdout"].strip() == "http://proxy-gateway:19000"
    assert captured_envs[-1]["HTTP_PROXY"] == "http://proxy-gateway:19001"
    assert captured_envs[-1]["JINGHONG_DIRECT_PROXY"] == "http://proxy-gateway:19000"

    res2 = await code_runner.run_python_script(
        code='import os; print("JINGHONG_DIRECT_PROXY" in os.environ)',
        proxy_url="http://proxy-gateway:19001",
        direct_proxy_url="",
        session_id="run_direct_env",
        task_id="run_direct_env",
    )
    assert res2["exit_code"] == 0
    assert res2["stdout"].strip() == "False"
    assert "JINGHONG_DIRECT_PROXY" not in captured_envs[-1]

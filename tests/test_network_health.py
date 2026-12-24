import asyncio
import base64
import socket
import struct
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import gateway.proxy_pool_server as broker
from gateway.network_health import (
    NetworkFailure,
    invalidate_health_cache,
    network_health,
    resolve_chain_via_url,
    should_skip_via_proxy,
)
from host.backup_manager import export_encrypted_backup, import_encrypted_backup
from host.docker_manager import DockerSandboxManager
from host.state_db import HostStateStore


def test_monitor_schema_and_delete_without_router(tmp_path):
    store = HostStateStore(data_dir=tmp_path)
    store.save_agent_run("run_test", title="Test", provider_id="test", status="completed", messages=[], events=[])
    with store._connect() as conn:
        conn.execute("INSERT INTO regression_monitors(run_id,baseline_id,minutes,next_at) VALUES('run_test','base',15,0)")
    assert store.delete_agent_run("run_test")
    with store._connect() as conn:
        assert conn.execute("SELECT count(*) FROM regression_monitors").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.asyncio
async def test_diagnostics_virtual_dns_does_not_disable_policy(monkeypatch):
    monkeypatch.setenv("HOST_PROXY_PORT", "7897")
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("198.18.0.11", 443))]))
    writer = Mock(wait_closed=AsyncMock())
    dial = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(asyncio, "open_connection", dial)
    result = await network_health()
    assert result["dns"] == "fake_ip" and result["host_tcp"] == "reachable"
    dial.assert_awaited_once_with("host.docker.internal", 7897)
    writer.close.assert_called_once()
    pool = broker.LocalProxyPoolServer(slot_count=1)
    slot = pool.configure_slot(1, mode="direct_egress")
    with pytest.raises(NetworkFailure, match="virtual_dns"):
        await pool._open_upstream(slot, "example.org", 443)
    assert dial.await_count == 1
    monkeypatch.setenv("HOST_PROXY_PORT", "0")
    assert (await network_health())["host_tcp"] == "disabled"
    assert dial.await_count == 1


@pytest.mark.asyncio
async def test_probe_separates_metadata_and_has_total_deadline(monkeypatch):
    pool = broker.LocalProxyPoolServer(slot_count=1)
    slot = pool.configure_slot(1, mode="custom_proxy", upstream_url="http://private:word@proxy.test:80/path?test")
    assert slot.to_public_dict()["masked_upstream"] == "http://proxy.test:80"
    get = AsyncMock(return_value=httpx.Response(429))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert (await pool.probe_slot_geoip(1))["geo_available"] is False
    assert slot.last_error == "geo_unavailable"
    get.return_value = httpx.Response(407)
    with pytest.raises(NetworkFailure, match="auth_required"):
        await pool.probe_slot_geoip(1)
    get.return_value = httpx.Response(200, json={"ip": "1.1.1.1", "country_code": "AU"})
    assert (await pool.probe_slot_geoip(1))["country_code"] == "AU"
    assert not slot.last_error
    monkeypatch.setattr(broker, "PROBE_BUDGET", .05)
    monkeypatch.setattr(httpx.AsyncClient, "get", lambda *args, **kwargs: asyncio.sleep(10))
    with pytest.raises(NetworkFailure, match="timeout"):
        await asyncio.wait_for(pool.probe_slot_geoip(1), timeout=1)


@pytest.mark.asyncio
async def test_manual_check_uses_only_free_slot_and_redacts_errors(tmp_path):
    store = HostStateStore(data_dir=tmp_path)
    store.add_proxy_entries_bulk("http://private:word@proxy.test:7897")
    row = store.list_proxies()[0]
    assert "private" not in row["masked_value"]
    manager = DockerSandboxManager(store)
    busy = {"slots": [{"slot_id": 16, "mode": "custom_proxy"}]}
    manager.gateway_request = AsyncMock(return_value=busy)
    assert (await manager.check_proxy_entry(row["id"]))["error"] == "no_free_slot"
    assert manager.gateway_request.await_count == 1
    available = {"slots": [{"slot_id": 4, "mode": "disabled"}]}
    manager.gateway_request = AsyncMock(side_effect=[available, {}, RuntimeError("private"), {}])
    assert (await manager.check_proxy_entry(row["id"]))["error"] == "probe_failed"
    assert manager.gateway_request.await_args.args[1] == "slots/4/release"
    assert store.list_proxies()[0]["last_error"] == "probe_failed"
    assert not manager._reserved_slots
    store.update_proxy_health(row["id"], status="active", last_exit_ip="1.1.1.1", last_country="AU")
    manager.gateway_request = AsyncMock(side_effect=[available, {}, {"geo_profile": {"latency_ms": 21, "geo_available": False}}, {}])
    result = await manager.check_proxy_entry(row["id"])
    assert result["ok"] and result["warning"] == "geo_unavailable" and result["latency_ms"] == 21
    assert store.list_proxies()[0]["last_exit_ip"] == ""


@pytest.mark.asyncio
async def test_chain_resolution_and_self_loop_guard(monkeypatch):
    invalidate_health_cache()
    monkeypatch.setenv("HOST_PROXY_PORT", "7897")
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("198.18.0.12", 443))]))
    writer = Mock(wait_closed=AsyncMock())
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(return_value=(None, writer)))

    # Fake-IP + reachable host port => auto mode chains external pool proxies through host proxy.
    via = await resolve_chain_via_url(mode="auto", upstream_url="socks5h://u:p@res.proxy.test:1080")
    assert via == "http://host.docker.internal:7897"

    # Mode "off" disables chaining even under Fake-IP.
    assert await resolve_chain_via_url(mode="off", upstream_url="socks5h://u:p@res.proxy.test:1080") == ""

    # Self-loop prevention: local host proxy entry never chains onto itself.
    assert should_skip_via_proxy("http://host.docker.internal:7897", "http://host.docker.internal:7897") is True
    assert should_skip_via_proxy("http://127.0.0.1:7890", "http://host.docker.internal:7897") is True
    assert await resolve_chain_via_url(mode="always", upstream_url="http://host.docker.internal:7897") == ""

    # Slot strips credentials from masked_via_proxy and never chains direct_egress.
    pool = broker.LocalProxyPoolServer(slot_count=2)
    s1 = pool.configure_slot(
        1,
        mode="custom_proxy",
        upstream_url="socks5h://u:p@res.proxy.test:1080",
        via_proxy_url="http://secretuser:secretpass@host.docker.internal:7897",
    )
    pub = s1.to_public_dict()
    assert pub["chained"] is True
    assert pub["masked_via_proxy"] == "http://host.docker.internal:7897"
    assert "secretpass" not in str(pub)

    s2 = pool.configure_slot(2, mode="direct_egress", via_proxy_url="http://host.docker.internal:7897")
    assert s2.via_proxy_url == ""

    # Public DNS => auto mode stays unchained, always mode still chains.
    invalidate_health_cache()
    monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[(socket.AF_INET, 1, 6, "", ("1.1.1.1", 443))]))
    assert await resolve_chain_via_url(mode="auto", upstream_url="socks5h://u:p@res.proxy.test:1080") == ""
    assert (
        await resolve_chain_via_url(mode="always", upstream_url="socks5h://u:p@res.proxy.test:1080")
        == "http://host.docker.internal:7897"
    )


@pytest.mark.asyncio
async def test_two_hop_http_via_to_socks5_pool_proxy():
    """End-to-end real TCP test: Gateway -> Hop-1 HTTP CONNECT -> Hop-2 SOCKS5h (auth + rdns) -> Target."""
    hop1_requests: list[str] = []
    hop2_seen: list[tuple[str, str, str, int]] = []

    async def handle_hop2_socks5(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            ver, nmethods = await reader.readexactly(2)
            assert ver == 5
            methods = await reader.readexactly(nmethods)
            assert 2 in methods  # username/password auth offered
            writer.write(b"\x05\x02")
            await writer.drain()

            subver, ulen = await reader.readexactly(2)
            assert subver == 1
            uname = (await reader.readexactly(ulen)).decode()
            plen = (await reader.readexactly(1))[0]
            passwd = (await reader.readexactly(plen)).decode()
            writer.write(b"\x01\x00")
            await writer.drain()

            hdr = await reader.readexactly(4)
            assert hdr[0] == 5 and hdr[1] == 1 and hdr[3] == 3  # ATYP=DOMAIN (rdns forced on chain)
            dlen = (await reader.readexactly(1))[0]
            dest_host = (await reader.readexactly(dlen)).decode()
            dest_port = struct.unpack("!H", await reader.readexactly(2))[0]
            hop2_seen.append((uname, passwd, dest_host, dest_port))
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()

            payload = await reader.read(64)
            writer.write(b"HOP2-SOCKS5-OK:" + payload)
            await writer.drain()
        finally:
            writer.close()

    hop2_srv = await asyncio.start_server(handle_hop2_socks5, "127.0.0.1", 0)
    hop2_port = hop2_srv.sockets[0].getsockname()[1]

    async def handle_hop1_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            first_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            hop1_requests.append(first_line)
            up_r, upstream_writer = await asyncio.open_connection("127.0.0.1", hop2_port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()

            async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                while True:
                    chunk = await src.read(4096)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
                if dst.can_write_eof():
                    dst.write_eof()

            await asyncio.gather(pipe(reader, upstream_writer), pipe(up_r, writer), return_exceptions=True)
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            writer.close()

    hop1_srv = await asyncio.start_server(handle_hop1_http, "127.0.0.1", 0)
    hop1_port = hop1_srv.sockets[0].getsockname()[1]

    try:
        pool = broker.LocalProxyPoolServer(slot_count=1)
        # Note plain `socks5://` (not socks5h) with an unresolvable domain proves:
        # 1. Hop-1 receives raw hostname `pool.fake.example:1080` (no container DNS needed).
        # 2. Chained Hop-2 upgrades to remote DNS (`ATYP=DOMAIN`) so Fake-IP never leaks into Hop-2.
        slot = pool.configure_slot(
            1,
            mode="custom_proxy",
            upstream_url="socks5://pooluser:poolpass@pool.fake.example:1080",
            via_proxy_url=f"http://127.0.0.1:{hop1_port}",
        )
        r, w = await pool._open_upstream(slot, "example.com", 443)
        try:
            w.write(b"PING")
            await w.drain()
            reply = await asyncio.wait_for(r.read(64), timeout=5.0)
        finally:
            w.close()
        assert reply == b"HOP2-SOCKS5-OK:PING"
        assert hop1_requests == ["CONNECT pool.fake.example:1080 HTTP/1.1"]
        assert hop2_seen == [("pooluser", "poolpass", "example.com", 443)]
    finally:
        hop1_srv.close()
        hop2_srv.close()
        await asyncio.gather(hop1_srv.wait_closed(), hop2_srv.wait_closed())


@pytest.mark.asyncio
async def test_two_hop_http_via_to_http_pool_and_via_errors():
    """End-to-end real TCP test: Hop-1 HTTP CONNECT -> Hop-2 HTTP CONNECT (Basic Auth) + Hop-1 407/refused errors."""
    hop1_lines: list[str] = []
    hop2_headers: list[str] = []

    async def handle_hop2_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            hop2_headers.append(head)
            expected_auth = base64.b64encode(b"h2u:h2p").decode()
            assert f"Proxy-Authorization: Basic {expected_auth}" in head
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            data = await reader.read(64)
            writer.write(b"HOP2-HTTP-OK:" + data)
            await writer.drain()
        finally:
            writer.close()

    hop2_srv = await asyncio.start_server(handle_hop2_http, "127.0.0.1", 0)
    hop2_port = hop2_srv.sockets[0].getsockname()[1]

    reject_407 = False

    async def handle_hop1_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            hop1_lines.append(head.split(b"\r\n", 1)[0].decode("latin-1"))
            if reject_407:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                await writer.drain()
                return
            up_r, upstream_writer = await asyncio.open_connection("127.0.0.1", hop2_port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()

            async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                while True:
                    chunk = await src.read(4096)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
                if dst.can_write_eof():
                    dst.write_eof()

            await asyncio.gather(pipe(reader, upstream_writer), pipe(up_r, writer), return_exceptions=True)
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            writer.close()

    hop1_srv = await asyncio.start_server(handle_hop1_http, "127.0.0.1", 0)
    hop1_port = hop1_srv.sockets[0].getsockname()[1]

    try:
        pool = broker.LocalProxyPoolServer(slot_count=1)
        slot = pool.configure_slot(
            1,
            mode="custom_proxy",
            upstream_url="http://h2u:h2p@http-pool.fake.example:8080",
            via_proxy_url=f"http://127.0.0.1:{hop1_port}",
        )
        r, w = await pool._open_upstream(slot, "example.org", 443)
        try:
            w.write(b"HELLO")
            await w.drain()
            reply = await asyncio.wait_for(r.read(64), timeout=5.0)
        finally:
            w.close()
        assert reply == b"HOP2-HTTP-OK:HELLO"
        assert hop1_lines == ["CONNECT http-pool.fake.example:8080 HTTP/1.1"]
        assert hop2_headers and hop2_headers[0].startswith("CONNECT example.org:443 HTTP/1.1")

        # Hop-1 407 surfaces distinct via_auth_required failure.
        reject_407 = True
        with pytest.raises(NetworkFailure, match="via_auth_required"):
            await pool._open_upstream(slot, "example.org", 443)
    finally:
        hop1_srv.close()
        hop2_srv.close()
        await asyncio.gather(hop1_srv.wait_closed(), hop2_srv.wait_closed())

    # Closed Hop-1 port surfaces distinct via_unreachable failure.
    slot = pool.configure_slot(
        1,
        mode="custom_proxy",
        upstream_url="http://h2u:h2p@http-pool.fake.example:8080",
        via_proxy_url=f"http://127.0.0.1:{hop1_port}",
    )
    with pytest.raises(NetworkFailure, match="via_unreachable"):
        await pool._open_upstream(slot, "example.org", 443)


@pytest.mark.asyncio
async def test_chain_settings_validation_backup_and_manager_forwarding(tmp_path):
    store = HostStateStore(data_dir=tmp_path / "src")
    assert store.get_settings()["proxy_chain_mode"] == "auto"
    assert store.get_settings()["proxy_chain_url"] == ""

    updated = store.update_settings({"proxy_chain_mode": "always", "proxy_chain_url": "127.0.0.1:7890"})
    assert updated["proxy_chain_mode"] == "always"
    assert updated["proxy_chain_url"] == "http://127.0.0.1:7890"

    with pytest.raises(ValueError):
        store.update_settings({"proxy_chain_mode": "invalid"})
    with pytest.raises(ValueError):
        store.update_settings({"proxy_chain_url": "http://proxy-gateway:19001"})
    with pytest.raises(ValueError):
        store.update_settings({"proxy_chain_url": "http://127.0.0.1"})

    # Backup & restore preserves chain settings.
    exported = export_encrypted_backup(store, password="StrongBackupPassword!1")
    target = HostStateStore(data_dir=tmp_path / "dst")
    import_encrypted_backup(target, bundle=exported["bundle"], password="StrongBackupPassword!1", mode="replace")
    restored_settings = target.get_settings()
    assert restored_settings["proxy_chain_mode"] == "always"
    assert restored_settings["proxy_chain_url"] == "http://127.0.0.1:7890"

    # DockerSandboxManager forwards via_proxy_mode & container-rewritten via_proxy_url and preserves via_* errors.
    store.add_proxy_entries_bulk("socks5h://u:p@res.proxy.test:1080")
    row = store.list_proxies()[0]
    manager = DockerSandboxManager(store)
    available = {"slots": [{"slot_id": 3, "mode": "disabled"}]}
    manager.gateway_request = AsyncMock(
        side_effect=[
            available,
            {},
            {"geo_profile": {"ip": "203.0.113.88", "country_code": "JP", "latency_ms": 42}, "slot": {"chained": True, "masked_via_proxy": "http://host.docker.internal:7890"}},
            {},
        ]
    )
    res = await manager.check_proxy_entry(row["id"])
    assert res["ok"] is True and res["chained"] is True and res["masked_via_proxy"] == "http://host.docker.internal:7890"
    cfg_call = manager.gateway_request.await_args_list[1]
    assert cfg_call.kwargs["json_body"]["via_proxy_mode"] == "always"
    assert cfg_call.kwargs["json_body"]["via_proxy_url"] == "http://host.docker.internal:7890"

    # Hop-1 error code is preserved cleanly.
    manager.gateway_request = AsyncMock(side_effect=[available, {}, RuntimeError("502: via_unreachable"), {}])
    fail_res = await manager.check_proxy_entry(row["id"])
    assert fail_res["ok"] is False and fail_res["error"] == "via_unreachable"
    assert store.list_proxies()[0]["last_error"] == "via_unreachable"

"""Regression tests for security review fixes (P0 setup guard, P1 WS origin & auth_disabled, P2 gateway & TOCTOU)."""

from __future__ import annotations

import concurrent.futures
import io
import logging
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from host.app import create_workbench_app
from host.auth import (
    AccountAlreadyExistsError,
    AuthManager,
    auth_disabled,
    is_allowed_ws_origin,
    validate_auth_runtime_config,
)
from host.state_db import HostStateStore


def _fake_request(peer: str, headers: dict[str, str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers={k.lower(): v for k, v in (headers or {}).items()},
    )


# ---------------------------------------------------------------------------
# P0: /api/auth/setup remote guard, bootstrap token, atomic lock, permanent close
# ---------------------------------------------------------------------------


def test_p0_setup_rejects_remote_and_forwarded_and_enforces_token_and_permanent_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("JINGHONG_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("JINGHONG_SETUP_TOKEN", raising=False)

    store = HostStateStore(data_dir=tmp_path)
    auth = AuthManager(store)

    # Non-loopback peer without JINGHONG_SETUP_TOKEN is blocked.
    with pytest.raises(PermissionError, match="本机回环"):
        auth.authorize_setup_request(_fake_request("203.0.113.55"))

    # Loopback peer carrying reverse-proxy forwarding headers is also blocked.
    with pytest.raises(PermissionError, match="本机回环"):
        auth.authorize_setup_request(
            _fake_request("127.0.0.1", {"x-forwarded-for": "203.0.113.55"})
        )

    # Direct loopback peer without forwarding headers is allowed.
    auth.authorize_setup_request(_fake_request("127.0.0.1"))
    auth.authorize_setup_request(_fake_request("::1"))

    # When JINGHONG_SETUP_TOKEN is set, even loopback MUST provide the matching token,
    # while remote with valid token succeeds once and then setup permanently closes.
    monkeypatch.setenv("JINGHONG_SETUP_TOKEN", "one-time-boot-secret-999")
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        r_missing = client.post(
            "/api/auth/setup", json={"username": "admin", "password": "StrongPassword!123"}
        )
        assert r_missing.status_code == 403

        r_wrong = client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "StrongPassword!123", "setup_token": "wrong"},
        )
        assert r_wrong.status_code == 403

        r_ok = client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "StrongPassword!123",
                "setup_token": "one-time-boot-secret-999",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["authenticated"] is True

        # Authenticated second call to /api/auth/setup returns 409.
        r_dup_authed = client.post(
            "/api/auth/setup",
            json={
                "username": "attacker",
                "password": "StrongPassword!999",
                "setup_token": "one-time-boot-secret-999",
            },
        )
        assert r_dup_authed.status_code == 409

    # Unauthenticated client can no longer reach /api/auth/setup at all (permanently non-public).
    with TestClient(app) as anon:
        r_dup_anon = anon.post(
            "/api/auth/setup",
            json={
                "username": "attacker",
                "password": "StrongPassword!999",
                "setup_token": "one-time-boot-secret-999",
            },
        )
        assert r_dup_anon.status_code == 401


def test_p0_setup_account_once_is_atomic_under_concurrency(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    auth = AuthManager(store)

    def _try(idx: int) -> str:
        try:
            auth.setup_account_once(f"admin_{idx}", f"StrongPass!{idx:04d}")
            return "ok"
        except AccountAlreadyExistsError:
            return "exists"

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try, range(8)))

    assert results.count("ok") == 1
    assert results.count("exists") == 7
    assert auth.has_account() is True


# ---------------------------------------------------------------------------
# P1: WebSocket Origin strict (scheme, host, port) & trusted proxy gating
# ---------------------------------------------------------------------------


def test_p1_ws_origin_rejects_cross_protocol_and_untrusted_forwarded_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JINGHONG_TRUSTED_PROXIES", raising=False)

    # Same-protocol, same-host, same-port -> allowed
    assert is_allowed_ws_origin("http://127.0.0.1:10000", "127.0.0.1:10000", scheme="ws", peer="127.0.0.1") is True
    assert (
        is_allowed_ws_origin(
            "https://app.example.com",
            "workbench:10000",
            "app.example.com",
            "https",
            scheme="ws",
            peer="127.0.0.1",
        )
        is True
    )

    # Cross-protocol http origin -> https websocket MUST be rejected (CSWSH guard)
    assert (
        is_allowed_ws_origin(
            "http://app.example.com",
            "workbench:10000",
            "app.example.com",
            "https",
            scheme="ws",
            peer="127.0.0.1",
        )
        is False
    )
    assert (
        is_allowed_ws_origin(
            "https://app.example.com",
            "app.example.com",
            scheme="ws",
            peer="127.0.0.1",
        )
        is False
    )

    # Untrusted peer forging X-Forwarded-Host / X-Forwarded-Proto MUST be ignored
    assert (
        is_allowed_ws_origin(
            "https://app.example.com",
            "127.0.0.1:10000",
            "app.example.com",
            "https",
            scheme="ws",
            peer="203.0.113.10",
        )
        is False
    )

    # Explicitly trusted proxy network (e.g. Caddy on Docker bridge) is honored
    monkeypatch.setenv("JINGHONG_TRUSTED_PROXIES", "172.26.0.0/16")
    assert (
        is_allowed_ws_origin(
            "https://panel.local",
            "workbench:10000",
            "panel.local",
            "https",
            scheme="ws",
            peer="172.26.0.5",
        )
        is True
    )
    assert (
        is_allowed_ws_origin(
            "http://panel.local",
            "workbench:10000",
            "panel.local",
            "https",
            scheme="ws",
            peer="172.26.0.5",
        )
        is False
    )

    # is_secure_request ignores forged X-Forwarded-Proto from untrusted peers
    assert AuthManager.is_secure_request("http", "https", peer="203.0.113.10") is False
    assert AuthManager.is_secure_request("http", "https", peer="172.26.0.5") is True


# ---------------------------------------------------------------------------
# P1: JINGHONG_AUTH_DISABLED fail-fast outside explicit non-Docker dev/test mode
# ---------------------------------------------------------------------------


def test_p1_auth_disabled_fail_fast_in_production_and_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    monkeypatch.delenv("WORKBENCH_IN_DOCKER", raising=False)

    # Production (explicit or unset) MUST refuse startup
    monkeypatch.setenv("WORKBENCH_ENV", "production")
    assert auth_disabled() is False
    with pytest.raises(RuntimeError, match="生产模式禁止启用"):
        create_workbench_app(data_dir=tmp_path)

    monkeypatch.delenv("WORKBENCH_ENV", raising=False)
    assert auth_disabled() is False
    with pytest.raises(RuntimeError, match="生产模式禁止启用"):
        validate_auth_runtime_config()

    # Docker container MUST refuse startup even if WORKBENCH_ENV=development
    monkeypatch.setenv("WORKBENCH_ENV", "development")
    monkeypatch.setenv("WORKBENCH_IN_DOCKER", "1")
    assert auth_disabled() is False
    with pytest.raises(RuntimeError, match="容器生产环境"):
        validate_auth_runtime_config()

    # Non-Docker explicit development mode is allowed and emits a prominent warning
    monkeypatch.delenv("WORKBENCH_IN_DOCKER", raising=False)
    assert auth_disabled() is True
    with caplog.at_level(logging.WARNING, logger="jinghong.auth"):
        validate_auth_runtime_config()
    assert any("JINGHONG_AUTH_DISABLED" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# P2: Gateway slot configuration enum & URL validation without state pollution
# ---------------------------------------------------------------------------


def test_p2_gateway_slot_validation_preserves_state_on_error() -> None:
    from gateway import app as gw_app
    from gateway.proxy_pool_server import LocalProxyPoolServer

    pool = LocalProxyPoolServer(slot_count=2)
    # Seed valid slot 1
    s1 = pool.configure_slot(
        1,
        mode="custom_proxy",
        upstream_url="socks5h://user:pass@proxy.example.com:1080",
        label="good",
    )
    gen_before = s1.generation
    assert s1.mode == "custom_proxy"
    assert s1.upstream_url == "socks5h://user:pass@proxy.example.com:1080"

    # Invalid mode / missing upstream / invalid scheme / invalid port / invalid via_proxy_url
    for bad_kwargs in (
        {"mode": "bogus_mode", "upstream_url": "http://1.2.3.4:8080"},
        {"mode": "custom_proxy", "upstream_url": ""},
        {"mode": "custom_proxy", "upstream_url": "ftp://1.2.3.4:21"},
        {"mode": "custom_proxy", "upstream_url": "http://1.2.3.4:99999"},
        {"mode": "custom_proxy", "upstream_url": "http://1.2.3.4:8080", "via_proxy_url": "ftp://bad:21"},
    ):
        with pytest.raises(ValueError):
            pool.configure_slot(1, **bad_kwargs)
        # Slot state & generation MUST remain untouched
        assert pool.slots[1].mode == "custom_proxy"
        assert pool.slots[1].upstream_url == "socks5h://user:pass@proxy.example.com:1080"
        assert pool.slots[1].generation == gen_before

    # Invalid traffic policy via_proxy_url must not mutate policy
    pool.configure_traffic_policy(via_proxy_mode="auto", via_proxy_url="http://127.0.0.1:7897")
    with pytest.raises(ValueError):
        pool.configure_traffic_policy(via_proxy_url="ftp://bad.host:21")
    assert pool.direct_via_url == "http://127.0.0.1:7897"

    # FastAPI gateway endpoint validation (422 for enum, 400 for invalid URL)
    headers = {"X-Workbench-Token": gw_app.INTERNAL_TOKEN}
    client = TestClient(gw_app.app)
    r_bad_mode = client.post("/slots/1/configure", headers=headers, json={"mode": "invalid_enum"})
    assert r_bad_mode.status_code == 422

    r_bad_url = client.post(
        "/slots/1/configure",
        headers=headers,
        json={"mode": "custom_proxy", "upstream_url": "ftp://1.2.3.4:21"},
    )
    assert r_bad_url.status_code == 400

    r_bad_via = client.post(
        "/traffic-policy",
        headers=headers,
        json={"via_proxy_mode": "always", "via_proxy_url": "not-a-proxy-url"},
    )
    assert r_bad_via.status_code == 400


# ---------------------------------------------------------------------------
# P2: Host & Sandbox dir_fd + O_NOFOLLOW TOCTOU resistance
# ---------------------------------------------------------------------------


def test_p2_host_and_sandbox_nofollow_blocks_symlinks_across_read_write_download_archive_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sandbox import path_guard as pg

    monkeypatch.setenv("WORKBENCH_ENV", "test")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "host_secret.txt"
    outside_secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")

    # 1. Host API endpoints (/list, /read, /download, /archive, /delete)
    data_dir = tmp_path / "data"
    app = create_workbench_app(data_dir=data_dir)
    ws_dir = data_dir / "sandbox_root" / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "legit.txt").write_text("hello sandbox", encoding="utf-8")
    (ws_dir / "link_file.txt").symlink_to(outside_secret)
    (ws_dir / "link_dir").symlink_to(outside_dir)

    with TestClient(app) as client:
        # Legitimate read/download works
        r_ok = client.get("/api/sandbox/fs/read", params={"path": "/sandbox/workspace/legit.txt"})
        assert r_ok.status_code == 200
        assert r_ok.json()["content"] == "hello sandbox"

        r_dl = client.get("/api/sandbox/fs/download", params={"path": "/sandbox/workspace/legit.txt"})
        assert r_dl.status_code == 200
        assert r_dl.content == b"hello sandbox"

        # Symlink file & symlink parent dir blocked with 403 across read/download/list/archive/delete
        for bad_path in ("/sandbox/workspace/link_file.txt", "/sandbox/workspace/link_dir/host_secret.txt"):
            assert client.get("/api/sandbox/fs/read", params={"path": bad_path}).status_code == 403
            assert client.get("/api/sandbox/fs/download", params={"path": bad_path}).status_code == 403
            assert client.get("/api/sandbox/fs/archive", params={"path": bad_path}).status_code == 403

        assert client.get("/api/sandbox/fs/list", params={"path": "/sandbox/workspace/link_dir"}).status_code == 403
        assert (
            client.delete("/api/sandbox/fs/delete", params={"path": "/sandbox/workspace/link_dir/host_secret.txt"})
            .status_code
            == 403
        )
        assert outside_secret.exists()

        # Archive of workspace skips symlinks and never packs outside_secret
        r_zip = client.get("/api/sandbox/fs/archive", params={"path": "/sandbox/workspace"})
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            names = zf.namelist()
            assert any(n.endswith("legit.txt") for n in names)
            assert not any("link_file" in n or "host_secret" in n for n in names)

        # Deleting symlink entry itself removes only the link, leaving outside_secret intact
        r_del_link = client.delete("/api/sandbox/fs/delete", params={"path": "/sandbox/workspace/link_file.txt"})
        assert r_del_link.status_code == 200
        assert r_del_link.json()["was_dir"] is False
        assert not (ws_dir / "link_file.txt").exists() and not (ws_dir / "link_file.txt").is_symlink()
        assert outside_secret.read_text(encoding="utf-8") == "TOP_SECRET_VALUE"

    # 2. Sandbox path_guard O_NOFOLLOW read/write/purge
    sb_root = tmp_path / "sb_root"
    (sb_root / "tmp" / "run_demo").mkdir(parents=True)
    monkeypatch.setattr(pg, "SANDBOX_ROOT", sb_root.resolve())

    legit_target = sb_root / "tmp" / "run_demo" / "out.txt"
    written, total = pg.safe_write_sandbox_bytes(legit_target, b"abc")
    assert (written, total) == (3, 3)
    written2, total2 = pg.safe_write_sandbox_bytes(legit_target, b"def", append=True)
    assert (written2, total2) == (3, 6)
    fd, st = pg.safe_open_sandbox_read(legit_target)
    with os.fdopen(fd, "rb") as fh:
        assert fh.read() == b"abcdef"
    assert st.st_size == 6

    link_leaf = sb_root / "tmp" / "run_demo" / "escape.txt"
    link_leaf.symlink_to(outside_secret)
    link_parent = sb_root / "tmp" / "run_demo" / "escape_dir"
    link_parent.symlink_to(outside_dir)

    with pytest.raises(pg.SandboxBoundaryError):
        pg.safe_open_sandbox_read(link_leaf)
    with pytest.raises(pg.SandboxBoundaryError):
        pg.safe_write_sandbox_bytes(link_leaf, b"pwned")
    with pytest.raises(pg.SandboxBoundaryError):
        pg.safe_write_sandbox_bytes(link_leaf, b"pwned", append=True)
    with pytest.raises(pg.SandboxBoundaryError):
        pg.safe_write_sandbox_bytes(link_parent / "host_secret.txt", b"pwned")
    assert outside_secret.read_text(encoding="utf-8") == "TOP_SECRET_VALUE"

    # _purge_buckets removes task folder without following symlinks into outside_dir
    pg._purge_buckets("demo", ("tmp",))
    assert not (sb_root / "tmp" / "run_demo").exists()
    assert outside_secret.read_text(encoding="utf-8") == "TOP_SECRET_VALUE"

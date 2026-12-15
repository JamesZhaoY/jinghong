"""Security, encryption, URL validation, and parsing regression tests for iCloud Prime settings & proxy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from host.maildesk_bridge import MaildeskScopedGateway
from host.state_db import (
    VAULT_PREFIX,
    HostStateStore,
    normalize_icloud_prime_url,
    validate_icloud_prime_token,
)


def test_normalize_icloud_prime_url_allows_valid_local_lan_and_public():
    assert normalize_icloud_prime_url("http://127.0.0.1:8081/") == "http://127.0.0.1:8081"
    assert normalize_icloud_prime_url("http://localhost:8081") == "http://localhost:8081"
    assert normalize_icloud_prime_url("http://[::1]:8081/") == "http://[::1]:8081"
    assert normalize_icloud_prime_url("http://127.0.0.1:80") == "http://127.0.0.1"
    assert normalize_icloud_prime_url("https://prime.example.com:443/sub/") == "https://prime.example.com/sub"
    assert normalize_icloud_prime_url("http://192.168.1.50:8081") == "http://192.168.1.50:8081"
    assert normalize_icloud_prime_url("http://host.docker.internal:8081") == "http://host.docker.internal:8081"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://127.0.0.1:8081",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@127.0.0.1:8081",
        "http://127.0.0.1:8081/?token=abc",
        "http://127.0.0.1:8081/#frag",
        "http://127.0.0.1:8081\r\nX-Inject: 1",
        "http://sandbox:9500",
        "http://proxy-gateway:10001",
        "http://workbench:10000",
        "http://metadata.google.internal",
        "http://foo.internal:8081",
        "http://169.254.169.254",
        "http://100.100.100.200",
        "http://[::ffff:169.254.169.254]:80",
        "http://[fe80::1]:8081",
        "http://0.0.0.0:8081",
        "http://[::]:8081",
        "http://2852039166:80",
        "http://0xa9fea9fe:80",
        "http://0177.0.0.1:8081",
    ],
)
def test_normalize_icloud_prime_url_blocks_ssrf_and_malformed(bad_url: str):
    with pytest.raises(ValueError):
        normalize_icloud_prime_url(bad_url)


def test_icloud_prime_token_encryption_migration_binding_and_redaction(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)

    # Reject control characters and non-ASCII tokens
    with pytest.raises(ValueError):
        store.update_settings({"icloud_prime_token": "tok\r\nX-Evil: 1"})
    with pytest.raises(ValueError):
        store.update_settings({"icloud_prime_token": "令牌-中文"})
    assert validate_icloud_prime_token("  prime-tok-123  ") == "prime-tok-123"

    # Save encrypted token bound to current URL
    st = store.update_settings(
        {
            "icloud_prime_url": "http://127.0.0.1:8081/",
            "icloud_prime_token": "prime_secret_987654",
        }
    )
    assert st["icloud_prime_url"] == "http://127.0.0.1:8081"
    assert st["has_icloud_prime_token"] is True
    assert st["icloud_prime_token_unreadable"] is False
    assert "987654" not in st["masked_icloud_prime_token"]

    # Stored at rest as v1: ciphertext, never plaintext
    raw_sec = json.loads(store.secrets_path.read_text(encoding="utf-8"))
    assert raw_sec["icloud_prime_token"].startswith(VAULT_PREFIX)
    assert "prime_secret_987654" not in store.secrets_path.read_text(encoding="utf-8")
    assert raw_sec["icloud_prime_token_bound_url"] == "http://127.0.0.1:8081"
    assert store.get_icloud_prime_token() == "prime_secret_987654"
    assert store.get_icloud_prime_token(service_url="https://other.example.com") == ""

    # Changing URL without re-entering or clearing token must be rejected
    with pytest.raises(ValueError, match="仅绑定原服务地址"):
        store.update_settings({"icloud_prime_url": "https://prime.example.com"})

    # Audit log redaction covers encrypted icloud_prime_token
    store.log_audit("test", "prime_leak_check", {"raw": "Authorization: Bearer prime_secret_987654"})
    logs = store.list_audit_logs(category="test", limit=5)
    assert "prime_secret_987654" not in json.dumps(logs)

    # Clearing token while switching URL succeeds
    st2 = store.update_settings(
        {
            "icloud_prime_url": "https://prime.example.com/",
            "clear_icloud_prime_token": True,
        }
    )
    assert st2["icloud_prime_url"] == "https://prime.example.com"
    assert st2["has_icloud_prime_token"] is False
    assert store.get_icloud_prime_token() == ""

    # Legacy plaintext migration on HostStateStore startup
    sec_legacy = json.loads(store.secrets_path.read_text(encoding="utf-8"))
    sec_legacy["icloud_prime_token"] = "legacy_plain_token_42"
    sec_legacy["icloud_prime_token_bound_url"] = ""
    store.secrets_path.write_text(json.dumps(sec_legacy), encoding="utf-8")

    reloaded = HostStateStore(data_dir=tmp_path)
    migrated = json.loads(reloaded.secrets_path.read_text(encoding="utf-8"))
    assert migrated["icloud_prime_token"].startswith(VAULT_PREFIX)
    assert migrated["icloud_prime_token_bound_url"] == "https://prime.example.com"
    assert reloaded.get_icloud_prime_token() == "legacy_plain_token_42"

    # Corrupted/undecryptable token is surfaced cleanly and fails closed on proxy calls
    migrated["icloud_prime_token"] = f"{VAULT_PREFIX}not-valid-base64!!!"
    reloaded.secrets_path.write_text(json.dumps(migrated), encoding="utf-8")
    st_bad = reloaded.get_settings()
    assert st_bad["has_icloud_prime_token"] is False
    assert st_bad["icloud_prime_token_unreadable"] is True
    assert reloaded.get_icloud_prime_token() == ""

    gw = MaildeskScopedGateway(reloaded)
    with pytest.raises(RuntimeError, match="无法解密"):
        asyncio.run(gw.list_icloud_prime_accounts())

    # Mismatched bound URL exposes icloud_prime_token_mismatch=True so UI shows Clear button
    reloaded.update_settings({"icloud_prime_token": "tok_mismatch_check", "clear_icloud_prime_token": False})
    sec_mis = json.loads(reloaded.secrets_path.read_text(encoding="utf-8"))
    sec_mis["icloud_prime_token_bound_url"] = "http://127.0.0.1:9999"
    reloaded.secrets_path.write_text(json.dumps(sec_mis), encoding="utf-8")
    st_mis = reloaded.get_settings()
    assert st_mis["has_icloud_prime_token"] is False
    assert st_mis["icloud_prime_token_mismatch"] is True
    assert reloaded.get_icloud_prime_token() == ""


def test_docker_host_url_rewrites_loopback_variants(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WORKBENCH_IN_DOCKER", "1")
    assert MaildeskScopedGateway._docker_host_url("http://127.0.0.1:8081/") == "http://host.docker.internal:8081"
    assert MaildeskScopedGateway._docker_host_url("http://127.0.0.1") == "http://host.docker.internal"
    assert MaildeskScopedGateway._docker_host_url("http://localhost:8081/sub") == "http://host.docker.internal:8081/sub"
    assert MaildeskScopedGateway._docker_host_url("http://[::1]:8081") == "http://host.docker.internal:8081"
    assert MaildeskScopedGateway._docker_host_url("https://prime.example.com:8443") == "https://prime.example.com:8443"


def test_prime_parse_json_dict_and_pickup_ssrf_guard(tmp_path: Path):
    html_resp = httpx.Response(502, content=b"<html><body>Bad Gateway</body></html>")
    with pytest.raises(RuntimeError, match="非 JSON 响应"):
        MaildeskScopedGateway._parse_json_dict(html_resp, context="连接 iCloud Prime 失败：")

    list_resp = httpx.Response(200, json=["unexpected", "list"])
    with pytest.raises(RuntimeError, match="格式无效"):
        MaildeskScopedGateway._parse_json_dict(list_resp, context="连接 iCloud Prime 失败：")

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    for bad_pickup in (
        "http://sandbox:9500/api/pickup",
        "http://169.254.169.254/latest/meta-data",
        "http://127.0.0.1:8081/api/pickup\r\nX-Inject: 1",
        "file:///etc/passwd",
    ):
        with pytest.raises(RuntimeError):
            asyncio.run(
                gw._fetch_icloud_pickup_or_prime(
                    "alias@icloud.com",
                    {"kind": "icloud_pickup", "pickup_url": bad_pickup},
                    top=5,
                    include_sanitized_body=False,
                )
            )

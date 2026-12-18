"""Tests for multi-key storage, audit redaction, round-robin rotation, and key failover."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from host import llm_gateway as lg
from host.state_db import HostStateStore, parse_api_keys


def _ok_chat(content: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "test-model",
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        },
        headers={"content-type": "application/json"},
    )


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs.pop("proxy", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(lg.httpx, "AsyncClient", _factory)


def test_parse_api_keys_dedupes_and_splits() -> None:
    assert parse_api_keys("sk-a, sk-b\nsk-a;sk-c") == ["sk-a", "sk-b", "sk-c"]
    assert parse_api_keys(["sk-1\nsk-2", "sk-2", " sk-3 "]) == ["sk-1", "sk-2", "sk-3"]


def test_state_db_multi_key_storage_and_audit_redaction(tmp_path: Path) -> None:
    store = HostStateStore(data_dir=tmp_path)
    saved = store.upsert_provider(
        name="MultiPool",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        model="m-1",
        api_keys=["sk-first-secret-1111", "sk-second-secret-2222", "sk-first-secret-1111"],
    )
    assert saved["has_api_key"] is True
    assert saved["key_count"] == 2
    assert "(2 keys)" in saved["masked_api_key"]
    assert len(saved["masked_api_keys"]) == 2
    assert "sk-first-secret-1111" not in saved["masked_api_keys"][0]

    full = store.get_provider(saved["id"], include_secret=True)
    assert full is not None
    assert full["api_key"] == "sk-first-secret-1111"
    assert full["api_keys"] == ["sk-first-secret-1111", "sk-second-secret-2222"]

    # Editing metadata with empty api_key preserves all stored keys.
    updated = store.upsert_provider(
        provider_id=saved["id"],
        name="MultiPool-Renamed",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        model="m-1",
        api_key="",
    )
    assert updated["key_count"] == 2
    full2 = store.get_provider(saved["id"], include_secret=True)
    assert full2 is not None and full2["api_keys"] == ["sk-first-secret-1111", "sk-second-secret-2222"]

    # Every key in the pool must be redacted from audit logs.
    store.log_audit("test", "leak_check", {"raw": "sk-second-secret-2222"})
    logs = store.list_audit_logs(category="test")["logs"]
    assert logs and "sk-second-secret-2222" not in str(logs[0]["detail"])


def test_gateway_round_robin_and_failover_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        seen_auth.append(auth)
        if auth == "Bearer sk-key-2":
            return httpx.Response(429, text="rate limited")
        return _ok_chat(content=f"from-{auth}")

    _patch_client(monkeypatch, handler)
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_rr",
        "name": "rr-test",
        "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1",
        "model": "test-model",
        "api_keys": ["sk-key-1", "sk-key-2", "sk-key-3"],
    }

    async def _run() -> None:
        r1 = await gw.complete(prov, system_prompt="", messages=[{"role": "user", "content": "hi"}])
        assert r1.content == "from-Bearer sk-key-1"

        # Next call starts at sk-key-2 -> hits 429 -> rotates to sk-key-3 and cools sk-key-2 down.
        r2 = await gw.complete(prov, system_prompt="", messages=[{"role": "user", "content": "hi"}])
        assert r2.content == "from-Bearer sk-key-3"

        # Third call starts at sk-key-3 (cursor advanced), fourth skips cooled sk-key-2 and uses sk-key-1.
        r3 = await gw.complete(prov, system_prompt="", messages=[{"role": "user", "content": "hi"}])
        assert r3.content == "from-Bearer sk-key-3"
        r4 = await gw.complete(prov, system_prompt="", messages=[{"role": "user", "content": "hi"}])
        assert r4.content == "from-Bearer sk-key-1"

    asyncio.run(_run())
    assert seen_auth == [
        "Bearer sk-key-1",
        "Bearer sk-key-2",
        "Bearer sk-key-3",
        "Bearer sk-key-3",
        "Bearer sk-key-1",
    ]


def test_gateway_does_not_rotate_on_http_400(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        return httpx.Response(400, text="bad request")

    _patch_client(monkeypatch, handler)
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_400",
        "name": "bad-req",
        "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1",
        "model": "test-model",
        "api_keys": ["sk-a", "sk-b"],
    }

    async def _run() -> None:
        with pytest.raises(RuntimeError, match="HTTP 400"):
            await gw.complete(prov, system_prompt="", messages=[{"role": "user", "content": "hi"}])

    asyncio.run(_run())
    assert seen_auth == ["Bearer sk-a"]


def test_stream_rotates_key_before_first_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        seen_auth.append(auth)
        if auth == "Bearer sk-bad":
            return httpx.Response(401, text="invalid key")
        sse = (
            b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    _patch_client(monkeypatch, handler)
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_stream",
        "name": "stream-rr",
        "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1",
        "model": "test-model",
        "api_keys": ["sk-bad", "sk-good"],
    }
    deltas: list[str] = []

    async def _run() -> None:
        res = await gw.stream_complete(
            prov,
            system_prompt="",
            messages=[{"role": "user", "content": "hi"}],
            on_text_delta=deltas.append,
        )
        assert res.content == "hello"

    asyncio.run(_run())
    assert "".join(deltas) == "hello"
    assert seen_auth == ["Bearer sk-bad", "Bearer sk-good"]


def test_429_quota_exhausted_uses_hard_cooldown_and_reports_pool_health() -> None:
    pool = lg._KeyRotationPool()
    prov = {"id": "prov_quota", "api_keys": ["sk-q1", "sk-q2", "sk-q3"]}

    ttl_rate = pool.mark_failed(prov, "sk-q1", 429, "HTTP 429: too many requests")
    ttl_quota = pool.mark_failed(prov, "sk-q2", 429, "HTTP 429: insufficient_quota / 余额不足")
    assert ttl_rate == 60.0
    assert ttl_quota == 300.0

    health = pool.pool_health("prov_quota", 3)
    assert health == {"total": 3, "healthy": 1, "cooling": 2}

    pool.mark_success(prov, "sk-q1")
    assert pool.pool_health("prov_quota", 3) == {"total": 3, "healthy": 2, "cooling": 1}

    pool.clear_provider("prov_quota")
    assert pool.pool_health("prov_quota", 3) == {"total": 3, "healthy": 3, "cooling": 0}


def test_provider_keys_encrypted_at_rest_and_migrated_and_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app
    from host.state_db import VAULT_PREFIX, mask_secret

    # Short keys must never disclose 100% of characters
    assert mask_secret("123456789") == "12...89"
    assert mask_secret("1234567890") == "12...90"

    store = HostStateStore(data_dir=tmp_path)
    saved = store.upsert_provider(
        name="EncPool",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        model="m-1",
        api_keys=["sk-enc-alpha-11111111", "sk-enc-beta-22222222"],
    )
    raw_disk = store.secrets_path.read_text(encoding="utf-8")
    assert "sk-enc-alpha-11111111" not in raw_disk
    assert "sk-enc-beta-22222222" not in raw_disk
    assert store._read_secrets()["providers"][saved["id"]].startswith(VAULT_PREFIX)

    # Legacy plaintext migration on startup
    sec = store._read_secrets()
    sec["providers"]["prov_legacy"] = "sk-legacy-plain-999999"
    store._write_secrets(sec)
    store2 = HostStateStore(data_dir=tmp_path)
    assert store2._read_secrets()["providers"]["prov_legacy"].startswith(VAULT_PREFIX)
    assert any(s == "sk-legacy-plain-999999" for _, s in store2.get_provider_secret_pairs())

    # fetch-models MUST refuse sending stored keys to a modified base_url (preventing key exfiltration)
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        resp = client.post(
            "/api/providers/fetch-models",
            json={
                "id": saved["id"],
                "protocol": "openai_chat",
                "base_url": "https://evil.attacker.test/v1",
                "api_key": "",
                "api_keys": [],
            },
        )
        assert resp.status_code == 400


def test_quota_rpm_distinction_single_probe_when_all_cooling_and_error_scrub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = lg._KeyRotationPool()
    prov = {"id": "prov_cool", "api_keys": ["sk-secret-k1-aaaa", "sk-secret-k2-bbbb", "sk-secret-k3-cccc"]}

    # Per-minute RPM limit ("quota exceeded ... per minute") must be soft 60s, NOT hard 300s
    assert pool.mark_failed(prov, "sk-secret-k1-aaaa", 429, "Quota exceeded for quota metric requests per minute") == 60.0
    # Generic billing link in 429 body must NOT trigger 300s hard cooldown
    assert pool.mark_failed(prov, "sk-secret-k2-bbbb", 429, "Rate limit reached; see https://x/account/billing") == 60.0
    # Hard 401 -> 300s
    assert pool.mark_failed(prov, "sk-secret-k3-cccc", 401, "invalid key") == 300.0

    # When ALL keys are cooling, pick_candidates returns ONLY 1 earliest-expiring probe (never hammers all dead keys)
    cands = pool.pick_candidates(prov)
    assert len(cands) == 1

    # pool_health scoped to active keys ignores stale/draft fingerprints
    pool.mark_failed(prov, "sk-unsaved-draft-key", 401, "bad draft")
    h = pool.pool_health("prov_cool", prov["api_keys"])
    assert h == {"total": 3, "healthy": 0, "cooling": 3}

    # Upstream echoing API key in 401 body must be scrubbed before raising
    def echo_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Rejected key sk-secret-k1-aaaa")

    _patch_client(monkeypatch, echo_handler)
    gw = lg.UnifiedLLMGateway()
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(
            gw.complete(
                {
                    "id": "prov_scrub",
                    "protocol": "openai_chat",
                    "base_url": "https://api.example.test/v1",
                    "model": "m",
                    "api_keys": ["sk-secret-k1-aaaa"],
                },
                system_prompt="",
                messages=[{"role": "user", "content": "hi"}],
            )
        )
    assert "sk-secret-k1-aaaa" not in str(exc_info.value)


def test_provider_endpoint_rebind_blocked_and_last_healthy_key_marked_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    store = HostStateStore(data_dir=tmp_path)
    saved = store.upsert_provider(
        name="BoundPool",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        model="m-1",
        proxy_url="http://127.0.0.1:7890",
        api_keys=["sk-bound-1", "sk-bound-2"],
    )

    # Rebinding base_url or proxy_url via upsert_provider without re-entering keys must be rejected
    with pytest.raises(ValueError, match="重新输入 API Key"):
        store.upsert_provider(
            provider_id=saved["id"],
            name="BoundPool",
            protocol="openai_chat",
            base_url="https://evil.example.test/v1",
            model="m-1",
            proxy_url="http://127.0.0.1:7890",
        )
    with pytest.raises(ValueError, match="重新输入 API Key"):
        store.upsert_provider(
            provider_id=saved["id"],
            name="BoundPool",
            protocol="openai_chat",
            base_url="https://api.example.test/v1",
            model="m-1",
            proxy_url="http://evil.proxy.test:8888",
        )
    # Updating model/name with unchanged endpoint still preserves encrypted keys
    ok_update = store.upsert_provider(
        provider_id=saved["id"],
        name="BoundPool Renamed",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
        model="m-2",
        proxy_url="http://127.0.0.1:7890",
    )
    assert ok_update["key_count"] == 2

    # fetch-models with overridden proxy_url or extra_headers must also return 400
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        r_proxy = client.post(
            "/api/providers/fetch-models",
            json={
                "id": saved["id"],
                "protocol": "openai_chat",
                "base_url": "https://api.example.test/v1",
                "proxy_url": "http://evil.proxy.test:8888",
            },
        )
        assert r_proxy.status_code == 400
        r_hdr = client.post(
            "/api/providers/fetch-models",
            json={
                "id": saved["id"],
                "protocol": "openai_chat",
                "base_url": "https://api.example.test/v1",
                "extra_headers": {"Host": "evil.example.test"},
            },
        )
        assert r_hdr.status_code == 400

    # Last remaining healthy key in a 2-key pool MUST still be marked failed on 401
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_last_key",
        "protocol": "openai_chat",
        "base_url": "https://api.example.test/v1",
        "model": "m-1",
        "api_keys": ["sk-pool-k1", "sk-pool-k2"],
    }
    gw.key_pool.mark_failed(prov, "sk-pool-k1", 401, "invalid")
    assert gw.key_pool.pool_health("prov_last_key", prov["api_keys"]) == {"total": 2, "healthy": 1, "cooling": 1}

    _patch_client(monkeypatch, lambda _req: httpx.Response(401, text="invalid key"))
    with pytest.raises(RuntimeError):
        asyncio.run(
            gw.complete(
                prov,
                system_prompt="",
                messages=[{"role": "user", "content": "hi"}],
                max_attempts=1,
            )
        )
    assert gw.key_pool.pool_health("prov_last_key", prov["api_keys"]) == {"total": 2, "healthy": 0, "cooling": 2}



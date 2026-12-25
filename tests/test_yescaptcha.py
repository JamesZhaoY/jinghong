"""YesCaptcha client, settings storage, and captcha-driver token validation."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host.state_db import HostStateStore  # noqa: E402
from host.yescaptcha import (  # noqa: E402
    YesCaptchaClient,
    YesCaptchaError,
    extract_token,
    normalize_api_base,
    task_type_for,
)


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _no_poll_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("host.yescaptcha.asyncio.sleep", _sleep)


def test_normalize_api_base_accepts_full_endpoint() -> None:
    assert normalize_api_base("https://api.yescaptcha.com/") == "https://api.yescaptcha.com"
    assert normalize_api_base("https://api.yescaptcha.com/createTask") == "https://api.yescaptcha.com"
    assert normalize_api_base("https://api.yescaptcha.com/getTaskResult") == "https://api.yescaptcha.com"
    assert normalize_api_base("https://cn.yescaptcha.com/getBalance") == "https://cn.yescaptcha.com"
    assert normalize_api_base("") == "https://api.yescaptcha.com"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.yescaptcha.com",
        "http://gateway:18080/internal",
        "https://gateway:18080",
        "https://localhost:8443",
        "https://foo.local",
        "https://service.internal",
        "https://127.0.0.1:8443",
        "https://10.0.0.5",
        "https://192.168.1.2",
        "http://169.254.169.254/latest",
        "https://169.254.169.254/latest",
        "https://user:pass@api.yescaptcha.com",
        "https://api.yescaptcha.com?foo=bar",
        "https://api.yescaptcha.com#frag",
        "api.yescaptcha.com",
        "https://[::1",
        "https://[bad]",
    ],
)
def test_normalize_api_base_rejects_unsafe_or_internal_urls(bad_url: str) -> None:
    with pytest.raises(YesCaptchaError):
        normalize_api_base(bad_url)


def test_task_type_and_token_extraction() -> None:
    assert task_type_for("recaptcha") == "NoCaptchaTaskProxyless"
    assert task_type_for("recaptcha_v3") == "RecaptchaV3TaskProxyless"
    assert task_type_for("hcaptcha") == "HCaptchaTaskProxyless"
    assert task_type_for("turnstile") == "TurnstileTaskProxyless"
    assert task_type_for("unknown") == ""
    assert extract_token("TurnstileTaskProxyless", {"token": "abc"}) == "abc"
    assert extract_token("NoCaptchaTaskProxyless", {"gRecaptchaResponse": "xyz"}) == "xyz"
    assert extract_token("NoCaptchaTaskProxyless", {}) == ""


async def test_solve_token_polls_until_ready() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/createTask"):
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-1"})
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"token": "tok"}})

    client = YesCaptchaClient(client_key="secret-key", poll_interval_sec=0.5)
    async with _client(handler) as http:
        result = await client.solve_token(
            kind="turnstile", website_url="https://example.org/login", website_key="site-key", client=http
        )

    assert result["ok"] is True
    assert result["token"] == "tok"
    assert calls == ["/createTask", "/getTaskResult"]


async def test_solve_token_surfaces_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"errorId": 1, "errorCode": "ERROR_KEY_DENIED", "errorDescription": "denied"}
        )

    client = YesCaptchaClient(client_key="bad")
    async with _client(handler) as http:
        with pytest.raises(YesCaptchaError, match="ERROR_KEY_DENIED"):
            await client.solve_token(
                kind="recaptcha", website_url="https://example.org", website_key="k", client=http
            )


async def test_solve_token_rejects_unknown_kind_and_missing_config() -> None:
    with pytest.raises(YesCaptchaError, match="不支持"):
        await YesCaptchaClient(client_key="k").solve_token(kind="unknown", website_url="u", website_key="w")
    with pytest.raises(YesCaptchaError, match="尚未配置"):
        await YesCaptchaClient(client_key="").solve_image("abc")


async def test_solve_image_returns_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {"text": "AB12"}})

    async with _client(handler) as http:
        result = await YesCaptchaClient(client_key="k").solve_image("aGVsbG8=", client=http)

    assert result["ok"] is True
    assert result["text"] == "AB12"


async def test_solve_image_rejects_empty_text_and_unknown_status_fast() -> None:
    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 0, "status": "ready", "solution": {}})

    async with _client(empty_handler) as http:
        with pytest.raises(YesCaptchaError, match="没有识别文本"):
            await YesCaptchaClient(client_key="k").solve_image("aGVsbG8=", client=http)

    polls = 0

    def failed_handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.url.path.endswith("/createTask"):
            return httpx.Response(200, json={"errorId": 0, "taskId": "t-img-1"})
        polls += 1
        return httpx.Response(200, json={"errorId": 0, "status": "failed"})

    async with _client(failed_handler) as http:
        with pytest.raises(YesCaptchaError, match="未知任务状态"):
            await YesCaptchaClient(client_key="k").solve_image("aGVsbG8=", client=http)
    assert polls == 1


async def test_errors_never_reflect_raw_upstream_text_or_client_key() -> None:
    secret = "YC_SUPER_SECRET_KEY_999"

    # 1) HTTP 500 body with secret straddling byte 300 must not leak even a partial prefix.
    def straddle_err(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=("x" * 290) + secret)

    async with _client(straddle_err) as http:
        with pytest.raises(YesCaptchaError) as exc_info:
            await YesCaptchaClient(client_key=secret).get_balance(client=http)
    assert secret[:8] not in str(exc_info.value)
    assert "HTTP 500" in str(exc_info.value)

    # 2) Structured error with secret embedded in errorCode and errorDescription.
    def structured_code_leak(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errorId": 1,
                "errorCode": f"ERROR_{secret}",
                "errorDescription": f"rejected key={secret}",
            },
        )

    async with _client(structured_code_leak) as http:
        with pytest.raises(YesCaptchaError) as exc_info2:
            await YesCaptchaClient(client_key=secret).get_balance(client=http)
    assert secret[:8] not in str(exc_info2.value)
    assert exc_info2.value.error_code == ""

    # 3) Known valid uppercase errorCode returns safe fixed hint without reflecting raw description.
    def structured_known_code(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "errorId": 1,
                "errorCode": "ERROR_KEY_DENIED",
                "errorDescription": f"raw upstream secret={secret}",
            },
        )

    async with _client(structured_known_code) as http:
        with pytest.raises(YesCaptchaError) as exc_info3:
            await YesCaptchaClient(client_key=secret).get_balance(client=http)
    assert exc_info3.value.error_code == "ERROR_KEY_DENIED"
    assert "ERROR_KEY_DENIED" in str(exc_info3.value)
    assert secret[:8] not in str(exc_info3.value)

    # 4) Transport error carrying secret in exception string does not leak secret.
    def transport_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {secret}")

    async with _client(transport_err) as http:
        with pytest.raises(YesCaptchaError) as exc_info4:
            await YesCaptchaClient(client_key=secret).get_balance(client=http)
    assert secret[:8] not in str(exc_info4.value)
    assert "ConnectError" in str(exc_info4.value)


@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (302, {"errorId": 0, "balance": 10}),
        (200, {}),
        (200, {"errorId": "bad-int", "balance": 10}),
        (200, {"errorId": 0.5, "balance": 10}),
        (200, {"errorId": -0.5, "balance": 10}),
        (200, {"errorId": 0.0, "balance": 10}),
        (200, {"errorId": "0.5", "balance": 10}),
        (200, {"errorId": None, "balance": 10}),
        (200, {"errorId": True, "balance": 10}),
        (200, {"errorId": False, "balance": 10}),
        (200, {"errorId": 0}),
        (200, {"errorId": 0, "balance": None}),
        (200, {"errorId": 0, "balance": "not-a-number"}),
        (200, {"errorId": 0, "balance": True}),
    ],
)
async def test_get_balance_rejects_redirects_and_malformed_responses(status_code: int, payload: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    async with _client(handler) as http:
        with pytest.raises(YesCaptchaError):
            await YesCaptchaClient(client_key="k").get_balance(client=http)


@pytest.mark.parametrize("zero_val", [0, 0.0, "0"])
async def test_get_balance_preserves_zero_balance_success(zero_val: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errorId": 0, "balance": zero_val})

    async with _client(handler) as http:
        res = await YesCaptchaClient(client_key="k").get_balance(client=http)
    assert res["ok"] is True
    assert res["balance"] == 0


def test_legacy_plaintext_yescaptcha_key_migrates_on_startup_and_save(tmp_path: Path) -> None:
    import json

    # Simulate an existing deployment whose secrets.json stored a plaintext key before encryption was added.
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text(
        json.dumps(
            {
                "settings": {"yescaptcha_api_base": "https://cn.yescaptcha.com"},
                "yescaptcha_client_key": "legacy_plain_secret_99",
            }
        ),
        encoding="utf-8",
    )

    store = HostStateStore(tmp_path)
    raw_after_init = secrets_file.read_text(encoding="utf-8")
    assert "legacy_plain_secret_99" not in raw_after_init
    assert '"v1:' in raw_after_init
    assert store.get_yescaptcha_client_key() == "legacy_plain_secret_99"
    assert store.get_yescaptcha_key_api_base() == "https://cn.yescaptcha.com"
    assert store.get_yescaptcha_client_key(api_base="https://cn.yescaptcha.com") == "legacy_plain_secret_99"
    assert store.get_yescaptcha_client_key(api_base="https://api.yescaptcha.com") == ""

    # Even if an external tool rewrote plaintext while running, any unrelated settings save also migrates it.
    sec = json.loads(secrets_file.read_text(encoding="utf-8"))
    sec["yescaptcha_client_key"] = "external_plain_secret_77"
    secrets_file.write_text(json.dumps(sec), encoding="utf-8")
    store.update_settings({"block_heavy_media_default": True})
    raw_after_save = secrets_file.read_text(encoding="utf-8")
    assert "external_plain_secret_77" not in raw_after_save
    assert store.get_yescaptcha_client_key() == "external_plain_secret_77"


def test_corrupted_yescaptcha_key_is_distinguished_from_missing_and_can_be_cleared_or_replaced(tmp_path: Path) -> None:
    import secrets as py_secrets
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    store1 = HostStateStore(tmp_path)
    st_ok = store1.update_settings(
        {"yescaptcha_api_base": "https://api.yescaptcha.com", "yescaptcha_client_key": "yc_before_rotation_123"}
    )
    assert st_ok["has_yescaptcha_key"] is True
    assert st_ok["yescaptcha_key_status"] == "configured"
    assert st_ok["yescaptcha_key_unreadable"] is False

    # Rotate vault.key so the existing ciphertext can no longer be decrypted.
    (tmp_path / "vault.key").write_bytes(py_secrets.token_bytes(32))
    store2 = HostStateStore(tmp_path)
    st_bad = store2.get_settings()
    assert st_bad["has_yescaptcha_key"] is False
    assert st_bad["yescaptcha_key_status"] == "corrupted"
    assert st_bad["yescaptcha_key_unreadable"] is True
    assert st_bad["masked_yescaptcha_key"] == ""

    # While corrupted, changing API Base without clearing or supplying a new key is blocked.
    with pytest.raises(ValueError, match="绑定原服务地址"):
        store2.update_settings({"yescaptcha_api_base": "https://cn.yescaptcha.com"})

    # Test endpoint reports the unreadable state clearly instead of "not configured".
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)
    assert client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"}).status_code == 200
    r_test = client.post("/api/system/yescaptcha/test")
    assert r_test.status_code == 400
    assert "无法解密" in r_test.json()["detail"]

    # User can clear the unreadable key cleanly.
    r_clear = client.put("/api/system/settings", json={"clear_yescaptcha_client_key": True})
    assert r_clear.status_code == 200
    st_cleared = r_clear.json()["settings"]
    assert st_cleared["has_yescaptcha_key"] is False
    assert st_cleared["yescaptcha_key_status"] == "missing"
    assert st_cleared["yescaptcha_key_unreadable"] is False

    # Or overwrite directly with a new key after another rotation.
    store2.update_settings({"yescaptcha_api_base": "https://cn.yescaptcha.com", "yescaptcha_client_key": "yc_temp_456"})
    orig_master = (tmp_path / "vault.key").read_bytes()
    (tmp_path / "vault.key").write_bytes(py_secrets.token_bytes(32))
    store3 = HostStateStore(tmp_path)
    assert store3.get_settings()["yescaptcha_key_status"] == "corrupted"
    st_replaced = store3.update_settings({"yescaptcha_client_key": "yc_fresh_789012"})
    assert st_replaced["has_yescaptcha_key"] is True
    assert st_replaced["yescaptcha_key_status"] == "configured"
    assert st_replaced["yescaptcha_key_unreadable"] is False
    assert store3.get_yescaptcha_client_key() == "yc_fresh_789012"

    # Defense-in-depth: even if `secrets.json` drifted so `settings.yescaptcha_api_base != yescaptcha_key_api_base`
    # (e.g. restored master key or manual edit), get_settings MUST report `base_mismatch` and `has_yescaptcha_key=False`.
    import json

    (tmp_path / "vault.key").write_bytes(orig_master)
    store4 = HostStateStore(tmp_path)
    store4.update_settings({"yescaptcha_api_base": "https://cn.yescaptcha.com", "yescaptcha_client_key": "yc_cn_only_777"})
    sec_path = tmp_path / "secrets.json"
    sec_data = json.loads(sec_path.read_text(encoding="utf-8"))
    sec_data["settings"]["yescaptcha_api_base"] = "https://api.yescaptcha.com"
    sec_path.write_text(json.dumps(sec_data), encoding="utf-8")

    st_mismatch = store4.get_settings()
    assert st_mismatch["has_yescaptcha_key"] is False
    assert st_mismatch["yescaptcha_key_status"] == "base_mismatch"
    assert st_mismatch["yescaptcha_key_bound_base"] == "https://cn.yescaptcha.com"
    assert st_mismatch["masked_yescaptcha_key"] == ""

    # Restoring the bound API Base recovers `configured` cleanly.
    st_recovered = store4.update_settings({"yescaptcha_api_base": "https://cn.yescaptcha.com"})
    assert st_recovered["has_yescaptcha_key"] is True
    assert st_recovered["yescaptcha_key_status"] == "configured"
    assert st_recovered["yescaptcha_key_bound_base"] == ""
    assert store4.get_yescaptcha_client_key(api_base="https://cn.yescaptcha.com") == "yc_cn_only_777"


def test_settings_store_encrypts_masks_and_clears_yescaptcha_key(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path)
    initial = store.get_settings()
    assert initial["yescaptcha_api_base"] == "https://api.yescaptcha.com"
    assert initial["has_yescaptcha_key"] is False

    updated = store.update_settings(
        {"yescaptcha_api_base": "https://api.yescaptcha.com/createTask", "yescaptcha_client_key": "abcdef1234567890"}
    )
    assert updated["yescaptcha_api_base"] == "https://api.yescaptcha.com"
    assert updated["has_yescaptcha_key"] is True
    assert updated["masked_yescaptcha_key"] == "abcd...7890"
    assert "abcdef1234567890" not in str(updated)
    assert store.get_yescaptcha_client_key() == "abcdef1234567890"

    # Stored on disk encrypted with v1: prefix, never plaintext.
    raw_file = (tmp_path / "secrets.json").read_text(encoding="utf-8")
    assert "abcdef1234567890" not in raw_file
    assert '"v1:' in raw_file

    # Changing API Base without supplying a new key or clearing the old key is rejected (key-domain binding).
    with pytest.raises(ValueError, match="绑定原服务地址"):
        store.update_settings({"yescaptcha_api_base": "https://other.yescaptcha.com"})
    assert store.get_settings()["yescaptcha_api_base"] == "https://api.yescaptcha.com"

    # Empty api_base resets cleanly to default when already bound to default; unsafe api_base is rejected.
    reset_base = store.update_settings({"yescaptcha_api_base": ""})
    assert reset_base["yescaptcha_api_base"] == "https://api.yescaptcha.com"
    with pytest.raises(YesCaptchaError):
        store.update_settings({"yescaptcha_api_base": "http://gateway:18080"})

    # P1-1: Clearing with ONLY `clear_yescaptcha_client_key: True` (frontend payload shape) must clear the key!
    cleared = store.update_settings({"clear_yescaptcha_client_key": True})
    assert cleared["has_yescaptcha_key"] is False
    assert cleared["masked_yescaptcha_key"] == ""
    assert store.get_yescaptcha_client_key() == ""
    assert store.get_yescaptcha_key_api_base() == ""

    # Same fix for `clear_icloud_prime_token: True` without `icloud_prime_token` key.
    store.update_settings({"icloud_prime_token": "tok_icloud_123456"})
    assert store.get_icloud_prime_token() == "tok_icloud_123456"
    cleared_ic = store.update_settings({"clear_icloud_prime_token": True})
    assert cleared_ic["has_icloud_prime_token"] is False
    assert store.get_icloud_prime_token() == ""


def test_yescaptcha_settings_and_test_api_routes(tmp_path: Path) -> None:
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    app = create_workbench_app(data_dir=tmp_path)
    anon = TestClient(app)
    assert anon.post("/api/system/yescaptcha/test").status_code == 401

    client = TestClient(app)
    assert client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword123!"}).status_code == 200

    # Unsafe or malformed api_base returns 400 consistently on both settings save and test endpoint (never 500).
    for bad_base in ("http://127.0.0.1:8080", "https://[::1", "https://[bad]"):
        assert client.put("/api/system/settings", json={"yescaptcha_api_base": bad_base}).status_code == 400
        assert (
            client.post(
                "/api/system/yescaptcha/test",
                json={"api_base": bad_base, "client_key": "k"},
            ).status_code
            == 400
        )
    assert (
        client.post(
            "/api/system/yescaptcha/test",
            json={"api_base": "http://169.254.169.254/latest", "client_key": "k"},
        ).status_code
        == 400
    )

    # Save custom base + key.
    r_save = client.put(
        "/api/system/settings",
        json={"yescaptcha_api_base": "https://cn.yescaptcha.com", "yescaptcha_client_key": "yc_cn_secret_987654"},
    )
    assert r_save.status_code == 200
    assert r_save.json()["settings"]["has_yescaptcha_key"] is True
    assert r_save.json()["settings"]["yescaptcha_api_base"] == "https://cn.yescaptcha.com"

    # Testing with no body (or matching saved base) uses the stored bound key.
    seen_targets: list[tuple[str, str]] = []

    async def _fake_get_balance(self: YesCaptchaClient) -> dict[str, Any]:
        seen_targets.append((self.api_base, self.client_key))
        return {"ok": True, "balance": 0}

    with patch("host.yescaptcha.YesCaptchaClient.get_balance", new=_fake_get_balance):
        r_test_saved = client.post("/api/system/yescaptcha/test")
        assert r_test_saved.status_code == 200 and r_test_saved.json() == {"ok": True, "balance": 0}
        assert seen_targets == [("https://cn.yescaptcha.com", "yc_cn_secret_987654")]

        # P1: Changing API Base without entering a new key MUST NOT send the saved key to another domain!
        seen_targets.clear()
        r_cross_domain = client.post(
            "/api/system/yescaptcha/test",
            json={"api_base": "https://other.yescaptcha.com"},
        )
        assert r_cross_domain.status_code == 400
        assert "绑定原服务地址" in r_cross_domain.json()["detail"]
        assert seen_targets == []

        # P2-3: Clearing API Base (`""`) in test resolves to DEFAULT_API_BASE (same as save), NOT old custom base!
        r_empty_base_no_key = client.post("/api/system/yescaptcha/test", json={"api_base": ""})
        assert r_empty_base_no_key.status_code == 400
        assert seen_targets == []

        # Supplying a new key alongside `api_base: ""` tests DEFAULT_API_BASE (matching what save will persist).
        r_empty_base_new_key = client.post(
            "/api/system/yescaptcha/test",
            json={"api_base": "", "client_key": "yc_default_key_123"},
        )
        assert r_empty_base_new_key.status_code == 200
        assert seen_targets == [("https://api.yescaptcha.com", "yc_default_key_123")]

    # Saving a different API Base without a new key or clearing is also rejected with 400.
    r_rebind_blocked = client.put(
        "/api/system/settings",
        json={"yescaptcha_api_base": "https://other.yescaptcha.com"},
    )
    assert r_rebind_blocked.status_code == 400

    # Frontend clear-key request shape clears the key completely.
    r_clear = client.put("/api/system/settings", json={"clear_yescaptcha_client_key": True})
    assert r_clear.status_code == 200
    assert r_clear.json()["settings"]["has_yescaptcha_key"] is False


async def test_orchestrator_captcha_solve_external_reports_ok_false_on_inject_failure(tmp_path: Path) -> None:
    from host.agent_orchestrator import ActiveRunState, AgentOrchestrator

    store = HostStateStore(tmp_path)
    store.update_settings({"yescaptcha_client_key": "yc_test_12345678"})

    class _FailApplyDocker:
        async def sandbox_rpc(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "ok": False,
                "executed": [{"action": "inject_token", "ok": False, "error": "response field missing"}],
                "state": {"kind": "turnstile", "url": "https://example.org"},
            }

    orc = AgentOrchestrator(
        store=store,
        docker_mgr=_FailApplyDocker(),  # type: ignore[arg-type]
        mail_gw=None,  # type: ignore[arg-type]
        llm_gw=None,  # type: ignore[arg-type]
        event_broadcaster=lambda *_: None,
    )

    async def _fake_solve(**_kw: Any) -> dict[str, Any]:
        return {"ok": True, "token": "tok_demo", "task_id": "t1", "task_type": "TurnstileTaskProxyless", "elapsed_ms": 5.0}

    orig = orc.yescaptcha_client

    def _patched() -> YesCaptchaClient:
        c = orig()
        c.solve_token = _fake_solve  # type: ignore[method-assign]
        return c

    orc.yescaptcha_client = _patched  # type: ignore[method-assign]
    run = ActiveRunState(run_id="run_yc", title="t", provider_id="p1")

    res_fail = await orc._captcha_solve_external(
        run, "run_yc::default", {"kind": "turnstile", "website_url": "https://example.org", "website_key": "site_k"}
    )
    assert res_fail["ok"] is False
    assert res_fail["injected"] is False
    assert res_fail["reason"] == "inject_failed"

    class _CrashDocker:
        async def sandbox_rpc(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("sandbox unreachable")

    orc.docker_mgr = _CrashDocker()  # type: ignore[arg-type]
    res_crash = await orc._captcha_solve_external(
        run, "run_yc::default", {"kind": "turnstile", "website_url": "https://example.org", "website_key": "site_k"}
    )
    assert res_crash["ok"] is False
    assert res_crash["injected"] is False
    assert res_crash["reason"] == "inject_error"


def test_captcha_frame_driver_validation_and_probe_sitekey_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import types

    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object, "Locator": object},
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    from sandbox import captcha_frame_driver, path_guard

    with pytest.raises(captcha_frame_driver.CaptchaDriverError, match="内部验证码服务通道"):
        captcha_frame_driver._validate([{"action": "inject_token", "token": "tok", "kind": "turnstile"}])
    assert captcha_frame_driver._validate(
        [{"action": "inject_token", "token": "tok", "kind": "turnstile"}], allow_token_injection=True
    ) == [
        {"action": "inject_token", "token": "tok", "kind": "turnstile"}
    ]
    with pytest.raises(captcha_frame_driver.CaptchaDriverError, match="非空"):
        captcha_frame_driver._validate([{"action": "inject_token", "token": ""}], allow_token_injection=True)
    with pytest.raises(captcha_frame_driver.CaptchaDriverError, match="上限"):
        captcha_frame_driver._validate([{"action": "inject_token", "token": "x" * 12001}], allow_token_injection=True)

    assert captcha_frame_driver.sitekey_from_src("https://www.google.com/recaptcha/api2/bframe?k=KEY_Q") == "KEY_Q"
    assert captcha_frame_driver.sitekey_from_src("https://newassets.hcaptcha.com/captcha/v1/#sitekey=KEY_F") == "KEY_F"

    class _FakeLocator:
        def __init__(self, *, visible: bool = False, count: int = 0, attrs: dict[str, str] | None = None) -> None:
            self._visible = visible
            self._count = count
            self._attrs = attrs or {}
            self.first = self

        def nth(self, _i: int) -> "_FakeLocator":
            return self

        async def wait_for(self, **_kw: Any) -> None:
            if not self._visible:
                raise TimeoutError("not visible")

        async def count(self) -> int:
            return self._count

        async def is_visible(self) -> bool:
            return self._visible

        async def inner_text(self) -> str:
            return ""

        async def bounding_box(self) -> dict[str, int]:
            return {"x": 0, "y": 0, "width": 300, "height": 300}

        async def get_attribute(self, name: str) -> str | None:
            return self._attrs.get(name)

        def locator(self, _sel: str) -> "_FakeLocator":
            return _FakeLocator()

    class _FakePage:
        def __init__(self, *, has_bframe: bool) -> None:
            self.url = "https://example.org/signup"
            self._has_bframe = has_bframe

        def locator(self, sel: str) -> _FakeLocator:
            if sel == captcha_frame_driver.BFRAME_SELECTOR and self._has_bframe:
                return _FakeLocator(
                    visible=True,
                    count=1,
                    attrs={"src": "https://www.google.com/recaptcha/api2/bframe?k=6Le_BFRAME_KEY"},
                )
            if sel == "[data-sitekey]":
                return _FakeLocator(visible=False, count=1, attrs={"data-sitekey": "6Le_ATTR_KEY"})
            return _FakeLocator()

        def frame_locator(self, _sel: str) -> _FakeLocator:
            return _FakeLocator()

        async def screenshot(self, **_kw: Any) -> bytes:
            return b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x64\x00\x64\xff\xd9"

    root = tmp_path.resolve()
    (root / "tmp").mkdir()
    monkeypatch.setattr(path_guard, "SANDBOX_ROOT", root)

    st_bframe = asyncio.run(captcha_frame_driver.probe(_FakePage(has_bframe=True), "run_p1"))  # type: ignore[arg-type]
    assert st_bframe["kind"] == "recaptcha_challenge"
    assert st_bframe["sitekey"] == "6Le_BFRAME_KEY"

    st_none = asyncio.run(captcha_frame_driver.probe(_FakePage(has_bframe=False), "run_p2"))  # type: ignore[arg-type]
    assert st_none["kind"] == "none"
    assert st_none["sitekey"] == "6Le_ATTR_KEY"

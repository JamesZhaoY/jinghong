"""Unit and FastAPI router tests for Live Browser Network Inspector & One-Click Reverse."""

from __future__ import annotations

import asyncio
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from host.network_inspector import (
    REDACTED_PLACEHOLDER,
    build_curl_snippet,
    build_httpx_snippet,
    build_reverse_prompt,
    fetch_live_network_entries,
    redact_body,
    redact_headers,
    redact_url,
)
from host.routes._ctx import AppContext
from host.routes.network_inspector import build_network_inspector_router


class _FakeStore:
    def __init__(
        self,
        vault_pairs: list[tuple[str, str]] | None = None,
        provider_pairs: list[tuple[str, str]] | None = None,
    ) -> None:
        self._vault_pairs = list(vault_pairs or [])
        self._provider_pairs = list(provider_pairs or [])

    def get_vault_secret_pairs(self) -> list[tuple[str, str]]:
        return list(self._vault_pairs)

    def get_provider_secret_pairs(self) -> list[tuple[str, str]]:
        return list(self._provider_pairs)


class _FakeWatchdog:
    def __init__(self, known: list[tuple[str, str]] | None = None) -> None:
        self._known = list(known or [])

    def collect_known_secrets(self) -> list[tuple[str, str]]:
        return list(self._known)


def _make_ctx(docker_mgr, store=None, watchdog=None) -> AppContext:
    return AppContext(
        store=store,
        cleanup_lock=asyncio.Lock(),
        hub=None,
        docker_mgr=docker_mgr,
        mail_gw=None,
        watchdog=watchdog,
        llm_gw=None,
        remote_approval=None,
        orchestrator=None,
        feishu_callback=None,
        feishu_ws=None,
        source_runner=None,
        rea_provisioner=None,
        rea_tools_provisioner=None,
        camoucat_provisioner=None,
        chrome_provisioner=None,
        app_updater=None,
        auth=None,
        web_dir=Path("."),
        image_exts=set(),
        spawn_bg_task=lambda coro: asyncio.create_task(coro),
        get_novnc_http_client=lambda: None,
        resolve_sandbox_host_path=lambda p: (Path(p), ""),
        format_hex_preview=lambda b: "",
        clear_workspace=lambda: 0,
        build_zip_archive_bytes=lambda: (b"", {}),
        safe_archive_filename=lambda n: n,
    )


def _build_test_client(docker_mgr, store=None, watchdog=None) -> TestClient:
    app = FastAPI()
    app.include_router(build_network_inspector_router(_make_ctx(docker_mgr, store=store, watchdog=watchdog)))
    return TestClient(app)


# ---------------------------------------------------------------------------
# Redaction tests
# ---------------------------------------------------------------------------

def test_redact_headers_masks_sensitive_headers_preserving_names():
    raw = {
        "Authorization": "Bearer super_secret_jwt_token_value",
        "Cookie": "sid=abc123456789; theme=dark",
        "Set-Cookie": "session_id=xyz987654321; HttpOnly; Secure",
        "X-Api-Key": "ak_live_9988776655",
        "X-Auth-Token": "tok_internal_445566",
        "Proxy-Authorization": "Basic dXNlcjpwYXNz",
        "X-Csrf-Token": "csrf_secret_123456",
        "Content-Type": "application/json",
        "X-Signature": "sig_abc123",
    }
    redacted = redact_headers(raw)

    assert redacted["Authorization"] == REDACTED_PLACEHOLDER
    assert redacted["Cookie"] == REDACTED_PLACEHOLDER
    assert redacted["Set-Cookie"] == REDACTED_PLACEHOLDER
    assert redacted["X-Api-Key"] == REDACTED_PLACEHOLDER
    assert redacted["X-Auth-Token"] == REDACTED_PLACEHOLDER
    assert redacted["Proxy-Authorization"] == REDACTED_PLACEHOLDER
    assert redacted["X-Csrf-Token"] == REDACTED_PLACEHOLDER
    # Non-sensitive structural & reverse-engineering headers preserved
    assert redacted["Content-Type"] == "application/json"
    assert redacted["X-Signature"] == "sig_abc123"


def test_redact_url_masks_userinfo_and_sensitive_query_params():
    url = (
        "https://alice:topsecretpass@api.example.com/v1/orders"
        "?page=2&access_token=eyJabc123&api_key=key_9999&filter=a,b&secret=shhh"
    )
    cleaned = redact_url(url)

    assert "topsecretpass" not in cleaned
    assert "eyJabc123" not in cleaned
    assert "key_9999" not in cleaned
    assert "shhh" not in cleaned
    assert "page=2" in cleaned
    assert "filter=a,b" in cleaned
    assert f"access_token={REDACTED_PLACEHOLDER}" in cleaned
    assert f"api_key={REDACTED_PLACEHOLDER}" in cleaned
    assert f"secret={REDACTED_PLACEHOLDER}" in cleaned


def test_redact_body_scrubs_json_and_form_secrets():
    json_body = (
        '{"username":"demo","password":"MyPassword!123","nested":{"refresh_token":"rt_999999"},'
        '"note":"Bearer abcdef1234567890"}'
    )
    clean_json = redact_body(json_body)
    assert "MyPassword!123" not in clean_json
    assert "rt_999999" not in clean_json
    assert "abcdef1234567890" not in clean_json
    assert '"username": "demo"' in clean_json
    assert REDACTED_PLACEHOLDER in clean_json

    form_body = "grant_type=password&username=demo&client_secret=cs_live_123456&password=pw_xyz"
    clean_form = redact_body(form_body)
    assert "cs_live_123456" not in clean_form
    assert "pw_xyz" not in clean_form
    assert "grant_type=password" in clean_form
    assert f"client_secret={REDACTED_PLACEHOLDER}" in clean_form


@pytest.mark.asyncio
async def test_fetch_live_network_entries_scrubs_vault_and_watchdog_secrets():
    vault_secret = "VaultTopSecret_987654321"
    provider_secret = "ProviderKey_XYZ7890123"
    watchdog_secret = "WatchdogCookie_QWE456789"

    sandbox_resp = {
        "total_captured": 1,
        "matched_count": 1,
        "matches": [
            {
                "entry_index": 7,
                "method": "POST",
                "url": f"https://target.example.com/api/checkout?ref={vault_secret}&token=raw_q_tok",
                "status": 200,
                "mime_type": "application/json",
                "time_ms": 84.3,
                "request_body_preview": f'{{"memo":"{vault_secret}","partner":"{provider_secret}","password":"p1"}}',
                "response_preview": f'{{"ok":true,"trace":"{watchdog_secret}"}}',
                "token_origins": [
                    {
                        "target": "header:Authorization",
                        "origin_entry_index": 2,
                        "origin_url": f"https://target.example.com/login?token={vault_secret}",
                        "origin_method": "POST",
                        "found_in": "response.body",
                    }
                ],
                "templates": {
                    "protocol_http_request_args": {
                        "method": "POST",
                        "url": f"https://target.example.com/api/checkout?ref={vault_secret}&token=raw_q_tok",
                        "headers": {
                            "Authorization": f"Bearer {vault_secret}",
                            "X-Api-Key": provider_secret,
                            "X-Custom-Echo": provider_secret,
                            "Content-Type": "application/json",
                        },
                        "cookies": {
                            "session_id": watchdog_secret,
                        },
                    }
                },
            }
        ],
    }

    docker_mgr = SimpleNamespace(sandbox_rpc=AsyncMock(return_value=sandbox_resp))
    store = _FakeStore(
        vault_pairs=[("cred_1", vault_secret)],
        provider_pairs=[("prov_openai", provider_secret)],
    )
    watchdog = _FakeWatchdog(known=[("cookie:session", watchdog_secret)])

    res = await fetch_live_network_entries(
        docker_mgr,
        store,
        watchdog,
        session_id="run_1::default",
        entry_index=7,
    )

    assert res["active"] is True
    detail = res["detail"]
    assert detail is not None
    serialized = str(res)
    assert vault_secret not in serialized
    assert provider_secret not in serialized
    assert watchdog_secret not in serialized
    assert "raw_q_tok" not in serialized
    assert detail["request_headers"]["Authorization"] == REDACTED_PLACEHOLDER
    assert detail["request_headers"]["X-Api-Key"] == REDACTED_PLACEHOLDER
    assert detail["request_headers"]["Cookie"] == REDACTED_PLACEHOLDER
    assert detail["cookies"]["session_id"] == REDACTED_PLACEHOLDER
    assert "{{vault:cred_1}}" in detail["url"] or REDACTED_PLACEHOLDER in detail["url"]
    assert "{{vault:prov_openai}}" in detail["request_headers"]["X-Custom-Echo"]
    assert "{{vault:cookie:session}}" in detail["response_body"]


# ---------------------------------------------------------------------------
# Snippet & prompt generation tests
# ---------------------------------------------------------------------------

def test_build_curl_snippet_shell_escaping_and_header_filtering():
    entry = {
        "entry_index": 3,
        "method": "POST",
        "url": "https://api.example.com/v1/o'connor?q=it's&api_key=leak123",
        "request_headers": {
            ":authority": "api.example.com",
            ":method": "POST",
            ":path": "/v1/o'connor",
            ":scheme": "https",
            "Host": "api.example.com",
            "Content-Length": "42",
            "Connection": "keep-alive",
            "Accept-Encoding": "gzip, deflate, br",
            "Content-Type": "application/json",
            "Authorization": "Bearer secret_raw_value",
            "Cookie": "sid=supersecret",
            "X-Sign": "sig'val",
        },
        "request_body": '{"msg":"it\'s a test","password":"pw123"}',
    }

    snippet = build_curl_snippet(entry)

    # Pseudo-headers and volatile transport headers must be stripped
    assert ":authority" not in snippet
    assert ":method" not in snippet
    assert ":path" not in snippet
    assert ":scheme" not in snippet
    assert "Content-Length" not in snippet
    assert "Host:" not in snippet
    assert "Connection:" not in snippet
    assert "Accept-Encoding:" not in snippet

    # Secrets must be redacted
    assert "secret_raw_value" not in snippet
    assert "supersecret" not in snippet
    assert "leak123" not in snippet
    assert "pw123" not in snippet
    assert "Authorization: <REDACTED>" in snippet
    assert "Cookie: <REDACTED>" in snippet

    # Verify POSIX shell parsing succeeds cleanly despite single quotes in URL, header, and body
    single_line = snippet.replace(" \\\n  ", " ")
    tokens = shlex.split(single_line)
    assert tokens[0] == "curl"
    assert "-X" in tokens and "POST" in tokens
    assert "--data-raw" in tokens
    assert any("o'connor" in t for t in tokens)
    assert any("it's a test" in t for t in tokens)
    assert any("X-Sign: sig'val" == t for t in tokens)


def test_build_httpx_snippet_valid_python_for_json_and_non_json():
    json_entry = {
        "entry_index": 10,
        "method": "POST",
        "url": "https://api.example.com/v1/submit",
        "request_headers": {
            ":authority": "api.example.com",
            "Content-Length": "99",
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": "Bearer secret_abc",
            "X-Trace": "t-1",
        },
        "request_body": '{"flag": true, "empty": null, "count": 3, "note": "it\'s json"}',
    }
    json_code = build_httpx_snippet(json_entry)
    compile(json_code, "<test_json>", "exec")
    assert "with httpx.Client(follow_redirects=True, timeout=20.0) as client:" in json_code
    assert "json=payload" in json_code
    assert "content=" not in json_code
    assert ":authority" not in json_code
    assert "Content-Length" not in json_code
    assert "secret_abc" not in json_code
    assert "'Authorization': '<REDACTED>'" in json_code

    form_entry = {
        "entry_index": 11,
        "method": "POST",
        "url": "https://api.example.com/v1/login",
        "request_headers": {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Api-Key": "ak_secret_value",
        },
        "request_body": "user=alice&password=plain_password&note=o'neil",
    }
    form_code = build_httpx_snippet(form_entry)
    compile(form_code, "<test_form>", "exec")
    assert "with httpx.Client(follow_redirects=True, timeout=20.0) as client:" in form_code
    assert "content=body" in form_code
    assert "json=" not in form_code
    assert "ak_secret_value" not in form_code
    assert "plain_password" not in form_code

    get_entry = {
        "entry_index": 12,
        "method": "GET",
        "url": "https://api.example.com/v1/items?page=1",
        "request_headers": {"Accept": "application/json"},
        "request_body": "",
    }
    get_code = build_httpx_snippet(get_entry)
    compile(get_code, "<test_get>", "exec")
    assert "json=" not in get_code
    assert "content=" not in get_code


def test_build_reverse_prompt_contains_structured_context_and_redacts_secrets():
    entry = {
        "entry_index": 42,
        "method": "POST",
        "url": "https://shop.example.com/api/v2/sign-order?token=tok_leak",
        "status": 200,
        "mime_type": "application/json",
        "resource_type": "fetch",
        "time_ms": 128.5,
        "request_headers": {
            "Authorization": "Bearer secret_bearer_999",
            "X-Sign": "f4c9a12b",
            "Content-Type": "application/json",
        },
        "request_body": '{"sku":"A100","timestamp":1710000000,"password":"hidden_pw"}',
        "response_body": '{"code":0,"order_id":"ORD-888"}',
        "token_origins": [
            {
                "target": "header:Authorization",
                "origin_entry_index": 5,
                "origin_url": "https://shop.example.com/api/v2/auth",
                "origin_method": "POST",
                "found_in": "response.body",
            }
        ],
    }

    prompt = build_reverse_prompt(
        entry,
        session_id="run_demo::default",
        user_goal="逆向 X-Sign 签名算法并复现下单接口",
    )

    assert "#42" in prompt
    assert "run_demo::default" in prompt
    assert "POST https://shop.example.com/api/v2/sign-order?token=<REDACTED>" in prompt
    assert "X-Sign: f4c9a12b" in prompt
    assert "Authorization: <REDACTED>" in prompt
    assert "ORD-888" in prompt
    assert "逆向 X-Sign 签名算法并复现下单接口" in prompt
    assert "browser_search_network(entry_index=42)" in prompt
    assert "REA" in prompt
    assert "secret_bearer_999" not in prompt
    assert "tok_leak" not in prompt
    assert "hidden_pw" not in prompt


# ---------------------------------------------------------------------------
# Inactive browser & resource_type filtering tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_live_network_entries_handles_inactive_browser_gracefully():
    docker_mgr = SimpleNamespace(
        sandbox_rpc=AsyncMock(
            side_effect=RuntimeError("Gateway/Sandbox error (500): 当前没有运行的浏览器抓包实例 (run_1::default)")
        )
    )
    res = await fetch_live_network_entries(
        docker_mgr,
        None,
        None,
        session_id="run_1::default",
    )
    assert res["active"] is False
    assert res["session_id"] == "run_1::default"
    assert res["total"] == 0
    assert res["entries"] == []
    assert res["detail"] is None
    assert res["message"]


@pytest.mark.asyncio
async def test_fetch_live_network_entries_filters_by_resource_type():
    sandbox_resp = {
        "total_captured": 3,
        "matched_count": 3,
        "matches": [
            {
                "entry_index": 1,
                "method": "GET",
                "url": "https://app.example.com/",
                "status": 200,
                "mime_type": "text/html; charset=utf-8",
                "time_ms": 20,
            },
            {
                "entry_index": 2,
                "method": "GET",
                "url": "https://app.example.com/static/app.js",
                "status": 200,
                "mime_type": "application/javascript",
                "time_ms": 15,
            },
            {
                "entry_index": 3,
                "method": "POST",
                "url": "https://app.example.com/api/list",
                "status": 200,
                "mime_type": "application/json",
                "time_ms": 45,
            },
        ],
    }
    docker_mgr = SimpleNamespace(sandbox_rpc=AsyncMock(return_value=sandbox_resp))

    only_scripts = await fetch_live_network_entries(
        docker_mgr, None, None, session_id="s1", resource_type="script"
    )
    assert only_scripts["active"] is True
    assert [e["entry_index"] for e in only_scripts["entries"]] == [2]
    assert only_scripts["entries"][0]["resource_type"] == "script"

    only_xhr = await fetch_live_network_entries(
        docker_mgr, None, None, session_id="s1", resource_type="xhr"
    )
    assert [e["entry_index"] for e in only_xhr["entries"]] == [3]

    only_doc = await fetch_live_network_entries(
        docker_mgr, None, None, session_id="s1", resource_type="document"
    )
    assert [e["entry_index"] for e in only_doc["entries"]] == [1]


# ---------------------------------------------------------------------------
# FastAPI Router TestClient tests
# ---------------------------------------------------------------------------

def test_router_get_network_inactive_returns_200_gracefully():
    docker_mgr = SimpleNamespace(
        sandbox_rpc=AsyncMock(
            side_effect=RuntimeError("Gateway/Sandbox error (500): 当前没有运行的浏览器抓包实例 (r1::default)")
        )
    )
    client = _build_test_client(docker_mgr)

    resp = client.get("/api/browser/network", params={"run_id": "r1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["active"] is False
    assert data["session_id"] == "r1::default"
    assert data["total"] == 0
    assert data["entries"] == []
    assert data["detail"] is None


def test_router_list_detail_export_and_reverse_prompt_end_to_end():
    vault_secret = "VaultSecretForRouter_556677"

    async def fake_sandbox_rpc(method: str, subpath: str, *, json_body=None, params=None, timeout=15.0):
        assert method == "POST"
        assert subpath == "browser/network-search"
        assert json_body["session_id"] == "run_42::worker1"
        idx = json_body.get("entry_index", -1)
        if idx == 999:
            return {"total_captured": 2, "matched_count": 0, "matches": []}
        entry = {
            "entry_index": 5,
            "method": "POST",
            "url": f"https://api.example.com/v1/order?api_key=raw_key&tag={vault_secret}",
            "status": 201,
            "mime_type": "application/json",
            "time_ms": 63.5,
            "request_body_preview": '{"item":"book","qty":2}',
            "response_preview": '{"order_id":"ord_123"}',
            "templates": {
                "protocol_http_request_args": {
                    "method": "POST",
                    "url": f"https://api.example.com/v1/order?api_key=raw_key&tag={vault_secret}",
                    "headers": {
                        "Authorization": "Bearer secret_header_token",
                        "Content-Type": "application/json",
                        "X-Sign": "abc999",
                    },
                    "cookies": {"sid": "cookie_val_secret"},
                }
            },
        }
        return {"total_captured": 2, "matched_count": 1, "matches": [entry]}

    docker_mgr = SimpleNamespace(sandbox_rpc=fake_sandbox_rpc)
    store = _FakeStore(vault_pairs=[("cred_42", vault_secret)])
    client = _build_test_client(docker_mgr, store=store)

    # 1. List endpoint
    r_list = client.get(
        "/api/browser/network",
        params={"run_id": "run_42", "browser_id": "worker1", "q": "order", "limit": 50},
    )
    assert r_list.status_code == 200
    list_data = r_list.json()
    assert list_data["active"] is True
    assert list_data["total"] == 1
    assert list_data["entries"][0]["entry_index"] == 5
    assert list_data["entries"][0]["status"] == 201
    assert vault_secret not in str(list_data)
    assert "raw_key" not in str(list_data)

    # 2. Detail via entry_index
    r_detail = client.get(
        "/api/browser/network",
        params={"run_id": "run_42", "browser_id": "worker1", "entry_index": 5},
    )
    assert r_detail.status_code == 200
    detail = r_detail.json()["detail"]
    assert detail["request_headers"]["Authorization"] == REDACTED_PLACEHOLDER
    assert detail["request_headers"]["Cookie"] == REDACTED_PLACEHOLDER
    assert detail["request_headers"]["X-Sign"] == "abc999"

    # 3. Export cURL snippet
    r_curl = client.post(
        "/api/browser/network/export-snippet",
        json={"run_id": "run_42", "browser_id": "worker1", "entry_index": 5, "format": "curl"},
    )
    assert r_curl.status_code == 200
    curl_data = r_curl.json()
    assert curl_data["format"] == "curl"
    assert "curl -X POST" in curl_data["snippet"]
    assert "secret_header_token" not in curl_data["snippet"]
    assert "cookie_val_secret" not in curl_data["snippet"]
    assert vault_secret not in curl_data["snippet"]

    # 4. Export httpx snippet (must compile!)
    r_httpx = client.post(
        "/api/browser/network/export-snippet",
        json={"run_id": "run_42", "browser_id": "worker1", "entry_index": 5, "format": "httpx"},
    )
    assert r_httpx.status_code == 200
    httpx_data = r_httpx.json()
    assert httpx_data["format"] == "httpx"
    compile(httpx_data["snippet"], "<router_httpx>", "exec")
    assert "json=payload" in httpx_data["snippet"]
    assert "secret_header_token" not in httpx_data["snippet"]

    # 5. Reverse prompt
    r_prompt = client.post(
        "/api/browser/network/reverse-prompt",
        json={
            "run_id": "run_42",
            "browser_id": "worker1",
            "entry_index": 5,
            "goal": "分析 X-Sign 生成逻辑",
        },
    )
    assert r_prompt.status_code == 200
    prompt_data = r_prompt.json()
    assert prompt_data["method"] == "POST"
    assert prompt_data["status"] == 201
    assert "分析 X-Sign 生成逻辑" in prompt_data["prompt"]
    assert "secret_header_token" not in prompt_data["prompt"]
    assert vault_secret not in prompt_data["prompt"]
    assert "summary" in prompt_data and "POST" in prompt_data["summary"]

    # 6. Missing entry_index returns 404
    r_missing = client.post(
        "/api/browser/network/reverse-prompt",
        json={"run_id": "run_42", "browser_id": "worker1", "entry_index": 999},
    )
    assert r_missing.status_code == 404

    # 7. Limit out-of-range validation
    r_bad_limit = client.get("/api/browser/network", params={"run_id": "run_42", "limit": 500})
    assert r_bad_limit.status_code == 422

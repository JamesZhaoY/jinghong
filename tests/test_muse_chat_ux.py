"""Tests for Muse-style chat interaction backend APIs, browser preview cache, and security fixes."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState
from host.app import create_workbench_app
from host.usage import normalize_usage

# Minimal valid JPEG SOI + EOI marker bytes for preview cache testing.
TINY_JPEG_1 = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
TINY_JPEG_2 = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x02\x00\x02\x00\x00\xff\xd9"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        yield client, app.state.store, app.state.orchestrator


def test_single_proposal_get_and_inline_approve_reject(env) -> None:
    client, store, _ = env

    doc_prop = store.create_proposal(
        kind="document",
        site="acme.example",
        title="Acme 登录签名分析",
        summary="核心签名逻辑为 HMAC-SHA256。",
        payload={
            "site": "acme.example",
            "title": "Acme 登录签名分析",
            "summary": "核心签名逻辑为 HMAC-SHA256。",
            "body_md": "## 核心实现\n\n```python\nprint('ok')\n```\n",
            "tags": ["sign", "auth"],
            "confidence": "high",
        },
        run_id="run_muse_prop1",
    )
    cred_prop = store.create_proposal(
        kind="credential",
        site="acme.example",
        title="Acme 测试账号",
        summary="测试环境凭据",
        payload={
            "site": "acme.example",
            "kind": "account",
            "label": "Acme 测试账号",
            "account": "qa@acme.example",
            "note": "仅用于测试",
        },
        secret="SuperSecretPass!99",
        run_id="run_muse_prop1",
    )

    assert client.get("/api/proposals/prop_nonexistent").status_code == 404

    r_doc = client.get(f"/api/proposals/{doc_prop['id']}")
    assert r_doc.status_code == 200
    p_doc = r_doc.json()["proposal"]
    assert p_doc["id"] == doc_prop["id"]
    assert p_doc["status"] == "pending"
    assert isinstance(p_doc["payload"], dict)
    assert "HMAC-SHA256" in p_doc["payload"]["summary"]
    assert "print('ok')" in p_doc["payload"]["body_md"]

    r_cred = client.get(f"/api/proposals/{cred_prop['id']}")
    assert r_cred.status_code == 200
    assert "SuperSecretPass!99" not in r_cred.text
    p_cred = r_cred.json()["proposal"]
    assert p_cred["has_secret"] is True
    assert p_cred["secret_masked"]

    r_bad_hash = client.post(
        f"/api/proposals/{doc_prop['id']}/approve",
        json={"expected_hash": "0" * 64, "note": ""},
    )
    assert r_bad_hash.status_code == 409

    r_ok = client.post(
        f"/api/proposals/{doc_prop['id']}/approve",
        json={"expected_hash": p_doc["content_hash"], "note": ""},
    )
    assert r_ok.status_code == 200
    approved = r_ok.json()["proposal"]
    assert approved["status"] == "approved"
    assert approved["target_id"].startswith("doc_")

    # Duplicate approve returns 400.
    r_dup = client.post(
        f"/api/proposals/{doc_prop['id']}/approve",
        json={"expected_hash": p_doc["content_hash"], "note": ""},
    )
    assert r_dup.status_code == 400

    r_bad_rej = client.post(
        f"/api/proposals/{cred_prop['id']}/reject",
        json={"expected_hash": "0" * 64, "note": "版本冲突测试"},
    )
    assert r_bad_rej.status_code == 409
    r_rej = client.post(
        f"/api/proposals/{cred_prop['id']}/reject",
        json={"expected_hash": p_cred["content_hash"], "note": "不需要保存该测试账号"},
    )
    assert r_rej.status_code == 200
    assert r_rej.json()["proposal"]["status"] == "rejected"
    assert r_rej.json()["proposal"]["review_note"] == "不需要保存该测试账号"


def test_browser_preview_cache_redaction_headers_refresh_and_validation(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store, orch = env

    # Validation: "::" run_id -> 400; nonexistent run_id -> 404.
    assert client.get("/api/agent/runs/run_real::default/browser-preview").status_code == 400
    assert client.get("/api/agent/runs/run_real::default/browser-frame").status_code == 400
    assert client.get("/api/agent/runs/run_does_not_exist/browser-preview").status_code == 404
    assert client.get("/api/agent/runs/run_does_not_exist/browser-frame").status_code == 404

    run_id = "run_muse_preview"
    run = ActiveRunState(run_id=run_id, title="preview", provider_id="p1")
    run.seen_vault_secrets["vault_secret_1"] = "MY_VAULT_SECRET_XYZ"
    orch.active_runs[run_id] = run

    emitted: list[tuple[str, dict[str, Any]]] = []
    orig_broadcast = orch._broadcast

    def _capture_broadcast(event: str, data: dict[str, Any]) -> None:
        emitted.append((event, data))
        orig_broadcast(event, data)

    monkeypatch.setattr(orch, "_broadcast", _capture_broadcast)

    # Initially empty.
    r_empty = client.get(f"/api/agent/runs/{run_id}/browser-preview")
    assert r_empty.status_code == 200
    assert r_empty.json()["preview"] is None
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").status_code == 404

    rpc_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def _fake_rpc(
        method: str, path: str, *, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        rpc_calls.append((method, path, params))
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"),
                "url": "https://acme.example/auth?token=tok_secret_999&v=MY_VAULT_SECRET_XYZ",
                "title": "Login MY_VAULT_SECRET_XYZ",
            }
        if path == "health":
            return {"browser_sessions": {}}
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc))

    meta = asyncio.run(
        orch._capture_browser_preview(
            run,
            f"{run_id}::default",
            "default",
            action="在页面输入表单内容 MY_VAULT_SECRET_XYZ",
        )
    )
    assert meta is not None
    assert meta["has_image"] is True
    assert meta["active"] is True
    assert "MY_VAULT_SECRET_XYZ" not in meta["url"]
    assert "tok_secret_999" not in meta["url"]
    assert "MY_VAULT_SECRET_XYZ" not in meta["title"]
    assert "MY_VAULT_SECRET_XYZ" not in meta["action"]

    frame_events = [d for ev, d in emitted if ev == "agent_event" and d.get("kind") == "browser_frame"]
    assert len(frame_events) == 1
    assert "bytes" not in frame_events[0]
    assert "image_b64" not in frame_events[0]

    # /browser-frame returns raw JPEG with nosniff + sandbox CSP + no-store (P1-4).
    r_img = client.get(f"/api/agent/runs/{run_id}/browser-frame")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"] == "image/jpeg"
    assert "no-store" in r_img.headers.get("cache-control", "")
    assert r_img.headers.get("x-content-type-options") == "nosniff"
    assert "sandbox" in r_img.headers.get("content-security-policy", "")
    assert r_img.content == TINY_JPEG_1

    # P2-1: Transient screenshot timeout/error must preserve previous valid JPEG & URL.
    async def _fake_rpc_fail(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/screenshot":
            raise TimeoutError("shot timed out")
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc_fail))
    meta_after_fail = asyncio.run(
        orch._capture_browser_preview(run, f"{run_id}::default", "default", action="滚动浏览页面")
    )
    assert meta_after_fail is not None
    assert meta_after_fail["has_image"] is True
    assert "acme.example/auth" in meta_after_fail["url"]
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").content == TINY_JPEG_1

    # P1-2: Refresh MUST fail CLOSED when health fails or lacks browser_sessions dict.
    rpc_calls.clear()

    async def _fake_rpc_health_err(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_calls.append((method, path, None))
        if path == "health":
            raise RuntimeError("sandbox unreachable")
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc_health_err))
    assert client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1").status_code == 200
    assert [p for _, p, _ in rpc_calls] == ["health"]

    # Refresh when sandbox health shows NO running browser: must NOT call browser/screenshot,
    # flips active -> False, clears bytes, and broadcasts browser_closed.
    rpc_calls.clear()
    emitted.clear()
    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc))
    r_ref_idle = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r_ref_idle.status_code == 200
    assert r_ref_idle.json()["preview"]["active"] is False
    assert [p for _, p, _ in rpc_calls] == ["health"]
    assert any(d.get("kind") == "browser_closed" for _, d in emitted)

    # P1-5: Refresh matches legacy pre-v1.5.3 single-underscore sandbox key (`run_id_default`).
    async def _fake_rpc_legacy_live(
        method: str, path: str, *, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        rpc_calls.append((method, path, params))
        if path == "health":
            return {"browser_sessions": {f"{run_id}_default": {"running": True}}}
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(TINY_JPEG_2).decode("ascii"),
                "url": "https://acme.example/dashboard",
                "title": "Dashboard",
            }
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc_legacy_live))
    rpc_calls.clear()
    r_ref_live = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r_ref_live.status_code == 200
    p_live = r_ref_live.json()["preview"]
    assert p_live["active"] is True
    assert p_live["url"] == "https://acme.example/dashboard"
    assert [p for _, p, _ in rpc_calls] == ["health", "browser/screenshot"]
    assert rpc_calls[1][2] and rpc_calls[1][2]["session_id"] == f"{run_id}_default"
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").content == TINY_JPEG_2

    # P1-1: Store-wide vault secret redaction works even when run is NOT in active_runs.
    store.save_agent_run(run_id, title="persisted", provider_id="p1", status="completed", messages=[], events=[])
    store.create_vault_entry(
        site="acme.example",
        kind="api_key",
        label="k",
        account="a",
        secret="STORE_ONLY_SECRET_7788",
    )
    orch.active_runs.pop(run_id, None)
    meta_store_redacted = orch._store_browser_frame(
        run_id,
        "default",
        raw_bytes=TINY_JPEG_1,
        url="https://acme.example/cb?x=STORE_ONLY_SECRET_7788",
        title="Title STORE_ONLY_SECRET_7788",
        action="Action STORE_ONLY_SECRET_7788",
    )
    assert "STORE_ONLY_SECRET_7788" not in meta_store_redacted["url"]
    assert "STORE_ONLY_SECRET_7788" not in meta_store_redacted["title"]
    assert "STORE_ONLY_SECRET_7788" not in meta_store_redacted["action"]

    # P1-3: Vault lock purges all cached browser frames.
    r_lock = client.post("/api/vault/lock")
    assert r_lock.status_code == 200
    assert client.get(f"/api/agent/runs/{run_id}/browser-preview").json()["preview"] is None
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").status_code == 404


def test_non_jpeg_rejected_and_sensitive_taint_and_wait_for_human_guards(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _store, orch = env

    run_id = "run_muse_guards"
    run = ActiveRunState(run_id=run_id, title="guards", provider_id="p1")
    run.seen_vault_secrets["vault_1"] = "LONG_VAULT_SECRET_999999"
    orch.active_runs[run_id] = run

    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "_broadcast", lambda ev, data: emitted.append(data) if ev == "agent_event" else None)

    rpc_paths: list[str] = []

    async def _fake_rpc_html(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_paths.append(path)
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii"),
                "url": "https://acme.example/login",
                "title": "Login",
            }
        if path == "health":
            return {"browser_sessions": {f"{run_id}::default": {"running": True}}}
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc_html))

    # P1-4: Non-JPEG bytes from sandbox are rejected (never stored or served).
    # P1-1: Long >90 char URL with query secret does not leak prefix into action.
    long_secret_url = (
        "https://acme.example/oauth/callback/very/long/path/segment/here/for/testing?"
        "k=LONG_VAULT_SECRET_999999"
    )
    asyncio.run(orch._execute_tool(run, "browser_goto", {"url": long_secret_url}))
    meta = orch.get_browser_preview_meta(run_id, "default")
    assert meta is not None
    assert meta["has_image"] is False
    assert "LONG_VAULT" not in meta["action"]
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").status_code == 404

    # Switch mock to valid JPEG and seed frame.
    async def _fake_rpc_jpeg(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        rpc_paths.append(path)
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"),
                "url": "https://acme.example/login",
                "title": "Login",
            }
        if path == "health":
            return {"browser_sessions": {f"{run_id}::default": {"running": True}}}
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc_jpeg))
    asyncio.run(orch._execute_tool(run, "browser_goto", {"url": "https://acme.example/login"}))
    assert client.get(f"/api/agent/runs/{run_id}/browser-frame").status_code == 200

    # P1-3: Typing into sensitive field (#password) skips screenshot AND taints page so
    # subsequent click & manual refresh on the SAME URL do NOT call browser/screenshot.
    rpc_paths.clear()
    asyncio.run(orch._execute_tool(run, "browser_type", {"target": "#password", "text": "PlainPassword#777"}))
    assert rpc_paths == ["browser/type"]
    meta_t = orch.get_browser_preview_meta(run_id, "default")
    assert meta_t is not None and "PlainPassword#777" not in meta_t["action"]

    rpc_paths.clear()
    asyncio.run(orch._execute_tool(run, "browser_click", {"target": "#submit"}))
    assert rpc_paths == ["browser/click"]

    rpc_paths.clear()
    assert client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1").status_code == 200
    assert "browser/screenshot" not in rpc_paths

    # Navigating to a different path clears sensitive taint and resumes preview screenshots.
    rpc_paths.clear()
    asyncio.run(orch._execute_tool(run, "browser_goto", {"url": "https://acme.example/dashboard"}))
    assert "browser/screenshot" in rpc_paths

    # P2-2: POST /api/browser/close clears cached frames and broadcasts browser_closed.
    emitted.clear()
    r_close = client.post("/api/browser/close", json={"session_id": f"{run_id}::default", "run_id": run_id})
    assert r_close.status_code == 200
    assert orch.get_browser_preview_meta(run_id, "default") is None
    assert any(e.get("kind") == "browser_closed" and e.get("browser_id") == "default" for e in emitted)

    # P1-2: browser_wait_for_human on a run with NO active browser must NOT call browser/screenshot.
    async def _wait_no_browser() -> None:
        rpc_paths.clear()
        task = asyncio.create_task(orch._execute_tool(run, "browser_wait_for_human", {"reason": "需要确认"}))
        await asyncio.sleep(0.05)
        assert "browser/screenshot" not in rpc_paths
        run.human_resume_event.set()
        res = await task
        assert res["resumed_by_human"] is True

    asyncio.run(_wait_no_browser())


def test_capture_race_with_close_usage_openai_responses_and_notifier_redaction(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, _store, orch = env

    # P1-6: OpenAI Responses API (`input_tokens` + `cached_tokens`) must NOT double-count cached tokens.
    oai_resp = normalize_usage({"input_tokens": 10_000, "cached_tokens": 8_000, "output_tokens": 200})
    assert oai_resp == {"prompt_tokens": 10_000, "completion_tokens": 200, "cached_tokens": 8_000}
    # Anthropic (`input_tokens` + `cache_read_input_tokens` + `cache_creation_input_tokens`) still sums all three.
    anth_resp = normalize_usage(
        {"input_tokens": 50, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 2_000, "output_tokens": 300}
    )
    assert anth_resp == {"prompt_tokens": 102_050, "completion_tokens": 300, "cached_tokens": 100_000}

    # P1-2 TOCTOU: close racing during screenshot await must not leave zombie frame.
    run_id = "run_muse_race"
    run = ActiveRunState(run_id=run_id, title="race", provider_id="p1")
    run.seen_vault_secrets["v1"] = "WEBHOOK_VAULT_SECRET_42"
    orch.active_runs[run_id] = run

    async def _race_scenario() -> None:
        gate = asyncio.Event()

        async def _slow_shot(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            if path == "browser/screenshot":
                await gate.wait()
                return {"image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"), "url": "https://x.test", "title": "X"}
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_slow_shot))
        cap_task = asyncio.create_task(orch._capture_browser_preview(run, f"{run_id}::default", "default", action="x"))
        await asyncio.sleep(0.02)
        await orch._execute_tool(run, "browser_close_session", {})
        gate.set()
        res = await cap_task
        assert res is None
        assert orch.get_browser_preview_meta(run_id, "default") is None

    asyncio.run(_race_scenario())

    # P2-3: _notify_safe redacts proxy credentials, Bearer/sk tokens, and vault secrets.
    mock_emit = MagicMock()
    monkeypatch.setattr(orch.notifier, "emit", mock_emit)
    orch._notify_safe(
        "run_finished",
        run=run,
        title="Run http://u:pass123@proxy.local",
        summary="ERR sk-live1234567890abcd WEBHOOK_VAULT_SECRET_42 http://alice:topsecret@10.0.0.1:8080",
        run_id=run_id,
        status="error",
    )
    assert mock_emit.called
    kwargs = mock_emit.call_args.kwargs
    assert "pass123" not in kwargs["title"]
    assert "topsecret" not in kwargs["summary"]
    assert "sk-live1234567890abcd" not in kwargs["summary"]
    assert "WEBHOOK_VAULT_SECRET_42" not in kwargs["summary"]


def test_muse_endpoints_enforce_authentication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        # Configure admin password so auth middleware enforces session cookies.
        setup = client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword!2026"})
        assert setup.status_code == 200
        # Drop session cookie to simulate unauthenticated caller.
        client.cookies.clear()
        assert client.get("/api/proposals/prop_1").status_code == 401
        assert client.get("/api/agent/runs/run_1/browser-preview").status_code == 401
        assert client.get("/api/agent/runs/run_1/browser-frame").status_code == 401


def test_reaudit_taint_edges_health_toctou_browser_close_and_url_userinfo(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _store, orch = env

    run_id = "run_reaudit_sec"
    run = ActiveRunState(run_id=run_id, title="reaudit", provider_id="p1")
    run.seen_vault_secrets["v1"] = "PATH_SECRET_TOKEN_98765"
    orch.active_runs[run_id] = run

    rpc_log: list[tuple[str, str, dict[str, Any] | None]] = []

    async def _rpc_taint(
        method: str, path: str, *, json_body: dict[str, Any] | None = None, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        rpc_log.append((method, path, json_body or params))
        if path == "browser/type":
            if (json_body or {}).get("target") == "e2":
                return {
                    "ok": True,
                    "url": "https://acme.example/login",
                    "interactive_elements": [{"ref": "e2", "type": "password", "label": "Password"}],
                }
            # Simulate empty URL response to exercise empty-taint fail-closed guard.
            return {"ok": True}
        if path == "browser/snapshot":
            return {"ok": True, "url": "https://acme.example/login"}
        if path == "browser/click":
            return {"ok": True, "url": "https://acme.example/dashboard"}
        if path == "browser/screenshot":
            return {
                "image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"),
                "url": "https://acme.example/dashboard",
                "title": "Dashboard",
            }
        if path == "health":
            return {
                "browser_sessions": {
                    f"{run_id}::default": {"running": True, "current_url": "https://acme.example/dashboard"}
                }
            }
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_taint))

    # P1-1a: With empty prev_frame (e.g. post vault-lock), typing into #password stores tainted_at=""
    # and a subsequent browser_snapshot on the same page MUST fail closed (no browser/screenshot).
    rpc_log.clear()
    asyncio.run(orch._execute_tool(run, "browser_type", {"target": "#password", "text": "pw"}))
    asyncio.run(orch._execute_tool(run, "browser_snapshot", {}))
    assert "browser/screenshot" not in [p for _, p, _ in rpc_log]

    # P1-1b & P2-1: Typing into snapshot ref "e2" (type=password) taints /login;
    # clicking submit that navigates to /dashboard clears taint and captures screenshot!
    orch._browser_sensitive_taint.clear()
    rpc_log.clear()
    asyncio.run(orch._execute_tool(run, "browser_type", {"target": "e2", "text": "otp123456"}))
    assert orch._browser_sensitive_taint.get((run_id, "default")) == "https://acme.example/login"
    asyncio.run(orch._execute_tool(run, "browser_snapshot", {}))
    assert "browser/screenshot" not in [p for _, p, _ in rpc_log]
    asyncio.run(orch._execute_tool(run, "browser_click", {"target": "#submit"}))
    assert "browser/screenshot" in [p for _, p, _ in rpc_log]
    assert (run_id, "default") not in orch._browser_sensitive_taint

    # P2-1b: refresh_browser_preview clears taint when health confirms current_url left tainted page.
    orch._browser_sensitive_taint[(run_id, "default")] = "https://acme.example/login"
    rpc_log.clear()
    r_ref = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r_ref.status_code == 200
    assert "browser/screenshot" in [p for _, p, _ in rpc_log]

    # P1-2: Vault lock during `await health` in refresh_browser_preview MUST abort BEFORE screenshot.
    async def _health_race() -> None:
        gate = asyncio.Event()
        shot_called = False

        async def _slow_health(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            nonlocal shot_called
            if path == "health":
                await gate.wait()
                return {"browser_sessions": {f"{run_id}::default": {"running": True}}}
            if path == "browser/screenshot":
                shot_called = True
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_slow_health))
        ref_task = asyncio.create_task(orch.refresh_browser_preview(run_id, "default"))
        await asyncio.sleep(0.02)
        orch.clear_all_browser_frames()
        gate.set()
        res = await ref_task
        assert res is None
        assert shot_called is False
        assert (run_id, "default") not in orch._browser_active_sids

    asyncio.run(_health_race())

    # P2-2: POST /api/browser/close with browser_id="case2" or legacy "run__case2" closes ONLY case2, preserving default.
    orch._store_browser_frame(run_id, "default", raw_bytes=TINY_JPEG_1, url="https://a.test", title="A", action="a")
    orch._store_browser_frame(run_id, "case2", raw_bytes=TINY_JPEG_1, url="https://b.test", title="B", action="b")
    orch._browser_active_sids[(run_id, "default")] = f"{run_id}::default"
    orch._browser_active_sids[(run_id, "case2")] = f"{run_id}__case2"
    close_calls: list[dict[str, Any]] = []

    async def _rpc_close(method: str, path: str, *, json_body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/close":
            close_calls.append(json_body or {})
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_close))
    r_c1 = client.post("/api/browser/close", json={"run_id": run_id, "browser_id": "case2", "include_children": False})
    assert r_c1.status_code == 200
    assert close_calls[-1]["session_id"] == f"{run_id}::case2"
    assert orch.get_browser_preview_meta(run_id, "case2") is None
    assert orch.get_browser_preview_meta(run_id, "default") is not None

    # Re-add case2 with legacy double-underscore key and close by legacy session_id.
    orch._store_browser_frame(run_id, "case2", raw_bytes=TINY_JPEG_1, url="https://b.test", title="B", action="b")
    orch._browser_active_sids[(run_id, "case2")] = f"{run_id}__case2"
    r_c2 = client.post("/api/browser/close", json={"session_id": f"{run_id}__case2", "run_id": run_id, "include_children": False})
    assert r_c2.status_code == 200
    assert orch.get_browser_preview_meta(run_id, "case2") is None
    assert orch.get_browser_preview_meta(run_id, "default") is not None

    # P2-4: _safe_action_url strips user:pass@ userinfo and redacts long path secrets BEFORE truncation; _notify_safe redacts site.
    long_path_url = (
        "https://alice:TopSecretPwd@acme.example/very/long/callback/segment/one/two/three/four/"
        "PATH_SECRET_TOKEN_98765?q=1"
    )
    safe_act = orch._safe_action_url(long_path_url, run)
    assert "TopSecretPwd" not in safe_act
    assert "alice" not in safe_act
    assert "PATH_SECRET" not in safe_act

    mock_emit = MagicMock()
    monkeypatch.setattr(orch.notifier, "emit", mock_emit)
    orch._notify_safe(
        "proposal_created",
        run=run,
        title="t",
        summary="s",
        run_id=run_id,
        site="https://u:pw99@acme.example/PATH_SECRET_TOKEN_98765",
    )
    assert "pw99" not in mock_emit.call_args.kwargs["site"]
    assert "PATH_SECRET_TOKEN_98765" not in mock_emit.call_args.kwargs["site"]


def test_final_audit_vault_lock_taint_persistence_type_race_inflight_and_omitted_run_id_close(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _store, orch = env

    run_id = "run_final_audit"
    run = ActiveRunState(run_id=run_id, title="final", provider_id="p1")
    orch.active_runs[run_id] = run

    # P1-1: Vault lock (clear_all_browser_frames) MUST purge cached JPEG frames while PRESERVING
    # sensitive taint on live pages so subsequent refresh cannot screenshot the tainted page.
    orch._store_browser_frame(
        run_id, "default", raw_bytes=TINY_JPEG_1, url="https://acme.example/login", title="Login", action="open"
    )
    orch._browser_active_sids[(run_id, "default")] = f"{run_id}::default"
    orch._browser_sensitive_taint[(run_id, "default")] = "https://acme.example/login"
    assert client.post("/api/vault/lock").status_code == 200
    assert orch.get_browser_preview_meta(run_id, "default") is None
    assert orch._browser_sensitive_taint.get((run_id, "default")) == "https://acme.example/login"

    shot_called = False

    async def _rpc_locked_refresh(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal shot_called
        if path == "health":
            return {
                "browser_sessions": {
                    f"{run_id}::default": {"running": True, "current_url": "https://acme.example/login"}
                }
            }
        if path == "browser/screenshot":
            shot_called = True
            return {"image_b64": base64.b64encode(TINY_JPEG_2).decode("ascii"), "url": "https://acme.example/login"}
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_locked_refresh))
    assert client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1").status_code == 200
    assert shot_called is False

    # P1-1b: 25th frame LRU eviction MUST NOT untaint a live browser.
    for idx in range(26):
        orch._store_browser_frame(
            f"run_fill_{idx}", "default", raw_bytes=TINY_JPEG_1, url="https://fill.test", title="F", action="f"
        )
    assert orch._browser_sensitive_taint.get((run_id, "default")) == "https://acme.example/login"

    # P1-2: Concurrent refresh_browser_preview while `browser_type` is in flight MUST NOT screenshot.
    orch._browser_sensitive_taint.clear()

    async def _type_race() -> None:
        type_gate = asyncio.Event()
        race_shot_called = False

        async def _rpc_type_race(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            nonlocal race_shot_called
            if path == "browser/type":
                await type_gate.wait()
                return {"ok": True, "url": "https://acme.example/token"}
            if path == "health":
                return {
                    "browser_sessions": {
                        f"{run_id}::default": {"running": True, "current_url": "https://acme.example/token"}
                    }
                }
            if path == "browser/screenshot":
                race_shot_called = True
                return {"image_b64": base64.b64encode(TINY_JPEG_2).decode("ascii")}
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_type_race))
        t_task = asyncio.create_task(
            orch._execute_tool(run, "browser_type", {"target": "#api_token", "text": "sk-secret-999"})
        )
        await asyncio.sleep(0.02)
        await orch.refresh_browser_preview(run_id, "default")
        type_gate.set()
        await t_task
        assert race_shot_called is False
        assert orch._browser_type_inflight == {}

    asyncio.run(_type_race())

    # P2-1: Ref-counted _browser_preview_inflight leaves zero leaked entries after fallback key switch.
    orch._browser_sensitive_taint.clear()
    orch._browser_frames.clear()
    orch._browser_active_sids.clear()
    orch._store_browser_frame(run_id, "case1", raw_bytes=TINY_JPEG_1, url="https://a.test", title="A", action="a")

    async def _rpc_fallback(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "health":
            return {"browser_sessions": {f"{run_id}::case2": {"running": True}}}
        if path == "browser/screenshot":
            return {"image_b64": base64.b64encode(TINY_JPEG_2).decode("ascii"), "url": "https://b.test"}
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_fallback))
    meta_fb = asyncio.run(orch.refresh_browser_preview(run_id, "default"))
    assert meta_fb is not None and meta_fb["browser_id"] == "case2"
    assert orch._browser_preview_inflight == {}

    # P2-2: POST /api/browser/close omitting `run_id` still honors `include_children=True` and bare `run_id` session_id.
    orch._store_browser_frame(run_id, "default", raw_bytes=TINY_JPEG_1, url="https://a.test", title="A", action="a")
    orch._store_browser_frame(run_id, "case2", raw_bytes=TINY_JPEG_1, url="https://b.test", title="B", action="b")
    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(return_value={"ok": True, "closed_sessions": []}))
    r_inc = client.post("/api/browser/close", json={"session_id": f"{run_id}::default", "include_children": True})
    assert r_inc.status_code == 200
    assert orch.get_browser_preview_meta(run_id, "default") is None
    assert orch.get_browser_preview_meta(run_id, "case2") is None

    orch._store_browser_frame(run_id, "default", raw_bytes=TINY_JPEG_1, url="https://a.test", title="A", action="a")
    orch._browser_active_sids[(run_id, "default")] = f"{run_id}::default"
    r_bare = client.post("/api/browser/close", json={"session_id": run_id, "include_children": False})
    assert r_bare.status_code == 200
    assert orch.get_browser_preview_meta(run_id, "default") is None


def test_stale_health_cannot_pop_taint_or_falsely_close_and_failed_type_fails_closed(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, store, orch = env

    run_id = "run_stale_health_race"
    run = ActiveRunState(run_id=run_id, title="stale-health", provider_id="p1")
    orch.active_runs[run_id] = run

    # Repro A: Stale `health` returning old `/home` URL MUST NOT pop live `/login` taint set
    # while `await health` was in flight, and MUST NOT call `browser/screenshot`.
    async def _repro_stale_url_taint() -> None:
        health_gate = asyncio.Event()
        shot_called = False

        async def _rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            nonlocal shot_called
            if path == "health":
                await health_gate.wait()
                return {
                    "browser_sessions": {
                        f"{run_id}::default": {"running": True, "current_url": "https://acme.example/home"}
                    }
                }
            if path == "browser/type":
                return {"ok": True, "url": "https://acme.example/login"}
            if path == "browser/screenshot":
                shot_called = True
                return {"image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii")}
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc))
        ref_task = asyncio.create_task(orch.refresh_browser_preview(run_id, "default"))
        await asyncio.sleep(0.02)
        await orch._execute_tool(run, "browser_type", {"target": "#password", "text": "Secret!1"})
        assert orch._browser_sensitive_taint[(run_id, "default")] == "https://acme.example/login"
        health_gate.set()
        await ref_task
        assert shot_called is False
        assert orch._browser_sensitive_taint.get((run_id, "default")) == "https://acme.example/login"

    asyncio.run(_repro_stale_url_taint())

    # Repro B: Stale empty `health` MUST NOT wipe `_browser_active_sids` or broadcast false `browser_closed`
    # for a browser opened while `await health` was in flight.
    orch._browser_sensitive_taint.clear()
    orch._browser_frames.clear()
    orch._browser_active_sids.clear()

    async def _repro_stale_empty_health() -> None:
        health_gate = asyncio.Event()
        emitted: list[dict[str, Any]] = []
        monkeypatch.setattr(orch, "_broadcast", lambda ev, data: emitted.append(data) if ev == "agent_event" else None)

        async def _rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            if path == "health":
                await health_gate.wait()
                return {"browser_sessions": {}}
            if path == "browser/start":
                return {"ok": True, "session_id": f"{run_id}::default"}
            if path == "browser/screenshot":
                return {"image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"), "url": "https://acme.example/home"}
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc))
        ref_task = asyncio.create_task(orch.refresh_browser_preview(run_id, "default"))
        await asyncio.sleep(0.02)
        await orch._execute_tool(run, "browser_open_session", {"use_active_proxy": False})
        health_gate.set()
        await ref_task
        assert (run_id, "default") in orch._browser_active_sids
        assert not any(e.get("kind") == "browser_closed" for e in emitted)

    asyncio.run(_repro_stale_empty_health())

    # P2-1: Timed-out OR url-less `browser_type` on sensitive field after redirect leaves fail-closed `""` taint.
    orch._store_browser_frame(
        run_id, "default", raw_bytes=TINY_JPEG_1, url="https://acme.example/step1", title="S1", action="goto"
    )

    async def _rpc_timeout(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "browser/type":
            raise TimeoutError("type timed out after redirect")
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_timeout))
    with pytest.raises(TimeoutError):
        asyncio.run(orch._execute_tool(run, "browser_type", {"target": "#password", "text": "pw"}))
    assert orch._browser_sensitive_taint.get((run_id, "default")) == ""

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(return_value={"ok": True}))
    asyncio.run(orch._execute_tool(run, "browser_type", {"target": "#password", "text": "pw"}))
    assert orch._browser_sensitive_taint.get((run_id, "default")) == ""

    # P2-2: Mid-reset `browser_open_session` bumps open_gen BEFORE awaiting `browser/start`, and
    # `POST /api/browser/start` omitting `run_id` still parses `session_id` to bump open_gen.
    async def _repro_mid_reset_open() -> None:
        orch._store_browser_frame(
            run_id, "default", raw_bytes=TINY_JPEG_1, url="https://acme.example/home", title="H", action="open"
        )
        orch._browser_active_sids[(run_id, "default")] = f"{run_id}::default"
        start_gate = asyncio.Event()
        health_gate = asyncio.Event()
        emitted: list[dict[str, Any]] = []
        monkeypatch.setattr(orch, "_broadcast", lambda ev, data: emitted.append(data) if ev == "agent_event" else None)

        async def _rpc_reset(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            if path == "browser/start":
                await start_gate.wait()
                return {"ok": True, "session_id": f"{run_id}::default"}
            if path == "health":
                await health_gate.wait()
                return {"browser_sessions": {}}
            if path == "browser/screenshot":
                return {"image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"), "url": "https://acme.example/new"}
            return {"ok": True}

        monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_rpc_reset))
        ref_task = asyncio.create_task(orch.refresh_browser_preview(run_id, "default"))
        await asyncio.sleep(0.01)
        open_task = asyncio.create_task(orch._execute_tool(run, "browser_open_session", {"use_active_proxy": False}))
        await asyncio.sleep(0.01)
        health_gate.set()
        await ref_task
        assert (run_id, "default") in orch._browser_active_sids
        assert not any(e.get("kind") == "browser_closed" for e in emitted)
        start_gate.set()
        await open_task

    asyncio.run(_repro_mid_reset_open())

    gen_before = orch._browser_open_gen.get((run_id, "case9"), 0)
    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(return_value={"ok": True, "session_id": f"{run_id}::case9"}))
    r_start = _client.post(
        "/api/browser/start",
        json={"session_id": f"{run_id}::case9", "use_proxy": False},
    )
    assert r_start.status_code == 200
    assert orch._browser_open_gen.get((run_id, "case9"), 0) > gen_before

    # P2-3: Batched `list_audit_logs` redacts secrets consistently for both plain & search queries.
    store.create_vault_entry(
        site="audit.test", kind="api_key", label="k", account="a", secret="BATCH_AUDIT_SECRET_999"
    )
    store.log_audit("test_cat", "op", {"note": "leaked BATCH_AUDIT_SECRET_999 value"})
    plain = store.list_audit_logs(category="test_cat")
    assert plain["total"] == 1
    assert "BATCH_AUDIT_SECRET_999" not in str(plain["logs"][0]["detail"])
    searched = store.list_audit_logs(category="test_cat", query="BATCH_AUDIT_SECRET_999")
    assert searched["total"] == 0


def test_proposal_approve_and_reject_broadcast_proposal_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store

    with TestClient(app) as client:
        setup = client.post("/api/auth/setup", json={"username": "admin", "password": "TestPassword!2026"})
        assert setup.status_code == 200

        p_app = store.create_proposal(
            kind="document",
            title="Auto Dismiss Approve",
            site="dismiss.test",
            summary="summary",
            payload={"title": "Auto Dismiss Approve", "site": "dismiss.test", "body_md": "## OK"},
            run_id="run_dismiss_1",
        )
        p_rej = store.create_proposal(
            kind="document",
            title="Auto Dismiss Reject",
            site="dismiss.test",
            summary="summary",
            payload={"title": "Auto Dismiss Reject", "site": "dismiss.test", "body_md": "## Reject"},
            run_id="run_dismiss_2",
        )

        with client.websocket_connect("/ws/events") as ws:
            # Approve broadcasts proposal_resolved with status=approved
            r_ok = client.post(
                f"/api/proposals/{p_app['id']}/approve",
                json={"expected_hash": p_app["content_hash"], "note": ""},
            )
            assert r_ok.status_code == 200
            ev1 = ws.receive_json()
            assert ev1["event"] == "agent_event"
            assert ev1["data"]["kind"] == "proposal_resolved"
            assert ev1["data"]["run_id"] == "run_dismiss_1"
            assert ev1["data"]["proposal_id"] == p_app["id"]
            assert ev1["data"]["status"] == "approved"

            # PATCH must NOT broadcast proposal_resolved (still pending)
            r_patch = client.patch(
                f"/api/proposals/{p_rej['id']}",
                json={
                    "payload": {"title": "Auto Dismiss Reject", "site": "dismiss.test", "body_md": "## Reject v2"},
                    "summary": "updated summary",
                    "expected_hash": p_rej["content_hash"],
                },
            )
            assert r_patch.status_code == 200
            new_hash = r_patch.json()["proposal"]["content_hash"]

            # Reject broadcasts proposal_resolved with status=rejected
            r_no = client.post(
                f"/api/proposals/{p_rej['id']}/reject",
                json={"expected_hash": new_hash, "note": "不需要"},
            )
            assert r_no.status_code == 200
            ev2 = ws.receive_json()
            assert ev2["event"] == "agent_event"
            assert ev2["data"]["kind"] == "proposal_resolved"
            assert ev2["data"]["run_id"] == "run_dismiss_2"
            assert ev2["data"]["proposal_id"] == p_rej["id"]
            assert ev2["data"]["status"] == "rejected"


def test_agent_run_tail_and_before_round_pagination_with_redaction(env) -> None:
    client, store, orch = env

    store.create_vault_entry(
        site="hist.test", kind="api_key", label="k", account="a", secret="HIST_SECRET_TOKEN_777"
    )

    run_id = "run_paginated_hist"
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "第1轮任务"},
        {"role": "assistant", "content": "开始第1轮", "msg_id": "m1", "tool_calls": [{"id": "c1", "name": "protocol_http_request", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "c1", "name": "protocol_http_request", "content": "r1 HIST_SECRET_TOKEN_777"},
        {"role": "assistant", "content": "第1轮结论"},
        {"role": "user", "content": "[提示] 内部纠偏提示"},
        {"role": "user", "content": "第2轮任务"},
        {"role": "assistant", "content": "第2轮执行", "msg_id": "m2", "tool_calls": [{"id": "c2", "name": "sandbox_run_python", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "c2", "name": "sandbox_run_python", "content": "ok2"},
        {"role": "user", "content": "[操作员运行中插话纠偏] 补充检查一下"},
        {"role": "assistant", "content": "第2轮完成"},
        {"role": "user", "content": "第3轮任务"},
        {"role": "assistant", "content": "第3轮执行", "msg_id": "m3", "tool_calls": [{"id": "c3", "name": "browser_goto", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "c3", "name": "browser_goto", "content": "ok3 HIST_SECRET_TOKEN_777"},
        {"role": "assistant", "content": "第3轮最终总结"},
    ]
    events = [
        {"kind": "user_message", "content": "第1轮任务", "ts": 100.0},
        {"kind": "tool_start", "tool_call_id": "c1", "tool": "protocol_http_request", "ts": 101.0},
        {"kind": "tool_end", "tool_call_id": "c1", "tool": "protocol_http_request", "result_preview": "HIST_SECRET_TOKEN_777", "duration_ms": 11, "ts": 102.0},
        {"kind": "user_message", "content": "第2轮任务", "ts": 200.0},
        {"kind": "tool_start", "tool_call_id": "c2", "tool": "sandbox_run_python", "ts": 201.0},
        {"kind": "tool_end", "tool_call_id": "c2", "tool": "sandbox_run_python", "duration_ms": 22, "ts": 202.0},
        {"kind": "user_message", "content": "第3轮任务", "ts": 300.0},
        {"kind": "tool_start", "tool_call_id": "c3", "tool": "browser_goto", "ts": 301.0},
        {"kind": "tool_end", "tool_call_id": "c3", "tool": "browser_goto", "result_preview": "ok3", "duration_ms": 33, "ts": 302.0},
        {"kind": "task_completion", "status": "completed", "ts": 303.0},
    ]
    store.save_agent_run(
        run_id=run_id,
        title="Paginated Run",
        provider_id="p1",
        status="completed",
        messages=messages,
        events=events,
        usage={"calls": 3},
        checkpoint={"label": "done"},
    )

    # 1. Initial load: tail_rounds=1 returns ONLY round 3 + accurate total_tool_calls & has_more=True.
    r_tail = client.get(f"/api/agent/runs/{run_id}?include_messages=true&tail_rounds=1")
    assert r_tail.status_code == 200
    d_tail = r_tail.json()
    w_tail = d_tail["history_window"]
    assert w_tail["mode"] == "tail"
    assert w_tail["total_rounds"] == 3
    assert w_tail["round_start"] == 2
    assert w_tail["round_end"] == 3
    assert w_tail["has_more"] is True
    assert w_tail["remaining_rounds"] == 2
    assert w_tail["total_tool_calls"] == 3
    assert w_tail["msg_start"] == 11
    assert [m.get("content") for m in d_tail["messages"] if m.get("role") == "user"] == ["第3轮任务"]
    assert "HIST_SECRET_TOKEN_777" not in str(d_tail)
    assert any(e.get("tool_call_id") == "c3" for e in d_tail["events"])
    assert not any(e.get("tool_call_id") == "c1" for e in d_tail["events"])

    # 2. Pull-up page 1: before_msg_index=11&limit_rounds=1 returns round 2 (including its steered user msg).
    r_p1 = client.get(f"/api/agent/runs/{run_id}?include_messages=true&before_msg_index=11&limit_rounds=1")
    assert r_p1.status_code == 200
    d_p1 = r_p1.json()
    w_p1 = d_p1["history_window"]
    assert w_p1["mode"] == "before"
    assert w_p1["round_start"] == 1
    assert w_p1["round_end"] == 2
    assert w_p1["msg_start"] == 6
    assert w_p1["msg_end"] == 11
    assert w_p1["has_more"] is True
    assert w_p1["remaining_rounds"] == 1
    assert [m.get("content") for m in d_p1["messages"] if m.get("role") == "user"] == [
        "第2轮任务",
        "[操作员运行中插话纠偏] 补充检查一下",
    ]
    assert any(e.get("tool_call_id") == "c2" for e in d_p1["events"])
    assert not any(e.get("tool_call_id") == "c3" for e in d_p1["events"])

    # 3. Pull-up page 2: before_msg_index=6&limit_rounds=2 reaches the beginning (msg_start=0, has_more=False).
    r_p2 = client.get(f"/api/agent/runs/{run_id}?include_messages=true&before_msg_index=6&limit_rounds=2")
    assert r_p2.status_code == 200
    d_p2 = r_p2.json()
    w_p2 = d_p2["history_window"]
    assert w_p2["msg_start"] == 0
    assert w_p2["msg_end"] == 6
    assert w_p2["has_more"] is False
    assert w_p2["remaining_rounds"] == 0
    assert "HIST_SECRET_TOKEN_777" not in str(d_p2)
    assert any(e.get("tool_call_id") == "c1" for e in d_p2["events"])

    # 4. Backward compatibility: omitting pagination params still returns full history.
    r_full = client.get(f"/api/agent/runs/{run_id}?include_messages=true")
    assert r_full.status_code == 200
    d_full = r_full.json()
    assert len(d_full["messages"]) == len(messages)
    assert d_full["history_window"]["mode"] == "full"
    assert d_full["history_window"]["has_more"] is False

    # 5. Active in-memory run ALSO supports tail_rounds=1 pagination and secret redaction.
    active_run = ActiveRunState(
        run_id="run_active_paginated",
        title="Active",
        provider_id="p1",
        status="running",
        messages=list(messages),
        events=list(events),
    )
    orch.active_runs[active_run.run_id] = active_run
    r_act = client.get(f"/api/agent/runs/{active_run.run_id}?include_messages=true&tail_rounds=1")
    assert r_act.status_code == 200
    d_act = r_act.json()
    assert d_act["history_window"]["has_more"] is True
    assert d_act["history_window"]["msg_start"] == 11
    assert "HIST_SECRET_TOKEN_777" not in str(d_act)

    # 6. Ring-buffer fallback (no `user_message` events left): stale round-0 state events BOTH
    # before `tool_start(c1)` AND after `tool_end(c1)` MUST NOT leak into tail_rounds=1.
    ring_run_id = "run_ring_fallback"
    ring_events = [
        {"kind": "reference_used", "id": "doc_old_round0", "label": "OldDoc", "ts": 100.5},
        {"kind": "tool_start", "tool_call_id": "c1", "tool": "protocol_http_request", "ts": 101.0},
        {"kind": "tool_end", "tool_call_id": "c1", "tool": "protocol_http_request", "ts": 102.0},
        {"kind": "budget_exceeded", "message": "old budget pause", "ts": 103.0},
        {"kind": "status_change", "status": "stopped", "ts": 103.1},
        {"kind": "tool_start", "tool_call_id": "c3", "tool": "browser_goto", "ts": 301.0},
        {"kind": "tool_end", "tool_call_id": "c3", "tool": "browser_goto", "ts": 302.0},
        {"kind": "task_completion", "status": "completed", "ts": 303.0},
    ]
    store.save_agent_run(
        run_id=ring_run_id,
        title="Ring Fallback",
        provider_id="p1",
        status="completed",
        messages=messages,
        events=ring_events,
    )
    r_ring = client.get(f"/api/agent/runs/{ring_run_id}?include_messages=true&tail_rounds=1")
    assert r_ring.status_code == 200
    ring_ev_kinds = [e.get("kind") for e in r_ring.json()["events"]]
    assert "reference_used" not in ring_ev_kinds
    assert "budget_exceeded" not in ring_ev_kinds
    assert "status_change" not in ring_ev_kinds
    assert "task_completion" in ring_ev_kinds
    assert any(e.get("tool_call_id") == "c3" for e in r_ring.json()["events"])
    assert not any(e.get("tool_call_id") == "c1" for e in r_ring.json()["events"])
    tsum = r_ring.json()["history_window"]["tool_summary"]
    assert tsum["used_protocol"] is True
    assert tsum["ran_python"] is True
    assert tsum["used_browser"] is True
    assert tsum["has_doc_archived"] is False

    # 7. `before` mode upper bound `ev_hi` MUST NOT leak next round's preceding `reference_picked`.
    ref_run_id = "run_ref_picked_boundary"
    ref_msgs = [
        {"role": "user", "content": "R1"},
        {"role": "assistant", "content": "A1", "tool_calls": [{"id": "rc1", "name": "protocol_http_request", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "rc1", "name": "protocol_http_request", "content": "ok"},
        {"role": "user", "content": "R2"},
        {"role": "assistant", "content": "A2", "tool_calls": [{"id": "rc2", "name": "browser_goto", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "rc2", "name": "browser_goto", "content": "ok"},
    ]
    ref_evs = [
        {"kind": "user_message", "content": "R1", "ts": 10.0},
        {"kind": "tool_start", "tool_call_id": "rc1", "tool": "protocol_http_request", "ts": 11.0},
        {"kind": "tool_end", "tool_call_id": "rc1", "tool": "protocol_http_request", "ts": 12.0},
        {"kind": "reference_picked", "targets": [{"id": "doc_r2", "kind": "document"}], "ts": 19.9},
        {"kind": "user_message", "content": "R2", "ts": 20.0},
        {"kind": "tool_start", "tool_call_id": "rc2", "tool": "browser_goto", "ts": 21.0},
        {"kind": "tool_end", "tool_call_id": "rc2", "tool": "browser_goto", "ts": 22.0},
    ]
    store.save_agent_run(
        run_id=ref_run_id,
        title="Ref Boundary",
        provider_id="p1",
        status="completed",
        messages=ref_msgs,
        events=ref_evs,
    )
    r_ref_tail = client.get(f"/api/agent/runs/{ref_run_id}?include_messages=true&tail_rounds=1")
    assert r_ref_tail.status_code == 200
    assert any(e.get("kind") == "reference_picked" for e in r_ref_tail.json()["events"])
    r_ref_prev = client.get(f"/api/agent/runs/{ref_run_id}?include_messages=true&before_msg_index=3&limit_rounds=1")
    assert r_ref_prev.status_code == 200
    assert not any(e.get("kind") == "reference_picked" for e in r_ref_prev.json()["events"])


def test_browser_preview_dedupe_and_novnc_realtime_viewer(env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _store, orch = env
    run_id = "run_preview_dedupe"
    _store.save_agent_run(run_id, title="Preview Dedupe", provider_id="p1", status="running", messages=[], events=[])

    current_shot: dict[str, Any] = {
        "image_b64": base64.b64encode(TINY_JPEG_1).decode("ascii"),
        "url": "https://example.test/page-1",
        "title": "Page 1",
    }
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(orch, "_broadcast", lambda ev, data: emitted.append(data) if ev == "agent_event" else None)

    async def _fake_rpc(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "health":
            return {"browser_sessions": {f"{run_id}::default": {"running": True, "current_url": current_shot["url"]}}}
        if path == "browser/screenshot":
            return dict(current_shot)
        return {"ok": True}

    monkeypatch.setattr(orch.docker_mgr, "sandbox_rpc", AsyncMock(side_effect=_fake_rpc))

    r1 = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r1.status_code == 200
    p1 = r1.json()["preview"]
    assert p1["active"] is True
    assert p1["has_image"] is True
    assert len([e for e in emitted if e.get("kind") == "browser_frame"]) == 1

    # Identical frame + URL + title on background refresh must NOT bump seq or spam WS browser_frame.
    emitted.clear()
    r2 = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r2.status_code == 200
    p2 = r2.json()["preview"]
    assert p2["seq"] == p1["seq"]
    assert p2["ts"] >= p1["ts"]
    assert emitted == []

    # Changed JPEG pixels bump seq and broadcast browser_frame immediately.
    current_shot["image_b64"] = base64.b64encode(TINY_JPEG_2).decode("ascii")
    r3 = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r3.status_code == 200
    p3 = r3.json()["preview"]
    assert p3["seq"] > p2["seq"]
    assert len([e for e in emitted if e.get("kind") == "browser_frame"]) == 1

    # Changed URL with same pixels also bumps seq and broadcasts browser_frame immediately.
    emitted.clear()
    current_shot["url"] = "https://example.test/page-2"
    r4 = client.get(f"/api/agent/runs/{run_id}/browser-preview?refresh=1")
    assert r4.status_code == 200
    p4 = r4.json()["preview"]
    assert p4["seq"] > p3["seq"]
    assert p4["url"] == "https://example.test/page-2"
    assert len([e for e in emitted if e.get("kind") == "browser_frame"]) == 1

    # Clean noVNC viewer reflects Camoucat branding and bounded progressive reconnect + visibility recovery.
    viewer = client.get("/novnc/viewer.html")
    assert viewer.status_code == 200
    assert "Camoucat Live Stage" in viewer.text
    assert "RETRY_DELAYS_MS" in viewer.text
    assert "MAX_AUTO_RETRIES" in viewer.text
    assert "visibilitychange" in viewer.text

    # POST /api/browser/start for unknown/scratch run_id ("default") must NOT pollute _browser_frames.
    r_scratch = client.post(
        "/api/browser/start",
        json={"session_id": "default::default", "run_id": "default", "browser_id": "default", "use_proxy": False},
    )
    assert r_scratch.status_code == 200
    assert orch.get_browser_preview_meta("default", "default") is None



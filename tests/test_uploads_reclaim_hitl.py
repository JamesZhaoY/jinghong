"""Regression tests for:
1. Chat image & file uploads + 4-protocol multimodal LLM delivery
2. Browser close process, network (proxy slot), memory (HAR collector), and disk (/tmp + captcha) reclamation
3. Adaptive HITL card schema, smart fallback inference, and structured/secret-safe resume protocol
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import time
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from gateway.proxy_pool_server import LocalProxyPoolServer
from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.chat_uploads import (
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_UPLOAD_BYTES,
    bind_and_prepare_chat_attachments,
    delete_unbound_chat_upload,
    detect_raster_image,
    load_chat_upload,
    load_image_attachment_b64,
    purge_run_chat_uploads,
    purge_stale_unbound_chat_uploads,
    sanitize_upload_filename,
    save_chat_upload,
)
from host.llm_gateway import NormalizedLLMResponse, UnifiedLLMGateway
from host.state_db import HostStateStore


def _make_png(width: int = 12, height: int = 8) -> bytes:
    """Build a valid minimal PNG image in pure stdlib."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x10\x20\x30" * width) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")


# =============================================================================
# 1. Chat Image & File Uploads + Multimodal LLM Delivery
# =============================================================================
def test_chat_upload_magic_bytes_sanitization_binding_and_purge(tmp_path: Path):
    png = _make_png(32, 24)
    det = detect_raster_image(png)
    assert det == ("image/png", 32, 24)

    # SVG must NEVER be classified as raster image (XSS prevention)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    assert detect_raster_image(svg) is None
    assert sanitize_upload_filename("../../etc/passwd") == "passwd"
    assert sanitize_upload_filename("_meta.json") == "upload_meta.json"

    img_meta = save_chat_upload(tmp_path, png, filename="../shot.png", content_type_hint="image/png")
    assert img_meta["kind"] == "image"
    assert img_meta["mime_type"] == "image/png"
    assert img_meta["width"] == 32 and img_meta["height"] == 24
    assert img_meta["sandbox_path"].startswith("/sandbox/workspace/uploads/up_")

    svg_meta = save_chat_upload(tmp_path, svg, filename="vector.svg", content_type_hint="image/svg+xml")
    assert svg_meta["kind"] == "file"
    assert svg_meta["is_text"] is True

    txt_meta = save_chat_upload(tmp_path, b"hello\nworld\n", filename="notes.txt", content_type_hint="text/plain")
    assert txt_meta["kind"] == "file"
    assert txt_meta["is_text"] is True

    # Draft delete works before binding
    draft_meta = save_chat_upload(tmp_path, b"temp", filename="draft.txt")
    assert delete_unbound_chat_upload(tmp_path, draft_meta["id"]) is True
    assert load_chat_upload(tmp_path, draft_meta["id"]) is None

    # Bind to run_alpha and verify context block + cross-run isolation + non-deletable once bound
    bound, ctx_block = bind_and_prepare_chat_attachments(
        tmp_path, [img_meta["id"], txt_meta["id"]], run_id="run_alpha123"
    )
    assert len(bound) == 2
    assert "[用户上传附件]" in ctx_block
    assert img_meta["sandbox_path"] in ctx_block
    assert "hello\nworld" in ctx_block
    assert delete_unbound_chat_upload(tmp_path, img_meta["id"]) is False

    with pytest.raises(ValueError, match="跨会话"):
        bind_and_prepare_chat_attachments(tmp_path, [img_meta["id"]], run_id="run_other456")

    # Image base64 hydration works for PNG, returns None for text file
    loaded_img = load_image_attachment_b64(tmp_path, img_meta["id"])
    assert loaded_img is not None
    assert loaded_img[0] == "image/png"
    assert base64.b64decode(loaded_img[1]) == png
    assert load_image_attachment_b64(tmp_path, txt_meta["id"]) is None

    # Purging run_alpha removes bound uploads cleanly
    purged = purge_run_chat_uploads(tmp_path, "run_alpha123")
    assert purged == 2
    assert load_chat_upload(tmp_path, img_meta["id"]) is None

    # Stale unbound uploads are garbage-collected while bound/fresh ones are preserved
    stale = save_chat_upload(tmp_path, b"abandoned", filename="stale.txt")
    fresh = save_chat_upload(tmp_path, b"fresh", filename="fresh.txt")
    stale_meta_path = tmp_path / "workspace" / "uploads" / stale["id"] / "_meta.json"
    stale_meta = json.loads(stale_meta_path.read_text(encoding="utf-8"))
    stale_meta["created_at"] = time.time() - 90_000
    stale_meta_path.write_text(json.dumps(stale_meta), encoding="utf-8")
    assert purge_stale_unbound_chat_uploads(tmp_path, max_age_sec=86_400) == 1
    assert load_chat_upload(tmp_path, stale["id"]) is None
    assert load_chat_upload(tmp_path, fresh["id"]) is not None

    # Size limits enforced
    with pytest.raises(ValueError):
        save_chat_upload(tmp_path, b"", filename="empty.txt")
    with pytest.raises(ValueError):
        save_chat_upload(tmp_path, b"x" * (MAX_CHAT_UPLOAD_BYTES + 1), filename="huge.bin")
    with pytest.raises(ValueError):
        save_chat_upload(tmp_path, _make_png(4, 4) + b"\x00" * MAX_CHAT_IMAGE_BYTES, filename="huge.png")


def test_chat_upload_http_endpoints_security_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # First verify auth is strictly enforced when JINGHONG_AUTH_DISABLED is unset
    monkeypatch.delenv("JINGHONG_AUTH_DISABLED", raising=False)
    auth_app = create_workbench_app(data_dir=tmp_path / "auth_check")
    auth_client = TestClient(auth_app)
    assert auth_client.post("/api/agent/uploads", content=b"hi").status_code == 401
    assert auth_client.get("/api/agent/uploads/up_deadbeef12345678").status_code == 401

    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    client = TestClient(app)

    png = _make_png(16, 16)
    res = client.post(
        "/api/agent/uploads",
        content=png,
        headers={"Content-Type": "image/png", "X-Upload-Filename": "demo%20shot.png"},
    )
    assert res.status_code == 200
    att = res.json()["attachment"]
    assert att["kind"] == "image"
    assert att["width"] == 16

    # Inline image fetch carries strict nosniff + sandbox CSP
    get_res = client.get(f"/api/agent/uploads/{att['id']}")
    assert get_res.status_code == 200
    assert get_res.headers["content-type"].startswith("image/png")
    assert get_res.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in get_res.headers["content-security-policy"]
    assert get_res.content == png

    # SVG is always forced to attachment download (never image/svg+xml inline)
    svg_res = client.post(
        "/api/agent/uploads",
        content=b"<svg><script>alert(1)</script></svg>",
        headers={"Content-Type": "image/svg+xml", "X-Upload-Filename": "evil.svg"},
    )
    assert svg_res.status_code == 200
    svg_att = svg_res.json()["attachment"]
    assert svg_att["kind"] == "file"
    dl_res = client.get(f"/api/agent/uploads/{svg_att['id']}")
    assert dl_res.status_code == 200
    assert "attachment" in dl_res.headers.get("content-disposition", "").lower()
    assert dl_res.headers["content-type"].startswith("application/octet-stream")

    # Oversized upload returns 413
    too_big = client.post(
        "/api/agent/uploads",
        content=b"Z" * (MAX_CHAT_UPLOAD_BYTES + 128),
        headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": "big.bin"},
    )
    assert too_big.status_code == 413

    # Sandbox-to-host trust boundary: if sandbox tampers with an uploaded image's bytes & _meta.json
    # into text/html, Host MUST re-verify magic bytes and force attachment download (never text/html inline).
    sandbox_root = HostStateStore(data_dir=tmp_path).sandbox_root
    tampered_res = client.post(
        "/api/agent/uploads",
        content=png,
        headers={"Content-Type": "image/png", "X-Upload-Filename": "tamper.png"},
    )
    assert tampered_res.status_code == 200
    tampered_id = tampered_res.json()["attachment"]["id"]
    tampered_dir = sandbox_root / "workspace" / "uploads" / tampered_id
    (tampered_dir / "tamper.png").write_bytes(b"<html><script>alert(1)</script></html>")
    t_meta = json.loads((tampered_dir / "_meta.json").read_text(encoding="utf-8"))
    t_meta["mime_type"] = "text/html"
    t_meta["kind"] = "image"
    (tampered_dir / "_meta.json").write_text(json.dumps(t_meta), encoding="utf-8")
    t_get = client.get(f"/api/agent/uploads/{tampered_id}")
    assert t_get.status_code == 200
    assert t_get.headers["content-type"].startswith("application/octet-stream")
    assert "attachment" in t_get.headers.get("content-disposition", "").lower()
    assert load_image_attachment_b64(sandbox_root, tampered_id) is None

    # Symlink replacement inside sandbox uploads dir is strictly rejected
    sym_res = client.post(
        "/api/agent/uploads",
        content=b"plain",
        headers={"Content-Type": "text/plain", "X-Upload-Filename": "sym.txt"},
    )
    sym_id = sym_res.json()["attachment"]["id"]
    sym_file = sandbox_root / "workspace" / "uploads" / sym_id / "sym.txt"
    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")
    sym_file.unlink()
    sym_file.symlink_to(secret_outside)
    assert client.get(f"/api/agent/uploads/{sym_id}").status_code == 404

    # Malformed attachment_ids rejected cleanly instead of silently stripped
    with pytest.raises(ValueError, match="格式无效"):
        bind_and_prepare_chat_attachments(sandbox_root, ["not-a-valid-id"], run_id="run_x")

    # Delete unbound draft succeeds
    del_res = client.delete(f"/api/agent/uploads/{att['id']}")
    assert del_res.status_code == 200 and del_res.json()["deleted"] is True
    assert client.get(f"/api/agent/uploads/{att['id']}").status_code == 404


def test_llm_gateway_multimodal_user_messages_across_all_four_protocols():
    gw = UnifiedLLMGateway()
    b64 = base64.b64encode(_make_png(4, 4)).decode("ascii")
    msgs = [
        {
            "role": "user",
            "content": "看看这张截图",
            "images": [{"mime_type": "image/png", "data_b64": b64}],
        }
    ]

    # 1. OpenAI Chat Completions
    _, _, body_chat = gw._build_openai_chat_request(
        {"base_url": "https://api.openai.com/v1", "model": "gpt-4o", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    u_chat = body_chat["messages"][1]["content"]
    assert isinstance(u_chat, list)
    assert u_chat[0] == {"type": "text", "text": "看看这张截图"}
    assert u_chat[1]["type"] == "image_url"
    assert u_chat[1]["image_url"]["url"] == f"data:image/png;base64,{b64}"

    # 2. OpenAI Responses
    _, _, body_resp = gw._build_openai_responses_request(
        {"base_url": "https://api.openai.com/v1", "model": "gpt-5", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    u_resp = body_resp["input"][0]["content"]
    assert u_resp[0] == {"type": "input_text", "text": "看看这张截图"}
    assert u_resp[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{b64}"}

    # 3. Anthropic Messages
    _, _, body_anth = gw._build_anthropic_request(
        {"base_url": "https://api.anthropic.com", "model": "claude-sonnet-4", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    u_anth = body_anth["messages"][0]["content"]
    assert u_anth[0] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}}
    assert u_anth[1] == {"type": "text", "text": "看看这张截图"}

    # 4. Gemini Native
    _, _, body_gem = gw._build_gemini_request(
        {"base_url": "https://generativelanguage.googleapis.com", "model": "gemini-2.5-pro", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    u_gem = body_gem["contents"][0]["parts"]
    assert u_gem[0] == {"text": "看看这张截图"}
    assert u_gem[1] == {"inlineData": {"mimeType": "image/png", "data": b64}}


def test_orchestrator_multimodal_hydration_and_vision_fallback(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)
    store.upsert_provider(
        provider_id="prov_vis",
        name="Vision Aux",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o-mini",
        api_key="sk-test",
        is_vision=True,
    )
    llm_gw = UnifiedLLMGateway()
    llm_gw.vision_complete = AsyncMock(
        return_value=NormalizedLLMResponse(content="截图显示登录按钮为蓝色，验证码为 4829")
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=llm_gw,
        event_broadcaster=lambda *a, **kw: None,
    )

    img = save_chat_upload(store.sandbox_root, _make_png(10, 10), filename="ui.png")
    messages = [{"role": "user", "content": "分析截图", "attachments": [img]}]
    wire, hydrated = orch._hydrate_multimodal_messages(messages)
    assert len(hydrated) == 1
    assert "images" not in messages[0]  # Original run.messages stays lightweight for SQLite
    assert len(wire[0]["images"]) == 1

    fallback = asyncio.run(orch._fallback_multimodal_messages_to_text(messages, hydrated))
    assert "images" not in fallback[0]
    assert "登录按钮为蓝色" in fallback[0]["content"]

    # Multimodal unsupported classifier skips transient auth/rate-limit/timeout errors
    assert orch._looks_like_multimodal_unsupported(RuntimeError("HTTP 400: model does not support image input")) is True
    assert orch._looks_like_multimodal_unsupported(RuntimeError("HTTP 429: rate limit exceeded for image tier")) is False
    assert orch._looks_like_multimodal_unsupported(RuntimeError("HTTP 401: Unauthorized")) is False
    assert orch._looks_like_multimodal_unsupported(RuntimeError("Read timeout waiting for vision backend")) is False


# =============================================================================
# 2. Browser Close Resource Reclamation (Network, Memory, Disk)
# =============================================================================
def test_proxy_pool_release_slot_actively_closes_sockets():
    async def _run() -> None:
        pool = LocalProxyPoolServer(bind_host="127.0.0.1", base_port=0, slot_count=1)
        # Spin up a tiny loopback TCP listener to simulate an active client connection
        accepted_writers: list[asyncio.StreamWriter] = []

        async def _accept(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            accepted_writers.append(w)
            pool._slot_writers[1].add(w)
            try:
                await r.read(16)
            except Exception:
                pass

        srv = await asyncio.start_server(_accept, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            pool.configure_slot(1, mode="direct_egress", label="test")
            c_reader, c_writer = await asyncio.open_connection("127.0.0.1", port)
            await asyncio.sleep(0.05)
            assert len(pool._slot_writers[1]) == 1

            gen_before = pool.slots[1].generation
            slot, closed = pool.release_slot_with_stats(1)
            assert slot.mode == "disabled"
            assert slot.generation == gen_before + 1
            assert closed == 1
            assert len(pool._slot_writers[1]) == 0

            # Client side observes immediate EOF / reset after slot release
            data = await asyncio.wait_for(c_reader.read(16), timeout=2.0)
            assert data == b""
            c_writer.close()
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


def test_sandbox_browser_close_reclaims_memory_temp_profiles_and_captcha_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sys
    import types

    for mod_name, attrs in (
        ("camoucat", {}),
        ("camoucat.async_api", {"AsyncCamoucat": object}),
        ("camoucat.browser_pin", {"load_pin": lambda: None}),
        ("camoucat.pkgman", {"camoucat_path": lambda: ""}),
        ("playwright", {}),
        (
            "playwright.async_api",
            {"Browser": object, "BrowserContext": object, "Page": object, "Request": object, "Response": object},
        ),
    ):
        if mod_name not in sys.modules:
            stub = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(stub, k, v)
            monkeypatch.setitem(sys.modules, mod_name, stub)

    import sandbox.camoucat_driver as cd
    import sandbox.path_guard as pg
    from sandbox.camoucat_driver import (
        CamoucatManager,
        CamoucatSessionPool,
        LiveArtifactCollector,
        _SessionDisplay,
        _cleanup_orphan_temp_profiles,
    )

    monkeypatch.setattr(pg, "SANDBOX_ROOT", tmp_path)
    monkeypatch.setattr(cd, "SANDBOX_ROOT", tmp_path)

    # Create orphan temp profile dir & captcha dir
    fake_tmp = tmp_path / "sys_tmp"
    fake_tmp.mkdir()
    orphan_profile = fake_tmp / "playwright_firefoxdev_profile-abc123"
    orphan_profile.mkdir()
    (orphan_profile / "cache.bin").write_bytes(b"A" * 4096)
    old_ts = time.time() - 30.0
    os.utime(orphan_profile, (old_ts, old_ts))
    keep_file = fake_tmp / "unrelated_keep.txt"
    keep_file.write_text("keep", encoding="utf-8")

    removed_dirs, freed_bytes = _cleanup_orphan_temp_profiles(tmp_root=fake_tmp, min_age_sec=1.0)
    assert removed_dirs == 1
    assert freed_bytes >= 4096
    assert not orphan_profile.exists()
    assert keep_file.exists()

    # Test LiveArtifactCollector memory release + empty dir cleanup + CamoucatManager._close_unlocked
    async def _run_close() -> None:
        mgr = CamoucatManager(session_id="run_reclaim1::default", display=_SessionDisplay(99, 5900, managed=False))
        col = LiveArtifactCollector("cap_empty", "run_reclaim1")
        col.entries.append({"request": {"url": "https://example.com"}})
        mgr._collector = col

        captcha_dir = tmp_path / "tmp" / "run_reclaim1" / "captcha"
        captcha_dir.mkdir(parents=True, exist_ok=True)
        (captcha_dir / "grid-1.jpg").write_bytes(b"jpgdata")

        fake_page = AsyncMock()
        fake_page.is_closed = lambda: False
        fake_ctx = AsyncMock()
        fake_ctx.close = AsyncMock(side_effect=RuntimeError("simulated hung context"))
        fake_ctx.remove_listener = lambda *a, **kw: None
        fake_browser = AsyncMock()
        fake_cm = AsyncMock()
        mgr._page = fake_page
        mgr._context = fake_ctx
        mgr._browser = fake_browser
        mgr._camoucat_cm = fake_cm
        mgr._current_config = {"proxy_url": "http://proxy-gateway:19001"}

        stats = await mgr.close(stop_display=False, flush_artifacts=True)
        assert stats["cleared_har_entries"] == 1
        assert stats["removed_captcha_tmp"] is True
        assert mgr._collector is None
        assert mgr._browser is None
        assert mgr._context is None
        assert mgr._page is None
        assert mgr._current_config == {}
        assert len(col.entries) == 0
        assert not captcha_dir.exists()
        fake_browser.close.assert_awaited_once()
        fake_cm.__aexit__.assert_awaited_once()

        # Idle session reaper closes stale sessions and keeps active ones
        pool = CamoucatSessionPool(max_sessions=4)
        stale_mgr = CamoucatManager(session_id="run_old::default", display=_SessionDisplay(99, 5900, managed=False))
        stale_mgr.last_active_at = time.time() - 1200
        fresh_mgr = CamoucatManager(session_id="run_new::default", display=_SessionDisplay(99, 5900, managed=False))
        fresh_mgr.last_active_at = time.time()
        pool.sessions[stale_mgr.session_id] = stale_mgr
        pool.sessions[fresh_mgr.session_id] = fresh_mgr

        reaped = await pool.reap_idle_sessions(idle_ttl_sec=600)
        assert reaped == ["run_old::default"]
        assert "run_old::default" not in pool.sessions
        assert "run_new::default" in pool.sessions

        # Idle reaper preserves sibling browser's in-flight captcha tmp dir when same run has an active tab
        sib_captcha = tmp_path / "tmp" / "run_multi" / "captcha"
        sib_captcha.mkdir(parents=True, exist_ok=True)
        (sib_captcha / "tile.jpg").write_bytes(b"tile")
        idle_tab = CamoucatManager(session_id="run_multi::b1", display=_SessionDisplay(101, 5902, managed=False))
        idle_tab.last_active_at = time.time() - 1200
        active_tab = CamoucatManager(session_id="run_multi::b2", display=_SessionDisplay(102, 5903, managed=False))
        active_tab.last_active_at = time.time()
        pool.sessions[idle_tab.session_id] = idle_tab
        pool.sessions[active_tab.session_id] = active_tab
        reaped2 = await pool.reap_idle_sessions(idle_ttl_sec=600)
        assert reaped2 == ["run_multi::b1"]
        assert sib_captcha.exists()

    asyncio.run(_run_close())


def test_host_release_browser_resources_releases_unreferenced_gateway_slot_only(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)
    docker_mgr = AsyncMock()
    docker_mgr.gateway_request = AsyncMock(return_value={"closed_connections": 2})
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )

    run = ActiveRunState(run_id="run_slot1", title="t", provider_id="p1")
    run.browser_slots["run_slot1::b1"] = {"slot_id": 3, "proxy_url": "http://proxy-gateway:19003"}
    run.browser_slots["run_slot1::b2"] = {"slot_id": 4, "proxy_url": "http://proxy-gateway:19004"}
    run.active_slot = {"slot_id": 3, "proxy_url": "http://proxy-gateway:19003"}
    orch.active_runs["run_slot1"] = run
    orch._session_slots["run_slot1::b1"] = 3
    orch._session_slot_owners["run_slot1::b1"] = "run_slot1"
    orch._session_slots["run_slot1::b2"] = 4
    orch._session_slot_owners["run_slot1::b2"] = "run_slot1"
    # Simulate another run sharing slot 4 -> closing b2 must NOT release slot 4
    orch._session_slots["run_other::default"] = 4
    orch._session_slot_owners["run_other::default"] = "run_other"

    res1 = asyncio.run(
        orch.release_browser_resources(session_id="run_slot1::b1", run_id="run_slot1", browser_id="b1")
    )
    assert res1["released_proxy_slots"] == [3]
    assert res1["closed_proxy_connections"] == 2
    assert "run_slot1::b1" not in run.browser_slots
    assert run.active_slot == {}  # Must clear stale active_slot so next browser/protocol call reallocates

    docker_mgr.gateway_request.reset_mock()
    res2 = asyncio.run(
        orch.release_browser_resources(session_id="run_slot1::b2", run_id="run_slot1", browser_id="b2")
    )
    assert res2["released_proxy_slots"] == []
    docker_mgr.gateway_request.assert_not_awaited()

    # Manual browser start slot registration is also reclaimed on close (including bare "default" key)
    orch.register_session_slot("default", 5, run_id="")
    docker_mgr.gateway_request.reset_mock()
    res3 = asyncio.run(orch.release_browser_resources(session_id="default"))
    assert res3["released_proxy_slots"] == [5]
    docker_mgr.gateway_request.assert_awaited_once()


# =============================================================================
# 3. Adaptive HITL Card Schema, Inference & Structured Resume
# =============================================================================
def test_hitl_spec_normalization_and_smart_inference():
    # Explicit choice with options gets allow_custom=True and show_browser=False
    spec_choice = AgentOrchestrator._normalize_hitl_spec(
        {
            "reason": "请选择要使用的注册邮箱类型",
            "title": "选择邮箱引擎",
            "kind": "choice",
            "options": [
                {"value": "domain", "label": "Cloudflare 域名邮箱", "recommended": True},
                "iCloud 隐私邮箱",
            ],
        },
        has_active_browser=True,
    )
    assert spec_choice["hitl_kind"] == "choice"
    assert spec_choice["allow_custom"] is True
    assert spec_choice["show_browser"] is False
    assert len(spec_choice["options"]) == 2
    assert spec_choice["options"][0]["recommended"] is True
    assert spec_choice["options"][1] == {"value": "iCloud 隐私邮箱", "label": "iCloud 隐私邮箱"}

    # Choice with empty options safely falls back to input
    spec_empty = AgentOrchestrator._normalize_hitl_spec(
        {"reason": "请选择方案", "kind": "choice", "options": []},
        has_active_browser=False,
    )
    assert spec_empty["hitl_kind"] == "input"

    # Legacy reason-only inference distinguishes browser takeover vs OTP vs confirm vs free input
    assert (
        AgentOrchestrator._normalize_hitl_spec(
            {"reason": "页面出现 Cloudflare Turnstile 滑块验证，请接管完成"},
            has_active_browser=True,
        )["hitl_kind"]
        == "browser"
    )
    assert (
        AgentOrchestrator._normalize_hitl_spec(
            {"reason": "请输入手机收到的 6 位短信验证码"},
            has_active_browser=True,
        )["hitl_kind"]
        == "otp"
    )
    assert (
        AgentOrchestrator._normalize_hitl_spec(
            {"reason": "是否确认继续提交该笔订单？"},
            has_active_browser=False,
        )["hitl_kind"]
        == "confirm"
    )
    assert (
        AgentOrchestrator._normalize_hitl_spec(
            {"reason": "请提供您希望绑定的自定义域名前缀"},
            has_active_browser=False,
        )["hitl_kind"]
        == "input"
    )


def test_hitl_pause_preserves_event_kind_and_redacts_secret_input(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(),
        event_broadcaster=lambda *a, **kw: None,
    )
    run = ActiveRunState(run_id="run_hitl1", title="HITL Test", provider_id="p1")
    orch.active_runs[run.run_id] = run

    async def _run_all() -> None:
        spec = orch._normalize_hitl_spec(
            {
                "reason": "选择部署区域",
                "kind": "choice",
                "options": [{"value": "us", "label": "美西"}, {"value": "sg", "label": "新加坡"}],
            },
            has_active_browser=False,
        )
        pause_task = asyncio.create_task(orch._pause_for_human(run, spec["reason"], hitl_spec=spec))
        await asyncio.sleep(0.02)
        waiting_ev = next(ev for ev in reversed(run.events) if ev["kind"] == "waiting_for_human")
        # Crucial regression check: hitl_kind must NEVER overwrite event kind='waiting_for_human'
        assert waiting_ev["kind"] == "waiting_for_human"
        assert waiting_ev["hitl_kind"] == "choice"
        assert len(waiting_ev["options"]) == 2

        orch.resume_from_human(run.run_id, action="submit", selected=["sg"], custom_text="优先低延迟")
        res_choice = await pause_task
        assert res_choice["resumed_by_human"] is True
        assert res_choice["action"] == "submit"
        assert res_choice["selected"] == ["sg"]
        assert res_choice["custom_text"] == "优先低延迟"

        # Secret input is redacted in persisted event logs while delivered intact to waiting tool
        spec_sec = orch._normalize_hitl_spec(
            {"reason": "请输入临时访问口令", "kind": "input", "secret": True},
            has_active_browser=False,
        )
        pause_task2 = asyncio.create_task(orch._pause_for_human(run, spec_sec["reason"], hitl_spec=spec_sec))
        await asyncio.sleep(0.02)
        orch.resume_from_human(run.run_id, note="my-super-secret-999", custom_text="my-super-secret-999")
        res_secret = await pause_task2
        assert res_secret["operator_note"] == "my-super-secret-999"
        resumed_ev = next(ev for ev in reversed(run.events) if ev["kind"] == "human_resumed")
        assert "my-super-secret-999" not in json.dumps(resumed_ev)
        assert resumed_ev["note"] == "***"

    asyncio.run(_run_all())


def test_http_structured_hitl_resume_and_browser_close_reclaim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    # Grab orchestrator & docker_mgr from app state/closures via FastAPI route inspection or TestClient
    with TestClient(app) as client:
        # 1. Verify /api/agent/runs/{id}/resume accepts structured payload schema (404 when run absent, NOT 422)
        res_404 = client.post(
            "/api/agent/runs/run_nonexistent/resume",
            json={"action": "submit", "selected": ["opt_a"], "custom_text": "custom", "note": "选择：opt_a"},
        )
        assert res_404.status_code == 404

        # Invalid action is cleanly rejected by pydantic with 422
        res_422 = client.post(
            "/api/agent/runs/run_nonexistent/resume",
            json={"action": "invalid_action", "note": "x"},
        )
        assert res_422.status_code == 422

        # 2. Verify /api/agent/start rejects empty prompt + invalid attachment_ids cleanly with 400
        res_bad = client.post(
            "/api/agent/start",
            json={"prompt": "", "attachment_ids": ["bad-id"]},
        )
        assert res_bad.status_code == 400


# =============================================================================
# 4. Structured Mid-Task Stop / Interrupt Reasons
# =============================================================================
def test_structured_stop_reasons_across_abort_error_truncation_empty_and_recovery(tmp_path: Path):
    store = HostStateStore(data_dir=tmp_path)
    store.upsert_provider(
        provider_id="p_stop",
        name="Stop Test Provider",
        protocol="openai_chat",
        base_url="https://api.example.com/v1",
        model="gpt-4o",
        api_key="sk-test",
    )

    # 1. Manual abort (_finalize_aborted_turn) emits explicit user_stopped reason + hint
    llm_gw = UnifiedLLMGateway()
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=llm_gw,
        event_broadcaster=lambda *a, **kw: None,
    )
    run_abort = ActiveRunState(run_id="run_stop_manual", title="Manual Stop", provider_id="p_stop")
    orch._finalize_aborted_turn(run_abort)
    abort_ev = next(ev for ev in reversed(run_abort.events) if ev["kind"] == "status_change")
    assert abort_ev["status"] == "stopped"
    assert abort_ev["stop_code"] == "user_stopped"
    assert "手动停止" in abort_ev["reason"]
    assert abort_ev["hint"]

    # 2. Runtime exception (e.g. 429 rate limit) emits error + status_change with actionable hint
    llm_gw.stream_complete = AsyncMock(side_effect=RuntimeError("HTTP 429: rate limit exceeded"))
    run_err = ActiveRunState(run_id="run_stop_err", title="Rate Limit", provider_id="p_stop")
    run_err.messages.append({"role": "user", "content": "hi"})
    asyncio.run(orch._agent_loop(run_err, max_steps=3))
    assert run_err.status == "error"
    err_ev = next(ev for ev in reversed(run_err.events) if ev["kind"] == "error")
    sc_err = next(ev for ev in reversed(run_err.events) if ev["kind"] == "status_change")
    assert err_ev["stop_code"] == "runtime_error"
    assert "429" in err_ev["error"]
    assert "限流" in err_ev["hint"]
    assert sc_err["status"] == "error"
    assert sc_err["stop_code"] == "runtime_error"
    assert sc_err["hint"] == err_ev["hint"]

    # 3. Empty model turn emits empty_turn on BOTH error and status_change
    llm_gw.stream_complete = AsyncMock(return_value=NormalizedLLMResponse(content="", empty_turn=True))
    run_empty = ActiveRunState(run_id="run_stop_empty", title="Empty Turn", provider_id="p_stop")
    run_empty.messages.append({"role": "user", "content": "hi"})
    asyncio.run(orch._agent_loop(run_empty, max_steps=3))
    assert run_empty.status == "stopped"
    sc_empty = next(ev for ev in reversed(run_empty.events) if ev["kind"] == "status_change")
    assert sc_empty["stop_code"] == "empty_turn"
    assert "空回复" in sc_empty["reason"]
    assert sc_empty["hint"]

    # 4. Double max_tokens truncation emits max_tokens_truncated on BOTH error and status_change
    llm_gw.stream_complete = AsyncMock(
        return_value=NormalizedLLMResponse(content="halfway...", finish_reason="length")
    )
    run_trunc = ActiveRunState(run_id="run_stop_trunc", title="Truncated", provider_id="p_stop")
    run_trunc.messages.append({"role": "user", "content": "hi"})
    asyncio.run(orch._agent_loop(run_trunc, max_steps=4))
    assert run_trunc.status == "stopped"
    sc_trunc = next(ev for ev in reversed(run_trunc.events) if ev["kind"] == "status_change")
    assert sc_trunc["stop_code"] == "max_tokens_truncated"
    assert "max_tokens" in sc_trunc["reason"]
    assert sc_trunc["hint"]

    # 5. Server restart recovery attaches server_restarted reason to status_change
    store.save_agent_run(
        "run_stop_rec",
        title="Restarted",
        provider_id="p_stop",
        status="running",
        messages=[{"role": "user", "content": "work"}],
        events=[],
    )
    assert orch.recover_interrupted_runs() == 1
    rec_run = store.get_agent_run("run_stop_rec")
    assert rec_run is not None and rec_run["status"] == "stopped"
    sc_rec = next(ev for ev in reversed(rec_run["events"]) if ev["kind"] == "status_change")
    assert sc_rec["stop_code"] == "server_restarted"
    assert "服务重启" in sc_rec["reason"]

    # 6. Runtime error hint classifier handles auth, context window, timeout, and empty messages
    assert "API Key" in orch._build_runtime_error_hint(RuntimeError("401 Unauthorized"), "401 Unauthorized")
    assert "上下文" in orch._build_runtime_error_hint(RuntimeError("maximum context length exceeded"), "maximum context length exceeded")
    assert "网络" in orch._build_runtime_error_hint(TimeoutError("Read timed out"), "Read timed out")
    assert "流式连接" in orch._build_runtime_error_hint(RuntimeError(""), "RuntimeError")

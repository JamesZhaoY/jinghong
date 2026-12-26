from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway import app as gateway_app
from host.app import create_workbench_app

ROOT = Path(__file__).resolve().parents[1]


def test_uvicorn_and_x11vnc_low_latency_flags() -> None:
    run_service = (ROOT / "docker" / "run-service.sh").read_text(encoding="utf-8")
    assert "--ws-per-message-deflate false" in run_service

    sandbox_pid1 = " ".join((ROOT / "docker" / "sandbox-pid1.py").read_text(encoding="utf-8").split())
    assert '"--ws-per-message-deflate", "false"' in sandbox_pid1

    entrypoint = (ROOT / "docker" / "entrypoint-sandbox.sh").read_text(encoding="utf-8")
    for flag in ("-wait 16", "-defer 16", "-nobell", "-nodpms", "-noscr", "-nowf", "-nowcr"):
        assert flag in entrypoint, f"missing x11vnc flag {flag} in entrypoint-sandbox.sh"
    assert "-nonap" not in entrypoint

    driver_src = (ROOT / "sandbox" / "camoucat_driver.py").read_text(encoding="utf-8")
    compact = " ".join(driver_src.split())
    for flag in (
        '"-wait", "6"',
        '"-defer", "6"',
        '"-sb", "0"',
        '"-threads"',
        '"-nobell"',
        '"-nodpms"',
        '"-noscr"',
        '"-nowf"',
        '"-nowcr"',
    ):
        assert flag in compact, f"missing x11vnc flag {flag} in sandbox/camoucat_driver.py"
    assert '"-nonap"' not in compact


def test_camoucat_chrome_animation_prefs_preserve_web_fingerprint() -> None:
    launch_src = (ROOT / "sandbox" / "camoucat_driver.py").read_text(encoding="utf-8")
    assert '"general.smoothScroll": False' in launch_src
    assert '"browser.tabs.animate": False' in launch_src
    assert '"toolkit.cosmeticAnimations.enabled": False' in launch_src
    # Must not alter web-facing prefers-reduced-motion fingerprint
    assert "prefersReducedMotion" not in launch_src


def test_vnc_bridge_and_ws_proxies_disable_double_compression() -> None:
    bridge_src = (ROOT / "sandbox" / "server.py").read_text(encoding="utf-8")
    assert "TCP_NODELAY" in bridge_src

    gw_src = inspect.getsource(gateway_app.forward_novnc_ws)
    assert '"compression": None' in gw_src
    assert '"max_queue": 64' in gw_src
    assert 'ws_kwargs["proxy"] = None' in gw_src

    gw_http_src = inspect.getsource(gateway_app.forward_novnc_http)
    assert "trust_env=False" in gw_http_src
    assert "is_closed" in gw_http_src

    host_src = (ROOT / "host" / "routes" / "realtime.py").read_text(encoding="utf-8")
    assert '"compression": None, "max_queue": 64' in host_src


def test_novnc_viewer_quality_presets_and_asset_caching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_workbench_app(data_dir=tmp_path)

    async def fake_get(self, url: str, *args, **kwargs):
        if url.endswith(".js"):
            return httpx.Response(200, content=b"export default {};", headers={"content-type": "text/javascript"})
        return httpx.Response(200, content=b"<html></html>", headers={"content-type": "text/html"})

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    # First lifespan cycle: setup auth + verify viewer hardening + asset caching
    with TestClient(app) as client:
        res = client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "TestPassword123!"},
        )
        assert res.status_code == 200

        viewer = client.get("/novnc/viewer.html")
        assert viewer.status_code == 200
        assert "Object.create(null)" in viewer.text
        assert "hasOwnProperty.call(QUALITY_PRESETS" in viewer.text
        assert "smooth: { qualityLevel: 5, compressionLevel: 0 }" in viewer.text
        assert "balanced: { qualityLevel: 6, compressionLevel: 0 }" in viewer.text
        assert "hd: { qualityLevel: 8, compressionLevel: 1 }" in viewer.text
        assert "will-change: transform;" in viewer.text
        assert "d.type === 'setQuality'" in viewer.text
        assert "ev.source !== window.parent" in viewer.text
        assert "location.origin || '*'" not in viewer.text
        assert "rfb.scaleViewport = scaleMode === 'fit';" in viewer.text

        js_res = client.get("/novnc/core/rfb.js")
        assert js_res.status_code == 200
        assert js_res.headers.get("cache-control") == "private, max-age=3600"

        html_res = client.get("/novnc/vnc.html")
        assert html_res.status_code == 200
        assert "cache-control" not in html_res.headers

    # Second lifespan cycle on the SAME app instance must re-create novnc_http_client cleanly (never 502)
    with TestClient(app) as client2:
        login = client2.post(
            "/api/auth/login",
            json={"username": "admin", "password": "TestPassword123!"},
        )
        assert login.status_code == 200
        js_res2 = client2.get("/novnc/core/rfb.js")
        assert js_res2.status_code == 200
        assert js_res2.headers.get("cache-control") == "private, max-age=3600"


@pytest.mark.asyncio
async def test_gateway_novnc_asset_caching_and_pooled_client(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = AsyncMock()
    fake_client.is_closed = False
    fake_client.get = AsyncMock(
        side_effect=[
            httpx.Response(200, content=b"console.log(1);", headers={"content-type": "application/javascript"}),
            httpx.Response(200, content=b"<html></html>", headers={"content-type": "text/html"}),
        ]
    )
    monkeypatch.setattr(gateway_app, "_novnc_http_client", fake_client)

    class _DummyURL:
        query = ""

    class _DummyRequest:
        url = _DummyURL()

    res_js = await gateway_app.forward_novnc_http("core/rfb.js", _DummyRequest())  # type: ignore[arg-type]
    assert res_js.status_code == 200
    assert res_js.headers.get("cache-control") == "private, max-age=3600"

    res_html = await gateway_app.forward_novnc_http("vnc.html", _DummyRequest())  # type: ignore[arg-type]
    assert res_html.status_code == 200
    assert "cache-control" not in res_html.headers
    assert fake_client.get.await_count == 2

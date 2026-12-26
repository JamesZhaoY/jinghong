"""Tests for HTTP immutable caching, safe GZip compression, and batch proposal APIs."""

from __future__ import annotations

import gzip
import inspect
import sys
from pathlib import Path
from typing import Any

from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from host import app as app_mod  # noqa: E402
from host.app import create_workbench_app  # noqa: E402
from host.auth import COOKIE_NAME  # noqa: E402


def _make_authenticated_client(tmp_path: Path) -> tuple[TestClient, Any]:
    app = create_workbench_app(data_dir=tmp_path)
    sid = app.state.auth.create_session(ua="pytest", ip="127.0.0.1")

    # Add probe routes for SSE, binary, pre-encoded, and large JSON/text responses so GZip
    # behavior is verified deterministically against the real middleware stack.
    @app.get("/api/_test/large-json")
    async def _large_json() -> dict[str, Any]:
        return {"items": [{"idx": i, "payload": "jinghong-gzip-check-" * 4} for i in range(40)]}

    @app.get("/api/_test/small-json")
    async def _small_json() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/_test/sse")
    async def _sse() -> StreamingResponse:
        async def _gen():
            for i in range(40):
                yield f"data: event-{i}-" + ("x" * 60) + "\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @app.get("/api/_test/binary-png")
    async def _binary_png() -> Response:
        return Response(content=b"\x89PNG\r\n\x1a\n" + (b"A" * 4096), media_type="image/png")

    @app.get("/api/_test/binary-zip")
    async def _binary_zip() -> Response:
        return Response(content=b"PK\x03\x04" + (b"Z" * 4096), media_type="application/zip")

    @app.get("/api/_test/already-encoded")
    async def _already_encoded() -> Response:
        raw = gzip.compress(b"hello " * 500)
        return Response(
            content=raw,
            media_type="application/json",
            headers={"Content-Encoding": "gzip"},
        )

    @app.get("/api/_test/run1/browser-frame")
    async def _browser_frame() -> PlainTextResponse:
        return PlainTextResponse("frame-bytes-" * 300)

    @app.get("/api/_test/run1/bundle")
    async def _bundle() -> PlainTextResponse:
        return PlainTextResponse("bundle-bytes-" * 300)

    @app.get("/api/_test/uploads/item1")
    async def _uploads() -> PlainTextResponse:
        return PlainTextResponse("upload-bytes-" * 300)

    client = TestClient(app)
    client.cookies.set(COOKIE_NAME, sid)
    return client, app


def test_static_cache_control_headers_and_startup_to_thread(tmp_path: Path) -> None:
    # Verify startup lifespan uses asyncio.to_thread for scrub_vault_secrets_from_runs.
    src = inspect.getsource(create_workbench_app)
    assert "asyncio.to_thread(store.scrub_vault_secrets_from_runs" in src

    client, _app = _make_authenticated_client(tmp_path)
    with client:
        # Root HTML and login must remain no-store
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "no-store" in root_resp.headers.get("cache-control", "")

        login_resp = client.get("/login")
        assert login_resp.status_code == 200
        assert "no-store" in login_resp.headers.get("cache-control", "")

        # Unhashed /static/app.js must remain no-store
        if (app_mod.WEB_DIR / "app.js").exists():
            app_js = client.get("/static/app.js")
            assert app_js.status_code == 200
            assert "no-store" in app_js.headers.get("cache-control", "")

        # Hashed /static/assets/* must be immutable for 1 year
        assets_dir = app_mod.WEB_DIR / "assets"
        js_assets = sorted(assets_dir.glob("*.js")) if assets_dir.exists() else []
        assert js_assets, "Expected built Vite assets in web/assets/"
        largest_js = max(js_assets, key=lambda p: p.stat().st_size)
        asset_resp = client.get(f"/static/assets/{largest_js.name}", headers={"Accept-Encoding": "gzip"})
        assert asset_resp.status_code == 200
        assert asset_resp.headers.get("cache-control") == "public, max-age=31536000, immutable"
        assert "pragma" not in asset_resp.headers
        assert asset_resp.headers.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in asset_resp.headers.get("vary", "")

        # Missing hashed asset should NOT receive immutable caching
        missing_resp = client.get("/static/assets/does-not-exist-0000.js")
        assert missing_resp.status_code == 404
        assert "immutable" not in missing_resp.headers.get("cache-control", "")


def test_safe_gzip_compresses_text_json_and_skips_sse_and_binaries(tmp_path: Path) -> None:
    client, _app = _make_authenticated_client(tmp_path)
    with client:
        # Large JSON is gzipped
        r_large = client.get("/api/_test/large-json", headers={"Accept-Encoding": "gzip"})
        assert r_large.status_code == 200
        assert r_large.headers.get("content-encoding") == "gzip"
        assert "Accept-Encoding" in r_large.headers.get("vary", "")
        assert len(r_large.json()["items"]) == 40

        # Without Accept-Encoding: gzip (identity only), response is uncompressed
        r_plain = client.get("/api/_test/large-json", headers={"Accept-Encoding": "identity"})
        assert r_plain.status_code == 200
        assert r_plain.headers.get("content-encoding") is None

        # Small JSON (< 1024 bytes) is NOT gzipped
        r_small = client.get("/api/_test/small-json", headers={"Accept-Encoding": "gzip"})
        assert r_small.status_code == 200
        assert r_small.headers.get("content-encoding") is None
        assert r_small.json() == {"ok": True}

        # SSE must NEVER be gzipped
        r_sse = client.get("/api/_test/sse", headers={"Accept-Encoding": "gzip"})
        assert r_sse.status_code == 200
        assert r_sse.headers.get("content-encoding") is None
        assert "event-39" in r_sse.text

        # Binary media types must NOT be gzipped
        for path in ("/api/_test/binary-png", "/api/_test/binary-zip"):
            resp = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert resp.status_code == 200
            assert resp.headers.get("content-encoding") is None

        # Excluded path segments (/browser-frame, /bundle, /uploads/) must NOT be gzipped
        for path in ("/api/_test/run1/browser-frame", "/api/_test/run1/bundle", "/api/_test/uploads/item1"):
            resp = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert resp.status_code == 200
            assert resp.headers.get("content-encoding") is None

        # Pre-encoded responses must not be double-compressed
        r_pre = client.get("/api/_test/already-encoded", headers={"Accept-Encoding": "gzip"})
        assert r_pre.status_code == 200
        assert r_pre.headers.get("content-encoding") == "gzip"
        assert r_pre.text == "hello " * 500


def test_proposals_batch_approve_and_reject(tmp_path: Path) -> None:
    client, app = _make_authenticated_client(tmp_path)
    store = app.state.store

    p1 = store.create_proposal(
        kind="document",
        site="example.com",
        title="Doc 1",
        summary="First doc summary",
        payload={"site": "example.com", "title": "Doc 1", "summary": "First doc summary", "body_md": "# Doc 1\nOK"},
        run_id="run_batch_test",
    )
    p2 = store.create_proposal(
        kind="document",
        site="example.org",
        title="Doc 2",
        summary="Second doc summary",
        payload={"site": "example.org", "title": "Doc 2", "summary": "Second doc summary", "body_md": "# Doc 2\nOK"},
        run_id="run_batch_test",
    )
    p3 = store.create_proposal(
        kind="document",
        site="reject.example.net",
        title="Doc 3",
        summary="To be rejected",
        payload={"site": "reject.example.net", "title": "Doc 3", "summary": "To be rejected", "body_md": "# Doc 3"},
        run_id="run_batch_test",
    )

    with client:
        # Empty items -> 400
        empty_res = client.post("/api/proposals/batch-approve", json={"items": []})
        assert empty_res.status_code == 400

        # Batch approve: p1 valid, p2 stale hash (409), p3 missing hash (400), unknown (404)
        approve_res = client.post(
            "/api/proposals/batch-approve",
            json={
                "items": [
                    {"proposal_id": p1["id"], "expected_hash": p1["content_hash"]},
                    {"proposal_id": p2["id"], "expected_hash": "wrong-hash"},
                    {"proposal_id": p3["id"], "expected_hash": ""},
                    {"proposal_id": "prop_missing", "expected_hash": "abc"},
                ],
                "note": "batch ok",
            },
        )
        assert approve_res.status_code == 200
        body = approve_res.json()
        assert body["ok"] is False
        assert body["approved"] == 1
        assert body["failed"] == 3
        assert body["total"] == 4
        assert body["pending_proposals"] == 2
        by_id = {row["proposal_id"]: row for row in body["results"]}
        assert by_id[p1["id"]]["ok"] is True
        assert by_id[p2["id"]]["status"] == 409
        assert by_id[p3["id"]]["status"] == 400
        assert by_id["prop_missing"]["status"] == 404

        # Verify p1 actually created a document
        docs = store.list_documents(site="example.com")
        assert any(d["title"] == "Doc 1" for d in docs)

        # Batch reject: p2 with mismatched hash -> 409, p3 valid -> 200, p1 already approved -> 400
        reject_res = client.post(
            "/api/proposals/batch-reject",
            json={
                "items": [
                    {"proposal_id": p2["id"], "expected_hash": "stale-hash"},
                    {"proposal_id": p3["id"], "expected_hash": p3["content_hash"]},
                    {"proposal_id": p1["id"], "expected_hash": p1["content_hash"]},
                ],
                "note": "不需要重复归档",
            },
        )
        assert reject_res.status_code == 200
        rbody = reject_res.json()
        assert rbody["ok"] is False
        assert rbody["rejected"] == 1
        assert rbody["failed"] == 2
        assert rbody["pending_proposals"] == 1
        r_by_id = {row["proposal_id"]: row for row in rbody["results"]}
        assert r_by_id[p2["id"]]["status"] == 409
        assert r_by_id[p3["id"]]["ok"] is True
        assert r_by_id[p1["id"]]["status"] == 400

        # Finally approve p2 with correct hash -> all ok!
        final_res = client.post(
            "/api/proposals/batch-approve",
            json={"items": [{"proposal_id": p2["id"], "expected_hash": p2["content_hash"]}]},
        )
        assert final_res.status_code == 200
        fbody = final_res.json()
        assert fbody["ok"] is True
        assert fbody["approved"] == 1
        assert fbody["failed"] == 0
        assert fbody["pending_proposals"] == 0

        # >100 items must fail explicitly with 400 rather than silently dropping items 101+
        too_many = [{"proposal_id": f"prop_{i}", "expected_hash": "h"} for i in range(101)]
        assert client.post("/api/proposals/batch-approve", json={"items": too_many}).status_code == 400
        assert client.post("/api/proposals/batch-reject", json={"items": too_many, "note": "x"}).status_code == 400


def test_safe_gzip_weak_etag_vary_on_identity_head_and_pathsend_order(tmp_path: Path) -> None:
    import asyncio

    client, _app = _make_authenticated_client(tmp_path)
    with client:
        assets_dir = app_mod.WEB_DIR / "assets"
        js_assets = sorted(assets_dir.glob("*.js")) if assets_dir.exists() else []
        assert js_assets
        largest_js = max(js_assets, key=lambda p: p.stat().st_size)
        url = f"/static/assets/{largest_js.name}"

        # Gzipped asset must weaken strong ETag to W/"..."
        r_gz = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert r_gz.status_code == 200
        assert r_gz.headers.get("content-encoding") == "gzip"
        etag = r_gz.headers.get("etag", "")
        assert etag.startswith("W/"), f"Expected weak ETag on gzipped response, got {etag!r}"
        assert "Accept-Encoding" in r_gz.headers.get("vary", "")

        # Identity GET & HEAD on compressible immutable asset must still carry Vary: Accept-Encoding
        r_id = client.get(url, headers={"Accept-Encoding": "identity"})
        assert r_id.status_code == 200
        assert r_id.headers.get("content-encoding") is None
        assert "Accept-Encoding" in r_id.headers.get("vary", "")

        r_hd = client.head(url, headers={"Accept-Encoding": "gzip"})
        assert r_hd.status_code == 200
        assert "Accept-Encoding" in r_hd.headers.get("vary", "")

    # ASGI http.response.pathsend must always be preceded by http.response.start
    sent: list[dict[str, Any]] = []

    async def _run_pathsend() -> None:
        async def dummy_app(scope, receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/javascript"), (b"content-length", b"5000")],
                }
            )
            await send({"type": "http.response.pathsend", "path": "/tmp/fake.js"})

        mw = app_mod._SafeGZipMiddleware(dummy_app, minimum_size=1024)

        async def _recv():
            return {}

        async def _snd(msg):
            sent.append(msg)

        await mw(
            {"type": "http", "method": "GET", "path": "/static/assets/x.js", "headers": [(b"accept-encoding", b"gzip")]},
            _recv,
            _snd,
        )

    asyncio.run(_run_pathsend())
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.pathsend"]
    start_hdrs = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"Accept-Encoding" in start_hdrs.get(b"vary", b"")

"""Tests for HTTP Range resumable download and retry in CamoufoxProvisioner."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest

from host import camoufox_provisioner as cp


class _DroppingStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes, *, drop_after: int | None = None) -> None:
        self._payload = payload
        self._drop_after = drop_after

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._drop_after is None:
            yield self._payload
            return
        yield self._payload[: self._drop_after]
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    async def aclose(self) -> None:
        return None


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(cp.httpx, "AsyncClient", _factory)


def test_resumes_from_range_after_mid_stream_drop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"0123456789abcdef" * 4096  # 64 KB
    ranges_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range", "")
        ranges_seen.append(rng)
        if not rng:
            return httpx.Response(
                200,
                headers={"content-length": str(len(payload))},
                stream=_DroppingStream(payload, drop_after=20000),
            )
        assert rng.startswith("bytes=")
        offset = int(rng.split("=", 1)[1].split("-", 1)[0])
        tail = payload[offset:]
        return httpx.Response(
            206,
            headers={
                "content-length": str(len(tail)),
                "content-range": f"bytes {offset}-{len(payload) - 1}/{len(payload)}",
            },
            stream=_DroppingStream(tail),
        )

    _patch_client(monkeypatch, handler)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    dest = tmp_path / "camoufox.zip"
    sha, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=len(payload),
            max_attempts=4,
            retry_delay_sec=0.0,
        )
    )
    assert size == len(payload)
    assert dest.read_bytes() == payload
    assert sha == hashlib.sha256(payload).hexdigest()
    assert ranges_seen == ["", "bytes=20000-"]


def test_fallback_200_overwrites_without_duplicating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"camoufox-full-payload" * 512
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                headers={"content-length": str(len(payload))},
                stream=_DroppingStream(payload, drop_after=500),
            )
        # Server ignores Range header and returns full 200 body.
        return httpx.Response(
            200,
            headers={"content-length": str(len(payload))},
            stream=_DroppingStream(payload),
        )

    _patch_client(monkeypatch, handler)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    dest = tmp_path / "camoufox.zip"
    sha, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=len(payload),
            max_attempts=3,
            retry_delay_sec=0.0,
        )
    )
    assert calls == 2
    assert size == len(payload)
    assert dest.read_bytes() == payload
    assert sha == hashlib.sha256(payload).hexdigest()


def test_raises_after_exhausting_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"abcdefgh" * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": str(len(payload))},
            stream=_DroppingStream(payload, drop_after=100),
        )

    _patch_client(monkeypatch, handler)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    dest = tmp_path / "camoufox.zip"
    with pytest.raises(RuntimeError, match="重试 2 次后仍中断"):
        asyncio.run(
            prov._download_asset_resumable(
                "https://example.test/camoufox.zip",
                dest,
                total_size=len(payload),
                max_attempts=2,
                retry_delay_sec=0.0,
            )
        )
    # Atomic .part guarantee: incomplete download must not leave a corrupt final zip_dest
    assert not dest.exists()


def test_rejects_mismatched_content_range_and_etag_then_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"camoufox-verified-payload" * 512
    calls = 0
    seen_accept_enc: list[str] = []
    seen_if_range: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_accept_enc.append(request.headers.get("accept-encoding", ""))
        seen_if_range.append(request.headers.get("if-range", ""))
        if calls == 1:
            return httpx.Response(
                200,
                headers={"content-length": str(len(payload)), "etag": '"v1"'},
                stream=_DroppingStream(payload, drop_after=400),
            )
        if calls == 2:
            # Misaligned Content-Range offset -> must discard .part and restart cleanly
            return httpx.Response(
                206,
                headers={
                    "content-length": str(len(payload) - 100),
                    "content-range": f"bytes 100-{len(payload) - 1}/{len(payload)}",
                    "etag": '"v1"',
                },
                stream=_DroppingStream(payload[100:]),
            )
        return httpx.Response(
            200,
            headers={"content-length": str(len(payload)), "etag": '"v2"'},
            stream=_DroppingStream(payload),
        )

    _patch_client(monkeypatch, handler)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    dest = tmp_path / "camoufox.zip"
    sha, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=len(payload),
            max_attempts=4,
            retry_delay_sec=0.0,
        )
    )
    assert calls == 3
    assert size == len(payload)
    assert dest.read_bytes() == payload
    assert sha == hashlib.sha256(payload).hexdigest()
    assert all(enc == "identity" for enc in seen_accept_enc)
    assert seen_if_range[1] == '"v1"'


def test_416_already_complete_and_blocks_insecure_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"complete-bytes" * 200
    dest = tmp_path / "camoufox.zip"
    part = tmp_path / "camoufox.zip.part"
    part.write_bytes(payload)

    def handler_416(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            416,
            headers={"content-range": f"bytes */{len(payload)}"},
        )

    _patch_client(monkeypatch, handler_416)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    sha, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=0,
            max_attempts=2,
            retry_delay_sec=0.0,
        )
    )
    assert size == len(payload)
    assert sha == hashlib.sha256(payload).hexdigest()
    assert dest.read_bytes() == payload

    # Redirect to http:// or internal host must be rejected
    def handler_bad_redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    _patch_client(monkeypatch, handler_bad_redirect)
    with pytest.raises(RuntimeError, match="HTTPS|不被允许"):
        asyncio.run(
            prov._download_asset_resumable(
                "https://example.test/camoufox.zip",
                tmp_path / "bad.zip",
                max_attempts=2,
                retry_delay_sec=0.0,
            )
        )


def test_retries_transient_503_and_verifies_expected_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"valid-zip-bytes" * 64
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"retry-after": "0"})
        return httpx.Response(
            200,
            headers={"content-length": str(len(payload))},
            stream=_DroppingStream(payload),
        )

    _patch_client(monkeypatch, handler)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    dest = tmp_path / "ok.zip"
    expected = hashlib.sha256(payload).hexdigest()
    sha, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=len(payload),
            expected_sha256=f"sha256:{expected}",
            max_attempts=3,
            retry_delay_sec=0.0,
        )
    )
    assert calls == 2
    assert sha == expected
    assert size == len(payload)


def test_blocks_cgnat_dns_rebinding_and_mismatched_416_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Literal Alibaba IMDS 100.100.100.200 (RFC 6598 CGNAT) and .internal suffixes must be blocked
    with pytest.raises(RuntimeError, match="不被允许"):
        cp._validate_download_url("https://100.100.100.200/latest/meta-data/")
    with pytest.raises(RuntimeError, match="不被允许"):
        cp._validate_download_url("https://proxy-gateway.internal/file.zip")

    # DNS resolving to non-global IP (e.g. 127.0.0.1) must be blocked; Clash Fake-IP 198.18.0.1 allowed
    monkeypatch.setattr(
        cp.socket,
        "getaddrinfo",
        lambda host, *_a, **_k: [(cp.socket.AF_INET, cp.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(RuntimeError, match="非公网|受限"):
        asyncio.run(cp._validate_download_url_dns("https://rebind.example.test/camoufox.zip"))

    monkeypatch.setattr(
        cp.socket,
        "getaddrinfo",
        lambda host, *_a, **_k: [(cp.socket.AF_INET, cp.socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))],
    )
    assert asyncio.run(cp._validate_download_url_dns("https://github.com/file.zip")) == "https://github.com/file.zip"

    # Mismatched 416 total must NOT overwrite known_total and accept truncated file
    dest = tmp_path / "trunc.zip"
    part = tmp_path / "trunc.zip.part"
    part.write_bytes(b"half" * 10)  # 40 bytes, but expected known_total=80
    full_payload = b"full" * 20
    calls = 0

    def handler_416_then_200(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(416, headers={"content-range": "bytes */40"})
        return httpx.Response(
            200,
            headers={"content-length": str(len(full_payload))},
            stream=_DroppingStream(full_payload),
        )

    _patch_client(monkeypatch, handler_416_then_200)
    prov = cp.CamoufoxProvisioner(data_dir=tmp_path)
    _, size = asyncio.run(
        prov._download_asset_resumable(
            "https://example.test/camoufox.zip",
            dest,
            total_size=len(full_payload),
            max_attempts=3,
            retry_delay_sec=0.0,
        )
    )
    assert calls == 2
    assert size == len(full_payload)
    assert dest.read_bytes() == full_payload


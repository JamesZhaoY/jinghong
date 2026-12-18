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


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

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

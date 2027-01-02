"""HTTP/2 multiplexing and automatic HTTP/1.1 fallback tests for `host.llm_gateway`."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from host import llm_gateway as lg


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def _sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(lg, "asyncio_sleep", _sleep)
    monkeypatch.delenv("JINGHONG_LLM_HTTP2", raising=False)
    return delays


def _chat_ok_response(text: str = "ok") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "gpt-test",
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        },
        headers={"content-type": "application/json"},
    )


def _client_is_http2(client: httpx.AsyncClient) -> bool:
    return bool(client._transport._pool._http2)


def test_should_use_http2_policy_and_downgrade_ttl_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    gw = lg.UnifiedLLMGateway()
    https_prov = {"id": "p1", "protocol": "openai_chat", "base_url": "https://api.openai.com/v1", "model": "gpt-4o"}

    # Enabled by default for https:// when h2 is installed
    assert lg._http2_available() is True
    assert gw._should_use_http2(https_prov) is True
    assert gw._client_kwargs(https_prov, 30.0).get("http2") is True

    # HTTP/HTTPS proxies are allowed (HTTP CONNECT tunnel)
    assert gw._should_use_http2({**https_prov, "proxy_url": "http://127.0.0.1:7890"}) is True
    assert gw._should_use_http2({**https_prov, "proxy_url": "https://proxy.example.test:8443"}) is True

    # Plaintext http:// and empty base_url are disabled
    assert gw._should_use_http2({**https_prov, "base_url": "http://127.0.0.1:8080/v1"}) is False
    assert gw._should_use_http2({**https_prov, "base_url": ""}) is False
    assert "http2" not in gw._client_kwargs({**https_prov, "base_url": "http://127.0.0.1:8080/v1"}, 30.0)

    # SOCKS proxies are disabled (all variants, case-insensitive)
    for socks_url in (
        "socks5://127.0.0.1:1080",
        "socks5h://user:pass@127.0.0.1:1080",
        "socks4://127.0.0.1:1080",
        "socks4a://127.0.0.1:1080",
        "SOCKS5://127.0.0.1:1080",
    ):
        prov_socks = {**https_prov, "proxy_url": socks_url}
        assert gw._should_use_http2(prov_socks) is False
        assert "http2" not in gw._client_kwargs(prov_socks, 30.0)

    # Per-provider opt-out
    assert gw._should_use_http2({**https_prov, "http2": False}) is False
    assert gw._should_use_http2({**https_prov, "http2": "off"}) is False

    # Env toggle disables HTTP/2
    for off_val in ("0", "false", "FALSE", "off", "no"):
        monkeypatch.setenv("JINGHONG_LLM_HTTP2", off_val)
        assert lg._http2_available() is False
        assert gw._should_use_http2(https_prov) is False
        assert "http2" not in gw._client_kwargs(https_prov, 30.0)
    monkeypatch.setenv("JINGHONG_LLM_HTTP2", "1")
    assert gw._should_use_http2(https_prov) is True

    # Missing `h2` package gracefully disables HTTP/2
    orig_find_spec = importlib.util.find_spec

    def _missing_h2(name: str, package: str | None = None):
        if name == "h2":
            return None
        return orig_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _missing_h2)
    assert lg._http2_available() is False
    assert gw._should_use_http2(https_prov) is False
    assert "http2" not in gw._client_kwargs(https_prov, 30.0)
    monkeypatch.setattr(importlib.util, "find_spec", orig_find_spec)

    # Downgrade memory normalizes suffixes & host case, expires after TTL, and stays bounded
    relay = {"protocol": "openai_chat", "base_url": "https://Relay.Example.Test/v1/chat/completions", "model": "m"}
    gw._mark_http2_downgraded(relay, reason="PROTOCOL_ERROR")
    assert gw._should_use_http2({"base_url": "https://relay.example.test/v1/"}) is False
    assert gw._should_use_http2(https_prov) is True

    # Simulate TTL expiration
    base_key = gw._http2_base_key(relay)
    gw._http2_downgraded_bases[base_key] = 0.0
    assert gw._should_use_http2(relay) is True
    assert base_key not in gw._http2_downgraded_bases

    # Bounded size
    for idx in range(lg._HTTP2_DOWNGRADE_MAX_ENTRIES + 25):
        gw._mark_http2_downgraded({"base_url": f"https://host-{idx}.example.test/v1"}, reason="GOAWAY")
    assert len(gw._http2_downgraded_bases) <= lg._HTTP2_DOWNGRADE_MAX_ENTRIES


@pytest.mark.asyncio
async def test_monkeypatched_strict_fake_client_without_http2_kwarg_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom FakeAsyncClient lacking `http2` or `**kwargs` must not receive `http2=True`."""
    init_kwargs: list[dict[str, Any]] = []

    class _StrictFakeClient:
        def __init__(self, timeout: float = 30.0, proxy: str | None = None) -> None:
            init_kwargs.append({"timeout": timeout, "proxy": proxy})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: Any):
            return None

        async def post(self, url: str, *, headers=None, json=None):
            return _chat_ok_response("strict-ok")

    monkeypatch.setattr(lg.httpx, "AsyncClient", _StrictFakeClient)
    gw = lg.UnifiedLLMGateway()
    prov = {"protocol": "openai_chat", "base_url": "https://strict.example.test/v1", "model": "gpt-test", "api_key": "k"}

    assert gw._should_use_http2(prov) is True
    assert "http2" not in gw._client_kwargs(prov, 45.0)
    resp = await gw.complete(prov, system_prompt="sys", messages=[{"role": "user", "content": "hi"}], timeout=45.0)
    assert resp.content == "strict-ok"
    assert init_kwargs == [{"timeout": 45.0, "proxy": None}]


@pytest.mark.asyncio
async def test_non_streaming_http2_protocol_error_downgrades_retires_and_retries_once(
    _fast_sleep: list[float],
) -> None:
    gw = lg.UnifiedLLMGateway()
    relay_prov = {
        "id": "prov_relay_ns",
        "protocol": "openai_chat",
        "base_url": "https://relay-ns.example.test/v1",
        "model": "gpt-test",
        "api_key": "sk-secret-relay-key",
    }
    healthy_prov = {
        "id": "prov_healthy_ns",
        "protocol": "openai_chat",
        "base_url": "https://healthy-ns.example.test/v1",
        "model": "gpt-test",
        "api_key": "sk-healthy-key",
    }
    seen_calls: list[tuple[str, bool, httpx.AsyncClient]] = []

    async def _fake_post(self_client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        is_h2 = _client_is_http2(self_client)
        seen_calls.append((url, is_h2, self_client))
        if "relay-ns.example.test" in url and is_h2:
            raise httpx.RemoteProtocolError("<StreamReset stream_id:1, error_code:ErrorCodes.PROTOCOL_ERROR>")
        return _chat_ok_response("ok-h2" if is_h2 else "ok-h1")

    try:
        with patch.object(httpx.AsyncClient, "post", new=_fake_post):
            # 1st call: attempts HTTP/2 -> PROTOCOL_ERROR -> immediate downgrade + HTTP/1.1 retry
            res1 = await gw.complete(relay_prov, system_prompt="sys", messages=[{"role": "user", "content": "hi"}])
            assert res1.content == "ok-h1"
            assert _fast_sleep == []
            assert len(seen_calls) == 2
            assert seen_calls[0][1] is True
            assert seen_calls[1][1] is False

            # The broken HTTP/2 pooled client was retired and closed; pool now only has HTTP/1.1 entry
            h2_client = seen_calls[0][2]
            h1_client = seen_calls[1][2]
            assert h2_client is not h1_client
            assert h2_client.is_closed is True
            assert h1_client.is_closed is False
            loop_pool = gw._http_clients[asyncio.get_running_loop()]
            assert ("id:prov_relay_ns", "", True) not in loop_pool
            assert ("id:prov_relay_ns", "", False) in loop_pool
            assert "https://relay-ns.example.test/v1" in gw._http2_downgraded_bases

            # 2nd call to same base URL: stays on HTTP/1.1 directly without another protocol error
            res2 = await gw.complete(relay_prov, system_prompt="sys", messages=[{"role": "user", "content": "again"}])
            assert res2.content == "ok-h1"
            assert len(seen_calls) == 3
            assert seen_calls[2][1] is False
            assert seen_calls[2][2] is h1_client

            # Unrelated healthy provider still uses HTTP/2
            res3 = await gw.complete(healthy_prov, system_prompt="sys", messages=[{"role": "user", "content": "ping"}])
            assert res3.content == "ok-h2"
            assert seen_calls[3][1] is True
    finally:
        await gw.aclose()


@pytest.mark.asyncio
async def test_streaming_http2_goaway_and_pre_delta_reset_downgrade_and_retry(
    _fast_sleep: list[float],
) -> None:
    gw = lg.UnifiedLLMGateway()
    prov_goaway = {
        "id": "prov_stream_goaway",
        "protocol": "openai_chat",
        "base_url": "https://relay-goaway.example.test/v1",
        "model": "gpt-test",
        "api_key": "sk-stream-1",
    }
    prov_reset = {
        "id": "prov_stream_reset",
        "protocol": "openai_chat",
        "base_url": "https://relay-reset.example.test/v1",
        "model": "gpt-test",
        "api_key": "sk-stream-2",
    }
    seen_streams: list[tuple[str, bool, httpx.AsyncClient]] = []

    class _ResetBeforeFirstChunkResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            raise httpx.RemoteProtocolError("STREAM_RESET before first frame")
            yield ""  # pragma: no cover

    class _GoodSseResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"hello "}}]}'
            yield 'data: {"choices":[{"delta":{"content":"world"},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    @contextlib.asynccontextmanager
    async def _fake_stream(self_client: httpx.AsyncClient, method: str, url: str, **kwargs: Any):
        is_h2 = _client_is_http2(self_client)
        seen_streams.append((url, is_h2, self_client))
        if "relay-goaway.example.test" in url and is_h2:
            raise httpx.RemoteProtocolError("<ConnectionTerminated error_code:ErrorCodes.PROTOCOL_ERROR, GOAWAY>")
        if "relay-reset.example.test" in url and is_h2:
            yield _ResetBeforeFirstChunkResp()
            return
        yield _GoodSseResp()

    try:
        with patch.object(httpx.AsyncClient, "stream", new=_fake_stream):
            # Case A: GOAWAY on handshake before stream opens
            deltas_a: list[str] = []
            res_a = await gw.stream_complete(
                prov_goaway,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                on_text_delta=deltas_a.append,
            )
            assert res_a.content == "hello world"
            assert deltas_a == ["hello ", "world"]
            assert _fast_sleep == []
            assert seen_streams[0][1] is True and seen_streams[0][2].is_closed is True
            assert seen_streams[1][1] is False and seen_streams[1][2].is_closed is False

            # Subsequent call to prov_goaway stays on HTTP/1.1 without paying another GOAWAY
            deltas_a2: list[str] = []
            res_a2 = await gw.stream_complete(
                prov_goaway,
                system_prompt="sys",
                messages=[{"role": "user", "content": "second"}],
                on_text_delta=deltas_a2.append,
            )
            assert res_a2.content == "hello world"
            assert len(seen_streams) == 3
            assert seen_streams[2][1] is False
            assert seen_streams[2][2] is seen_streams[1][2]

            # Case B: STREAM_RESET inside aiter_lines BEFORE first emitted delta
            deltas_b: list[str] = []
            res_b = await gw.stream_complete(
                prov_reset,
                system_prompt="sys",
                messages=[{"role": "user", "content": "hi"}],
                on_text_delta=deltas_b.append,
            )
            assert res_b.content == "hello world"
            assert deltas_b == ["hello ", "world"]
            assert seen_streams[3][1] is True and seen_streams[3][2].is_closed is True
            assert seen_streams[4][1] is False
    finally:
        await gw.aclose()


@pytest.mark.asyncio
async def test_streaming_http2_error_after_emitted_delta_does_not_replay_but_downgrades() -> None:
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_mid_stream",
        "protocol": "openai_chat",
        "base_url": "https://relay-mid.example.test/v1",
        "model": "gpt-test",
        "api_key": "sk-mid",
    }
    seen_streams: list[tuple[bool, httpx.AsyncClient]] = []

    class _MidStreamFailResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"partial "}}]}'
            raise httpx.RemoteProtocolError("GOAWAY mid-stream")

    class _GoodSseResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}'
            yield "data: [DONE]"

    @contextlib.asynccontextmanager
    async def _fake_stream(self_client: httpx.AsyncClient, method: str, url: str, **kwargs: Any):
        is_h2 = _client_is_http2(self_client)
        seen_streams.append((is_h2, self_client))
        if is_h2:
            yield _MidStreamFailResp()
        else:
            yield _GoodSseResp()

    try:
        with patch.object(httpx.AsyncClient, "stream", new=_fake_stream):
            deltas: list[str] = []
            with pytest.raises(httpx.RemoteProtocolError, match="GOAWAY"):
                await gw.stream_complete(
                    prov,
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "hi"}],
                    on_text_delta=deltas.append,
                )
            # Never replayed after first delta was emitted
            assert deltas == ["partial "]
            assert len(seen_streams) == 1
            assert seen_streams[0][0] is True
            # H2 client was still retired and base URL downgraded for future turns
            assert seen_streams[0][1].is_closed is True
            assert gw._should_use_http2(prov) is False

            # Next turn immediately goes over HTTP/1.1 and succeeds
            deltas2: list[str] = []
            res = await gw.stream_complete(
                prov,
                system_prompt="sys",
                messages=[{"role": "user", "content": "next"}],
                on_text_delta=deltas2.append,
            )
            assert res.content == "recovered"
            assert deltas2 == ["recovered"]
            assert len(seen_streams) == 2
            assert seen_streams[1][0] is False
    finally:
        await gw.aclose()


@pytest.mark.asyncio
async def test_http2_pool_key_isolation_and_inflight_safe_retirement() -> None:
    gw = lg.UnifiedLLMGateway()
    prov = {
        "id": "prov_iso",
        "protocol": "openai_chat",
        "base_url": "https://iso.example.test/v1",
        "model": "gpt-4o",
    }
    other_prov = {
        "id": "prov_other",
        "protocol": "openai_chat",
        "base_url": "https://other.example.test/v1",
        "model": "gpt-4o",
    }
    try:
        # HTTP/2 and HTTP/1.1 clients for the same provider occupy distinct pool keys
        async with gw._acquire_client(prov, 30.0, use_http2=True) as c_h2, gw._acquire_client(
            prov, 30.0, use_http2=False
        ) as c_h1, gw._acquire_client(other_prov, 30.0, use_http2=True) as c_other:
            assert c_h2._client is not c_h1._client
            assert _client_is_http2(c_h2._client) is True
            assert _client_is_http2(c_h1._client) is False
            assert c_h2.use_http2 is True
            assert c_h1.use_http2 is False

            pool = gw._http_clients[asyncio.get_running_loop()]
            assert ("id:prov_iso", "", True) in pool
            assert ("id:prov_iso", "", False) in pool
            assert ("id:prov_other", "", True) in pool

            # Downgrading while `c_h2` is still in-flight removes it from the pool and marks pending_close,
            # WITHOUT tearing it down while active!
            await gw._downgrade_http2_for_provider(prov, reason="GOAWAY")
            assert ("id:prov_iso", "", True) not in pool
            assert ("id:prov_iso", "", False) in pool
            assert ("id:prov_other", "", True) in pool
            assert c_h2._client.is_closed is False

        # As soon as the in-flight `c_h2` context exits, it is retired cleanly; H1 and other H2 stay open!
        assert c_h2._client.is_closed is True
        assert c_h1._client.is_closed is False
        assert c_other._client.is_closed is False
    finally:
        await gw.aclose()


@pytest.mark.asyncio
async def test_non_http2_errors_do_not_downgrade_while_h2_local_protocol_error_does(
    _fast_sleep: list[float],
) -> None:
    import h2.exceptions

    gw = lg.UnifiedLLMGateway()
    prov_timeout = {
        "id": "prov_to",
        "protocol": "openai_chat",
        "base_url": "https://timeout.example.test/v1",
        "model": "gpt-test",
        "api_key": "k",
    }
    prov_http500 = {
        "id": "prov_500",
        "protocol": "openai_chat",
        "base_url": "https://err500.example.test/v1",
        "model": "gpt-test",
        "api_key": "k",
    }
    prov_h2_local = {
        "id": "prov_h2loc",
        "protocol": "openai_chat",
        "base_url": "https://h2loc.example.test/v1",
        "model": "gpt-test",
        "api_key": "k",
    }

    async def _fake_post(self_client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        is_h2 = _client_is_http2(self_client)
        if "timeout.example.test" in url:
            raise httpx.ReadTimeout("timed out")
        if "err500.example.test" in url:
            return httpx.Response(500, text='{"error": "upstream mentioned http2 goaway"}')
        if "h2loc.example.test" in url and is_h2:
            try:
                raise h2.exceptions.ProtocolError("Invalid input ConnectionInputs.RECV_HEADERS")
            except h2.exceptions.ProtocolError as h2_exc:
                raise httpx.LocalProtocolError(str(h2_exc)) from h2_exc
        return _chat_ok_response("h1-fallback-ok")

    try:
        with patch.object(httpx.AsyncClient, "post", new=_fake_post):
            with pytest.raises(httpx.ReadTimeout):
                await gw.complete(prov_timeout, system_prompt="s", messages=[{"role": "user", "content": "hi"}], max_attempts=1)
            assert gw._should_use_http2(prov_timeout) is True

            with pytest.raises(lg.LLMHTTPError):
                await gw.complete(prov_http500, system_prompt="s", messages=[{"role": "user", "content": "hi"}], max_attempts=1)
            assert gw._should_use_http2(prov_http500) is True

            # Wrapped h2.exceptions.ProtocolError triggers downgrade + HTTP/1.1 retry
            res = await gw.complete(prov_h2_local, system_prompt="s", messages=[{"role": "user", "content": "hi"}], max_attempts=1)
            assert res.content == "h1-fallback-ok"
            assert gw._should_use_http2(prov_h2_local) is False
    finally:
        await gw.aclose()


@pytest.mark.asyncio
async def test_fetch_models_and_vision_complete_http2_fallback(_fast_sleep: list[float]) -> None:
    gw = lg.UnifiedLLMGateway()
    prov_models = {
        "id": "prov_models_h2",
        "protocol": "openai_chat",
        "base_url": "https://models-h2.example.test/v1",
        "model": "gpt-test",
        "api_key": "k",
    }
    prov_vision = {
        "id": "prov_vision_h2",
        "protocol": "openai_chat",
        "base_url": "https://vision-h2.example.test/v1",
        "model": "gpt-vision",
        "api_key": "k",
    }

    async def _fake_get(self_client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        if _client_is_http2(self_client):
            raise httpx.RemoteProtocolError("PROTOCOL_ERROR")
        return httpx.Response(200, json={"data": [{"id": "gpt-test"}]}, headers={"content-type": "application/json"})

    async def _fake_post(self_client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        if _client_is_http2(self_client):
            raise httpx.RemoteProtocolError("GOAWAY")
        return _chat_ok_response("vision-h1-ok")

    try:
        with patch.object(httpx.AsyncClient, "get", new=_fake_get), patch.object(httpx.AsyncClient, "post", new=_fake_post):
            models = await gw.fetch_models(prov_models)
            assert [m["id"] for m in models] == ["gpt-test"]
            assert gw._should_use_http2(prov_models) is False

            vres = await gw.vision_complete(
                prov_vision,
                system_prompt="s",
                user_prompt="read",
                image_b64="iVBORw0KGgo=",
            )
            assert vres.content == "vision-h1-ok"
            assert gw._should_use_http2(prov_vision) is False
    finally:
        await gw.aclose()

"""Retry semantics for the multi-protocol LLM gateway.

Covers the two reusable helpers (`_post_with_retry`, `_stream_with_retry`) and the
streaming guarantee that a retry never replays already-emitted deltas.
"""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import httpx
import pytest

from host import llm_gateway as lg


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record retry delays instead of actually sleeping."""
    delays: list[float] = []

    async def _sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(lg, "asyncio_sleep", _sleep)
    return delays


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _ok_json() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "gpt-test",
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
        headers={"content-type": "application/json"},
    )


def _status(code: int, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(code, text="transient", headers=headers or {})


async def test_post_retries_429_then_succeeds(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _status(429) if calls["n"] < 3 else _ok_json()

    async with _client(handler) as client:
        resp = await lg._post_with_retry(client, "https://example.test/v1/x", headers={}, body={}, label="t")

    assert resp.status_code == 200
    assert calls["n"] == 3
    assert len(_fast_sleep) == 2
    assert _fast_sleep[0] < _fast_sleep[1]


async def test_post_gives_up_after_max_attempts(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _status(503)

    async with _client(handler) as client:
        with pytest.raises(RuntimeError, match="HTTP 503"):
            await lg._post_with_retry(
                client, "https://example.test/v1/x", headers={}, body={}, label="t", max_attempts=3
            )

    assert calls["n"] == 3
    assert len(_fast_sleep) == 2


async def test_post_does_not_retry_client_errors(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _status(403)

    async with _client(handler) as client:
        with pytest.raises(RuntimeError, match="HTTP 403"):
            await lg._post_with_retry(client, "https://example.test/v1/x", headers={}, body={}, label="t")

    assert calls["n"] == 1
    assert _fast_sleep == []


async def test_post_retries_transport_errors(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return _ok_json()

    async with _client(handler) as client:
        resp = await lg._post_with_retry(client, "https://example.test/v1/x", headers={}, body={}, label="t")

    assert resp.status_code == 200
    assert calls["n"] == 2
    assert len(_fast_sleep) == 1


async def test_post_honors_retry_after_header(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _status(429, headers={"retry-after": "2"}) if calls["n"] == 1 else _ok_json()

    async with _client(handler) as client:
        await lg._post_with_retry(client, "https://example.test/v1/x", headers={}, body={}, label="t")

    assert _fast_sleep == [2.0]


async def test_stream_retries_transient_status_before_first_chunk(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _status(503)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=b'data: {"x":1}\n\n'
        )

    async with _client(handler) as client:
        async with lg._stream_with_retry(
            client, "https://example.test/v1/x", headers={}, body={}, label="t"
        ) as resp:
            body = await resp.aread()

    assert resp.status_code == 200
    assert body == b'data: {"x":1}\n\n'
    assert calls["n"] == 2
    assert len(_fast_sleep) == 1


async def test_stream_does_not_retry_after_deltas_emitted() -> None:
    """Once the caller sees data, an error must propagate, never replay."""
    emitted: list[str] = []

    class _BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
            raise httpx.ReadError("connection dropped mid-stream")

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_BrokenStream())

    gateway = lg.UnifiedLLMGateway()
    provider = {
        "protocol": "openai_chat",
        "base_url": "https://example.test/v1",
        "model": "gpt-test",
        "api_key": "k",
    }

    async def _on_text(delta: str) -> None:
        emitted.append(delta)

    async with _client(handler) as client:
        with pytest.raises(httpx.ReadError):
            await gateway._stream_openai_chat(
                client, provider, "sys", [{"role": "user", "content": "hi"}], [], _on_text, None
            )

    assert emitted == ["a"]
    assert calls["n"] == 1


async def test_complete_wraps_protocol_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """`complete` must route through the retrying protocol calls, not bare httpx."""
    gateway = lg.UnifiedLLMGateway()
    seen: dict[str, Any] = {}

    class _FakeClient:
        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    async def _fake_call(
        self, client, provider, system_prompt, messages, tools, *, max_attempts=3, base_delay=0.5
    ) -> lg.NormalizedLLMResponse:
        seen["attempts"] = max_attempts
        return lg.NormalizedLLMResponse(content="ok")

    monkeypatch.setattr(lg.httpx, "AsyncClient", lambda **kw: _FakeClient())
    monkeypatch.setattr(gateway, "_call_openai_chat", _fake_call.__get__(gateway, type(gateway)))

    provider = {"protocol": "openai_chat", "base_url": "https://example.test/v1", "model": "m"}
    resp = await gateway.complete(
        provider, system_prompt="s", messages=[{"role": "user", "content": "hi"}], max_attempts=5
    )

    assert resp.content == "ok"
    assert seen["attempts"] == 5


async def test_stream_keeps_response_open_while_caller_reads() -> None:
    """The stream must not be finalized by the garbage collector mid-read.

    `_stream_with_retry` used to call `client.stream(...).__aenter__()` on a temporary.
    The context-manager object was then unreferenced, so GC closed the response a few
    chunks in, surfacing as `httpx.ReadError('')` — an empty error with no explanation.
    Reading every line and asserting nothing closed early locks that lifetime in place.
    """
    closed_at: list[int] = []
    seen: dict[str, int] = {"lines": 0}

    class _CountingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx in range(6):
                await asyncio.sleep(0)
                seen["lines"] = idx + 1
                yield f'data: {{"i":{idx}}}\n\n'.encode()

        async def aclose(self) -> None:
            closed_at.append(seen["lines"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_CountingStream()
        )

    async with _client(handler) as client:
        async with lg._stream_with_retry(
            client, "https://example.test/v1/x", headers={}, body={}, label="t"
        ) as resp:
            gc.collect()
            lines = [line async for line in resp.aiter_lines()]

    assert len(lines) == 12  # 6 data frames + 6 blank separators
    assert closed_at and closed_at[0] == 6, "stream closed before the caller finished reading"


async def test_stream_retries_cloudflare_524_then_succeeds(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}
    cf_html = (
        "<!DOCTYPE html><html lang='en-US'><head>"
        "<title>22y.uk | 524: A timeout occurred</title></head>"
        "<body>Ray ID: <code>a1b2c3d4e5f60708</code></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(524, text=cf_html, headers={"content-type": "text/html; charset=UTF-8"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b'data: {"ok":true}\n\n')

    async with _client(handler) as client:
        async with lg._stream_with_retry(
            client, "https://example.test/v1/chat/completions", headers={}, body={}, label="OpenAI Chat"
        ) as resp:
            body = await resp.aread()

    assert resp.status_code == 200
    assert body == b'data: {"ok":true}\n\n'
    assert calls["n"] == 2
    assert len(_fast_sleep) == 1


async def test_stream_524_exhausted_summarizes_cloudflare_html(_fast_sleep: list[float]) -> None:
    calls = {"n": 0}
    cf_html = (
        "<!DOCTYPE html>\n<!--[if lt IE 7]> <html class='no-js'> <![endif]-->\n"
        "<head>\n<title>22y.uk | 524: A timeout occurred</title>\n</head>\n"
        "<body><p>Origin timed out</p><span>Cloudflare Ray ID: <strong>9f8e7d6c5b4a3210</strong></span></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(524, text=cf_html, headers={"content-type": "text/html; charset=UTF-8"})

    async with _client(handler) as client:
        with pytest.raises(RuntimeError) as exc_info:
            async with lg._stream_with_retry(
                client,
                "https://example.test/v1/chat/completions",
                headers={},
                body={},
                label="OpenAI Chat",
                max_attempts=3,
            ):
                pass

    msg = str(exc_info.value)
    assert calls["n"] == 3
    assert len(_fast_sleep) == 2
    assert "OpenAI Chat HTTP 524: 22y.uk | 524: A timeout occurred (CF Ray ID: 9f8e7d6c5b4a3210)" == msg
    assert "<!DOCTYPE" not in msg


def test_summarize_http_error_body_and_orchestrator_524_hint() -> None:
    from host.agent_orchestrator import AgentOrchestrator

    # Plain JSON error passes through unchanged.
    raw_json = '{"error":{"message":"invalid_api_key"}}'
    assert lg._summarize_http_error_body(raw_json, "application/json") == raw_json

    # HTML without <title> strips tags cleanly.
    no_title = "<html><body><h1>502 Bad Gateway</h1><p>nginx</p></body></html>"
    assert lg._summarize_http_error_body(no_title, "text/html") == "502 Bad Gateway nginx"

    hint_524 = AgentOrchestrator._build_runtime_error_hint(
        RuntimeError("OpenAI Chat HTTP 524: 22y.uk | 524: A timeout occurred"),
        "OpenAI Chat HTTP 524: 22y.uk | 524: A timeout occurred",
    )
    assert "HTTP 524" in hint_524
    assert "Cloudflare" in hint_524

    hint_522 = AgentOrchestrator._build_runtime_error_hint(
        RuntimeError("OpenAI Chat HTTP 522: 22y.uk | 522: Connection timed out"),
        "OpenAI Chat HTTP 522: 22y.uk | 522: Connection timed out",
    )
    assert "HTTP 52x" in hint_522

    hint_net = AgentOrchestrator._build_runtime_error_hint(
        TimeoutError("Read timed out"),
        "Read timed out",
    )
    assert "网络" in hint_net


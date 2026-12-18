"""Tests for wdmail/HTML iCloud pickup links with preserved query parameters."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from host import maildesk_bridge as mb
from host.state_db import HostStateStore


def test_wdmail_html_pickup_parser() -> None:
    empty_html = "<html><body><div>暂无邮件</div></body></html>"
    assert mb._parse_wdmail_html_messages(empty_html) == []

    mail_html = (
        '<html><body><article><h2>Your login code</h2>'
        '<pre>style preview</pre>'
        '<iframe srcdoc="&lt;p&gt;Code: 482910&lt;/p&gt;'
        '&lt;a href=&quot;https://example.test/verify?token=abc123&quot;&gt;Verify&lt;/a&gt;"></iframe>'
        '</article></body></html>'
    )
    msgs = mb._parse_wdmail_html_messages(mail_html)
    assert len(msgs) == 1
    assert msgs[0]["subject"] == "Your login code"
    art = mb.extract_verification_artifacts(msgs[0]["subject"], msgs[0]["html"], msgs[0]["preview"])
    assert art["primary_code"] == "482910"
    assert art["primary_link"] == "https://example.test/verify?token=abc123"


def test_wdmail_pickup_preserves_existing_query_params(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        html = (
            '<html><body><article><h2>Verify account</h2>'
            '<iframe srcdoc="&lt;p&gt;OTP: 918273&lt;/p&gt;"></iframe>'
            '</article></body></html>'
        )
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text=html)

    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(mb.httpx, "AsyncClient", _factory)
    gw = mb.MaildeskScopedGateway(HostStateStore(data_dir=tmp_path))
    messages = asyncio.run(
        gw._fetch_icloud_pickup_or_prime(
            "demo@icloud.com",
            {"pickup_url": "https://api.wdmail.top/m?e=abc123&f=html"},
            top=10,
            include_sanitized_body=False,
        )
    )
    assert seen_urls == ["https://api.wdmail.top/m?e=abc123&f=html"]
    assert len(messages) == 1
    assert messages[0]["primary_code"] == "918273"


def test_wdmail_parser_handles_multi_articles_meta_data_srcdoc_and_redos() -> None:
    html_multi = (
        '<html><body>'
        '<article><h2>First alert</h2><p>From: noreply@alpha.test</p><time datetime="2026-12-18T10:00:00Z">now</time>'
        '<iframe data-srcdoc="&lt;p&gt;FAKE: 000000&lt;/p&gt;" srcdoc="&lt;p&gt;Code: 112233&lt;/p&gt;"></iframe></article>'
        '<article><h2>Second alert</h2><p>发件人: security@beta.test</p><p>Date: 2026-12-18T10:05:00Z</p>'
        '<pre>&lt;a href=&quot;https://evil.test/verify&quot;&gt;fake&lt;/a&gt; OTP 445566</pre></article>'
        '</body></html>'
    )
    msgs = mb._parse_wdmail_html_messages(html_multi)
    assert len(msgs) == 2
    assert msgs[0]["from"] == "noreply@alpha.test"
    assert msgs[0]["date"] == "2026-12-18T10:00:00Z"
    assert "000000" not in msgs[0]["html"]
    assert "112233" in msgs[0]["html"]
    assert msgs[1]["from"] == "security@beta.test"
    assert msgs[1]["date"] == "2026-12-18T10:05:00Z"
    # Escaped <a> inside <pre> must not survive as raw anchor tag
    assert "<a " not in msgs[1]["body"].lower()
    # Deterministic ID across repeated parses
    assert msgs[0]["id"] == mb._parse_wdmail_html_messages(html_multi)[0]["id"]

    # Crafted unclosed tags must parse linearly without ReDoS hang
    crafted = "<script>" * 5000 + "<article><h2>Fast</h2><p>Code: 778899</p></article>"
    # Inside unclosed script, parser stays fast and fails cleanly as unrecognizable
    with pytest.raises(RuntimeError):
        mb._parse_wdmail_html_messages(crafted)


def test_wdmail_json_mode_query_preservation_and_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "big=1" in str(request.url):
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                content=b"a" * (mb._MAX_PICKUP_HTML_BYTES + 1024),
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "success": True,
                "messages": [{"id": "j1", "subject": "JSON OTP", "from": "a@b.test", "body": "Code: 654321"}],
            },
        )

    real_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(mb.httpx, "AsyncClient", _factory)
    gw = mb.MaildeskScopedGateway(HostStateStore(data_dir=tmp_path))

    # api.wdmail.top with explicit f=json parses JSON cleanly
    msgs = asyncio.run(
        gw._fetch_icloud_pickup_or_prime(
            "demo@icloud.com",
            {"pickup_url": "https://api.wdmail.top/m?e=tok1&f=json"},
            top=10,
            include_sanitized_body=False,
        )
    )
    assert seen_urls[-1] == "https://api.wdmail.top/m?e=tok1&f=json"
    assert len(msgs) == 1 and msgs[0]["primary_code"] == "654321"

    # Non-wdmail pickup URL with existing query token preserves its query string
    msgs2 = asyncio.run(
        gw._fetch_icloud_pickup_or_prime(
            "demo@icloud.com",
            {"pickup_url": "https://pickup.example.test/inbox?token=secret123"},
            top=10,
            include_sanitized_body=False,
        )
    )
    assert seen_urls[-1] == "https://pickup.example.test/inbox?token=secret123"
    assert len(msgs2) == 1

    # Oversized HTML response aborts cleanly
    with pytest.raises(RuntimeError, match="超过上限"):
        asyncio.run(
            gw._fetch_icloud_pickup_or_prime(
                "demo@icloud.com",
                {"pickup_url": "https://api.wdmail.top/m?e=tok1&f=html&big=1"},
                top=10,
                include_sanitized_body=False,
            )
        )


def test_wdmail_html5_omitted_head_close_and_fallback_anchor_neutralization() -> None:
    # HTML5 document omitting optional </head> tag before <body> must still parse <article>
    html_no_head_close = (
        '<!doctype html><html><head><meta charset="utf-8"><title>wdmail</title>'
        '<body><article><h2>Verify Account</h2>'
        '<p>Code: 987654 and escaped &lt;a href="https://evil.example/phish"&gt;click&lt;/a&gt;</p>'
        "</article></body></html>"
    )
    msgs = mb._parse_wdmail_html_messages(html_no_head_close)
    assert len(msgs) == 1
    assert msgs[0]["subject"] == "Verify Account"
    assert "987654" in msgs[0]["body"]
    assert "<a " not in msgs[0]["body"].lower()


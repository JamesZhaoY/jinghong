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

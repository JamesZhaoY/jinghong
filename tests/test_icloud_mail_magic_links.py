"""Regression tests for iCloud magic-link extraction, HME sender matching, pickup HTML/links ingestion, and IMAP HME filtering."""

from __future__ import annotations

import asyncio
import email as py_email
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import httpx
import pytest

from host.maildesk_bridge import (
    MaildeskScopedGateway,
    _build_normalized_message,
    _decode_icloud_hme_sender,
    _extract_mime_parts,
    _imap_recipient_matches,
    _parse_email_timestamp,
    _sender_matches_keyword,
    extract_verification_artifacts,
)
from host.state_db import HostStateStore


def test_extract_verification_artifacts_magic_link_ranking_and_security():
    raw_html = """
    <html>
      <head><style>body { background: url(https://cdn.example.com/bg.png); }</style></head>
      <body>
        <img src="https://track.example.com/wf/open?token=pixel_token_123" width="1" height="1" />
        <p>Click below to sign in:</p>
        <a data-href="https://noise.example.com/verify-decoy" href="https://chat.sakana.ai/__/auth/action?mode=signIn&amp;oobCode=SAKANA_OOB_42&amp;lang=en">Sign in to Sakana AI</a>
        <a href="https://chat.sakana.ai/privacy-policy">Privacy</a>
        <a href="https://chat.sakana.ai/unsubscribe?id=99">Unsubscribe</a>
        <a href="javascript:alert(1)">Bad JS</a>
      </body>
    </html>
    """
    art = extract_verification_artifacts(
        "Sign in to Sakana AI",
        raw_html,
        preview="Click below to sign in: Sign in to Sakana AI",
        extra_links=[
            "javascript:alert(2)",
            "mailto:support@sakana.ai",
            "data:text/html,<script>alert(1)</script>",
            "https://bad.example.com/has\nnewline",
            "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=SAKANA_OOB_42&lang=en",
        ],
    )
    expected = "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=SAKANA_OOB_42&lang=en"
    assert art["primary_link"] == expected
    assert art["verification_links"][0] == expected
    # Noise and unsafe schemes must never appear.
    for link in art["verification_links"]:
        assert link.startswith(("http://", "https://"))
        assert "privacy" not in link
        assert "unsubscribe" not in link
        assert "javascript:" not in link
        assert "mailto:" not in link
        assert "bg.png" not in link


def test_extract_verification_artifacts_combines_multipart_html_and_plain():
    msg = MIMEMultipart("alternative")
    msg["Subject"] = "Sign in to Claude"
    msg["From"] = "no-reply@mail.anthropic.com"
    msg["To"] = "alias@icloud.com"
    msg.attach(MIMEText("Use verification code 482910 if asked.\nSign in to Claude\n", "plain", "utf-8"))
    msg.attach(
        MIMEText(
            '<html><body><p>Welcome!</p><a href="https://claude.ai/magic-link#tok_xyz_123">Sign in to Claude</a></body></html>',
            "html",
            "utf-8",
        )
    )

    html_body, text_body, preview = _extract_mime_parts(msg)
    normalized = _build_normalized_message(
        msg_id="m1",
        folder="inbox",
        subject="Sign in to Claude",
        from_addr="no-reply@mail.anthropic.com",
        received_at="2026-12-17T01:08:17Z",
        received_epoch=1797469697.0,
        raw_content=html_body or text_body,
        preview=preview,
        include_sanitized_body=True,
        extra_artifact_text=text_body if (html_body and text_body) else "",
    )
    assert normalized["primary_code"] == "482910"
    assert normalized["primary_link"] == "https://claude.ai/magic-link#tok_xyz_123"
    # sanitized_body should not duplicate plain text + HTML text.
    assert normalized["sanitized_body"].count("Sign in to Claude") == 1


def test_icloud_hme_sender_decoding_and_keyword_matching():
    sakana_hme = "noreply_at_chat_sakana_ai_pk517by6ja6dyy_6f1n8045@icloud.com"
    assert _decode_icloud_hme_sender(sakana_hme) == "noreply@chat.sakana.ai"
    assert _sender_matches_keyword(sakana_hme, "sakana.ai") is True
    assert _sender_matches_keyword(sakana_hme, "chat.sakana.ai") is True
    assert _sender_matches_keyword(sakana_hme, "noreply@chat.sakana.ai") is True
    assert _sender_matches_keyword(sakana_hme, "sakana") is True
    assert _sender_matches_keyword(sakana_hme, "openai.com") is False

    hyphen_hme = "no_reply_at_my_app_example_com_sh693167nk466c_37js6006@icloud.com"
    assert _sender_matches_keyword(hyphen_hme, "no-reply@my-app.example.com") is True
    assert _sender_matches_keyword(hyphen_hme, "my-app.example.com") is True

    subq_hme = "hello_at_mail_subq_ai_sh693167nk466c_37js6006@icloud.com"
    assert _sender_matches_keyword(subq_hme, "subq.ai") is True
    assert _sender_matches_keyword(subq_hme, "hello@mail.subq.ai") is True

    # Non-HME senders must keep strict substring semantics.
    assert _decode_icloud_hme_sender("alice@gmail.com") == ""
    assert _sender_matches_keyword("alice@gmail.com", "gmail.com") is True
    assert _sender_matches_keyword("alice@gmail.com", "alice.gmail.com") is False


def test_imap_recipient_matches_hme_headers_and_strict_boundaries():
    alias = "01_cranial_devout@icloud.com"

    # Apple HME rewrites To to display-only label while storing exact alias in X-iCloud-HME.
    msg_hme = py_email.message_from_string(
        f"From: noreply_at_chat_sakana_ai_pk517by6ja6dyy_6f1n8045@icloud.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=chat.sakana.ai\r\n"
        f"\r\nBody"
    )
    assert _imap_recipient_matches(msg_hme, alias) is True

    # Reject prefix/suffix collisions on X-iCloud-HME and To.
    msg_fake_hme = py_email.message_from_string(
        f"To: other@icloud.com\r\nX-iCloud-HME: p={alias}.evil.com; extra={alias}\r\n\r\nBody"
    )
    assert _imap_recipient_matches(msg_fake_hme, alias) is False

    msg_orig = py_email.message_from_string(
        f"To: other@icloud.com\r\nOriginal-Recipient: rfc822; {alias}\r\n\r\nBody"
    )
    assert _imap_recipient_matches(msg_orig, alias) is True

    msg_fwd = py_email.message_from_string(
        f"To: other@icloud.com\r\nX-Forwarded-To: {alias}\r\n\r\nBody"
    )
    assert _imap_recipient_matches(msg_fwd, alias) is True

    msg_rcvd_ok = py_email.message_from_string(
        f"To: other@icloud.com\r\nReceived: from mx.example.com for <{alias}>; Thu, 17 Dec 2026 01:08:17 +0000\r\n\r\nBody"
    )
    assert _imap_recipient_matches(msg_rcvd_ok, alias) is True

    msg_rcvd_bad = py_email.message_from_string(
        f"To: other@icloud.com\r\nReceived: from mx.example.com for <x{alias}.evil>; Thu, 17 Dec 2026 01:08:17 +0000\r\n\r\nBody"
    )
    assert _imap_recipient_matches(msg_rcvd_bad, alias) is False


def test_parse_email_timestamp_supports_iso_and_rfc2822():
    ts_iso = _parse_email_timestamp("2026-12-17T09:08:17+08:00")
    ts_z = _parse_email_timestamp("2026-12-17T01:08:17Z")
    ts_rfc = _parse_email_timestamp("Thu, 17 Dec 2026 01:08:17 +0000")
    assert ts_iso > 0
    assert ts_iso == pytest.approx(ts_z, abs=1.0)
    assert ts_rfc == pytest.approx(ts_z, abs=1.0)
    assert _parse_email_timestamp("not-a-date") == 0.0


def _seed_icloud_prime_account(store: HostStateStore, email_addr: str, pickup_url: str) -> None:
    store.upsert_mailbox_credentials(
        [
            (
                email_addr,
                {
                    "kind": "icloud_prime",
                    "prime_account_id": "acc_test",
                    "pickup_url": pickup_url,
                },
            )
        ]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_prime', 'acc_test', 'test', 'ready', 1, ?)
            """,
            (email_addr, time.time()),
        )


def test_fetch_icloud_pickup_consumes_html_links_sender_hme_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    addr = "01_cranial_devout@icloud.com"
    pickup_url = "http://127.0.0.1:8081/api/pickup/deadbeef01234567"
    _seed_icloud_prime_account(store, addr, pickup_url)

    mode = {"case": "html_and_links"}

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def stream(self, method: str, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
            client = self

            class _StreamCtx:
                async def __aenter__(self) -> httpx.Response:
                    return await client.get(url, params=params, headers=headers)

                async def __aexit__(self, *args: Any) -> None:
                    return None

            return _StreamCtx()

        async def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
            c = mode["case"]
            if c == "html_and_links":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "messages": [
                                {
                                    "id": "INBOX:6833",
                                    "folder": "INBOX",
                                    "subject": "Sign in to Sakana AI",
                                    "from": "noreply_at_chat_sakana_ai_pk517by6ja6dyy_6f1n8045@icloud.com",
                                    "date": "Thu, 17 Dec 2026 01:08:17 +0000",
                                    "preview": "Hello,\n\nSign in to Sakana AI\n",
                                    "html": '<html><body><a href="https://chat.sakana.ai/__/auth/action?mode=signIn&amp;oobCode=ABC123">Sign in to Sakana AI</a></body></html>',
                                    "links": [
                                        "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=ABC123",
                                        "javascript:alert(1)",
                                    ],
                                }
                            ]
                        },
                    },
                )
            if c == "links_only":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "messages": [
                                {
                                    "id": "INBOX:6834",
                                    "folder": "INBOX",
                                    "subject": "Sign in to Claude",
                                    "from": "no_reply_at_mail_anthropic_com_pk517by6ja6dyy_6f1n8045@icloud.com",
                                    "date": "2026-12-17T09:10:00+08:00",
                                    "preview": "Click the button to sign in to Claude.",
                                    "links": ["https://claude.ai/magic-link#tok_999"],
                                }
                            ]
                        },
                    },
                )
            if c == "html_only_with_big_style":
                big_style = "<style>" + ("body { color: #111; }\n" * 40) + "</style>"
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "messages": [
                                {
                                    "id": "INBOX:6835",
                                    "folder": "INBOX",
                                    "subject": "Magic Login",
                                    "from": "noreply@example.com",
                                    "date": "2026-12-17T09:12:00+08:00",
                                    "html": f'<html><head>{big_style}</head><body><a href="https://app.example.com/auth/magic?t=xyz">Log in now</a></body></html>',
                                }
                            ]
                        },
                    },
                )
            if c == "timeout":
                raise httpx.ReadTimeout("")
            if c == "http_503":
                return httpx.Response(
                    503,
                    json={"success": False, "message": "请让邮箱管理员配置 IMAP"},
                )
            raise AssertionError(f"unexpected case {c}")

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    # Case 1: HTML + links + RFC2822 date + Apple HME sender_keyword matching
    msgs = asyncio.run(gw.fetch_messages(addr, sender_keyword="sakana.ai", include_sanitized_body=True))
    assert len(msgs) == 1
    assert msgs[0]["primary_link"] == "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=ABC123"
    assert msgs[0]["received_epoch"] > 0
    assert all(u.startswith("https://") for u in msgs[0]["verification_links"])

    # Case 2: Links-only response (no html field) still surfaces magic link
    mode["case"] = "links_only"
    msgs2 = asyncio.run(gw.fetch_messages(addr, sender_keyword="anthropic.com"))
    assert len(msgs2) == 1
    assert msgs2[0]["primary_link"] == "https://claude.ai/magic-link#tok_999"

    # Case 3: HTML-only response with large <style> block strips CSS before preview truncation
    mode["case"] = "html_only_with_big_style"
    msgs3 = asyncio.run(gw.fetch_messages(addr, include_sanitized_body=True))
    assert len(msgs3) == 1
    assert msgs3[0]["primary_link"] == "https://app.example.com/auth/magic?t=xyz"
    assert "color: #111" not in msgs3[0]["sanitized_preview"]
    assert "Log in now" in msgs3[0]["sanitized_preview"]

    # Case 4: Timeout surfaces readable error and persists status='error'
    mode["case"] = "timeout"
    with pytest.raises(RuntimeError, match="超时"):
        asyncio.run(gw.fetch_messages(addr))
    with store._connect() as conn:
        row = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
    assert row["status"] == "error"
    assert "超时" in row["last_error"]

    # Case 5: Non-200 error surfaces server message
    mode["case"] = "http_503"
    with pytest.raises(RuntimeError, match="请让邮箱管理员配置 IMAP"):
        asyncio.run(gw.fetch_messages(addr))


def test_imap_fetch_sync_targeted_hme_search_and_fallback(monkeypatch: pytest.MonkeyPatch):
    alias = "01_cranial_devout@icloud.com"
    raw_hme_email = (
        f"From: noreply_at_chat_sakana_ai_pk517by6ja6dyy_6f1n8045@icloud.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=chat.sakana.ai\r\n"
        f"Subject: Sign in to Sakana AI\r\n"
        f"Date: Thu, 17 Dec 2026 01:08:17 +0000\r\n"
        f"Message-ID: <sakana-1@example.com>\r\n"
        f"MIME-Version: 1.0\r\n"
        f'Content-Type: multipart/alternative; boundary="b1"\r\n'
        f"\r\n"
        f"--b1\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Sign in to Sakana AI\r\n"
        f"--b1\r\n"
        f"Content-Type: text/html; charset=utf-8\r\n\r\n"
        f'<a href="https://chat.sakana.ai/__/auth/action?mode=signIn&amp;oobCode=IMAP_99">Sign in to Sakana AI</a>\r\n'
        f"--b1--\r\n"
    ).encode("utf-8")

    search_calls: list[tuple[Any, ...]] = []

    class FakeIMAP4SSL:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"logged in"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"1"]

        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command == "SEARCH":
                search_calls.append((self.folder, args))
                if self.folder == "INBOX" and "TO" in args:
                    return "OK", [b"6833"]
                return "OK", [b""]
            if command == "FETCH":
                uid_bytes = args[0]
                if uid_bytes == b"6833":
                    return "OK", [(b"6833 (BODY[] {100})", raw_hme_email), b")"]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    import imaplib

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP4SSL)

    results = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="xxxx-xxxx-xxxx-xxxx",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
    )
    assert len(results) == 1
    assert results[0]["primary_link"] == "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=IMAP_99"
    # Verify targeted TO, independent HEADER X-iCloud-HME, and bounded SINCE searches (zero OR)
    # were issued for INBOX so no forwarded/HME message can be shadowed by an older TO hit.
    inbox_searches = [args for folder, args in search_calls if folder == "INBOX"]
    assert len(inbox_searches) == 3
    assert "TO" in inbox_searches[0] and "OR" not in inbox_searches[0]
    assert "HEADER" in inbox_searches[1] and "X-iCloud-HME" in inbox_searches[1] and "OR" not in inbox_searches[1]
    assert any("SINCE" in str(a) for a in inbox_searches[2]) and "OR" not in inbox_searches[2]


def test_imap_fetch_sync_merges_older_to_and_newer_hme_without_missing_hme(monkeypatch: pytest.MonkeyPatch):
    """Older TO match must NOT shadow a newer HME-only email (both HEADER-hit and HEADER-rejected paths)."""
    alias = "07_mixed_alias@icloud.com"
    raw_old_to = (
        f"From: billing@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Old invoice\r\n"
        f"Date: Thu, 17 Dec 2026 01:00:00 +0000\r\n"
        f"Message-ID: <old-to-5001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Old message body 111111\r\n"
    ).encode("utf-8")
    raw_new_hme = (
        f"From: auth@example.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=example.com\r\n"
        f"Subject: New verification code\r\n"
        f"Date: Thu, 17 Dec 2026 02:30:00 +0000\r\n"
        f"Message-ID: <new-hme-5002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your fresh OTP code is 998877\r\n"
    ).encode("utf-8")

    hdr_old_to = (
        f"From: billing@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Old invoice\r\n"
        f"Date: Thu, 17 Dec 2026 01:00:00 +0000\r\n"
        f"Message-ID: <old-to-5001@example.com>\r\n\r\n"
    ).encode("utf-8")
    hdr_new_hme = (
        f"From: auth@example.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=example.com\r\n"
        f"Subject: New verification code\r\n"
        f"Date: Thu, 17 Dec 2026 02:30:00 +0000\r\n"
        f"Message-ID: <new-hme-5002@example.com>\r\n\r\n"
    ).encode("utf-8")

    mode = {"reject_hme_search": False}

    class FakeMixedIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"2"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args:
                    return "OK", [b"5001"]
                if "HEADER" in args and "X-iCloud-HME" in args:
                    if mode["reject_hme_search"]:
                        return "NO", [b"unsupported"]
                    return "OK", [b"5001 5002"]  # overlap 5001 verifies dedup
                return "OK", [b"5001 5002"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    parts: list[Any] = []
                    for u in spec.split(b","):
                        if u == b"5001":
                            parts.append((b"1 (UID 5001 BODY[HEADER.FIELDS] {100})", hdr_old_to))
                        elif u == b"5002":
                            parts.append((b"2 (UID 5002 BODY[HEADER.FIELDS] {100})", hdr_new_hme))
                    return "OK", parts
                parts = []
                for u in spec.split(b","):
                    if u == b"5001":
                        parts.append((b"1 (UID 5001 BODY[] {100})", raw_old_to))
                    elif u == b"5002":
                        parts.append((b"2 (UID 5002 BODY[] {100})", raw_new_hme))
                return "OK", parts
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    import imaplib

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeMixedIMAP)

    # Subcase A: Independent HEADER X-iCloud-HME succeeds and merges with TO (deduplicating 5001)
    res_both = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
    )
    assert [m["id"] for m in res_both] == ["INBOX:5002", "INBOX:5001"]
    assert res_both[0]["primary_code"] == "998877"

    # Even with top=1, the newer HME email (UID 5002) wins over older TO email (UID 5001)
    res_top1 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
    )
    assert len(res_top1) == 1
    assert res_top1[0]["id"] == "INBOX:5002"
    assert res_top1[0]["primary_code"] == "998877"

    # Subcase B: Server rejects HEADER X-iCloud-HME with NO -> bounded SINCE merge still finds newer 5002
    mode["reject_hme_search"] = True
    res_fallback = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
    )
    assert [m["id"] for m in res_fallback] == ["INBOX:5002", "INBOX:5001"]
    assert res_fallback[0]["primary_code"] == "998877"


def test_imap_fetch_sync_finds_newest_x_original_to_forwarded_mail_despite_older_to_and_hme(
    monkeypatch: pytest.MonkeyPatch,
):
    """Older TO (5001) + older X-iCloud-HME (5002) hits must NOT hide a newer X-Original-To mail (5003)."""
    alias = "08_forwarded_newest@icloud.com"
    raw_5001 = (
        f"From: a@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Older regular mail\r\n"
        f"Date: Thu, 17 Dec 2026 01:00:00 +0000\r\n"
        f"Message-ID: <m-5001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 111111\r\n"
    ).encode("utf-8")
    raw_5002 = (
        f"From: b@example.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=example.com\r\n"
        f"Subject: Older HME mail\r\n"
        f"Date: Thu, 17 Dec 2026 02:00:00 +0000\r\n"
        f"Message-ID: <m-5002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 222222\r\n"
    ).encode("utf-8")
    raw_5003 = (
        f"From: auth@example.com\r\n"
        f"To: master@icloud.com\r\n"
        f"X-Original-To: {alias}\r\n"
        f"Subject: Latest forwarded OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <m-5003@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Latest OTP code is 333333\r\n"
    ).encode("utf-8")

    hdrs = {
        b"5001": raw_5001.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
        b"5002": raw_5002.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
        b"5003": raw_5003.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
    }
    raws = {b"5001": raw_5001, b"5002": raw_5002, b"5003": raw_5003}

    class FakeThreeWayIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"3"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args:
                    return "OK", [b"5001"]
                if "HEADER" in args and "X-iCloud-HME" in args:
                    return "OK", [b"5002"]
                return "OK", [b"5001 5002 5003"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                source = hdrs if "HEADER.FIELDS" in item else raws
                tag = b"BODY[HEADER.FIELDS]" if "HEADER.FIELDS" in item else b"BODY[]"
                parts: list[Any] = []
                for idx, u in enumerate(spec.split(b","), 1):
                    if u in source:
                        parts.append((f"{idx} (UID ".encode() + u + b" " + tag + b" {100})", source[u]))
                return "OK", parts
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    import imaplib

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeThreeWayIMAP)

    # With top=1, newest X-Original-To mail (5003) MUST win over older TO (5001) and HME (5002)
    top1 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
    )
    assert len(top1) == 1
    assert top1[0]["id"] == "INBOX:5003"
    assert top1[0]["primary_code"] == "333333"

    # With top=5, all 3 are returned newest-first with zero duplicates
    all3 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
    )
    assert [m["id"] for m in all3] == ["INBOX:5003", "INBOX:5002", "INBOX:5001"]


def test_imap_fetch_sync_falls_back_to_broad_scan_when_targeted_empty(monkeypatch: pytest.MonkeyPatch):
    alias = "02_fallback_alias@icloud.com"
    raw_fwd_email = (
        f"From: noreply@example.com\r\n"
        f"To: master@icloud.com\r\n"
        f"X-Original-To: {alias}\r\n"
        f"Subject: Verify login\r\n"
        f"Date: Thu, 17 Dec 2026 02:00:00 +0000\r\n"
        f"Message-ID: <fallback-1@example.com>\r\n"
        f"Content-Type: text/html; charset=utf-8\r\n"
        f"\r\n"
        f'<a href="https://example.com/login?token=FALLBACK_77">Sign in</a>\r\n'
    ).encode("utf-8")

    search_calls: list[tuple[Any, ...]] = []

    class FakeIMAPFallback:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"logged in"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"1"]

        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command == "SEARCH":
                search_calls.append((self.folder, args))
                if self.folder == "INBOX" and ("TO" in args or "HEADER" in args):
                    return "OK", [b""]
                if self.folder == "INBOX":
                    return "OK", [b"7001"]
                return "OK", [b""]
            if command == "FETCH" and args[0] == b"7001":
                return "OK", [(b"7001 (BODY[] {100})", raw_fwd_email), b")"]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    import imaplib

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAPFallback)

    results = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="xxxx-xxxx-xxxx-xxxx",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=False,
    )
    assert len(results) == 1
    assert results[0]["primary_link"] == "https://example.com/login?token=FALLBACK_77"
    inbox_searches = [args for folder, args in search_calls if folder == "INBOX"]
    assert len(inbox_searches) == 3
    assert "TO" in inbox_searches[0] and "OR" not in inbox_searches[0]
    assert "HEADER" in inbox_searches[1] and "X-iCloud-HME" in inbox_searches[1]


def test_fetch_icloud_prime_inbox_endpoint_consumes_html_and_handles_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    addr = "03_prime_only@icloud.com"
    store.upsert_mailbox_credentials(
        [(addr, {"kind": "icloud_prime", "prime_account_id": "acc_1", "pickup_url": ""})]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_prime', 'acc_1', 'prime', 'ready', 1, ?)
            """,
            (addr, time.time()),
        )

    state = {"timeout": False}

    class FakePrimeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakePrimeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def stream(self, method: str, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
            client = self

            class _StreamCtx:
                async def __aenter__(self) -> httpx.Response:
                    return await client.get(url, params=params, headers=headers)

                async def __aexit__(self, *args: Any) -> None:
                    return None

            return _StreamCtx()

        async def get(self, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> httpx.Response:
            assert url.endswith("/api/inbox")
            assert (params or {}).get("folder") == "all"
            assert (params or {}).get("body") == "1"
            if state["timeout"]:
                raise httpx.ConnectTimeout("")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "messages": [
                            {
                                "id": "INBOX:99",
                                "folder": "INBOX",
                                "subject": "Sign in",
                                "from": "noreply_at_chat_sakana_ai_pk517by6ja6dyy_6f1n8045@icloud.com",
                                "date": "2026-12-17T09:30:00+08:00",
                                "preview": "Sign in to Sakana AI",
                                "body_html": '<a href="https://chat.sakana.ai/__/auth/action?mode=signIn&amp;oobCode=PRIME_88">Sign in</a>',
                            }
                        ]
                    },
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakePrimeClient)

    msgs = asyncio.run(gw.fetch_messages(addr, sender_keyword="chat.sakana.ai"))
    assert len(msgs) == 1
    assert msgs[0]["primary_link"] == "https://chat.sakana.ai/__/auth/action?mode=signIn&oobCode=PRIME_88"

    state["timeout"] = True
    with pytest.raises(RuntimeError, match="超时"):
        asyncio.run(gw.fetch_messages(addr))


def test_icloud_prime_prefers_direct_inbox_with_dynamic_window_and_pickup_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    addr = "04_fast_prime@icloud.com"
    pickup_url = "https://icloud.example.test/api/pickup/abcdef0123456789"
    _seed_icloud_prime_account(store, addr, pickup_url)

    async def _noop_dns(_host: str) -> None:
        return None

    from host import maildesk_bridge as mb

    monkeypatch.setattr(mb, "_validate_external_pickup_dns", _noop_dns)

    calls: list[tuple[str, dict[str, Any]]] = []
    mode = {"fail_prime": False}

    class FakeRoutingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeRoutingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def stream(self, method: str, url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
            client = self

            class _StreamCtx:
                async def __aenter__(self) -> httpx.Response:
                    return await client.get(url, params=params, headers=headers)

                async def __aexit__(self, *args: Any) -> None:
                    return None

            return _StreamCtx()

        async def get(
            self,
            url: str,
            params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            calls.append((url, dict(params or {})))
            if url.endswith("/api/inbox") and mode["fail_prime"]:
                raise httpx.ConnectError("connection refused")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "messages": [
                            {
                                "id": "INBOX:501",
                                "folder": "INBOX",
                                "subject": "Verification Code",
                                "from": "noreply@example.com",
                                "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "preview": "Your verification code is 778899",
                            }
                        ]
                    },
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeRoutingClient)

    # 1. Prefers direct /api/inbox over public pickup_url, shrinks days=1 for recent since_epoch, and honors folders=("inbox",)
    now = time.time()
    msgs = asyncio.run(
        gw.fetch_messages(
            addr,
            folders=("inbox",),
            top=5,
            since_epoch=now - 300,
            include_sanitized_body=True,
        )
    )
    assert len(msgs) == 1
    assert msgs[0]["primary_code"] == "778899"
    assert len(calls) == 1
    assert calls[0][0].endswith("/api/inbox")
    assert calls[0][1]["folder"] == "inbox"
    assert calls[0][1]["days"] == "1"
    assert calls[0][1]["limit"] == "5"

    # 2. When local /api/inbox refuses connection, automatically falls back to pickup_url and caches cooldown
    calls.clear()
    mode["fail_prime"] = True
    msgs2 = asyncio.run(gw.fetch_messages(addr, top=5, since_epoch=now - 300))
    assert len(msgs2) == 1
    assert len(calls) == 2
    assert calls[0][0].endswith("/api/inbox")
    assert calls[1][0] == pickup_url
    assert calls[1][1]["days"] == "1"

    # 3. During cooldown, subsequent call skips /api/inbox completely and goes straight to pickup_url
    calls.clear()
    msgs3 = asyncio.run(gw.fetch_messages(addr, folders=("inbox",), top=5, since_epoch=now - 300))
    assert len(msgs3) == 1
    assert len(calls) == 1
    assert calls[0][0] == pickup_url
    assert calls[0][1]["folder"] == "inbox"


def test_wait_for_verification_icloud_polls_inbox_first_then_widens_to_junk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    addr = "05_junk_otp@icloud.com"
    _seed_icloud_prime_account(store, addr, "")

    seen_polls: list[dict[str, Any]] = []

    class FakeWaitClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeWaitClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(
            self,
            url: str,
            params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            p = dict(params or {})
            seen_polls.append(p)
            if p.get("folder") == "inbox":
                return httpx.Response(200, json={"success": True, "data": {"messages": []}})
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "messages": [
                            {
                                "id": "Junk:99",
                                "folder": "Junk",
                                "subject": "Login code",
                                "from": "security@example.com",
                                "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "preview": "Code: 314159",
                            }
                        ]
                    },
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeWaitClient)

    res = asyncio.run(
        gw.wait_for_verification(
            addr,
            since_epoch=time.time() - 60,
            timeout_sec=5.0,
            poll_interval_sec=0.05,
        )
    )
    assert res["found"] is True
    assert res["message"]["primary_code"] == "314159"
    assert len(seen_polls) == 2
    assert seen_polls[0]["folder"] == "inbox"
    assert seen_polls[0]["limit"] == "5"
    assert seen_polls[0]["days"] == "1"
    assert seen_polls[1]["folder"] == "all"


def test_imap_conn_pool_reuses_probes_and_retries_stale_connection():
    import imaplib

    from host.maildesk_bridge import _ImapConnPool

    alias = "06_pooled@icloud.com"
    raw_mail = (
        f"From: noreply@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Pooled OTP\r\n"
        f"Date: {time.strftime('%a, %d %b %Y %H:%M:%S +0000', time.gmtime())}\r\n"
        f"Message-ID: <pooled-1@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your code is 246810\r\n"
    ).encode("utf-8")

    stats = {"dials": 0, "logins": 0, "noops": 0, "logouts": 0, "fail_next_select": False, "folders_seen": []}

    class FakePooledIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            stats["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            stats["logins"] += 1
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            stats["noops"] += 1
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            if stats["fail_next_select"]:
                stats["fail_next_select"] = False
                raise imaplib.IMAP4.abort("socket EOF")
            self.folder = mailbox.strip('"')
            stats["folders_seen"].append(self.folder)
            return "OK", [b"1"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder == "INBOX" and "TO" in args:
                    return "OK", [b"42"]
                return "OK", [b""]
            if cmd == "FETCH" and args[0] == b"42":
                return "OK", [(b"42 (UID 42 BODY[] {100})", raw_mail), b")"]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            stats["logouts"] += 1
            return "BYE", []

    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakePooledIMAP)

    # First fetch dials once and honors folders=("inbox",)
    r1 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert len(r1) == 1 and r1[0]["primary_code"] == "246810"
    assert stats["dials"] == 1 and stats["logins"] == 1 and stats["logouts"] == 0
    assert stats["folders_seen"] == ["INBOX"]

    # Second fetch reuses the pooled connection without re-dialing
    r2 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert len(r2) == 1
    assert stats["dials"] == 1 and stats["logins"] == 1

    # Simulate stale pooled connection aborting mid-select -> auto-discards and retries with fresh dial
    stats["fail_next_select"] = True
    r3 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email="master@icloud.com",
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert len(r3) == 1
    assert stats["dials"] == 2 and stats["logouts"] == 1

    # close_all cleans up remaining idle connection
    closed = pool.close_all()
    assert closed == 1 and stats["logouts"] == 2


def test_imap_fetch_keyword_filter_runs_before_top_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P2-01: subject_keyword / sender_keyword filtering must happen before [:top] truncation."""
    import imaplib

    alias = "09_kw_before_top@icloud.com"
    master = "master@icloud.com"
    raw_5001 = (
        f"From: Billing Team <billing@example.com>\r\n"
        f"To: {alias}\r\n"
        f"Subject: =?UTF-8?B?T2xkIEludm9pY2UgQ29kZQ==?=\r\n"
        f"Date: Thu, 17 Dec 2026 01:00:00 +0000\r\n"
        f"Message-ID: <kw-5001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Invoice code 111111\r\n"
    ).encode("utf-8")
    raw_5003 = (
        f"From: Weekly News <news@other.com>\r\n"
        f"To: {master}\r\n"
        f"X-Original-To: {alias}\r\n"
        f"Subject: Weekly Newsletter\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <kw-5003@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"General announcement\r\n"
    ).encode("utf-8")
    hdrs = {
        b"5001": raw_5001.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
        b"5003": raw_5003.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
    }
    raws = {b"5001": raw_5001, b"5003": raw_5003}
    state: dict[str, Any] = {"reject_headers": False, "body_fetches": []}

    class FakeKwIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"2"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args:
                    return "OK", [b"5001"]
                if "HEADER" in args and "X-iCloud-HME" in args:
                    return "OK", [b""]
                return "OK", [b"5001 5003"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    if state["reject_headers"]:
                        return "NO", []
                    parts = [
                        (f"{i} (UID ".encode() + u + b" BODY[HEADER.FIELDS] {100})", hdrs[u])
                        for i, u in enumerate(spec.split(b","), 1)
                        if u in hdrs
                    ]
                    return "OK", parts
                state["body_fetches"].append(spec)
                parts = [
                    (f"{i} (UID ".encode() + u + b" BODY[] {100})", raws[u])
                    for i, u in enumerate(spec.split(b","), 1)
                    if u in raws
                ]
                return "OK", parts
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeKwIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
            (
                master,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
        ]
    )
    with store._connect() as conn:
        for email_row in (alias, master):
            conn.execute(
                """
                INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
                """,
                (email_row, master, time.time()),
            )

    # 1. top=1 without keywords still returns the newest forwarded email (5003)
    res_plain = asyncio.run(gw.fetch_messages(alias, top=1))
    assert [m["id"] for m in res_plain] == ["INBOX:5003"]

    # 2. top=1 with subject_keyword targeting older direct TO email (5001) MUST hit 5001
    #    and only download 5001's body (not 5003's)
    state["body_fetches"].clear()
    seen_nonmatching: set[tuple[str, str, str]] = set()
    res_subj = asyncio.run(
        gw.fetch_messages(
            alias,
            top=1,
            subject_keyword="Old Invoice",
            seen_nonmatching_uids=seen_nonmatching,
        )
    )
    assert [m["id"] for m in res_subj] == ["INBOX:5001"]
    assert res_subj[0]["primary_code"] == "111111"
    assert state["body_fetches"] == [b"5001"]
    # Keyword mismatch must NOT pollute seen_nonmatching_uids (5003 is still a valid alias mail)
    assert all(uid != "5003" for _, _, uid in seen_nonmatching)

    # 3. top=1 with sender_keyword targeting older email MUST also hit 5001
    res_sender = asyncio.run(gw.fetch_messages(alias, top=1, sender_keyword="billing@example.com"))
    assert [m["id"] for m in res_sender] == ["INBOX:5001"]

    # 4. Non-alias master mailbox query with top=1 + subject_keyword MUST NOT truncate to newest before filtering
    res_master = asyncio.run(gw.fetch_messages(master, top=1, subject_keyword="Old Invoice"))
    assert [m["id"] for m in res_master] == ["INBOX:5001"]

    # 5. Fallback when HEADER.FIELDS returns NO: Phase 2 still filters keywords before counting toward top
    state["reject_headers"] = True
    res_fallback = asyncio.run(gw.fetch_messages(alias, top=1, subject_keyword="Old Invoice"))
    assert [m["id"] for m in res_fallback] == ["INBOX:5001"]


def test_imap_fetch_since_bad_preserves_targeted_hits_and_abort_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P2-02: SINCE IMAP4.error (BAD) keeps TO/HME results; IMAP4.abort/OSError retries pooled connection."""
    import imaplib

    from host.maildesk_bridge import _ImapConnPool

    alias = "10_since_bad@icloud.com"
    master = "master@icloud.com"
    raw_5001 = (
        f"From: a@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Old TO mail\r\n"
        f"Date: Thu, 17 Dec 2026 01:00:00 +0000\r\n"
        f"Message-ID: <sb-5001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 123456\r\n"
    ).encode("utf-8")
    raw_5002 = (
        f"From: b@example.com\r\n"
        f"To: =?UTF-8?B?6ZqQ6JeP6YKu5Lu25Zyw5Z2A?=\r\n"
        f"X-iCloud-HME: p={alias}; d=example.com\r\n"
        f"Subject: Newer HME mail\r\n"
        f"Date: Thu, 17 Dec 2026 02:00:00 +0000\r\n"
        f"Message-ID: <sb-5002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 654321\r\n"
    ).encode("utf-8")
    hdrs = {
        b"5001": raw_5001.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
        b"5002": raw_5002.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
    }
    raws = {b"5001": raw_5001, b"5002": raw_5002}
    stats: dict[str, Any] = {
        "dials": 0,
        "logouts": 0,
        "since_mode": "bad",
        "to_oserror_once": False,
    }

    class FakeSinceErrIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            stats["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"2"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args:
                    if stats["to_oserror_once"]:
                        stats["to_oserror_once"] = False
                        raise OSError("connection reset by peer")
                    return "OK", [b"5001"]
                if "HEADER" in args and "X-iCloud-HME" in args:
                    return "OK", [b"5002"]
                if any(isinstance(a, str) and a.startswith("(SINCE ") for a in args):
                    if stats["since_mode"] == "bad":
                        raise imaplib.IMAP4.error("SEARCH failed: BAD")
                    if stats["since_mode"] == "abort_once":
                        stats["since_mode"] = "ok"
                        raise imaplib.IMAP4.abort("socket EOF")
                    return "OK", [b"5001 5002"]
                return "OK", [b"5001 5002"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                source = hdrs if "HEADER.FIELDS" in item else raws
                tag = b"BODY[HEADER.FIELDS]" if "HEADER.FIELDS" in item else b"BODY[]"
                parts = [
                    (f"{i} (UID ".encode() + u + b" " + tag + b" {100})", source[u])
                    for i, u in enumerate(spec.split(b","), 1)
                    if u in source
                ]
                return "OK", parts
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            stats["logouts"] += 1
            return "BYE", []

    # Subcase A: Full fetch_messages() with SINCE raising IMAP4.error("BAD") preserves TO & HME hits
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeSinceErrIMAP)
    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            )
        ]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
            """,
            (alias, master, time.time()),
        )
    res_bad = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res_bad] == ["INBOX:5002", "INBOX:5001"]
    assert res_bad[0]["primary_code"] == "654321"

    # Subcase B: Pooled connection abort on SINCE propagates, discards broken socket, and retries cleanly
    stats["dials"] = 0
    stats["logouts"] = 0
    stats["since_mode"] = "ok"
    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakeSinceErrIMAP)
    r_warm = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert [m["id"] for m in r_warm] == ["INBOX:5002", "INBOX:5001"]
    assert stats["dials"] == 1

    stats["since_mode"] = "abort_once"
    r_abort_retry = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert [m["id"] for m in r_abort_retry] == ["INBOX:5002", "INBOX:5001"]
    assert stats["dials"] == 2 and stats["logouts"] == 1

    # Subcase C: OSError during TO search on pooled socket also propagates and triggers reconnect
    stats["to_oserror_once"] = True
    r_oserr_retry = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        folders=("inbox",),
        imap_pool=pool,
    )
    assert [m["id"] for m in r_oserr_retry] == ["INBOX:5002", "INBOX:5001"]
    assert stats["dials"] == 3 and stats["logouts"] == 2
    pool.close_all()


def test_imap_fetch_inbox_search_failure_not_masked_by_empty_junk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P2-01: INBOX search failure (SINCE+ALL BAD) must not be masked by an empty OK in Junk."""
    import imaplib

    from host.maildesk_bridge import _ImapConnPool

    alias = "11_folder_err@icloud.com"
    master = "master@icloud.com"
    raw_junk = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Junk OTP\r\n"
        f"Date: Thu, 17 Dec 2026 02:00:00 +0000\r\n"
        f"Message-ID: <junk-6001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your code is 778899\r\n"
    ).encode("utf-8")
    raw_inbox = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Inbox OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <inbox-6002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your code is 112233\r\n"
    ).encode("utf-8")
    state: dict[str, Any] = {
        "inbox_fail": True,
        "inbox_fail_once": False,
        "junk_has_match": False,
        "dials": 0,
        "logouts": 0,
    }

    class FakePartialFailIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            state["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"1"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder == "INBOX":
                    if "TO" in args or ("HEADER" in args and "X-iCloud-HME" in args):
                        return "OK", [b""]
                    if state["inbox_fail"]:
                        raise imaplib.IMAP4.error("SEARCH failed: BAD")
                    if state["inbox_fail_once"]:
                        if "ALL" in args:
                            state["inbox_fail_once"] = False
                        raise imaplib.IMAP4.error("SEARCH failed: BAD")
                    return "OK", [b"6002"]
                if self.folder == "Junk":
                    if state["junk_has_match"]:
                        if "TO" in args:
                            return "OK", [b"6001"]
                        return "OK", [b"6001"]
                    return "OK", [b""]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    return "NO", []
                if spec == b"6001":
                    return "OK", [(b"1 (UID 6001 BODY[] {100})", raw_junk)]
                if spec == b"6002":
                    return "OK", [(b"1 (UID 6002 BODY[] {100})", raw_inbox)]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            state["logouts"] += 1
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakePartialFailIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                master,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
        ]
    )
    with store._connect() as conn:
        for email_row in (master, alias):
            conn.execute(
                """
                INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
                """,
                (email_row, master, time.time()),
            )

    # Subcase A: Master account — INBOX SINCE+ALL fail BAD, Junk returns empty OK -> MUST raise and mark error
    with pytest.raises(RuntimeError, match="SEARCH failed: BAD"):
        asyncio.run(gw.fetch_messages(master, top=5))
    with store._connect() as conn:
        master_status = conn.execute("SELECT status FROM mail_accounts WHERE email = ?", (master,)).fetchone()[0]
    assert master_status == "error"

    # Subcase B: Alias account — INBOX TO/HME empty, SINCE+ALL fail BAD, Junk returns empty OK -> MUST raise
    with pytest.raises(RuntimeError, match="SEARCH failed: BAD"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        alias_status = conn.execute("SELECT status FROM mail_accounts WHERE email = ?", (alias,)).fetchone()[0]
    assert alias_status == "error"

    # Subcase C: Pooled retry — reused connection fails INBOX BAD while Junk is empty -> discards & retries cleanly
    state["dials"] = 0
    state["logouts"] = 0
    state["inbox_fail"] = False
    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakePartialFailIMAP)
    warm = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in warm] == ["INBOX:6002"]
    assert state["dials"] == 1

    state["inbox_fail_once"] = True
    retried = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in retried] == ["INBOX:6002"]
    assert state["dials"] == 2 and state["logouts"] == 1
    pool.close_all()

    # Subcase D: INBOX fails BAD, but Junk genuinely returns a matching mail -> preserve Junk result
    state["inbox_fail"] = True
    state["junk_has_match"] = True
    res_junk = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res_junk] == ["Junk:6001"]
    assert res_junk[0]["primary_code"] == "778899"


def test_imap_fetch_header_fields_failure_chunks_and_bounds_body_downloads(
    monkeypatch: pytest.MonkeyPatch,
):
    """P2-02: When HEADER.FIELDS fails (NO/BAD), body fallback must fetch small chunks,
    stop immediately once `top` matches are found, and never bulk-download 80 bodies at once."""
    import imaplib

    alias = "12_chunked_fallback@icloud.com"
    master = "master@icloud.com"

    all_uids = [str(5001 + i).encode("ascii") for i in range(80)]
    all_uids_line = b" ".join(all_uids)
    config: dict[str, Any] = {
        "target_uids": {b"5079"},
        "to_uids": b"",
        "header_mode": "no",
        "body_batches": [],
    }

    def _build_raw(uid_b: bytes) -> bytes:
        uid_s = uid_b.decode("ascii")
        if uid_b in config["target_uids"]:
            return (
                f"From: auth@example.com\r\n"
                f"To: {alias}\r\n"
                f"Subject: Target OTP {uid_s}\r\n"
                f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
                f"Message-ID: <chunk-{uid_s}@example.com>\r\n"
                f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                f"Verification code {uid_s}99\r\n"
            ).encode("utf-8")
        return (
            f"From: news@other.com\r\n"
            f"To: someone_else@icloud.com\r\n"
            f"Subject: Noise mail {uid_s}\r\n"
            f"Date: Thu, 17 Dec 2026 02:00:00 +0000\r\n"
            f"Message-ID: <noise-{uid_s}@example.com>\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"Unrelated body\r\n"
        ).encode("utf-8")

    class FakeBigInboxNoHeadersIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"80" if self.folder == "INBOX" else b"0"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args:
                    return "OK", [config["to_uids"]]
                if "HEADER" in args and "X-iCloud-HME" in args:
                    return "OK", [b""]
                return "OK", [all_uids_line]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    if config["header_mode"] == "bad":
                        raise imaplib.IMAP4.error("FETCH HEADER.FIELDS BAD")
                    return "NO", []
                uids = spec.split(b",")
                config["body_batches"].append(uids)
                parts = [
                    (f"{i} (UID ".encode() + u + b" BODY[] {100})", _build_raw(u))
                    for i, u in enumerate(uids, 1)
                ]
                return "OK", parts
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeBigInboxNoHeadersIMAP)

    # Subcase A: Match in 2nd newest message (5079) -> only 1 chunk of 4 bodies fetched (NOT 80)
    res_a = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
    )
    assert [m["id"] for m in res_a] == ["INBOX:5079"]
    assert len(config["body_batches"]) == 1
    assert len(config["body_batches"][0]) == 4
    assert sum(len(b) for b in config["body_batches"]) == 4

    # Subcase B: Match in 6th newest message (5075) -> stops after 2 chunks (8 bodies total, NOT 80)
    config["target_uids"] = {b"5075"}
    config["body_batches"].clear()
    res_b = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
    )
    assert [m["id"] for m in res_b] == ["INBOX:5075"]
    assert len(config["body_batches"]) == 2
    assert all(len(b) <= 4 for b in config["body_batches"])
    assert sum(len(b) for b in config["body_batches"]) == 8

    # Subcase C: 25th newest mail (5056) matched ONLY via local X-Original-To header (not TO/HME)
    # -> progressive expansion past 24 finds 5056 in chunk 7 (28 bodies total, NOT 80)
    orig_build_raw = _build_raw

    def _build_raw_with_forwarded(uid_b: bytes) -> bytes:
        if uid_b == b"5056":
            return (
                f"From: auth@example.com\r\n"
                f"To: {master}\r\n"
                f"X-Original-To: {alias}\r\n"
                f"Subject: Target OTP 5056\r\n"
                f"Date: Thu, 17 Dec 2026 02:50:00 +0000\r\n"
                f"Message-ID: <fwd-5056@example.com>\r\n"
                f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                f"Verification code 505699\r\n"
            ).encode("utf-8")
        return orig_build_raw(uid_b)

    _build_raw = _build_raw_with_forwarded  # type: ignore[assignment]
    config["target_uids"] = set()
    config["to_uids"] = b""
    config["body_batches"].clear()
    res_25th = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
    )
    assert [m["id"] for m in res_25th] == ["INBOX:5056"]
    assert len(config["body_batches"]) == 7
    assert sum(len(b) for b in config["body_batches"]) == 28
    assert all(len(b) <= 4 for b in config["body_batches"])
    _build_raw = orig_build_raw  # type: ignore[assignment]

    # Subcase D: Zero matches across 80 UIDs with polling seen_nonmatching_uids ->
    # Poll 1 scans in <=4-UID chunks up to cap 80 and caches non-matching UIDs;
    # Poll 2 skips all 80 cached UIDs and fetches ONLY newly arrived UID 5081 (1 body).
    config["target_uids"] = set()
    config["body_batches"].clear()
    seen_cache: set[tuple[str, str, str]] = set()
    res_empty = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
        seen_nonmatching_uids=seen_cache,
    )
    assert res_empty == []
    assert sum(len(b) for b in config["body_batches"]) == 80
    assert all(len(b) <= 4 for b in config["body_batches"])
    assert len(seen_cache) == 80

    all_uids_line = b" ".join(all_uids + [b"5081"])
    config["target_uids"] = {b"5081"}
    config["body_batches"].clear()
    res_poll2 = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
        seen_nonmatching_uids=seen_cache,
    )
    assert [m["id"] for m in res_poll2] == ["INBOX:5081"]
    assert config["body_batches"] == [[b"5081"]]

    # Subcase E: HEADER.FIELDS raises BAD + 120-UID inbox with older server-matched TO UID (5001)
    # beyond the 80-UID recent window -> still locates 5001 via priority_uids without fetching all 120
    big_120 = [str(5001 + i).encode("ascii") for i in range(120)]
    all_uids_line = b" ".join(big_120)
    config["header_mode"] = "bad"
    config["target_uids"] = {b"5001"}
    config["to_uids"] = b"5001"
    config["body_batches"].clear()
    res_e = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=1,
        include_sanitized_body=True,
        subject_keyword="Target OTP",
    )
    assert [m["id"] for m in res_e] == ["INBOX:5001"]
    assert sum(len(b) for b in config["body_batches"]) == 81
    assert all(len(b) <= 4 for b in config["body_batches"])


def test_imap_fetch_protocol_no_on_all_searches_raises_and_retries_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """P1: Protocol-level ('NO', [...]) on all SEARCH commands must raise an error,
    mark mailbox error, trigger pooled connection retry, and log diagnostics on partial success."""
    import imaplib
    import logging

    from host.maildesk_bridge import _ImapConnPool

    alias = "13_search_no@icloud.com"
    master = "master@icloud.com"
    raw_inbox = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Recovered OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <no-rec-7001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 445566\r\n"
    ).encode("utf-8")
    raw_junk = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Junk Fallback OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:05:00 +0000\r\n"
        f"Message-ID: <no-junk-7002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 665544\r\n"
    ).encode("utf-8")
    state: dict[str, Any] = {
        "inbox_no": True,
        "inbox_no_once": False,
        "junk_mode": "empty_ok",
        "dials": 0,
        "logouts": 0,
    }

    class FakeNoSearchIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            state["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"1"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder == "INBOX":
                    if state["inbox_no"]:
                        return "NO", [b"[UNAVAILABLE] search refused"]
                    if state["inbox_no_once"]:
                        if "ALL" in args:
                            state["inbox_no_once"] = False
                        return "NO", [b"[UNAVAILABLE] temp search refused"]
                    if "TO" in args or any(isinstance(a, str) and a.startswith("(SINCE ") for a in args):
                        return "OK", [b"7001"]
                    return "OK", [b""]
                if self.folder == "Junk":
                    if state["junk_mode"] == "no":
                        return "NO", [b"[UNAVAILABLE] junk refused"]
                    if state["junk_mode"] == "match":
                        return "OK", [b"7002"]
                    return "OK", [b""]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    return "NO", []
                if spec == b"7001":
                    return "OK", [(b"1 (UID 7001 BODY[] {100})", raw_inbox)]
                if spec == b"7002":
                    return "OK", [(b"1 (UID 7002 BODY[] {100})", raw_junk)]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            state["logouts"] += 1
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeNoSearchIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
            (
                master,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            ),
        ]
    )
    with store._connect() as conn:
        for email_row in (alias, master):
            conn.execute(
                """
                INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
                """,
                (email_row, master, time.time()),
            )

    # Subcase A: Alias — all INBOX searches return NO and Junk returns empty OK -> MUST fail and mark error
    with pytest.raises(RuntimeError, match="returned NO"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        row = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert row[0] == "error"
    assert "returned NO" in row[1]

    # Subcase B: Master — INBOX SINCE+ALL return NO and Junk returns NO -> MUST fail and mark error
    state["junk_mode"] = "no"
    with pytest.raises(RuntimeError, match="returned NO"):
        asyncio.run(gw.fetch_messages(master, top=5))
    with store._connect() as conn:
        row_m = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (master,)).fetchone()
    assert row_m[0] == "error"
    assert "returned NO" in row_m[1]

    # Subcase C: Pooled retry — reused connection gets NO on INBOX -> discards, dials fresh, succeeds
    state["dials"] = 0
    state["logouts"] = 0
    state["inbox_no"] = False
    state["junk_mode"] = "empty_ok"
    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakeNoSearchIMAP)
    r_warm = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_warm] == ["INBOX:7001"]
    assert state["dials"] == 1

    state["inbox_no_once"] = True
    r_retried = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_retried] == ["INBOX:7001"]
    assert state["dials"] == 2 and state["logouts"] == 1
    pool.close_all()

    # Subcase D: INBOX returns NO on all searches, Junk returns a real match -> keep Junk result and log warning
    state["inbox_no"] = True
    state["junk_mode"] = "match"
    with caplog.at_level(logging.WARNING, logger="host.maildesk_bridge"):
        res_partial = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res_partial] == ["Junk:7002"]
    assert res_partial[0]["primary_code"] == "665544"
    assert any("partial folder failure" in rec.message and "INBOX" in rec.message for rec in caplog.records)


def test_imap_fetch_select_and_body_fetch_no_bad_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """P1: SELECT NO/BAD and total BODY.PEEK[] FETCH NO must be treated as folder-level errors,
    never masked into active+empty, retry pooled connections, and preserve partial-folder hits."""
    import imaplib
    import logging

    from host.maildesk_bridge import _ImapConnPool

    alias = "14_select_no@icloud.com"
    master = "master@icloud.com"
    raw_inbox = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Select OK OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <sel-8001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 135790\r\n"
    ).encode("utf-8")
    raw_junk = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Junk Survives Select NO\r\n"
        f"Date: Thu, 17 Dec 2026 03:05:00 +0000\r\n"
        f"Message-ID: <sel-8002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Code 246801\r\n"
    ).encode("utf-8")
    state: dict[str, Any] = {
        "inbox_select": "no",
        "junk_select": "empty_ok",
        "inbox_body_no": False,
        "dials": 0,
        "logouts": 0,
    }

    class FakeSelectFailIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            state["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            if self.folder == "INBOX":
                mode = state["inbox_select"]
                if mode == "no":
                    return "NO", [b"[UNAVAILABLE] mailbox denied"]
                if mode == "no_once":
                    state["inbox_select"] = "ok"
                    return "NO", [b"[UNAVAILABLE] temp mailbox denied"]
                if mode == "bad":
                    raise imaplib.IMAP4.error("SELECT failed: BAD")
                if mode == "abort_once":
                    state["inbox_select"] = "ok"
                    raise imaplib.IMAP4.abort("socket EOF during select")
                return "OK", [b"1"]
            if self.folder == "Junk":
                jmode = state["junk_select"]
                if jmode == "bad":
                    raise imaplib.IMAP4.error("SELECT failed: BAD")
                if jmode == "empty_ok":
                    return "OK", [b"0"]
                return "OK", [b"1"]
            return "OK", [b"0"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder == "INBOX":
                    if "TO" in args or any(isinstance(a, str) and a.startswith("(SINCE ") for a in args):
                        return "OK", [b"8001"]
                    return "OK", [b""]
                if self.folder == "Junk" and state["junk_select"] == "match":
                    return "OK", [b"8002"]
                return "OK", [b""]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    return "NO", []
                if spec == b"8001":
                    if state["inbox_body_no"]:
                        return "NO", [b"[UNAVAILABLE] fetch denied"]
                    return "OK", [(b"1 (UID 8001 BODY[] {100})", raw_inbox)]
                if spec == b"8002":
                    return "OK", [(b"1 (UID 8002 BODY[] {100})", raw_junk)]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            state["logouts"] += 1
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeSelectFailIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            )
        ]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
            """,
            (alias, master, time.time()),
        )

    # 1. INBOX SELECT returns NO + Junk empty OK -> MUST fail with error status & detail (not active/[])
    with pytest.raises(RuntimeError, match=r"IMAP INBOX SELECT returned NO: \[UNAVAILABLE\] mailbox denied"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        row = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert row[0] == "error"
    assert "SELECT returned NO" in row[1]

    # 2. Both INBOX and Junk SELECT raise BAD -> MUST fail and mark error
    state["inbox_select"] = "bad"
    state["junk_select"] = "bad"
    with pytest.raises(RuntimeError, match="SELECT failed: BAD"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        row2 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert row2[0] == "error"
    assert "SELECT failed: BAD" in row2[1]

    # 3. INBOX SELECT returns NO while Junk returns a real match -> preserve Junk mail and log warning
    state["inbox_select"] = "no"
    state["junk_select"] = "match"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="host.maildesk_bridge"):
        res_junk = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res_junk] == ["Junk:8002"]
    assert res_junk[0]["primary_code"] == "246801"
    assert any(
        "partial folder failure" in rec.message and "INBOX" in rec.message and "SELECT returned NO" in rec.message
        for rec in caplog.records
    )

    # 4. Pooled connection retries on both SELECT NO and SELECT abort
    state["dials"] = 0
    state["logouts"] = 0
    state["inbox_select"] = "ok"
    state["junk_select"] = "empty_ok"
    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakeSelectFailIMAP)
    r_warm = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_warm] == ["INBOX:8001"]
    assert state["dials"] == 1

    state["inbox_select"] = "no_once"
    r_retry_no = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_retry_no] == ["INBOX:8001"]
    assert state["dials"] == 2 and state["logouts"] == 1

    state["inbox_select"] = "abort_once"
    r_retry_abort = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_retry_abort] == ["INBOX:8001"]
    assert state["dials"] == 3 and state["logouts"] == 2
    pool.close_all()

    # 5. All BODY.PEEK[] fetches returning NO must fail & mark error rather than returning empty active
    state["inbox_select"] = "ok"
    state["junk_select"] = "empty_ok"
    state["inbox_body_no"] = True
    with pytest.raises(RuntimeError, match=r"IMAP INBOX FETCH \(BODY\.PEEK\[\]\) returned NO"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        row5 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert row5[0] == "error"
    assert "FETCH (BODY.PEEK[]) returned NO" in row5[1]


def test_imap_fetch_partial_body_fetch_failure_not_masked_by_nonmatching_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """P2: Partial BODY.PEEK[] failure on one candidate UID must not be masked by another
    successfully fetched non-matching UID; same-folder match preserves result with warning;
    pooled connection retries on partial fetch failure."""
    import imaplib
    import logging

    from host.maildesk_bridge import _ImapConnPool

    alias = "15_partial_fetch@icloud.com"
    master = "master@icloud.com"
    raw_nonmatch = (
        "From: news@other.com\r\n"
        "To: someone_else@icloud.com\r\n"
        "Subject: Other alias mail\r\n"
        "Date: Thu, 17 Dec 2026 03:05:00 +0000\r\n"
        "Message-ID: <pf-nonmatch@example.com>\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "Not for target alias\r\n"
    ).encode("utf-8")
    raw_match = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Target OTP\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <pf-match@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your code is 556677\r\n"
    ).encode("utf-8")
    state: dict[str, Any] = {
        "uid_9002_raw": raw_nonmatch,
        "uid_9001_mode": "bad",
        "dials": 0,
        "logouts": 0,
    }

    class FakePartialBodyFetchIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            state["dials"] += 1
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def noop(self) -> tuple[str, list[bytes]]:
            return "OK", [b"noop"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"2" if self.folder == "INBOX" else b"0"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args or ("HEADER" in args and "X-iCloud-HME" in args):
                    return "OK", [b""]
                return "OK", [b"9001 9002"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    return "NO", []
                # Reject multi-UID batch BODY.PEEK[] to force single-UID fallback loop
                if b"," in spec:
                    return "NO", [b"multi-uid fetch unsupported"]
                if spec == b"9002":
                    return "OK", [(b"2 (UID 9002 BODY[] {100})", state["uid_9002_raw"])]
                if spec == b"9001":
                    mode = state["uid_9001_mode"]
                    if mode == "bad":
                        raise imaplib.IMAP4.error("FETCH UID 9001 failed: BAD")
                    if mode == "bad_once":
                        state["uid_9001_mode"] = "ok_match"
                        raise imaplib.IMAP4.error("FETCH UID 9001 transient BAD")
                    if mode == "no":
                        return "NO", [b"[UNAVAILABLE] uid 9001 refused"]
                    if mode == "ok_nonmatch":
                        return "OK", [(b"1 (UID 9001 BODY[] {100})", raw_nonmatch)]
                    return "OK", [(b"1 (UID 9001 BODY[] {100})", raw_match)]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            state["logouts"] += 1
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakePartialBodyFetchIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            )
        ]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
            """,
            (alias, master, time.time()),
        )

    # 1. UID 9002 fetched OK (non-matching) + UID 9001 raises IMAP4.error -> MUST fail & mark error
    with pytest.raises(RuntimeError, match="FETCH UID 9001 failed: BAD"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        r1 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert r1[0] == "error"
    assert "FETCH UID 9001 failed: BAD" in r1[1]

    # 2. UID 9002 fetched OK (non-matching) + UID 9001 returns NO -> MUST fail & mark error
    state["uid_9001_mode"] = "no"
    with pytest.raises(RuntimeError, match=r"IMAP INBOX FETCH \(BODY\.PEEK\[\]\) returned NO"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        r2 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert r2[0] == "error"
    assert "FETCH (BODY.PEEK[]) returned NO" in r2[1]

    # 3. Same folder: UID 9002 matches alias + UID 9001 fails BAD -> return match AND log partial failure
    state["uid_9002_raw"] = raw_match
    state["uid_9001_mode"] = "bad"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="host.maildesk_bridge"):
        res_partial = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res_partial] == ["INBOX:9002"]
    assert res_partial[0]["primary_code"] == "556677"
    assert any(
        "partial folder failure" in rec.message and "INBOX" in rec.message and "FETCH UID 9001 failed: BAD" in rec.message
        for rec in caplog.records
    )

    # 4. Pooled connection retries when reused socket hits partial body fetch failure
    state["dials"] = 0
    state["logouts"] = 0
    state["uid_9002_raw"] = raw_nonmatch
    state["uid_9001_mode"] = "ok_match"
    pool = _ImapConnPool(max_idle_per_key=2, idle_ttl_sec=60.0, probe_after_sec=15.0, factory=FakePartialBodyFetchIMAP)
    r_warm = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_warm] == ["INBOX:9001"]
    assert state["dials"] == 1

    state["uid_9001_mode"] = "bad_once"
    r_retried = MaildeskScopedGateway._imap_fetch_sync(
        target_email=alias,
        master_email=master,
        app_password="app-password",
        imap_host="imap.mail.me.com",
        imap_port=993,
        top=5,
        include_sanitized_body=True,
        imap_pool=pool,
    )
    assert [m["id"] for m in r_retried] == ["INBOX:9001"]
    assert state["dials"] == 2 and state["logouts"] == 1
    pool.close_all()

    # 5. Negative control: batch BODY.PEEK[] returns NO, but single-UID fallback succeeds for all UIDs (none match)
    # -> must return [] cleanly and mark status active (no false error from batch fallback).
    state["uid_9002_raw"] = raw_nonmatch
    state["uid_9001_mode"] = "ok_nonmatch"
    res_clean_empty = asyncio.run(gw.fetch_messages(alias, top=5))
    assert res_clean_empty == []
    with store._connect() as conn:
        r5 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert r5[0] == "active"
    assert r5[1] == ""


def test_imap_fetch_partial_batch_ok_backfills_missing_uids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1: Partial batch OK on BODY.PEEK[] (and HEADER.FIELDS) must backfill missing UIDs
    in newest-first order, reuse already-returned bodies without re-fetching, and propagate
    NO/BAD errors on missing UIDs."""
    import imaplib

    alias = "16_partial_batch_ok@icloud.com"
    master = "master@icloud.com"
    raw_nonmatch_9002 = (
        "From: news@other.com\r\n"
        "To: someone_else@icloud.com\r\n"
        "Subject: Unrelated 9002\r\n"
        "Date: Thu, 17 Dec 2026 03:05:00 +0000\r\n"
        "Message-ID: <pbo-nonmatch-9002@example.com>\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        "Noise\r\n"
    ).encode("utf-8")
    raw_match_9001 = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Verification mail A\r\n"
        f"Date: Thu, 17 Dec 2026 03:00:00 +0000\r\n"
        f"Message-ID: <pbo-match-9001@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your code is 889900\r\n"
    ).encode("utf-8")
    raw_match_9002 = (
        f"From: auth@example.com\r\n"
        f"To: {alias}\r\n"
        f"Subject: Newer verification mail B\r\n"
        f"Date: Thu, 17 Dec 2026 03:10:00 +0000\r\n"
        f"Message-ID: <pbo-match-9002@example.com>\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"Your newer code is 112299\r\n"
    ).encode("utf-8")
    hdr_nonmatch_9002 = raw_nonmatch_9002.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"

    state: dict[str, Any] = {
        "header_mode": "no",
        "batch_return_uids": [b"9002"],
        "raw_by_uid": {b"9001": raw_match_9001, b"9002": raw_nonmatch_9002},
        "single_9001_mode": "ok",
        "single_fetches": [],
        "batch_fetches": [],
    }

    class FakePartialBatchOkIMAP:
        def __init__(self, host: str, port: int, timeout: int = 20) -> None:
            self.folder = ""

        def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
            return "OK", [b"ok"]

        def select(self, mailbox: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            self.folder = mailbox.strip('"')
            return "OK", [b"2" if self.folder == "INBOX" else b"0"]

        def uid(self, cmd: str, *args: Any) -> tuple[str, list[Any]]:
            if cmd == "SEARCH":
                if self.folder != "INBOX":
                    return "OK", [b""]
                if "TO" in args or ("HEADER" in args and "X-iCloud-HME" in args):
                    return "OK", [b""]
                return "OK", [b"9001 9002"]
            if cmd == "FETCH":
                spec = args[0]
                item = str(args[1])
                if "HEADER.FIELDS" in item:
                    if state["header_mode"] == "partial_9002_only":
                        return "OK", [(b"2 (UID 9002 BODY[HEADER.FIELDS] {100})", hdr_nonmatch_9002)]
                    return "NO", []
                if b"," in spec:
                    state["batch_fetches"].append(spec)
                    parts = [
                        (f"{i} (UID ".encode() + u + b" BODY[] {100})", state["raw_by_uid"][u])
                        for i, u in enumerate(state["batch_return_uids"], 1)
                        if u in state["raw_by_uid"]
                    ]
                    return "OK", parts
                state["single_fetches"].append(spec)
                if spec == b"9001":
                    if state["single_9001_mode"] == "no":
                        return "NO", [b"[UNAVAILABLE] missing 9001 fetch denied"]
                    if state["single_9001_mode"] == "bad":
                        raise imaplib.IMAP4.error("FETCH 9001 BAD")
                if spec in state["raw_by_uid"]:
                    return "OK", [(b"1 (UID " + spec + b" BODY[] {100})", state["raw_by_uid"][spec])]
            return "NO", []

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakePartialBatchOkIMAP)

    store = HostStateStore(data_dir=tmp_path)
    gw = MaildeskScopedGateway(store)
    store.upsert_mailbox_credentials(
        [
            (
                alias,
                {
                    "kind": "icloud_imap",
                    "master_email": master,
                    "app_password": "app-password",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                },
            )
        ]
    )
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
            VALUES (?, 'icloud', 'icloud_imap', ?, 'imap', 'ready', 1, ?)
            """,
            (alias, master, time.time()),
        )

    # 1. Batch OK returns only non-matching 9002, omits matching 9001 -> reuses 9002, backfills ONLY 9001
    res1 = asyncio.run(gw.fetch_messages(alias, top=5))
    assert [m["id"] for m in res1] == ["INBOX:9001"]
    assert res1[0]["primary_code"] == "889900"
    assert state["batch_fetches"] == [b"9002,9001"]
    assert state["single_fetches"] == [b"9001"]

    # 2. Batch OK returns only older matching 9001, omits newer matching 9002 with top=1 ->
    #    backfills newer 9002 FIRST and returns 9002 (preserves newest-first order!)
    state["batch_fetches"].clear()
    state["single_fetches"].clear()
    state["batch_return_uids"] = [b"9001"]
    state["raw_by_uid"] = {b"9001": raw_match_9001, b"9002": raw_match_9002}
    res2 = asyncio.run(gw.fetch_messages(alias, top=1))
    assert [m["id"] for m in res2] == ["INBOX:9002"]
    assert res2[0]["primary_code"] == "112299"
    assert state["single_fetches"] == [b"9002"]

    # 3. Batch OK returns matching 9002 with top=1, omits 9001 -> satisfies top=1 without fetching 9001
    state["batch_fetches"].clear()
    state["single_fetches"].clear()
    state["batch_return_uids"] = [b"9002"]
    res3 = asyncio.run(gw.fetch_messages(alias, top=1))
    assert [m["id"] for m in res3] == ["INBOX:9002"]
    assert state["single_fetches"] == []

    # 4. Batch OK returns only non-matching 9002, missing 9001 backfill returns NO -> raises & marks error
    state["batch_fetches"].clear()
    state["single_fetches"].clear()
    state["batch_return_uids"] = [b"9002"]
    state["raw_by_uid"] = {b"9001": raw_match_9001, b"9002": raw_nonmatch_9002}
    state["single_9001_mode"] = "no"
    with pytest.raises(RuntimeError, match=r"IMAP INBOX FETCH \(BODY\.PEEK\[\]\) returned NO"):
        asyncio.run(gw.fetch_messages(alias, top=5))
    with store._connect() as conn:
        r4 = conn.execute("SELECT status, last_error FROM mail_accounts WHERE email = ?", (alias,)).fetchone()
    assert r4[0] == "error"
    assert "FETCH (BODY.PEEK[]) returned NO" in r4[1]

    # 5. Phase 1 HEADER.FIELDS returns partial OK with only non-matching 9002, omitting 9001 ->
    #    skips rejected 9002 body and still fetches & returns missing 9001 in Phase 2
    state["header_mode"] = "partial_9002_only"
    state["single_9001_mode"] = "ok"
    state["batch_fetches"].clear()
    state["single_fetches"].clear()
    res5 = asyncio.run(gw.fetch_messages(alias, top=1))
    assert [m["id"] for m in res5] == ["INBOX:9001"]
    assert res5[0]["primary_code"] == "889900"
    assert state["batch_fetches"] == []
    assert state["single_fetches"] == [b"9001"]


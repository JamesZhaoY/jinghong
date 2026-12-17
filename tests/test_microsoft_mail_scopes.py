"""Tests for Microsoft Graph OAuth2 exact-scope fallback, persistence, error classification,
and concurrent refresh-token serialization.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from host.maildesk_bridge import (
    MS_GRAPH_SCOPE_OMIT,
    MaildeskScopedGateway,
    _ms_granted_scope_supports_graph_mail,
)
from host.state_db import HostStateStore


def _seed_ms_account(store: HostStateStore, email: str = "user@hotmail.com", rt: str = "rt_init_1") -> None:
    res = store.import_mailboxes_bulk(
        f"{email}----Pass123----9e5f94bc-e8a4-4e73-b8be-63364c29d753----{rt}"
    )
    assert res["imported"] == 1


@pytest.mark.asyncio
async def test_ms_mail_readwrite_fallback_and_scope_persistence(tmp_path: Path) -> None:
    """Accounts consented only for Mail.ReadWrite must auto-fallback from Mail.Read and persist the working scope."""
    store = HostStateStore(tmp_path / "data")
    _seed_ms_account(store, "rw_user@outlook.com", "rt_rw_v1")
    gw = MaildeskScopedGateway(store)

    seen_scopes: list[str | None] = []

    async def _fake_post(_self, url: str, *, headers=None, data=None, **_kw):
        req_scope = (data or {}).get("scope")
        seen_scopes.append(req_scope)
        if req_scope == "https://graph.microsoft.com/Mail.Read offline_access":
            return httpx.Response(
                400,
                json={
                    "error": "invalid_grant",
                    "error_description": "70000: The provided value for the input parameter 'scope' is not valid. Trace ID: abc",
                },
            )
        if req_scope == "https://graph.microsoft.com/Mail.ReadWrite offline_access":
            return httpx.Response(
                200,
                json={
                    "access_token": "tok_rw_ok",
                    "refresh_token": "rt_rw_v2",
                    "expires_in": 3600,
                    "scope": "Mail.ReadWrite offline_access",
                },
            )
        return httpx.Response(400, json={"error": "invalid_scope"})

    with (
        patch("httpx.AsyncClient.post", new=_fake_post),
        patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get,
    ):
        mock_get.side_effect = [
            httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": "m1",
                            "subject": "Verification code",
                            "from": {"emailAddress": {"address": "noreply@example.com"}},
                            "receivedDateTime": "2026-12-17T01:00:00Z",
                            "bodyPreview": "Your code is 841290",
                            "body": {"content": "Your code is <b>841290</b>"},
                        }
                    ]
                },
            ),
            httpx.Response(200, json={"value": []}),
        ]
        msgs = await gw.fetch_messages("rw_user@outlook.com", include_sanitized_body=True)

    assert len(msgs) == 1
    assert msgs[0]["primary_code"] == "841290"
    assert seen_scopes == [
        "https://graph.microsoft.com/Mail.Read offline_access",
        "https://graph.microsoft.com/Mail.ReadWrite offline_access",
    ]

    meta, cred = store.get_mailbox_credential("rw_user@outlook.com")
    assert meta is not None and meta["status"] == "active" and meta["last_error"] == ""
    assert cred["refresh_token"] == "rt_rw_v2"
    assert cred["oauth_scope"] == "https://graph.microsoft.com/Mail.ReadWrite offline_access"

    # Next forced refresh MUST go straight to Mail.ReadWrite on the very first attempt!
    seen_scopes.clear()
    with patch("httpx.AsyncClient.post", new=_fake_post):
        tok2 = await gw._get_microsoft_access_token(
            "rw_user@outlook.com",
            cred["client_id"],
            cred["refresh_token"],
            preferred_scope=cred["oauth_scope"],
            force_refresh=True,
        )
    assert tok2 == "tok_rw_ok"
    assert seen_scopes == ["https://graph.microsoft.com/Mail.ReadWrite offline_access"]


@pytest.mark.asyncio
async def test_ms_omit_scope_fallback_and_non_graph_rejection(tmp_path: Path) -> None:
    """Omitting scope works for shared/custom Graph scopes, but rejects non-Graph IMAP-only tokens cleanly."""
    assert _ms_granted_scope_supports_graph_mail("Mail.ReadWrite User.Read") is True
    assert _ms_granted_scope_supports_graph_mail("https://graph.microsoft.com/Mail.ReadWrite.Shared") is True
    assert _ms_granted_scope_supports_graph_mail("https://outlook.office.com/IMAP.AccessAsUser.All") is False
    assert _ms_granted_scope_supports_graph_mail("https://outlook.office.com/Mail.Read") is False
    assert _ms_granted_scope_supports_graph_mail("") is True

    store = HostStateStore(tmp_path / "data")
    _seed_ms_account(store, "custom_graph@hotmail.com", "rt_cg_1")
    _seed_ms_account(store, "imap_only@hotmail.com", "rt_imap_1")
    gw = MaildeskScopedGateway(store)

    async def _custom_graph_post(_self, _url: str, *, headers=None, data=None, **_kw):
        if "scope" in (data or {}):
            return httpx.Response(400, json={"error": "invalid_scope", "error_description": "AADSTS70011: scope invalid"})
        return httpx.Response(
            200,
            json={
                "access_token": "tok_shared_ok",
                "refresh_token": "rt_cg_2",
                "expires_in": 3600,
                "scope": "Mail.ReadWrite.Shared offline_access",
            },
        )

    with patch("httpx.AsyncClient.post", new=_custom_graph_post):
        tok = await gw._get_microsoft_access_token(
            "custom_graph@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_cg_1"
        )
    assert tok == "tok_shared_ok"
    _, cred = store.get_mailbox_credential("custom_graph@hotmail.com")
    assert cred["oauth_scope"] == MS_GRAPH_SCOPE_OMIT
    assert cred["refresh_token"] == "rt_cg_2"

    # IMAP-only account: omit returns IMAP scope (with rotated RT); rotated RT MUST be saved
    # and account marked `error` (NOT `invalid`) with actionable scope message!
    async def _imap_only_post(_self, _url: str, *, headers=None, data=None, **_kw):
        if "scope" in (data or {}):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "AADSTS65001: user has not consented"})
        return httpx.Response(
            200,
            json={
                "access_token": "tok_imap_only",
                "refresh_token": "rt_imap_rotated",
                "expires_in": 3600,
                "scope": "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
            },
        )

    with patch("httpx.AsyncClient.post", new=_imap_only_post):
        with pytest.raises(RuntimeError, match="不含 Graph 读信权限"):
            await gw._get_microsoft_access_token(
                "imap_only@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_imap_1"
            )
    meta, cred_imap = store.get_mailbox_credential("imap_only@hotmail.com")
    assert meta is not None and meta["status"] == "error"
    assert "IMAP.AccessAsUser.All" in meta["last_error"]
    assert cred_imap["refresh_token"] == "rt_imap_rotated"


@pytest.mark.asyncio
async def test_ms_terminal_expired_token_short_circuits_and_concurrent_lock_prevents_double_refresh(
    tmp_path: Path,
) -> None:
    store = HostStateStore(tmp_path / "data")
    _seed_ms_account(store, "expired@hotmail.com", "rt_dead")
    _seed_ms_account(store, "conc@hotmail.com", "rt_conc_1")
    gw = MaildeskScopedGateway(store)

    dead_calls = 0

    async def _dead_post(_self, _url: str, *, headers=None, data=None, **_kw):
        nonlocal dead_calls
        dead_calls += 1
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "AADSTS700082: The refresh token has expired due to inactivity. Trace ID: 12345",
            },
        )

    with patch("httpx.AsyncClient.post", new=_dead_post):
        with pytest.raises(RuntimeError, match="AADSTS700082"):
            await gw._get_microsoft_access_token(
                "expired@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_dead"
            )
    assert dead_calls == 1
    meta, _ = store.get_mailbox_credential("expired@hotmail.com")
    assert meta is not None and meta["status"] == "invalid"
    assert "AADSTS700082" in meta["last_error"]
    assert "Trace ID" not in meta["last_error"]

    # Concurrent refreshes for same account MUST serialize and send only 1 token POST!
    conc_calls = 0

    async def _slow_ok_post(_self, _url: str, *, headers=None, data=None, **_kw):
        nonlocal conc_calls
        conc_calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(
            200,
            json={
                "access_token": f"tok_conc_{conc_calls}",
                "refresh_token": f"rt_conc_rot_{conc_calls}",
                "expires_in": 3600,
                "scope": "Mail.Read offline_access",
            },
        )

    with patch("httpx.AsyncClient.post", new=_slow_ok_post):
        t1, t2, t3 = await asyncio.gather(
            gw._get_microsoft_access_token("conc@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_conc_1"),
            gw._get_microsoft_access_token("conc@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_conc_1"),
            gw._get_microsoft_access_token("conc@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_conc_1"),
        )
    assert conc_calls == 1
    assert t1 == t2 == t3 == "tok_conc_1"

    # Re-importing the same email with a brand new refresh token busts the cached access token!
    _seed_ms_account(store, "conc@hotmail.com", "rt_brand_new")
    with patch("httpx.AsyncClient.post", new=_slow_ok_post):
        t4 = await gw._get_microsoft_access_token(
            "conc@hotmail.com", "9e5f94bc-e8a4-4e73-b8be-63364c29d753", "rt_brand_new"
        )
    assert conc_calls == 2
    assert t4 == "tok_conc_2"


@pytest.mark.asyncio
async def test_ms_json_import_honors_explicit_scope(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path / "data")
    res = store.import_maildesk_accounts_records(
        [
            {
                "email": "json_rw@outlook.com",
                "client": "9e5f94bc-e8a4-4e73-b8be-63364c29d753",
                "refreshToken": "rt_json_1",
                "scope": "https://graph.microsoft.com/Mail.ReadWrite",
            }
        ]
    )
    assert res["imported"] == 1
    gw = MaildeskScopedGateway(store)
    captured: list[dict[str, Any]] = []

    async def _post(_self, _url: str, *, headers=None, data=None, **_kw):
        captured.append(dict(data or {}))
        return httpx.Response(200, json={"access_token": "tok_json_rw", "expires_in": 3600})

    _, cred = store.get_mailbox_credential("json_rw@outlook.com")
    with patch("httpx.AsyncClient.post", new=_post):
        tok = await gw._get_microsoft_access_token(
            "json_rw@outlook.com",
            cred["client_id"],
            cred["refresh_token"],
            preferred_scope=cred.get("oauth_scope", ""),
        )
    assert tok == "tok_json_rw"
    assert len(captured) == 1
    assert captured[0]["scope"] == "https://graph.microsoft.com/Mail.ReadWrite offline_access"

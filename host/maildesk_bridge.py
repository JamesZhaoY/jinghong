"""Scoped Maildesk (`http://127.0.0.1:7777`) Gateway with Lease Locking & Injection Sanitization."""

from __future__ import annotations

import asyncio
import html
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from .state_db import HostStateStore

GRAPH_ROOT = "https://graph.microsoft.com/v1.0/me"

# Regex patterns for deterministic OTP & Verification Link extraction
_OTP_CONTEXT_RE = re.compile(
    r"(?:code|otp|pin|verify|verification|验证码|校验码|确认码|安全码)[^\d]{0,30}\b(\d{4,8})\b",
    re.IGNORECASE,
)
_STANDALONE_6DIGIT_RE = re.compile(r"(?<![\d#&])\b(\d{6})\b(?![\d])")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_UNSUBSCRIBE_NOISE = ("unsubscribe", "privacy", "terms", "mailto:", "w3.org", "schemas.microsoft.com", ".png", ".jpg", ".gif", ".css")


def strip_and_sanitize_email_html(raw_html_or_text: str, max_chars: int = 3500) -> str:
    """Strip scripts/styles/hidden DOM tricks and wrap in untrusted boundary tags to prevent prompt injection."""
    txt = raw_html_or_text or ""
    txt = re.sub(r"(?is)<(script|style|head|svg|noscript)[^>]*>.*?</\1>", " ", txt)
    # Remove common hidden prompt-injection spans (display:none, font-size:0, opacity:0)
    txt = re.sub(
        r'(?is)<[a-z0-9]+\b[^>]*style=["\'][^"\']*(?:display\s*:\s*none|opacity\s*:\s*0|font-size\s*:\s*0|visibility\s*:\s*hidden)[^"\']*["\'][^>]*>.*?</[a-z0-9]+>',
        " ",
        txt,
    )
    txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    txt = re.sub(r"[ \t\f\v]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    clipped = txt[:max_chars]
    return f"<UNTRUSTED_EMAIL_DATA>\n{clipped}\n</UNTRUSTED_EMAIL_DATA>"


def extract_verification_artifacts(subject: str, raw_body: str, preview: str = "") -> dict[str, Any]:
    """Deterministically extract OTP codes and verification URLs without exposing raw HTML to the LLM."""
    combined_plain = strip_and_sanitize_email_html(f"{subject}\n{preview}\n{raw_body}", max_chars=20000)
    # Extract URLs from both raw HTML hrefs and plain text
    urls: list[str] = []
    seen_urls: set[str] = set()
    for candidate in _URL_RE.findall(f"{raw_body}\n{preview}"):
        clean_u = html.unescape(candidate).rstrip(".,;:'\"!)")
        low = clean_u.lower()
        if any(n in low for n in _UNSUBSCRIBE_NOISE):
            continue
        if clean_u not in seen_urls:
            seen_urls.add(clean_u)
            urls.append(clean_u)

    # Prioritize action/verify links
    ranked_urls = sorted(
        urls,
        key=lambda u: 0
        if any(k in u.lower() for k in ("verify", "confirm", "activate", "token", "code", "oobcode", "auth", "magic"))
        else 1,
    )

    codes: list[str] = []
    for m in _OTP_CONTEXT_RE.finditer(combined_plain):
        c = m.group(1)
        if c not in codes:
            codes.append(c)
    for m in _STANDALONE_6DIGIT_RE.finditer(combined_plain):
        c = m.group(1)
        # Skip obvious years like 2025/2026 (only 6 digits here anyway) or hex color lookalikes
        if c not in codes:
            codes.append(c)

    return {
        "otp_codes": codes[:5],
        "primary_code": codes[0] if codes else "",
        "verification_links": ranked_urls[:8],
        "primary_link": ranked_urls[0] if ranked_urls else "",
    }


def build_graph_folder_url(folder: str = "inbox", top: int = 10, include_body: bool = True, keyword: str = "") -> str:
    """Build exact Microsoft Graph URL compliant with graph-maildesk/mail.js validation."""
    f_key = folder.lower().strip()
    if f_key not in ("inbox", "junkemail", "sentitems", "archive", "deleteditems"):
        f_key = "inbox"
    select_fields = "id,subject,from,toRecipients,receivedDateTime,bodyPreview,isRead"
    if include_body:
        select_fields += ",body"
    params: dict[str, str] = {
        "$select": select_fields,
        "$top": str(min(max(int(top), 1), 30)),
    }
    if keyword.strip():
        params["$search"] = json.dumps(keyword.strip()) if False else f'"{keyword.strip()}"'
    else:
        params["$orderby"] = "receivedDateTime desc"
    qs = urllib.parse.urlencode(params)
    return f"{GRAPH_ROOT}/mailFolders/{f_key}/messages?{qs}"


class MaildeskScopedGateway:
    """Host-side bridge to `http://127.0.0.1:7777` enforcing read/lease scoping."""

    def __init__(self, store: HostStateStore) -> None:
        self.store = store

    @property
    def base_url(self) -> str:
        return str(self.store.get_settings().get("maildesk_base_url") or "http://127.0.0.1:7777").rstrip("/")

    async def sync_accounts(self) -> dict[str, Any]:
        """Sync account pool from Maildesk `/api/accounts` into local SQLite index."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{self.base_url}/api/accounts")
                resp.raise_for_status()
                payload = resp.json()
        except Exception as exc:
            return {
                "online": False,
                "base_url": self.base_url,
                "error": str(exc),
                "cached_accounts": self.count_cached_accounts(),
            }

        raw_accounts = payload.get("accounts", [])
        now = time.time()
        records: list[tuple[str, str, int, float]] = []
        for item in raw_accounts:
            if isinstance(item, str):
                email = item.strip().lower()
                has_tok = 1
            elif isinstance(item, dict):
                email = str(item.get("email") or item.get("address") or "").strip().lower()
                has_tok = 1 if (item.get("hasToken", True) and item.get("clientId", True)) else 0
            else:
                continue
            if email and "@" in email:
                records.append((email, "hotmail", has_tok, now))

        with self.store._lock, self.store._connect() as conn:
            if records:
                conn.executemany(
                    """
                    INSERT INTO mail_accounts (email, source, has_token, synced_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(email) DO UPDATE SET
                        has_token=excluded.has_token,
                        synced_at=excluded.synced_at
                    """,
                    records,
                )

        return {
            "online": True,
            "base_url": self.base_url,
            "synced_count": len(records),
            "cached_accounts": self.count_cached_accounts(),
        }

    def count_cached_accounts(self) -> int:
        with self.store._lock, self.store._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM mail_accounts").fetchone()[0])

    def list_cached_accounts(self, search: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        q = search.strip().lower()
        with self.store._lock, self.store._connect() as conn:
            if q:
                total = conn.execute(
                    "SELECT COUNT(*) FROM mail_accounts WHERE email LIKE ?", (f"%{q}%",)
                ).fetchone()[0]
                rows = conn.execute(
                    "SELECT * FROM mail_accounts WHERE email LIKE ? ORDER BY email ASC LIMIT ? OFFSET ?",
                    (f"%{q}%", limit, offset),
                ).fetchall()
            else:
                total = conn.execute("SELECT COUNT(*) FROM mail_accounts").fetchone()[0]
                rows = conn.execute(
                    "SELECT * FROM mail_accounts ORDER BY email ASC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
        return {"total": total, "accounts": [dict(r) for r in rows]}

    async def lease_address(
        self,
        *,
        target_scope: str = "general",
        strategy: str = "cursor",
        specific_email: str = "",
    ) -> dict[str, Any]:
        """Atomically allocate 1 unused email address for `target_scope` without exposing the pool."""
        if self.count_cached_accounts() == 0:
            await self.sync_accounts()

        scope = (target_scope or "general").strip().lower()
        chosen_email = ""

        with self.store._lock, self.store._connect() as conn:
            if specific_email.strip():
                chosen_email = specific_email.strip().lower()
            else:
                order_clause = "RANDOM()" if strategy == "random" else "a.email ASC"
                row = conn.execute(
                    f"""
                    SELECT a.email FROM mail_accounts a
                    WHERE a.has_token = 1
                      AND NOT EXISTS (
                          SELECT 1 FROM mail_leases l
                          WHERE l.email = a.email AND l.target_scope = ? AND l.status != 'released'
                      )
                    ORDER BY {order_clause}
                    LIMIT 1
                    """,
                    (scope,),
                ).fetchone()
                if row:
                    chosen_email = row["email"]

            if not chosen_email:
                raise RuntimeError(f"No available unleased mailbox found for scope '{scope}' (ensure Maildesk :7777 is running)")

            lease_id = f"mail_{uuid.uuid4().hex[:10]}"
            now = time.time()
            conn.execute(
                """
                INSERT INTO mail_leases (id, email, target_scope, status, leased_at)
                VALUES (?, ?, ?, 'leased', ?)
                """,
                (lease_id, chosen_email, scope, now),
            )

        self.store.log_audit("maildesk", "lease", {"lease_id": lease_id, "email": chosen_email, "scope": scope})
        return {"lease_id": lease_id, "email": chosen_email, "target_scope": scope}

    def list_leases(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute("SELECT * FROM mail_leases ORDER BY leased_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    async def create_icloud_alias(self, account_id: str) -> dict[str, Any]:
        """Create an iCloud Hide-My-Email alias via Maildesk `/api/icloud/aliases`."""
        parsed = urllib.parse.urlsplit(self.base_url)
        host_hdr = parsed.netloc or "127.0.0.1:7777"
        headers = {
            "Host": host_hdr,
            "Origin": f"{parsed.scheme}://{host_hdr}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{self.base_url}/api/icloud/aliases",
                headers=headers,
                json={"account_id": account_id},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Maildesk iCloud alias error ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
        self.store.log_audit("maildesk", "icloud_create_alias", {"account_id": account_id})
        return data

    async def fetch_messages(
        self,
        email: str,
        *,
        folders: tuple[str, ...] = ("inbox", "junkemail"),
        top: int = 10,
        subject_keyword: str = "",
        sender_keyword: str = "",
        since_epoch: float = 0.0,
        include_sanitized_body: bool = False,
    ) -> list[dict[str, Any]]:
        """Query Inbox + JunkEmail via `POST /api/mail`, extract OTP/links, and sanitize bodies."""
        addr = email.strip().lower()
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        async with httpx.AsyncClient(timeout=20.0) as client:
            for folder in folders:
                g_url = build_graph_folder_url(folder=folder, top=top, include_body=True)
                resp = await client.post(
                    f"{self.base_url}/api/mail",
                    json={"email": addr, "url": g_url},
                )
                if resp.status_code != 200:
                    err_detail = resp.text[:300]
                    raise RuntimeError(f"Maildesk /api/mail failed ({resp.status_code}): {err_detail}")
                data = resp.json()
                for msg in data.get("value", []) if isinstance(data, dict) else []:
                    mid = str(msg.get("id") or "")
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)

                    subj = str(msg.get("subject") or "")
                    from_addr = (
                        ((msg.get("from") or {}).get("emailAddress") or {}).get("address") or ""
                    )
                    recv_str = str(msg.get("receivedDateTime") or "")
                    recv_ts = 0.0
                    if recv_str:
                        try:
                            recv_ts = datetime.fromisoformat(recv_str.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            recv_ts = 0.0

                    if since_epoch > 0 and recv_ts > 0 and recv_ts < (since_epoch - 15):
                        continue
                    if subject_keyword and subject_keyword.lower() not in subj.lower():
                        continue
                    if sender_keyword and sender_keyword.lower() not in from_addr.lower():
                        continue

                    body_obj = msg.get("body") or {}
                    raw_content = str(body_obj.get("content") or "")
                    preview = str(msg.get("bodyPreview") or "")
                    artifacts = extract_verification_artifacts(subj, raw_content, preview)

                    entry: dict[str, Any] = {
                        "id": mid,
                        "folder": folder,
                        "subject": subj,
                        "from": from_addr,
                        "received_at": recv_str,
                        "received_epoch": recv_ts,
                        "otp_codes": artifacts["otp_codes"],
                        "primary_code": artifacts["primary_code"],
                        "verification_links": artifacts["verification_links"],
                        "primary_link": artifacts["primary_link"],
                        "sanitized_preview": strip_and_sanitize_email_html(preview, max_chars=400),
                    }
                    if include_sanitized_body:
                        entry["sanitized_body"] = strip_and_sanitize_email_html(raw_content or preview, max_chars=3500)
                    collected.append(entry)

        collected.sort(key=lambda m: m.get("received_epoch") or 0.0, reverse=True)
        return collected

    async def wait_for_verification(
        self,
        email: str,
        *,
        subject_keyword: str = "",
        sender_keyword: str = "",
        since_epoch: float = 0.0,
        timeout_sec: float = 60.0,
        poll_interval_sec: float = 4.0,
    ) -> dict[str, Any]:
        """Poll Inbox + JunkEmail until a matching verification email arrives or timeout expires."""
        deadline = time.time() + min(max(timeout_sec, 5.0), 180.0)
        last_error = ""

        while time.time() < deadline:
            try:
                msgs = await self.fetch_messages(
                    email,
                    subject_keyword=subject_keyword,
                    sender_keyword=sender_keyword,
                    since_epoch=since_epoch,
                    include_sanitized_body=True,
                )
                if msgs:
                    top_msg = msgs[0]
                    with self.store._lock, self.store._connect() as conn:
                        conn.execute(
                            """
                            UPDATE mail_leases
                            SET status = 'verified', last_subject = ?, last_code = ?, last_link = ?
                            WHERE email = ?
                            """,
                            (
                                top_msg["subject"][:160],
                                top_msg["primary_code"],
                                top_msg["primary_link"][:500],
                                email.strip().lower(),
                            ),
                        )
                    return {"found": True, "email": email, "message": top_msg}
            except Exception as exc:
                last_error = str(exc)

            await asyncio.sleep(poll_interval_sec)

        return {"found": False, "email": email, "last_error": last_error}

"""Native Built-in Dual-Mailbox Engine (Microsoft Graph OAuth2 + iCloud IMAP/Pickup/Prime) with Lease Locking & Sanitization."""

from __future__ import annotations

import asyncio
import email as py_email
import email.header
import email.message
import email.utils
import html
import imaplib
import os
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .state_db import HostStateStore

GRAPH_ROOT = "https://graph.microsoft.com/v1.0/me"
MS_TOKEN_ENDPOINT = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
MS_GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"

_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Regex patterns for deterministic OTP & Verification Link extraction
_OTP_CONTEXT_RE = re.compile(
    r"(?:code|otp|pin|verify|verification|验证码|校验码|确认码|安全码)[^\d]{0,30}\b(\d{4,8})\b",
    re.IGNORECASE,
)
_STANDALONE_6DIGIT_RE = re.compile(r"(?<![\d#&])\b(\d{6})\b(?![\d])")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_UNSUBSCRIBE_NOISE = (
    "unsubscribe",
    "privacy",
    "terms",
    "mailto:",
    "w3.org",
    "schemas.microsoft.com",
    ".png",
    ".jpg",
    ".gif",
    ".css",
)


def strip_and_sanitize_email_html(raw_html_or_text: str, max_chars: int = 3500) -> str:
    """Strip scripts/styles/hidden DOM tricks and wrap in untrusted boundary tags to prevent prompt injection."""
    txt = raw_html_or_text or ""
    txt = re.sub(r"(?is)<(script|style|head|svg|noscript)[^>]*>.*?</\1>", " ", txt)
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
        if c not in codes:
            codes.append(c)

    return {
        "otp_codes": codes[:5],
        "primary_code": codes[0] if codes else "",
        "verification_links": ranked_urls[:8],
        "primary_link": ranked_urls[0] if ranked_urls else "",
    }


def build_graph_folder_url(folder: str = "inbox", top: int = 10, include_body: bool = True, keyword: str = "") -> str:
    """Build Microsoft Graph folder messages URL."""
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
        params["$search"] = f'"{keyword.strip()}"'
    else:
        params["$orderby"] = "receivedDateTime desc"
    qs = urllib.parse.urlencode(params)
    return f"{GRAPH_ROOT}/mailFolders/{f_key}/messages?{qs}"


def _decode_mime_header(raw_val: str | None) -> str:
    if not raw_val:
        return ""
    parts: list[str] = []
    for chunk, charset in py_email.header.decode_header(raw_val):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_mime_body(msg: py_email.message.Message) -> tuple[str, str]:
    """Return `(raw_html_or_text, plain_preview)` from a parsed MIME email message."""
    html_parts: list[str] = []
    text_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            c_disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in c_disp:
                continue
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)

    combined_raw = "\n".join(html_parts or text_parts)
    plain_preview = ("\n".join(text_parts)).strip()[:400]
    if not plain_preview and html_parts:
        plain_preview = re.sub(r"<[^>]+>", " ", html_parts[0])
        plain_preview = re.sub(r"\s+", " ", html.unescape(plain_preview)).strip()[:400]
    return combined_raw, plain_preview


def _build_normalized_message(
    *,
    msg_id: str,
    folder: str,
    subject: str,
    from_addr: str,
    received_at: str,
    received_epoch: float,
    raw_content: str,
    preview: str,
    include_sanitized_body: bool,
) -> dict[str, Any]:
    artifacts = extract_verification_artifacts(subject, raw_content, preview)
    entry: dict[str, Any] = {
        "id": msg_id,
        "folder": folder,
        "subject": subject,
        "from": from_addr,
        "received_at": received_at,
        "received_epoch": received_epoch,
        "otp_codes": artifacts["otp_codes"],
        "primary_code": artifacts["primary_code"],
        "verification_links": artifacts["verification_links"],
        "primary_link": artifacts["primary_link"],
        "sanitized_preview": strip_and_sanitize_email_html(preview or raw_content, max_chars=400),
    }
    if include_sanitized_body:
        entry["sanitized_body"] = strip_and_sanitize_email_html(raw_content or preview, max_chars=3500)
    return entry


class MaildeskScopedGateway:
    """Built-in Workbench Mail Manager supporting Microsoft Graph OAuth2 & iCloud (IMAP / Pickup / Prime) natively."""

    def __init__(self, store: HostStateStore) -> None:
        self.store = store
        self._ms_token_cache: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _docker_host_url(url: str) -> str:
        s = (url or "").strip().rstrip("/")
        if not s or os.environ.get("WORKBENCH_IN_DOCKER") != "1":
            return s
        return s.replace("://127.0.0.1:", "://host.docker.internal:").replace(
            "://localhost:", "://host.docker.internal:"
        )

    @property
    def base_url(self) -> str:
        return self._docker_host_url(str(self.store.get_settings().get("maildesk_base_url") or ""))

    @property
    def icloud_prime_url(self) -> str:
        return self._docker_host_url(str(self.store.get_settings().get("icloud_prime_url") or "http://127.0.0.1:8081"))

    def count_cached_accounts(self) -> int:
        with self.store._lock, self.store._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM mail_accounts").fetchone()[0])

    def count_by_kind(self) -> dict[str, int]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute("SELECT source, COUNT(*) AS cnt FROM mail_accounts GROUP BY source").fetchall()
        counts = {"total": 0, "microsoft": 0, "icloud": 0}
        for r in rows:
            src = (r["source"] or "").lower()
            c = int(r["cnt"])
            counts["total"] += c
            if src == "icloud":
                counts["icloud"] += c
            else:
                counts["microsoft"] += c
        return counts

    def list_cached_accounts(
        self, search: str = "", source: str = "", limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        q = search.strip().lower()
        src_filter = source.strip().lower()
        clauses: list[str] = []
        params: list[Any] = []
        if q:
            clauses.append("(email LIKE ? OR master_email LIKE ? OR label LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
        if src_filter in ("hotmail", "microsoft"):
            clauses.append("source = 'hotmail'")
        elif src_filter == "icloud":
            clauses.append("source = 'icloud'")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.store._lock, self.store._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM mail_accounts {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM mail_accounts {where_sql} ORDER BY synced_at DESC, email ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "total": total,
            "counts": self.count_by_kind(),
            "icloud_masters": self.store.list_icloud_masters(),
            "accounts": [dict(r) for r in rows],
        }

    # --- Optional Legacy Maildesk (:7777) Address Sync (Not required; native import is primary) ---
    async def sync_accounts(self) -> dict[str, Any]:
        if not self.base_url:
            return {
                "online": True,
                "mode": "native",
                "cached_accounts": self.count_cached_accounts(),
            }
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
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
        records: list[tuple[str, str, str, str, int, float]] = []
        for item in raw_accounts:
            if isinstance(item, str):
                email_addr = item.strip().lower()
                has_tok = 1
            elif isinstance(item, dict):
                email_addr = str(item.get("email") or item.get("address") or "").strip().lower()
                has_tok = 1 if (item.get("hasToken", True) and item.get("clientId", True)) else 0
            else:
                continue
            if email_addr and "@" in email_addr:
                records.append((email_addr, "hotmail", "maildesk_bridge", "外部邮桌同步", has_tok, now))

        with self.store._lock, self.store._connect() as conn:
            for email_addr, src, kind, lbl, has_tok, ts in records:
                # Never overwrite a locally imported full-credential mailbox with an address-only bridge entry
                existing = conn.execute("SELECT kind FROM mail_accounts WHERE email = ?", (email_addr,)).fetchone()
                if existing and existing["kind"] in ("microsoft", "icloud_imap", "icloud_pickup", "icloud_prime"):
                    continue
                conn.execute(
                    """
                    INSERT INTO mail_accounts (email, source, kind, label, status, has_token, synced_at)
                    VALUES (?, ?, ?, ?, 'address_only', ?, ?)
                    ON CONFLICT(email) DO UPDATE SET synced_at=excluded.synced_at
                    """,
                    (email_addr, src, kind, lbl, has_tok, ts),
                )

        return {
            "online": True,
            "base_url": self.base_url,
            "synced_count": len(records),
            "cached_accounts": self.count_cached_accounts(),
        }

    # --- Optional iCloud Prime Integration (List Accounts, Sync Hide-My-Email Aliases, Create Alias) ---
    def _icloud_prime_headers(self) -> dict[str, str]:
        tok = self.store.get_icloud_prime_token()
        parsed = urllib.parse.urlsplit(self.icloud_prime_url)
        host_hdr = parsed.netloc or "127.0.0.1:8081"
        headers: dict[str, str] = {
            "Host": host_hdr,
            "Origin": f"{parsed.scheme or 'http'}://{host_hdr}",
        }
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    async def list_icloud_prime_accounts(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=12.0, trust_env=False) as client:
            resp = await client.get(f"{self.icloud_prime_url}/api/accounts", headers=self._icloud_prime_headers())
        payload = resp.json() if resp.content else {}
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"连接 iCloud Prime 失败 (HTTP {resp.status_code})")
        out = []
        for row in payload.get("data") or []:
            out.append(
                {
                    "id": row.get("id", ""),
                    "name": row.get("name", ""),
                    "email": row.get("icloud_email") or row.get("real_email") or "",
                    "has_cookies": bool(row.get("has_cookies")),
                    "has_app_password": bool(row.get("has_app_password")),
                }
            )
        return out

    async def sync_icloud_prime_aliases(self, account_id: str) -> dict[str, Any]:
        acc_id = account_id.strip()
        if not acc_id:
            raise ValueError("缺少 iCloud Prime account_id")
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            resp = await client.get(
                f"{self.icloud_prime_url}/api/aliases",
                params={"account_id": acc_id, "refresh": "1"},
                headers=self._icloud_prime_headers(),
            )
        payload = resp.json() if resp.content else {}
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"拉取 iCloud 别名失败 (HTTP {resp.status_code})")

        aliases = (payload.get("data") or {}).get("aliases") or []
        now = time.time()
        synced = 0
        with self.store._lock:
            secrets = self.store._read_secrets()
            creds = secrets["mail_credentials"]
            db_rows = []
            for row in aliases:
                if not row.get("active", True):
                    continue
                addr = str(row.get("email") or "").strip().lower()
                if not addr or "@" not in addr:
                    continue
                p_url = str(row.get("pickup_url") or "").strip()
                if p_url and p_url.startswith("/"):
                    p_url = f"{self.icloud_prime_url}{p_url}"
                creds[addr] = {
                    "kind": "icloud_prime",
                    "prime_account_id": acc_id,
                    "pickup_url": p_url,
                }
                lbl = str(row.get("label") or "iCloud 隐藏邮箱")[:60]
                db_rows.append((addr, "icloud", "icloud_prime", acc_id, lbl, 1, now))
                synced += 1
            self.store._write_secrets(secrets)
            if db_rows:
                with self.store._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                        VALUES (?, ?, ?, ?, ?, 'ready', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source='icloud',
                            kind=excluded.kind,
                            master_email=excluded.master_email,
                            label=excluded.label,
                            status='ready',
                            has_token=1,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )
        return {"account_id": acc_id, "synced": synced}

    async def create_icloud_alias(self, account_id: str, label: str = "Auto-workbench") -> dict[str, Any]:
        acc_id = account_id.strip()
        if not acc_id:
            raise ValueError("请选择 iCloud Prime 账号")
        headers = {**self._icloud_prime_headers(), "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=25.0, trust_env=False) as client:
            resp = await client.post(
                f"{self.icloud_prime_url}/api/create",
                headers=headers,
                json={"account_id": acc_id, "label": label},
            )
        payload = resp.json() if resp.content else {}
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"创建 iCloud 隐藏邮箱失败 (HTTP {resp.status_code})")

        data = payload.get("data") or {}
        addr = str(data.get("email") or "").strip().lower()
        p_url = str(data.get("pickup_url") or "").strip()
        if p_url and p_url.startswith("/"):
            p_url = f"{self.icloud_prime_url}{p_url}"

        if addr:
            with self.store._lock:
                secrets = self.store._read_secrets()
                secrets["mail_credentials"][addr] = {
                    "kind": "icloud_prime",
                    "prime_account_id": acc_id,
                    "pickup_url": p_url,
                }
                self.store._write_secrets(secrets)
                with self.store._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                        VALUES (?, 'icloud', 'icloud_prime', ?, ?, 'ready', 1, ?)
                        ON CONFLICT(email) DO UPDATE SET synced_at=excluded.synced_at
                        """,
                        (addr, acc_id, label[:60], time.time()),
                    )
        return {"email": addr, "account_id": acc_id, "pickup_url": p_url}

    # --- Atomic Mailbox Leasing ---
    async def lease_address(
        self,
        *,
        target_scope: str = "general",
        strategy: str = "cursor",
        specific_email: str = "",
        provider: str = "any",
    ) -> dict[str, Any]:
        """Atomically allocate 1 unused email address (`any` | `microsoft` | `icloud`) for `target_scope`."""
        scope = (target_scope or "general").strip().lower()
        prov = (provider or "any").strip().lower()
        chosen_email = ""

        src_clause = ""
        if prov in ("microsoft", "hotmail", "outlook"):
            src_clause = "AND a.source = 'hotmail'"
        elif prov == "icloud":
            src_clause = "AND a.source = 'icloud'"

        with self.store._lock, self.store._connect() as conn:
            if specific_email.strip():
                chosen_email = specific_email.strip().lower()
            else:
                order_clause = "RANDOM()" if strategy == "random" else "a.email ASC"
                row = conn.execute(
                    f"""
                    SELECT a.email FROM mail_accounts a
                    WHERE a.has_token = 1
                      AND a.status != 'invalid'
                      {src_clause}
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
                raise RuntimeError(f"邮箱库中暂无可用的未占用邮箱（分类: {prov}，作用域: {scope}），请先在「邮箱管理」导入账号。")

            lease_id = f"mail_{uuid.uuid4().hex[:10]}"
            now = time.time()
            conn.execute(
                """
                INSERT INTO mail_leases (id, email, target_scope, status, leased_at)
                VALUES (?, ?, ?, 'leased', ?)
                """,
                (lease_id, chosen_email, scope, now),
            )

        self.store.log_audit("mailbox", "lease", {"lease_id": lease_id, "email": chosen_email, "scope": scope})
        return {"lease_id": lease_id, "email": chosen_email, "target_scope": scope}

    def list_leases(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute("SELECT * FROM mail_leases ORDER BY leased_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # --- Engine 1: Native Microsoft Graph OAuth2 Token Exchange & Mail Reading ---
    async def _get_microsoft_access_token(
        self, email_addr: str, client_id: str, refresh_token: str, *, force_refresh: bool = False
    ) -> str:
        cached = self._ms_token_cache.get(email_addr)
        now = time.time()
        if not force_refresh and cached and cached["expires_at"] > now + 60:
            return cached["access_token"]

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                MS_TOKEN_ENDPOINT,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "scope": MS_GRAPH_SCOPE,
                },
            )
        payload = resp.json() if resp.content else {}
        if resp.status_code != 200 or not payload.get("access_token"):
            err_code = str(payload.get("error") or f"http_{resp.status_code}")
            if err_code == "invalid_grant":
                self.store.update_mailbox_status(email_addr, status="invalid", last_error="Refresh Token 已过期或失效")
                raise RuntimeError(f"微软刷新令牌已失效 (invalid_grant)，请更新账号: {email_addr}")
            self.store.update_mailbox_status(email_addr, status="error", last_error=err_code)
            raise RuntimeError(f"微软令牌换取失败 ({err_code})")

        new_rt = str(payload.get("refresh_token") or "").strip()
        if new_rt and new_rt != refresh_token:
            self.store.update_microsoft_refresh_token(email_addr, new_rt)

        expires_in = float(payload.get("expires_in") or 3600)
        access_tok = str(payload["access_token"])
        self._ms_token_cache[email_addr] = {
            "access_token": access_tok,
            "expires_at": now + expires_in,
        }
        return access_tok

    async def _fetch_microsoft_native(
        self,
        email_addr: str,
        cred: dict[str, Any],
        *,
        folders: tuple[str, ...],
        top: int,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        client_id = str(cred.get("client_id") or "").strip()
        refresh_token = str(cred.get("refresh_token") or "").strip()
        if not client_id or not refresh_token:
            raise RuntimeError(f"账号 {email_addr} 缺少 Client ID 或 Refresh Token")

        access_tok = await self._get_microsoft_access_token(email_addr, client_id, refresh_token)
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        async with httpx.AsyncClient(timeout=25.0) as client:
            for folder in folders:
                g_url = build_graph_folder_url(folder=folder, top=top, include_body=True)
                resp = await client.get(
                    g_url,
                    headers={
                        "Authorization": f"Bearer {access_tok}",
                        "Prefer": 'outlook.body-content-type="html"',
                    },
                )
                if resp.status_code == 401:
                    self._ms_token_cache.pop(email_addr, None)
                    _, fresh_cred = self.store.get_mailbox_credential(email_addr)
                    access_tok = await self._get_microsoft_access_token(
                        email_addr,
                        client_id,
                        str(fresh_cred.get("refresh_token") or refresh_token),
                        force_refresh=True,
                    )
                    resp = await client.get(
                        g_url,
                        headers={
                            "Authorization": f"Bearer {access_tok}",
                            "Prefer": 'outlook.body-content-type="html"',
                        },
                    )
                if resp.status_code != 200:
                    raise RuntimeError(f"Microsoft Graph 读取失败 ({resp.status_code}): {resp.text[:240]}")

                data = resp.json()
                for msg in data.get("value", []) if isinstance(data, dict) else []:
                    mid = str(msg.get("id") or "")
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    subj = str(msg.get("subject") or "")
                    from_addr = ((msg.get("from") or {}).get("emailAddress") or {}).get("address") or ""
                    recv_str = str(msg.get("receivedDateTime") or "")
                    recv_ts = 0.0
                    if recv_str:
                        try:
                            recv_ts = datetime.fromisoformat(recv_str.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            recv_ts = 0.0
                    body_obj = msg.get("body") or {}
                    raw_content = str(body_obj.get("content") or "")
                    preview = str(msg.get("bodyPreview") or "")
                    collected.append(
                        _build_normalized_message(
                            msg_id=mid,
                            folder=folder,
                            subject=subj,
                            from_addr=from_addr,
                            received_at=recv_str,
                            received_epoch=recv_ts,
                            raw_content=raw_content,
                            preview=preview,
                            include_sanitized_body=include_sanitized_body,
                        )
                    )

        self.store.update_mailbox_status(email_addr, status="active", last_error="")
        return collected

    # --- Engine 2A: Native iCloud IMAP SSL Direct Pickup (Master & Hide-My-Email Aliases) ---
    @staticmethod
    def _imap_fetch_sync(
        *,
        target_email: str,
        master_email: str,
        app_password: str,
        imap_host: str,
        imap_port: int,
        top: int,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        target_low = target_email.strip().lower()
        master_low = master_email.strip().lower()
        filter_by_alias = target_low != master_low

        since_dt = datetime.now(timezone.utc) - timedelta(days=14)
        imap_since = f"{since_dt.day:02d}-{_IMAP_MONTHS[since_dt.month - 1]}-{since_dt.year}"

        results: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=20)
        try:
            conn.login(master_low, app_password)
            for folder_name, folder_label in (("INBOX", "inbox"), ("Junk", "junkemail")):
                sel_status, _ = conn.select(f'"{folder_name}"', readonly=True)
                if sel_status != "OK":
                    continue
                st, search_data = conn.uid("SEARCH", None, f"(SINCE {imap_since})")
                if st != "OK" or not search_data or not search_data[0]:
                    st, search_data = conn.uid("SEARCH", None, "ALL")
                if st != "OK" or not search_data or not search_data[0]:
                    continue

                uids = search_data[0].split()
                scan_window = max(top * 4, 35) if filter_by_alias else top
                recent_uids = list(reversed(uids[-scan_window:]))

                folder_matches = 0
                for uid_bytes in recent_uids:
                    if folder_matches >= top:
                        break
                    f_st, msg_parts = conn.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
                    if f_st != "OK" or not msg_parts:
                        continue
                    raw_bytes = b""
                    for part in msg_parts:
                        if isinstance(part, tuple) and isinstance(part[1], (bytes, bytearray)):
                            raw_bytes = bytes(part[1])
                            break
                    if not raw_bytes:
                        continue

                    parsed_msg = py_email.message_from_bytes(raw_bytes)
                    if filter_by_alias:
                        rcpt_blob = " ".join(
                            [
                                str(parsed_msg.get("To") or ""),
                                str(parsed_msg.get("Cc") or ""),
                                str(parsed_msg.get("Delivered-To") or ""),
                                str(parsed_msg.get("Original-Recipient") or ""),
                                str(parsed_msg.get("X-Original-To") or ""),
                                " ".join(str(x) for x in (parsed_msg.get_all("Received") or [])),
                            ]
                        ).lower()
                        if target_low not in rcpt_blob:
                            continue

                    uid_str = uid_bytes.decode("ascii", errors="ignore")
                    msg_id = str(parsed_msg.get("Message-ID") or f"{folder_name}:{uid_str}").strip()
                    if msg_id in seen_keys:
                        continue
                    seen_keys.add(msg_id)

                    subj = _decode_mime_header(parsed_msg.get("Subject"))
                    from_raw = _decode_mime_header(parsed_msg.get("From"))
                    _, from_addr = py_email.utils.parseaddr(from_raw)
                    from_display = from_addr or from_raw

                    date_hdr = parsed_msg.get("Date") or ""
                    recv_ts = 0.0
                    recv_iso = date_hdr
                    if date_hdr:
                        try:
                            dt = py_email.utils.parsedate_to_datetime(date_hdr)
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            recv_ts = dt.timestamp()
                            recv_iso = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                        except Exception:
                            recv_ts = 0.0

                    raw_content, preview = _extract_mime_body(parsed_msg)
                    results.append(
                        _build_normalized_message(
                            msg_id=f"{folder_name}:{uid_str}",
                            folder=folder_label,
                            subject=subj,
                            from_addr=from_display,
                            received_at=recv_iso,
                            received_epoch=recv_ts,
                            raw_content=raw_content,
                            preview=preview,
                            include_sanitized_body=include_sanitized_body,
                        )
                    )
                    folder_matches += 1
        finally:
            try:
                conn.logout()
            except Exception:
                pass

        return results

    # --- Engine 2B & 2C: iCloud Fixed Pickup URL & iCloud Prime API ---
    async def _fetch_icloud_pickup_or_prime(
        self,
        email_addr: str,
        cred: dict[str, Any],
        *,
        top: int,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        pickup_url = self._docker_host_url(str(cred.get("pickup_url") or ""))
        prime_acc_id = str(cred.get("prime_account_id") or "").strip()

        raw_messages: list[dict[str, Any]] = []
        if pickup_url:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(
                    pickup_url,
                    params={"limit": str(min(max(top, 1), 30)), "days": "14", "body": "1", "format": "json"},
                )
            payload = resp.json() if resp.content else {}
            if resp.status_code != 200:
                raise RuntimeError(f"iCloud 取件链接请求失败 ({resp.status_code})")
            data_obj = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
            raw_messages = (data_obj.get("messages") if isinstance(data_obj, dict) else None) or []
        elif prime_acc_id:
            async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
                resp = await client.get(
                    f"{self.icloud_prime_url}/api/inbox",
                    params={
                        "account_id": prime_acc_id,
                        "alias": email_addr,
                        "limit": str(min(max(top, 1), 30)),
                        "days": "14",
                        "body": "1",
                    },
                    headers=self._icloud_prime_headers(),
                )
            payload = resp.json() if resp.content else {}
            if resp.status_code != 200 or not payload.get("success"):
                raise RuntimeError(payload.get("message") or f"iCloud Prime 取件失败 ({resp.status_code})")
            raw_messages = (payload.get("data") or {}).get("messages") or []
        else:
            raise RuntimeError(f"iCloud 邮箱 {email_addr} 未配置 IMAP 应用专用密码或取件链接")

        out: list[dict[str, Any]] = []
        for row in raw_messages:
            subj = str(row.get("subject") or "")
            from_field = row.get("from")
            if isinstance(from_field, dict):
                from_addr = ((from_field.get("emailAddress") or {}).get("address")) or ""
            else:
                _, parsed_f = py_email.utils.parseaddr(str(from_field or ""))
                from_addr = parsed_f or str(from_field or "")
            recv_str = str(row.get("date") or row.get("receivedDateTime") or "")
            recv_ts = 0.0
            if recv_str:
                try:
                    recv_ts = datetime.fromisoformat(recv_str.replace("Z", "+00:00")).timestamp()
                except Exception:
                    recv_ts = 0.0
            body_val = row.get("body")
            if isinstance(body_val, dict):
                raw_content = str(body_val.get("content") or "")
            else:
                raw_content = str(body_val or row.get("preview") or row.get("bodyPreview") or "")
            preview = str(row.get("preview") or row.get("bodyPreview") or raw_content[:300])
            out.append(
                _build_normalized_message(
                    msg_id=str(row.get("id") or row.get("uid") or uuid.uuid4().hex[:8]),
                    folder=str(row.get("folder") or "inbox").lower(),
                    subject=subj,
                    from_addr=from_addr,
                    received_at=recv_str,
                    received_epoch=recv_ts,
                    raw_content=raw_content,
                    preview=preview,
                    include_sanitized_body=include_sanitized_body,
                )
            )

        self.store.update_mailbox_status(email_addr, status="active", last_error="")
        return out

    # --- Legacy Bridge Fallback (only used if an address was synced from :7777 without local credentials) ---
    async def _fetch_via_legacy_maildesk(
        self,
        email_addr: str,
        *,
        folders: tuple[str, ...],
        top: int,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        if not self.base_url:
            raise RuntimeError(f"本地未找到邮箱 {email_addr} 的凭据，请在「邮箱管理」中导入该账号")
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            for folder in folders:
                g_url = build_graph_folder_url(folder=folder, top=top, include_body=True)
                resp = await client.post(f"{self.base_url}/api/mail", json={"email": email_addr, "url": g_url})
                if resp.status_code != 200:
                    raise RuntimeError(f"外部邮桌返回错误 ({resp.status_code}): {resp.text[:240]}")
                data = resp.json()
                for msg in data.get("value", []) if isinstance(data, dict) else []:
                    mid = str(msg.get("id") or "")
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    subj = str(msg.get("subject") or "")
                    from_addr = ((msg.get("from") or {}).get("emailAddress") or {}).get("address") or ""
                    recv_str = str(msg.get("receivedDateTime") or "")
                    recv_ts = 0.0
                    if recv_str:
                        try:
                            recv_ts = datetime.fromisoformat(recv_str.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            recv_ts = 0.0
                    body_obj = msg.get("body") or {}
                    collected.append(
                        _build_normalized_message(
                            msg_id=mid,
                            folder=folder,
                            subject=subj,
                            from_addr=from_addr,
                            received_at=recv_str,
                            received_epoch=recv_ts,
                            raw_content=str(body_obj.get("content") or ""),
                            preview=str(msg.get("bodyPreview") or ""),
                            include_sanitized_body=include_sanitized_body,
                        )
                    )
        return collected

    # --- Unified Message Dispatcher ---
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
        """Natively read Inbox + JunkEmail for either Microsoft Graph or iCloud mailboxes without external Maildesk."""
        addr = email.strip().lower()
        meta, cred = self.store.get_mailbox_credential(addr)
        kind = str((cred.get("kind") if cred else None) or (meta.get("kind") if meta else "") or "")

        if kind == "microsoft":
            collected = await self._fetch_microsoft_native(
                addr,
                cred,
                folders=folders,
                top=top,
                include_sanitized_body=include_sanitized_body,
            )
        elif kind == "icloud_imap":
            master_email = str(cred.get("master_email") or (meta.get("master_email") if meta else "") or addr)
            app_pwd = str(cred.get("app_password") or "").strip()
            if not app_pwd:
                raise RuntimeError(f"iCloud 主账号 {master_email} 尚未配置应用专用密码")
            try:
                collected = await asyncio.to_thread(
                    self._imap_fetch_sync,
                    target_email=addr,
                    master_email=master_email,
                    app_password=app_pwd,
                    imap_host=str(cred.get("imap_host") or "imap.mail.me.com"),
                    imap_port=int(cred.get("imap_port") or 993),
                    top=top,
                    include_sanitized_body=include_sanitized_body,
                )
                self.store.update_mailbox_status(addr, status="active", last_error="")
            except Exception as exc:
                self.store.update_mailbox_status(addr, status="error", last_error=str(exc))
                raise RuntimeError(f"iCloud IMAP 取件失败: {exc}") from exc
        elif kind in ("icloud_pickup", "icloud_prime"):
            collected = await self._fetch_icloud_pickup_or_prime(
                addr,
                cred,
                top=top,
                include_sanitized_body=include_sanitized_body,
            )
        else:
            collected = await self._fetch_via_legacy_maildesk(
                addr,
                folders=folders,
                top=top,
                include_sanitized_body=include_sanitized_body,
            )

        filtered: list[dict[str, Any]] = []
        for item in collected:
            recv_ts = float(item.get("received_epoch") or 0.0)
            if since_epoch > 0 and recv_ts > 0 and recv_ts < (since_epoch - 15):
                continue
            if subject_keyword and subject_keyword.lower() not in (item.get("subject") or "").lower():
                continue
            if sender_keyword and sender_keyword.lower() not in (item.get("from") or "").lower():
                continue
            filtered.append(item)

        filtered.sort(key=lambda m: m.get("received_epoch") or 0.0, reverse=True)
        return filtered[: max(top, 1)]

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

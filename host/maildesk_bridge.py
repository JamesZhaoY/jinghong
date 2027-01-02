"""Native Built-in Tri-Mailbox Engine (Microsoft Graph OAuth2 + iCloud IMAP/Pickup/Prime + Cloudflare Temp Email) with Lease Locking & Sanitization."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
import email as py_email
import email.header
import email.message
import email.utils
import hashlib
import html
import http.cookiejar
from html.parser import HTMLParser
import imaplib
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_ORIG_IMAP4_SSL = imaplib.IMAP4_SSL
_log = logging.getLogger(__name__)


class _ImapConnPool:
    """Thread-safe idle IMAP4_SSL connection pool keyed by (host, port, master_email, pwd_hash)."""

    def __init__(
        self,
        *,
        max_idle_per_key: int = 2,
        idle_ttl_sec: float = 90.0,
        probe_after_sec: float = 15.0,
        factory: Any = None,
    ) -> None:
        self.max_idle_per_key = max(1, int(max_idle_per_key))
        self.idle_ttl_sec = max(5.0, float(idle_ttl_sec))
        self.probe_after_sec = max(1.0, float(probe_after_sec))
        self._factory = factory
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int, str, str], list[tuple[Any, float]]] = {}

    @staticmethod
    def _make_key(host: str, port: int, master_low: str, app_password: str) -> tuple[str, int, str, str]:
        pwd_hash = hashlib.sha256(app_password.encode("utf-8")).hexdigest()
        return (host.strip().lower(), int(port), master_low.strip().lower(), pwd_hash)

    @staticmethod
    def discard(conn: Any) -> None:
        if conn is None:
            return
        try:
            conn.logout()
        except Exception:
            try:
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    sock.close()
            except Exception:
                pass

    def acquire(
        self,
        host: str,
        port: int,
        master_low: str,
        app_password: str,
        *,
        timeout: int = 20,
    ) -> tuple[Any, bool]:
        key = self._make_key(host, port, master_low, app_password)
        now = time.monotonic()
        while True:
            with self._lock:
                bucket = self._idle.get(key)
                if not bucket:
                    break
                conn, returned_at = bucket.pop()
                if not bucket:
                    self._idle.pop(key, None)
            idle_age = now - returned_at
            if idle_age >= self.idle_ttl_sec:
                self.discard(conn)
                continue
            if idle_age >= self.probe_after_sec:
                try:
                    typ, _ = conn.noop()
                    if typ != "OK":
                        self.discard(conn)
                        continue
                except Exception:
                    self.discard(conn)
                    continue
            return conn, True

        dial_cls = self._factory if self._factory is not None else imaplib.IMAP4_SSL
        conn = dial_cls(host, port, timeout=timeout)
        try:
            conn.login(master_low, app_password)
        except Exception:
            self.discard(conn)
            raise
        return conn, False

    def release(self, host: str, port: int, master_low: str, app_password: str, conn: Any) -> None:
        if conn is None:
            return
        key = self._make_key(host, port, master_low, app_password)
        now = time.monotonic()
        overflow: Any = None
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self.max_idle_per_key:
                overflow = conn
            else:
                bucket.append((conn, now))
        if overflow is not None:
            self.discard(overflow)

    def reclaim_idle(self, *, max_idle_sec: float | None = None) -> int:
        cutoff = self.idle_ttl_sec if max_idle_sec is None else max(0.0, float(max_idle_sec))
        now = time.monotonic()
        expired: list[Any] = []
        with self._lock:
            for key in list(self._idle.keys()):
                kept: list[tuple[Any, float]] = []
                for conn, returned_at in self._idle[key]:
                    if (now - returned_at) >= cutoff:
                        expired.append(conn)
                    else:
                        kept.append((conn, returned_at))
                if kept:
                    self._idle[key] = kept
                else:
                    self._idle.pop(key, None)
        for conn in expired:
            self.discard(conn)
        return len(expired)

    def close_all(self) -> int:
        conns: list[Any] = []
        with self._lock:
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    conns.append(conn)
            self._idle.clear()
        for conn in conns:
            self.discard(conn)
        return len(conns)


class _NoOpCookieJar(http.cookiejar.CookieJar):
    def extract_cookies(self, response: Any, request: Any) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: Any) -> None:  # type: ignore[override]
        return None


class _TimeoutBoundHttpClient:
    __slots__ = ("_client", "_timeout")

    def __init__(self, client: httpx.AsyncClient, timeout: float | httpx.Timeout) -> None:
        self._client = client
        self._timeout = timeout

    def get(self, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.get(url, **kwargs)

    def post(self, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.post(url, **kwargs)

    def stream(self, method: str, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.stream(method, url, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

from .cf_temp_email import (
    MAX_RAW_EMAIL_CHARS,
    CfTempEmailClient,
    CfTempEmailError,
    _is_non_global_ip,
    _is_tun_fake_ip,
    normalize_cf_email_base_url,
    normalize_domain_name,
    parse_cf_timestamp,
)
from .mail_site_usage import (
    MailSiteUsageConflictError,
    normalize_purpose,
    normalize_site_key,
    normalize_usage_status,
    try_parse_legacy_scope_to_site_key,
)
from .state_db import (
    DEFAULT_ICLOUD_PRIME_URL,
    HostStateStore,
    normalize_icloud_prime_url,
    validate_icloud_prime_token,
)

GRAPH_ROOT = "https://graph.microsoft.com/v1.0/me"
MS_TOKEN_ENDPOINT = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
MS_GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"
MS_GRAPH_SCOPE_OMIT = "__omit__"
# Microsoft OAuth2 validates delegated scope names strictly (exact match: consenting to
# `Mail.ReadWrite` does NOT implicitly satisfy a refresh request for `Mail.Read`).
# Probe least-privilege `Mail.Read`, then `Mail.ReadWrite`, then omit `scope` (inherits the
# refresh_token's originally consented scopes), then `Mail.ReadBasic`, and persist whichever
# scope works per account so subsequent refreshes succeed in a single round-trip.
MS_GRAPH_SCOPE_CANDIDATES: tuple[str, ...] = (
    "https://graph.microsoft.com/Mail.Read offline_access",
    "https://graph.microsoft.com/Mail.ReadWrite offline_access",
    MS_GRAPH_SCOPE_OMIT,
    "https://graph.microsoft.com/Mail.ReadBasic offline_access",
)
_MS_TERMINAL_AADSTS_RE = re.compile(
    r"\b(?:AADSTS70008(?:2|4)?|AADSTS50173|AADSTS50076|AADSTS50079|AADSTS50057|AADSTS700016|AADSTS7000215)\b",
    re.IGNORECASE,
)
_MS_SCOPE_ERR_RE = re.compile(
    r"(?:\bscope\b|\bconsent(?:ed)?\b|\bAADSTS65001\b|\bAADSTS70011\b|\b70000\b)",
    re.IGNORECASE,
)


def _summarize_ms_oauth_error(raw_desc: str) -> str:
    """Keep the concise first line of Microsoft's OAuth2 error_description without trace noise."""
    text = (raw_desc or "").strip()
    if not text:
        return ""
    first_line = text.splitlines()[0].strip()
    first_line = re.sub(r"\s*Trace ID:.*$", "", first_line, flags=re.IGNORECASE).strip()
    return first_line[:200]


def _normalize_ms_scope_candidate(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if clean == MS_GRAPH_SCOPE_OMIT:
        return MS_GRAPH_SCOPE_OMIT
    tokens = clean.split()
    if "offline_access" not in {t.lower() for t in tokens}:
        tokens.append("offline_access")
    return " ".join(tokens)


def _ms_granted_scope_supports_graph_mail(granted_scope: str) -> bool:
    """Return True if Microsoft's returned `scope` string includes a Graph Mail.Read* permission (or is omitted)."""
    clean = (granted_scope or "").strip()
    if not clean:
        return True
    for tok in clean.split():
        low = tok.lower()
        if "mail.read" not in low:
            continue
        # Accept either Microsoft Graph full URI or Graph short-form scope (no scheme);
        # reject non-Graph resource URIs such as https://outlook.office.com/Mail.Read.
        if "://" not in low or low.startswith("https://graph.microsoft.com/"):
            return True
    return False

_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Regex patterns for deterministic OTP & Verification Link extraction
_OTP_CONTEXT_RE = re.compile(
    r"(?:code|otp|pin|verify|verification|验证码|校验码|确认码|安全码)[^\d]{0,30}\b(\d{4,8})\b",
    re.IGNORECASE,
)
_STANDALONE_6DIGIT_RE = re.compile(r"(?<![\d#&])\b(\d{6})\b(?![\d])")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_ANCHOR_HREF_RE = re.compile(
    r"""(?is)<a\b[^>]*\shref\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'<>]+))"""
)
_VERIFICATION_LINK_KEYWORDS = (
    "verify",
    "confirm",
    "activate",
    "token",
    "code",
    "oobcode",
    "auth",
    "magic",
    "signin",
    "sign-in",
    "sign_in",
    "login",
    "log-in",
    "log_in",
    "ticket",
    "emaillink",
    "action",
    "callback",
)
_STATIC_ASSET_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".woff",
    ".woff2",
)
_NOISE_HOSTS = frozenset(
    {
        "w3.org",
        "www.w3.org",
        "schemas.microsoft.com",
        "schema.org",
        "www.schema.org",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
    }
)
_NOISE_PATH_TOKENS = (
    "unsubscribe",
    "privacy",
    "terms",
    "preferences-center",
    "email-preferences",
)
_ICLOUD_HME_RELAY_DOMAINS = frozenset({"icloud.com", "me.com", "mac.com"})
_ICLOUD_HME_SUFFIX_RE = re.compile(r"_[a-z0-9]{8,}_[a-z0-9]{6,}$", re.IGNORECASE)
_IMAP_RECIPIENT_HEADERS = (
    "To",
    "Cc",
    "Delivered-To",
    "Original-Recipient",
    "X-Original-To",
    "Envelope-To",
    "X-Forwarded-To",
    "X-Apple-HME",
)


def _normalize_verification_url(raw_url: str, *, strip_trailing_punct: bool = True) -> str:
    """Unescape and validate an http(s) URL; returns empty string if unsafe or malformed."""
    clean = html.unescape(str(raw_url or "")).strip()
    if strip_trailing_punct:
        clean = clean.rstrip(".,;:'\"!)")
    if not clean:
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in clean):
        return ""
    try:
        parsed = urllib.parse.urlsplit(clean)
    except ValueError:
        return ""
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return clean


def _is_noise_url(url: str) -> bool:
    """Filter out obvious boilerplate, static asset, and unsubscribe/policy links."""
    low = url.lower()
    if "unsubscribe" in low or "mailto:" in low:
        return True
    try:
        parsed = urllib.parse.urlsplit(low)
    except ValueError:
        return True
    host = (parsed.hostname or "").strip()
    path = parsed.path or ""
    if host in _NOISE_HOSTS:
        return True
    if path.endswith(_STATIC_ASSET_EXTS):
        return True
    host_and_path = f"{host}{path}"
    if any(tok in host_and_path for tok in _NOISE_PATH_TOKENS):
        return True
    return False


def _decode_icloud_hme_sender(from_addr: str) -> str:
    """Decode Apple Hide My Email relay senders like `noreply_at_chat_sakana_ai_xxx_yyy@icloud.com`
    back to an approximate original address (`noreply@chat.sakana.ai`) for keyword matching.
    """
    _, parsed_addr = py_email.utils.parseaddr(from_addr or "")
    addr = (parsed_addr or from_addr or "").strip().lower()
    if "@" not in addr:
        return ""
    local, domain = addr.rsplit("@", 1)
    if domain not in _ICLOUD_HME_RELAY_DOMAINS or "_at_" not in local:
        return ""
    raw_local, raw_rest = local.split("_at_", 1)
    if not raw_local or not raw_rest:
        return ""
    raw_domain = _ICLOUD_HME_SUFFIX_RE.sub("", raw_rest).strip("_")
    if not raw_domain:
        return ""
    return f"{raw_local}@{raw_domain.replace('_', '.')}"


def _sender_matches_keyword(from_addr: str, keyword: str) -> bool:
    """Match `sender_keyword` against raw sender or Apple Hide My Email decoded sender."""
    kw = (keyword or "").strip().lower()
    if not kw:
        return True
    raw_from = (from_addr or "").strip().lower()
    if kw in raw_from:
        return True
    decoded = _decode_icloud_hme_sender(raw_from)
    if not decoded:
        return False
    if kw in decoded:
        return True
    # Apple HME folds both `.` and `-` into `_` in the relay local-part.
    kw_norm = re.sub(r"[-_.]+", ".", kw)
    dec_norm = re.sub(r"[-_.]+", ".", decoded)
    return kw_norm in dec_norm


def _parse_email_timestamp(raw_date: str) -> float:
    """Parse ISO-8601 / RFC-3339 or RFC-2822 email date string into UTC epoch seconds."""
    s = (raw_date or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    try:
        dt = py_email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _imap_recipient_matches(parsed_msg: py_email.message.Message, target_low: str) -> bool:
    """Verify whether a parsed MIME message was addressed/forwarded to `target_low` (including iCloud HME)."""
    if not target_low:
        return True
    for raw_hme in parsed_msg.get_all("X-iCloud-HME") or []:
        first_field = str(raw_hme).split(";", 1)[0].strip()
        if first_field.lower().startswith("p="):
            if first_field[2:].strip().lower() == target_low:
                return True
    for hdr_name in _IMAP_RECIPIENT_HEADERS:
        raw_vals = parsed_msg.get_all(hdr_name) or []
        if not raw_vals:
            continue
        cleaned_vals: list[str] = []
        for rv in raw_vals:
            dec = _decode_mime_header(str(rv))
            # Handle RFC 3461 `Original-Recipient: rfc822; alias@icloud.com`.
            if dec.lower().startswith("rfc822;"):
                dec = dec.split(";", 1)[1].strip()
            cleaned_vals.append(dec)
        for _, addr in py_email.utils.getaddresses(cleaned_vals):
            if addr.strip().lower() == target_low:
                return True
    boundary_re = re.compile(
        rf"(?<![a-z0-9._%+-]){re.escape(target_low)}(?![a-z0-9.-])",
        re.IGNORECASE,
    )
    for rec in parsed_msg.get_all("Received") or []:
        if boundary_re.search(str(rec)):
            return True
    return False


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


def extract_verification_artifacts(
    subject: str,
    raw_body: str,
    preview: str = "",
    *,
    extra_links: list[str] | None = None,
    extra_text: str = "",
) -> dict[str, Any]:
    """Deterministically extract OTP codes and verification URLs without exposing raw HTML to the LLM."""
    combined_plain = strip_and_sanitize_email_html(
        f"{subject}\n{preview}\n{extra_text}\n{raw_body}",
        max_chars=25000,
    )
    urls: list[str] = []
    anchor_urls: set[str] = set()
    seen_urls: set[str] = set()

    def _add_url(raw_candidate: str, *, is_anchor: bool, strip_trailing_punct: bool) -> None:
        clean_u = _normalize_verification_url(raw_candidate, strip_trailing_punct=strip_trailing_punct)
        if not clean_u or _is_noise_url(clean_u):
            return
        if is_anchor:
            anchor_urls.add(clean_u)
        if clean_u not in seen_urls:
            seen_urls.add(clean_u)
            urls.append(clean_u)

    url_scan_blob = f"{raw_body}\n{extra_text}\n{preview}"
    # 1. Extract explicit <a href="..."> links first so magic-link buttons outrank embedded img/css URLs.
    for match in _ANCHOR_HREF_RE.finditer(url_scan_blob):
        href = match.group(1) or match.group(2) or match.group(3) or ""
        _add_url(href, is_anchor=True, strip_trailing_punct=False)

    # 2. Merge pre-extracted links (e.g., from iCloud Prime's `links` field) with strict scheme validation.
    for link in extra_links or []:
        if isinstance(link, str):
            _add_url(link, is_anchor=True, strip_trailing_punct=False)

    # 3. Scan raw text/HTML for any remaining bare URLs.
    for candidate in _URL_RE.findall(url_scan_blob):
        _add_url(candidate, is_anchor=False, strip_trailing_punct=True)

    def _rank_url(u: str) -> int:
        low = u.lower()
        has_kw = any(k in low for k in _VERIFICATION_LINK_KEYWORDS)
        in_anchor = u in anchor_urls
        if in_anchor and has_kw:
            return 0
        if has_kw:
            return 1
        if in_anchor:
            return 2
        return 3

    ranked_urls = sorted(urls, key=_rank_url)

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


_IMAP_HEADER_FETCH_SPEC = (
    "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS "
    "(To Cc Delivered-To Original-Recipient X-Original-To Envelope-To "
    "X-Forwarded-To X-Apple-HME X-iCloud-HME Received Date Subject From Message-ID)])"
)
_IMAP_UID_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_IMAP_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
_MAILBOX_STATUS_CACHE_TTL_SEC = 60.0
_MAILBOX_STATUS_CACHE_MAX = 1024
_TERMINAL_POLL_ERROR_MARKERS = (
    "invalid_grant",
    "jwt_invalid",
    "jwt_missing",
    "admin_auth_invalid",
    "admin_auth_required",
    "site_auth_invalid",
    "auth_admin_credential_invalid",
    "auth_site_password_invalid",
    "invalid_client",
    "aadsts70008",
    "aadsts50173",
    "aadsts700016",
    "aadsts7000215",
    "authenticationfailed",
    "authentication failed",
    "缺少 client id 或 refresh token",
    "未找到邮箱",
    "尚未配置应用专用密码",
    "未配置 imap 应用专用密码或取件链接",
)


def _is_terminal_mail_error(exc: Exception) -> bool:
    """Return True for non-recoverable auth/config errors that should fast-fail verification polling."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = str(getattr(cur, "code", "") or "").strip().lower()
        if code in (
            "jwt_invalid",
            "jwt_missing",
            "admin_auth_invalid",
            "admin_auth_required",
            "site_auth_invalid",
            "invalid_credential",
        ):
            return True
        msg_low = str(cur).lower()
        if any(marker in msg_low for marker in _TERMINAL_POLL_ERROR_MARKERS):
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _parse_imap_internaldate(meta_bytes: bytes) -> float:
    m = _IMAP_INTERNALDATE_RE.search(meta_bytes or b"")
    if not m:
        return 0.0
    raw = m.group(1).decode("ascii", errors="ignore").strip()
    if not raw:
        return 0.0
    for fmt in ("%d-%b-%Y %H:%M:%S %z", "%d-%b-%Y %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return 0.0


def build_graph_folder_url(
    folder: str = "inbox",
    top: int = 10,
    include_body: bool = True,
    keyword: str = "",
    since_epoch: float = 0.0,
) -> str:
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
        if since_epoch > 0:
            since_iso = datetime.fromtimestamp(max(since_epoch - 15.0, 0.0), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            params["$filter"] = f"receivedDateTime ge {since_iso}"
    qs = urllib.parse.urlencode(params)
    return f"{GRAPH_ROOT}/mailFolders/{f_key}/messages?{qs}"


_WDMAIL_EMPTY_RE = re.compile(
    r"(?i)暂无邮件|没有邮件|尚无邮件|\bno\s+(?:new\s+)?(?:mail|messages)\b"
)
_WDMAIL_FROM_LINE_RE = re.compile(r"(?im)^\s*(?:from|发件人)\s*[:：]\s*(.+?)\s*$")
_WDMAIL_DATE_LINE_RE = re.compile(r"(?im)^\s*(?:date|time|received|时间|日期)\s*[:：]\s*(.+?)\s*$")
_WDMAIL_ANCHOR_TAG_RE = re.compile(r"(?i)</?a\b[^>]*>")
_PICKUP_URL_QUERY_REDACT_RE = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]+")
_MAX_PICKUP_HTML_BYTES = 2 * 1024 * 1024
_MAX_PICKUP_JSON_BYTES = 8 * 1024 * 1024
_MAX_WDMAIL_ARTICLES = 30
_BLOCKED_PICKUP_HOSTS = frozenset({"metadata.google.internal", "sandbox", "gateway"})


def _redact_pickup_error(detail: str) -> str:
    return _PICKUP_URL_QUERY_REDACT_RE.sub(r"\1?<redacted>", str(detail or ""))


async def _validate_external_pickup_dns(host: str) -> None:
    """Reject external pickup hostnames that resolve to private/loopback/link-local/metadata IPs."""
    clean = (host or "").strip().lower().rstrip(".")
    if not clean or clean in ("127.0.0.1", "localhost", "::1", "host.docker.internal"):
        return
    if clean in _BLOCKED_PICKUP_HOSTS:
        raise RuntimeError("iCloud 取件链接指向受限内部主机，已拒绝请求")
    try:
        ip_obj = ipaddress.ip_address(clean)
        if (
            ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
            or ip_obj.is_reserved
            or str(ip_obj) in ("169.254.169.254", "100.100.100.200")
        ):
            raise RuntimeError("iCloud 取件链接指向受限地址，已拒绝请求")
        return
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, clean, None, 0, socket.SOCK_STREAM)
    except OSError:
        # Unresolvable hostnames fall through to httpx (fails on real sockets, allows MockTransport in tests).
        return
    for info in infos:
        addr_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if _is_non_global_ip(ip_obj) and not _is_tun_fake_ip(ip_obj):
            raise RuntimeError("iCloud 取件链接域名解析到内网或受限 IP，已拒绝请求")


class _WdmailHTMLParser(HTMLParser):
    """Linear-time O(N) HTML parser extracting all `<article>` messages safely without regex backtracking."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.articles: list[dict[str, Any]] = []
        self.outside_text: list[str] = []
        self._in_head = False
        self._skip_depth = 0
        self._article_depth = 0
        self._heading_depth = 0
        self._pre_depth = 0
        self._time_depth = 0
        self._cur: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "head":
            self._in_head = True
            return
        if t == "body":
            self._in_head = False
            return
        if self._in_head:
            return
        if t == "article":
            if self._article_depth == 0 and len(self.articles) < _MAX_WDMAIL_ARTICLES:
                self._cur = {
                    "subject_parts": [],
                    "pre_parts": [],
                    "body_parts": [],
                    "srcdocs": [],
                    "date_attr": "",
                    "time_parts": [],
                }
            self._article_depth += 1
            return
        if self._cur is None:
            return
        if t in ("h1", "h2", "h3") and not self._cur["subject_parts"]:
            self._heading_depth += 1
        elif t == "pre":
            self._pre_depth += 1
        elif t == "time":
            self._time_depth += 1
            if not self._cur["date_attr"]:
                for k, v in attrs:
                    if k.lower() == "datetime" and v and v.strip():
                        self._cur["date_attr"] = v.strip()
                        break
        elif t == "iframe":
            for k, v in attrs:
                if k.lower() == "srcdoc" and v and v.strip():
                    self._cur["srcdocs"].append(v)
                    break
        elif t in ("br", "p", "div", "li", "tr"):
            self._cur["body_parts"].append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "head":
            self._in_head = False
            return
        if self._in_head:
            return
        if t == "article" and self._article_depth > 0:
            self._article_depth -= 1
            if self._article_depth == 0 and self._cur is not None:
                self.articles.append(self._cur)
                self._cur = None
                self._heading_depth = 0
                self._pre_depth = 0
                self._time_depth = 0
            return
        if self._cur is None:
            return
        if t in ("h1", "h2", "h3") and self._heading_depth > 0:
            self._heading_depth -= 1
        elif t == "pre" and self._pre_depth > 0:
            self._pre_depth -= 1
        elif t == "time" and self._time_depth > 0:
            self._time_depth -= 1
            self._cur["body_parts"].append("\n")
        elif t in ("p", "div", "li", "tr"):
            self._cur["body_parts"].append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_head or self._skip_depth > 0 or not data:
            return
        if self._cur is None:
            self.outside_text.append(data)
            return
        if self._heading_depth > 0:
            self._cur["subject_parts"].append(data)
        elif self._pre_depth > 0:
            self._cur["pre_parts"].append(data)
        else:
            if self._time_depth > 0:
                self._cur["time_parts"].append(data)
            self._cur["body_parts"].append(data)


def _parse_wdmail_html_messages(raw_html: str) -> list[dict[str, Any]]:
    """Parse `api.wdmail.top/m?e=...&f=html` HTML pickup page into normalized raw message dicts."""
    parser = _WdmailHTMLParser()
    parser.feed(raw_html or "")
    parser.close()

    if not parser.articles:
        plain = " ".join(parser.outside_text)
        if _WDMAIL_EMPTY_RE.search(plain):
            return []
        raise RuntimeError("iCloud 接码页面未返回可识别邮件内容，请检查链接是否有效")

    results: list[dict[str, Any]] = []
    for art in parser.articles:
        subject = re.sub(r"\s+", " ", "".join(art["subject_parts"])).strip()
        raw_pre = "".join(art["pre_parts"]).strip()
        body_fallback = "\n".join(
            line.strip() for line in "".join(art["body_parts"]).splitlines() if line.strip()
        ).strip()
        # Neutralize any literal `<a ...>` strings in plain text (`<pre>` or fallback) so escaped HTML is never promoted to an anchor.
        pre_text = _WDMAIL_ANCHOR_TAG_RE.sub(" ", raw_pre).strip() if raw_pre else ""
        safe_fallback = _WDMAIL_ANCHOR_TAG_RE.sub(" ", body_fallback).strip() if body_fallback else ""
        body_html = "\n".join(s.strip() for s in art["srcdocs"] if s.strip()).strip()
        plain_body = pre_text or safe_fallback

        if not subject and not plain_body and not body_html:
            continue

        meta_blob = f"{body_fallback}\n{raw_pre}"
        from_m = _WDMAIL_FROM_LINE_RE.search(meta_blob)
        from_addr = from_m.group(1).strip()[:200] if from_m else ""
        date_str = str(art["date_attr"] or "").strip()
        if not date_str:
            time_txt = re.sub(r"\s+", " ", "".join(art["time_parts"])).strip()
            if time_txt:
                date_str = time_txt[:100]
            else:
                date_m = _WDMAIL_DATE_LINE_RE.search(meta_blob)
                if date_m:
                    date_str = date_m.group(1).strip()[:100]

        seed = f"{subject}\0{from_addr}\0{date_str}\0{plain_body}\0{body_html}".encode("utf-8", errors="replace")
        msg_id = f"wdm_{hashlib.sha256(seed).hexdigest()[:12]}"
        results.append(
            {
                "id": msg_id,
                "folder": "inbox",
                "subject": subject or "（无主题）",
                "from": from_addr,
                "date": date_str,
                "html": body_html,
                "body": plain_body,
                "preview": plain_body[:300],
            }
        )
    return results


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


def _extract_mime_parts(msg: py_email.message.Message) -> tuple[str, str, str]:
    """Return `(html_body, text_body, plain_preview)` from a parsed MIME email message."""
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

    html_body = "\n".join(html_parts)
    text_body = "\n".join(text_parts)
    plain_preview = text_body.strip()[:400]
    if not plain_preview and html_parts:
        plain_preview = re.sub(r"<[^>]+>", " ", html_parts[0])
        plain_preview = re.sub(r"\s+", " ", html.unescape(plain_preview)).strip()[:400]
    return html_body, text_body, plain_preview


def _extract_mime_body(msg: py_email.message.Message) -> tuple[str, str]:
    """Return `(raw_html_or_text, plain_preview)` from a parsed MIME email message."""
    html_body, text_body, plain_preview = _extract_mime_parts(msg)
    return html_body or text_body, plain_preview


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
    extra_links: list[str] | None = None,
    extra_artifact_text: str = "",
) -> dict[str, Any]:
    artifacts = extract_verification_artifacts(
        subject,
        raw_content,
        preview,
        extra_links=extra_links,
        extra_text=extra_artifact_text,
    )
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
    """Built-in Workbench Mail Manager supporting Microsoft Graph OAuth2, iCloud, and Cloudflare Temp Email natively."""

    def __init__(
        self,
        store: HostStateStore,
        *,
        cf_client: CfTempEmailClient | None = None,
    ) -> None:
        self.store = store
        self.cf_client = cf_client or CfTempEmailClient()
        self._ms_token_cache: dict[str, dict[str, Any]] = {}
        self._ms_token_locks: dict[str, asyncio.Lock] = {}
        self._last_mailbox_status: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
        self._http_clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[bool, bool], httpx.AsyncClient]
        ] = weakref.WeakKeyDictionary()
        self._http_last_used: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[bool, bool], float]
        ] = weakref.WeakKeyDictionary()
        self._http_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()
        self._imap_pool = _ImapConnPool()
        self._prime_inbox_cooldown: dict[tuple[str, str, str], float] = {}

    @contextlib.asynccontextmanager
    async def _acquire_http_client(
        self,
        *,
        timeout: float | httpx.Timeout = 25.0,
        trust_env: bool = True,
        follow_redirects: bool = False,
    ):
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(
                timeout=timeout,
                trust_env=trust_env,
                follow_redirects=follow_redirects,
            ) as ephemeral:
                yield ephemeral
            return
        loop = asyncio.get_running_loop()
        pool_lock = self._http_locks.get(loop)
        if pool_lock is None:
            pool_lock = asyncio.Lock()
            self._http_locks[loop] = pool_lock
        key = (bool(trust_env), bool(follow_redirects))
        async with pool_lock:
            loop_map = self._http_clients.get(loop)
            if loop_map is None:
                loop_map = {}
                self._http_clients[loop] = loop_map
            client = loop_map.get(key)
            if client is None or client.is_closed:
                client = httpx.AsyncClient(
                    timeout=30.0,
                    trust_env=bool(trust_env),
                    follow_redirects=bool(follow_redirects),
                    cookies=_NoOpCookieJar(),
                    limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
                )
                loop_map[key] = client
            used_map = self._http_last_used.get(loop)
            if used_map is None:
                used_map = {}
                self._http_last_used[loop] = used_map
            used_map[key] = time.monotonic()
        try:
            yield _TimeoutBoundHttpClient(client, timeout)
        finally:
            used_map = self._http_last_used.get(loop)
            if used_map is not None:
                used_map[key] = time.monotonic()

    @staticmethod
    def _pool_entry_id(client: Any) -> str:
        eid = getattr(client, "_jh_pool_entry_id", "")
        if not eid:
            eid = f"mail_gateway:{uuid.uuid4().hex[:12]}"
            try:
                setattr(client, "_jh_pool_entry_id", eid)
            except Exception:
                eid = f"mail_gateway:id{id(client)}"
        return eid

    def http_pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        """Inspect pooled mail gateway & Cloudflare temp-email HTTP clients."""
        now_mono = time.monotonic()
        threshold = max(30.0, float(idle_sec))
        total = 0
        open_count = 0
        idle_stale = 0
        closed_loop_leaks = 0
        reclaimable_entries: list[dict[str, Any]] = []
        for loop, loop_map in list(self._http_clients.items()):
            used_map = self._http_last_used.get(loop) or {}
            loop_closed = loop.is_closed()
            for key, client in list(loop_map.items()):
                total += 1
                is_open = not client.is_closed
                if is_open:
                    open_count += 1
                last_used = float(used_map.get(key, now_mono))
                reason = ""
                if loop_closed and is_open:
                    closed_loop_leaks += 1
                    reason = "closed_loop_leak"
                elif is_open and (now_mono - last_used) >= threshold:
                    idle_stale += 1
                    reason = "idle_stale"
                if reason:
                    reclaimable_entries.append(
                        {
                            "entry_id": self._pool_entry_id(client),
                            "last_used": last_used,
                            "reason": reason,
                        }
                    )
        cf_stats = (
            self.cf_client.http_pool_stats(idle_sec=threshold)
            if hasattr(self.cf_client, "http_pool_stats")
            else {"total": 0, "open": 0, "idle_stale": 0, "closed_loop_leaks": 0, "reclaimable_entries": []}
        )
        reclaimable_entries.extend(list(cf_stats.get("reclaimable_entries") or []))
        return {
            "pool": "mail_gateway",
            "total": total + int(cf_stats.get("total") or 0),
            "open": open_count + int(cf_stats.get("open") or 0),
            "in_use": 0,
            "idle_stale": idle_stale + int(cf_stats.get("idle_stale") or 0),
            "pending_close": 0,
            "closed_loop_leaks": closed_loop_leaks + int(cf_stats.get("closed_loop_leaks") or 0),
            "cf_temp_email": cf_stats,
            "reclaimable_entries": reclaimable_entries,
        }

    async def reclaim_idle_clients(
        self,
        *,
        max_idle_sec: float = 600.0,
        target_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Close idle pooled HTTP clients in mail gateway and Cloudflare temp-email client."""
        now_mono = time.monotonic()
        threshold = max(30.0, float(max_idle_sec))
        mail_target_map: dict[str, dict[str, Any]] | None = None
        cf_targets: list[dict[str, Any]] | None = None
        if target_entries is not None:
            mail_target_map = {}
            cf_targets = []
            for e in target_entries:
                if not isinstance(e, dict) or not e.get("entry_id"):
                    continue
                eid = str(e["entry_id"])
                if eid.startswith("cf_temp_email:"):
                    cf_targets.append(e)
                else:
                    mail_target_map[eid] = e
        seen_targets: set[str] = set()
        skipped_state_changed: list[str] = []
        to_close: list[httpx.AsyncClient] = []
        pruned = 0
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for loop, loop_map in list(self._http_clients.items()):
            used_map = self._http_last_used.get(loop) or {}
            if loop.is_closed():
                for key, client in list(loop_map.items()):
                    eid = self._pool_entry_id(client)
                    if mail_target_map is not None:
                        if eid not in mail_target_map:
                            continue
                        seen_targets.add(eid)
                    loop_map.pop(key, None)
                    used_map.pop(key, None)
                    if not client.is_closed:
                        to_close.append(client)
                    pruned += 1
                if not loop_map:
                    self._http_clients.pop(loop, None)
                    self._http_last_used.pop(loop, None)
                    self._http_locks.pop(loop, None)
                continue
            lock = self._http_locks.get(loop)
            if running is loop and lock is not None:
                async with lock:
                    for key, client in list(loop_map.items()):
                        eid = self._pool_entry_id(client)
                        cur_last = float(used_map.get(key, 0.0))
                        if mail_target_map is not None:
                            spec = mail_target_map.get(eid)
                            if spec is None:
                                continue
                            seen_targets.add(eid)
                            if client.is_closed:
                                loop_map.pop(key, None)
                                used_map.pop(key, None)
                                pruned += 1
                                continue
                            exp_last = float(spec.get("last_used") or 0.0)
                            if (exp_last <= 0.0 or cur_last <= exp_last + 1e-6) and (now_mono - cur_last) >= threshold:
                                loop_map.pop(key, None)
                                used_map.pop(key, None)
                                to_close.append(client)
                            else:
                                skipped_state_changed.append(eid)
                            continue
                        if client.is_closed:
                            loop_map.pop(key, None)
                            used_map.pop(key, None)
                            pruned += 1
                        elif (now_mono - cur_last) >= threshold:
                            loop_map.pop(key, None)
                            used_map.pop(key, None)
                            to_close.append(client)
        if mail_target_map is not None:
            for eid in mail_target_map:
                if eid not in seen_targets:
                    skipped_state_changed.append(eid)
        closed = 0
        for client in to_close:
            try:
                if not client.is_closed:
                    await client.aclose()
                    closed += 1
            except Exception:
                pass
        cf_reclaimed: dict[str, Any] = {"closed": 0, "pruned": 0, "skipped_state_changed": []}
        if hasattr(self.cf_client, "reclaim_idle_clients") and (cf_targets is None or len(cf_targets) > 0):
            if cf_targets is not None:
                cf_reclaimed = await self.cf_client.reclaim_idle_clients(
                    max_idle_sec=threshold, target_entries=cf_targets
                )
            else:
                cf_reclaimed = await self.cf_client.reclaim_idle_clients(max_idle_sec=threshold)
        skipped_state_changed.extend(list(cf_reclaimed.get("skipped_state_changed") or []))
        if target_entries is None:
            self._imap_pool.reclaim_idle(max_idle_sec=min(threshold, self._imap_pool.idle_ttl_sec))
        return {
            "closed": closed + int(cf_reclaimed.get("closed") or 0),
            "pruned": pruned + int(cf_reclaimed.get("pruned") or 0),
            "skipped_state_changed": skipped_state_changed,
        }

    async def aclose(self) -> None:
        clients: list[httpx.AsyncClient] = []
        for loop_map in list(self._http_clients.values()):
            clients.extend(loop_map.values())
        self._http_clients.clear()
        self._http_last_used.clear()
        self._http_locks.clear()
        self._imap_pool.close_all()
        self._prime_inbox_cooldown.clear()
        for client in clients:
            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                pass
        if hasattr(self.cf_client, "aclose"):
            await self.cf_client.aclose()

    def _update_mailbox_status_if_changed(self, email_addr: str, *, status: str, last_error: str) -> None:
        addr = email_addr.strip().lower()
        st = str(status or "")
        err = str(last_error or "")
        now = time.monotonic()
        prev = self._last_mailbox_status.get(addr)
        if prev is not None and prev[0] == st and prev[1] == err and (now - prev[2]) < _MAILBOX_STATUS_CACHE_TTL_SEC:
            self._last_mailbox_status.move_to_end(addr)
            return
        self.store.update_mailbox_status(addr, status=st, last_error=err)
        self._last_mailbox_status[addr] = (st, err, now)
        self._last_mailbox_status.move_to_end(addr)
        while len(self._last_mailbox_status) > _MAILBOX_STATUS_CACHE_MAX:
            self._last_mailbox_status.popitem(last=False)

    @staticmethod
    def _docker_host_url(url: str) -> str:
        s = (url or "").strip()
        if not s:
            return s
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return s.rstrip("/")
        if not parsed.query and not parsed.fragment:
            s = s.rstrip("/")
            parsed = urllib.parse.urlsplit(s)
        if os.environ.get("WORKBENCH_IN_DOCKER") != "1":
            return s
        host = (parsed.hostname or "").strip().lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return s
        port = parsed.port
        userinfo = ""
        if parsed.username is not None:
            userinfo = parsed.username
            if parsed.password is not None:
                userinfo += f":{parsed.password}"
            userinfo += "@"
        netloc = f"{userinfo}host.docker.internal:{port}" if port is not None else f"{userinfo}host.docker.internal"
        rebuilt = urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        return rebuilt if (parsed.query or parsed.fragment) else rebuilt.rstrip("/")

    @property
    def _raw_icloud_prime_url(self) -> str:
        raw = str(self.store.get_settings().get("icloud_prime_url") or DEFAULT_ICLOUD_PRIME_URL)
        return normalize_icloud_prime_url(raw)

    @property
    def icloud_prime_url(self) -> str:
        return self._docker_host_url(self._raw_icloud_prime_url)

    def count_by_kind(self, *, conn: Any = None) -> dict[str, int]:
        def _query(c: Any) -> dict[str, int]:
            rows = c.execute("SELECT source, COUNT(*) AS cnt FROM mail_accounts GROUP BY source").fetchall()
            counts = {"total": 0, "microsoft": 0, "icloud": 0, "domain": 0}
            for r in rows:
                src = (r["source"] or "").lower()
                c_val = int(r["cnt"])
                counts["total"] += c_val
                if src == "icloud":
                    counts["icloud"] += c_val
                elif src == "domain":
                    counts["domain"] += c_val
                else:
                    counts["microsoft"] += c_val
            return counts

        if conn is not None:
            return _query(conn)
        with self.store._lock, self.store._connect() as c:
            return _query(c)

    def list_cached_accounts(
        self,
        search: str = "",
        source: str = "",
        status: str = "",
        limit: int = 100,
        offset: int = 0,
        tag_ids: list[str] | None = None,
        exclude_tag_ids: list[str] | None = None,
        site_key: str = "",
        unused_for_site: str = "",
        usage_status: str = "",
        purpose: str = "",
    ) -> dict[str, Any]:
        q = search.strip().lower()
        src_filter = source.strip().lower()
        st_filter = status.strip().lower()
        sk_filter = site_key.strip()
        unused_sk_filter = unused_for_site.strip()
        usage_st_filter = usage_status.strip().lower()
        purpose_filter = purpose.strip().lower()
        clauses: list[str] = []
        params: list[Any] = []
        if q:
            clauses.append("(a.email LIKE ? OR a.master_email LIKE ? OR a.label LIKE ?)")
            params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
        if src_filter in ("hotmail", "microsoft"):
            clauses.append("a.source = 'hotmail'")
        elif src_filter == "icloud":
            clauses.append("a.source = 'icloud'")
        elif src_filter in ("domain", "cf_temp_email", "cloudflare"):
            clauses.append("a.source = 'domain'")
        if st_filter == "ready":
            clauses.append("a.status = 'ready' COLLATE NOCASE AND a.has_token = 1")
        elif st_filter == "missing_token":
            clauses.append("a.has_token = 0")
        elif st_filter == "invalid":
            clauses.append("(a.status != 'ready' COLLATE NOCASE OR COALESCE(a.last_error, '') != '')")
        elif st_filter:
            clauses.append("a.status = ? COLLATE NOCASE")
            params.append(st_filter)

        if sk_filter or usage_st_filter:
            sub_clauses: list[str] = ["mu.email = a.email"]
            sub_params: list[Any] = []
            if sk_filter:
                try:
                    sub_clauses.append("mu.site_key = ?")
                    sub_params.append(normalize_site_key(sk_filter))
                except ValueError:
                    sub_clauses.append("mu.site_key LIKE ?")
                    sub_params.append(f"%{sk_filter.lower()}%")
            if purpose_filter and purpose_filter != "any":
                sub_clauses.append("mu.purpose = ?")
                sub_params.append(normalize_purpose(purpose_filter))
            if usage_st_filter:
                if usage_st_filter == "active":
                    sub_clauses.append("mu.status IN ('reserved', 'registered', 'unknown')")
                else:
                    sub_clauses.append("mu.status = ?")
                    sub_params.append(normalize_usage_status(usage_st_filter))
            clauses.append(f"EXISTS (SELECT 1 FROM mail_site_usages mu WHERE {' AND '.join(sub_clauses)})")
            params.extend(sub_params)

        if unused_sk_filter:
            norm_unused = normalize_site_key(unused_sk_filter)
            sub_clauses = ["xu.email = a.email", "xu.site_key = ?", "xu.status IN ('reserved', 'registered', 'unknown')"]
            sub_params = [norm_unused]
            if purpose_filter != "any":
                sub_clauses.append("xu.purpose = ?")
                sub_params.append(normalize_purpose(purpose_filter or "register"))
            clauses.append(f"NOT EXISTS (SELECT 1 FROM mail_site_usages xu WHERE {' AND '.join(sub_clauses)})")
            params.extend(sub_params)

        self.store._ensure_system_mail_tags_seeded()
        with self.store._lock, self.store._connect() as conn:
            resolved_inc = self.store.resolve_mail_tag_ids(tag_ids, conn=conn) if tag_ids else []
            resolved_exc = self.store.resolve_mail_tag_ids(exclude_tag_ids, conn=conn) if exclude_tag_ids else []
            for tid in resolved_inc:
                clauses.append(
                    "EXISTS (SELECT 1 FROM mail_account_tags mat WHERE mat.email = a.email AND mat.tag_id = ?)"
                )
                params.append(tid)
            for tid in resolved_exc:
                clauses.append(
                    "NOT EXISTS (SELECT 1 FROM mail_account_tags xat WHERE xat.email = a.email AND xat.tag_id = ?)"
                )
                params.append(tid)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            counts = self.count_by_kind(conn=conn)
            # Reuse `counts` when unfiltered or source-only so we skip a redundant 30k-row COUNT(*).
            if not clauses:
                total = counts["total"]
            elif len(clauses) == 1 and not params and src_filter in ("hotmail", "microsoft", "icloud", "domain", "cf_temp_email", "cloudflare"):
                if src_filter == "icloud":
                    total = counts["icloud"]
                elif src_filter in ("domain", "cf_temp_email", "cloudflare"):
                    total = counts["domain"]
                else:
                    total = counts["microsoft"]
            else:
                total = int(conn.execute(f"SELECT COUNT(*) FROM mail_accounts a {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT a.* FROM mail_accounts a {where_sql} ORDER BY a.synced_at DESC, a.email ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            accounts = [dict(r) for r in rows]
            page_emails = [a["email"] for a in accounts]
            tags_map = self.store.get_mail_tags_map(page_emails, conn=conn)
            usage_map = self.store.get_mail_usage_summary_map(page_emails, conn=conn)
            mail_tags = self.store.list_mail_tags(conn=conn)

        for acc in accounts:
            em = acc["email"]
            acc["tags"] = tags_map.get(em, [])
            acc["usage_summary"] = usage_map.get(
                em,
                {"total": 0, "reserved": 0, "registered": 0, "unknown": 0, "failed": 0, "active": 0, "recent_sites": []},
            )
        domain_providers = self.store.list_cf_temp_email_providers()
        admin_provider_ids = {
            p["id"]
            for p in domain_providers
            if p.get("has_admin_password") or p.get("disable_admin_password_check")
        }
        domain_emails = [a["email"] for a in accounts if (a.get("source") or "").lower() == "domain"]
        if domain_emails:
            meta_map = self.store.get_mailbox_meta_map(domain_emails)
            for acc in accounts:
                m = meta_map.get(acc["email"])
                if not m:
                    continue
                pid = str(m.get("provider_id") or "")
                rid = m.get("remote_address_id")
                acc["provider_id"] = pid
                acc["can_delete_remote"] = bool(
                    m.get("kind") == "cf_temp_email"
                    and pid in admin_provider_ids
                    and isinstance(rid, int)
                    and not isinstance(rid, bool)
                    and rid > 0
                )

        return {
            "total": total,
            "counts": counts,
            "icloud_masters": self.store.list_icloud_masters(),
            "domain_providers": domain_providers,
            "mail_tags": mail_tags,
            "accounts": accounts,
        }

    # --- Optional iCloud Prime Integration (List Accounts, Sync Hide-My-Email Aliases, Create Alias) ---
    @staticmethod
    def _parse_json_dict(resp: httpx.Response, *, context: str) -> dict[str, Any]:
        if not resp.content:
            return {}
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"{context}返回非 JSON 响应 (HTTP {resp.status_code})，请确认服务地址指向 iCloud Prime 实例") from None
        if not isinstance(data, dict):
            raise RuntimeError(f"{context}返回格式无效 (HTTP {resp.status_code})")
        return data

    def _icloud_prime_headers(self, *, base_url: str = "", target_url: str = "") -> dict[str, str]:
        settings = self.store.get_settings()
        if settings.get("icloud_prime_token_unreadable"):
            raise RuntimeError("已保存的 iCloud Prime 访问令牌无法解密，请在「配置服务」中重新填写或清除")
        raw_base = base_url or self._raw_icloud_prime_url
        tok = self.store.get_icloud_prime_token(service_url=raw_base)
        if tok:
            try:
                tok = validate_icloud_prime_token(tok)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
        eff_url = target_url or self._docker_host_url(raw_base)
        parsed = urllib.parse.urlsplit(eff_url)
        host_hdr = parsed.netloc or "127.0.0.1:8081"
        headers: dict[str, str] = {
            "Host": host_hdr,
            "Origin": f"{parsed.scheme or 'http'}://{host_hdr}",
        }
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def _icloud_prime_local_pickup_stats(self) -> dict[str, dict[str, int]]:
        """Count synced iCloud Prime aliases & fixed pickup URLs per prime_account_id in local storage."""
        stats: dict[str, dict[str, int]] = {}
        try:
            with self.store._lock:
                with self.store._connect() as conn:
                    acc_rows = conn.execute(
                        "SELECT email, master_email FROM mail_accounts WHERE kind = 'icloud_prime'"
                    ).fetchall()
                emails_by_acc: dict[str, list[str]] = {}
                email_to_acc: dict[str, str] = {}
                for row in acc_rows:
                    addr = str(row["email"] or "").strip().lower()
                    acc_id = str(row["master_email"] or "").strip()
                    if not addr or not acc_id:
                        continue
                    emails_by_acc.setdefault(acc_id, []).append(addr)
                    email_to_acc[addr] = acc_id
                if not email_to_acc:
                    return stats
                for acc_id, addrs in emails_by_acc.items():
                    stats[acc_id] = {"synced": len(addrs), "pickup": 0}
                with self.store._connect_mail_vault() as vconn:
                    vrows = vconn.execute(
                        "SELECT email, cred_json FROM mail_credentials WHERE kind = 'icloud_prime'"
                    ).fetchall()
                for vrow in vrows:
                    addr = str(vrow["email"] or "").strip().lower()
                    if addr not in email_to_acc:
                        continue
                    try:
                        cred = json.loads(vrow["cred_json"]) if vrow["cred_json"] else {}
                    except Exception:
                        continue
                    if not isinstance(cred, dict):
                        continue
                    acc_id = str(cred.get("prime_account_id") or email_to_acc.get(addr) or "").strip()
                    if not acc_id:
                        continue
                    bucket = stats.setdefault(acc_id, {"synced": 0, "pickup": 0})
                    p_url = str(cred.get("pickup_url") or "").strip()
                    if p_url.lower().startswith(("http://", "https://")):
                        bucket["pickup"] += 1
        except Exception:
            pass
        return stats

    async def list_icloud_prime_accounts(self) -> list[dict[str, Any]]:
        raw_base = self._raw_icloud_prime_url
        eff_url = self._docker_host_url(raw_base)
        headers = self._icloud_prime_headers(base_url=raw_base, target_url=eff_url)
        async with self._acquire_http_client(timeout=12.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.get(f"{eff_url}/api/accounts", headers=headers)
        payload = self._parse_json_dict(resp, context="连接 iCloud Prime 失败：")
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"连接 iCloud Prime 失败 (HTTP {resp.status_code})")
        local_stats = await asyncio.to_thread(self._icloud_prime_local_pickup_stats)
        out = []
        rows = payload.get("data")
        if not isinstance(rows, list):
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            acc_id = str(row.get("id") or "").strip()
            has_cookies = bool(row.get("has_cookies"))
            has_app_password = bool(row.get("has_app_password"))
            acc_stats = local_stats.get(acc_id) or {}
            synced_aliases = int(acc_stats.get("synced") or 0)
            local_pickup_aliases = int(acc_stats.get("pickup") or 0)
            raw_remote_cnt = row.get("pickup_alias_count")
            remote_pickup_aliases = (
                raw_remote_cnt
                if isinstance(raw_remote_cnt, int) and not isinstance(raw_remote_cnt, bool) and raw_remote_cnt > 0
                else (int(raw_remote_cnt) if isinstance(raw_remote_cnt, str) and raw_remote_cnt.isdigit() else 0)
            )
            pickup_aliases = max(local_pickup_aliases, remote_pickup_aliases)
            has_pickup_url = bool(pickup_aliases > 0 or row.get("has_pickup_url"))
            can_pickup = bool(has_cookies or has_app_password or has_pickup_url)
            pickup_only = bool((not has_cookies) and (has_pickup_url or has_app_password))
            out.append(
                {
                    "id": acc_id,
                    "name": row.get("name", ""),
                    "email": row.get("icloud_email") or row.get("real_email") or "",
                    "has_cookies": has_cookies,
                    "has_app_password": has_app_password,
                    "synced_alias_count": synced_aliases,
                    "pickup_alias_count": pickup_aliases,
                    "has_pickup_url": has_pickup_url,
                    "can_pickup": can_pickup,
                    "can_manage_aliases": has_cookies,
                    "pickup_only": pickup_only,
                }
            )
        return out

    async def sync_icloud_prime_aliases(self, account_id: str) -> dict[str, Any]:
        acc_id = account_id.strip()
        if not acc_id:
            raise ValueError("缺少 iCloud Prime account_id")
        raw_base = self._raw_icloud_prime_url
        eff_url = self._docker_host_url(raw_base)
        headers = self._icloud_prime_headers(base_url=raw_base, target_url=eff_url)
        async with self._acquire_http_client(timeout=20.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.get(
                f"{eff_url}/api/aliases",
                params={"account_id": acc_id, "refresh": "1"},
                headers=headers,
            )
        payload = self._parse_json_dict(resp, context="拉取 iCloud 别名失败：")
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"拉取 iCloud 别名失败 (HTTP {resp.status_code})")

        data_obj = payload.get("data")
        aliases = (data_obj.get("aliases") if isinstance(data_obj, dict) else None) or []
        now = time.time()
        synced = 0
        with self.store._lock:
            cred_items: list[tuple[str, dict[str, Any]]] = []
            db_rows = []
            for row in aliases:
                if not isinstance(row, dict) or not row.get("active", True):
                    continue
                addr = str(row.get("email") or "").strip().lower()
                if not addr or "@" not in addr:
                    continue
                p_url = str(row.get("pickup_url") or "").strip()
                if p_url.startswith("//"):
                    p_url = ""
                elif p_url.startswith("/"):
                    p_url = f"{raw_base}{p_url}"
                cred_items.append(
                    (
                        addr,
                        {
                            "kind": "icloud_prime",
                            "prime_account_id": acc_id,
                            "pickup_url": p_url,
                        },
                    )
                )
                lbl = str(row.get("label") or "iCloud 隐藏邮箱")[:60]
                db_rows.append((addr, "icloud", "icloud_prime", acc_id, lbl, 1, now))
                synced += 1
            self.store.upsert_mailbox_credentials(cred_items)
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

    async def create_icloud_alias(self, account_id: str, label: str = "jinghong") -> dict[str, Any]:
        acc_id = account_id.strip()
        if not acc_id:
            raise ValueError("请选择 iCloud Prime 账号")
        raw_base = self._raw_icloud_prime_url
        eff_url = self._docker_host_url(raw_base)
        headers = {**self._icloud_prime_headers(base_url=raw_base, target_url=eff_url), "Content-Type": "application/json"}
        async with self._acquire_http_client(timeout=25.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(
                f"{eff_url}/api/create",
                headers=headers,
                json={"account_id": acc_id, "label": label},
            )
        payload = self._parse_json_dict(resp, context="创建 iCloud 隐藏邮箱失败：")
        if resp.status_code != 200 or not payload.get("success"):
            raise RuntimeError(payload.get("message") or f"创建 iCloud 隐藏邮箱失败 (HTTP {resp.status_code})")

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        addr = str(data.get("email") or "").strip().lower()
        p_url = str(data.get("pickup_url") or "").strip()
        if p_url.startswith("//"):
            p_url = ""
        elif p_url.startswith("/"):
            p_url = f"{raw_base}{p_url}"

        if addr:
            with self.store._lock:
                self.store.upsert_mailbox_credentials(
                    [
                        (
                            addr,
                            {
                                "kind": "icloud_prime",
                                "prime_account_id": acc_id,
                                "pickup_url": p_url,
                            },
                        )
                    ]
                )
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

    # --- Engine 3: Cloudflare Temp Email (dreamhunter2333/cloudflare_temp_email) ---
    @staticmethod
    def _parse_cf_raw_rows(
        raw_rows: list[dict[str, Any]],
        *,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or row.get("message_id") or uuid.uuid4().hex[:8]).strip()
            if mid in seen_ids:
                continue
            seen_ids.add(mid)

            raw_text = str(row.get("raw") or "")
            if len(raw_text) > MAX_RAW_EMAIL_CHARS:
                raw_text = raw_text[:MAX_RAW_EMAIL_CHARS]

            subj = ""
            from_display = ""
            recv_ts = 0.0
            recv_iso = ""
            raw_content = ""
            extra_artifact_text = ""
            preview = ""

            if raw_text:
                parsed_msg = py_email.message_from_bytes(raw_text.encode("utf-8", errors="replace"))
                subj = _decode_mime_header(parsed_msg.get("Subject"))
                from_raw = _decode_mime_header(parsed_msg.get("From"))
                _, parsed_from = py_email.utils.parseaddr(from_raw)
                from_display = parsed_from or from_raw

                date_hdr = parsed_msg.get("Date") or ""
                if date_hdr:
                    try:
                        dt = py_email.utils.parsedate_to_datetime(date_hdr)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        dt_utc = dt.astimezone(timezone.utc)
                        recv_ts = dt_utc.timestamp()
                        recv_iso = dt_utc.isoformat().replace("+00:00", "Z")
                    except Exception:
                        recv_ts = 0.0
                html_body, text_body, preview = _extract_mime_parts(parsed_msg)
                raw_content = html_body or text_body
                extra_artifact_text = text_body if (html_body and text_body) else ""
                if not raw_content and not preview:
                    raw_content = raw_text[:4000]
                    preview = raw_text[:400]

            if not from_display:
                raw_src = str(row.get("source") or "").strip()
                _, parsed_src = py_email.utils.parseaddr(raw_src)
                from_display = parsed_src or raw_src

            if recv_ts <= 0:
                fb_ts, fb_iso = parse_cf_timestamp(row.get("created_at"))
                if fb_ts > 0:
                    recv_ts = fb_ts
                    recv_iso = fb_iso
                elif not recv_iso and fb_iso:
                    recv_iso = fb_iso

            out.append(
                _build_normalized_message(
                    msg_id=mid,
                    folder="inbox",
                    subject=subj,
                    from_addr=from_display,
                    received_at=recv_iso,
                    received_epoch=recv_ts,
                    raw_content=raw_content,
                    preview=preview,
                    include_sanitized_body=include_sanitized_body,
                    extra_artifact_text=extra_artifact_text,
                )
            )
        return out

    def _select_auto_create_cf_provider(self, domain: str = "") -> dict[str, Any] | None:
        want_domain = normalize_domain_name(domain) if domain else ""
        providers = self.store.list_cf_temp_email_providers(include_secrets=True)
        for p in providers:
            if not p.get("enabled") or not p.get("auto_create_on_lease"):
                continue
            if not (p.get("admin_password") or p.get("disable_admin_password_check")):
                continue
            if want_domain:
                p_domains = list(p.get("domains") or [])
                if p.get("default_domain") and p["default_domain"] not in p_domains:
                    p_domains.append(p["default_domain"])
                if want_domain not in p_domains:
                    continue
            return p
        return None

    def _find_catchall_cf_provider(self, email_addr: str) -> dict[str, Any] | None:
        if "@" not in email_addr:
            return None
        dom = email_addr.rsplit("@", 1)[1].strip().lower()
        if not dom:
            return None
        for p in self.store.list_cf_temp_email_providers(include_secrets=True):
            if not p.get("enabled"):
                continue
            if not (p.get("admin_password") or p.get("disable_admin_password_check")):
                continue
            p_domains = set(p.get("domains") or [])
            if p.get("default_domain"):
                p_domains.add(p["default_domain"])
            if dom in p_domains:
                return p
            rand_domains = p.get("random_subdomain_domains") or []
            if any(dom.endswith(f".{rd}") for rd in rand_domains):
                return p
        return None

    async def test_cf_email_provider(
        self,
        *,
        base_url: str,
        provider_id: str = "",
        admin_password: str = "",
        clear_admin_password: bool = False,
        site_password: str = "",
        clear_site_password: bool = False,
    ) -> dict[str, Any]:
        norm_base = normalize_cf_email_base_url(base_url)
        existing = (
            self.store.get_cf_temp_email_provider(provider_id, include_secrets=True)
            if (provider_id or "").strip()
            else None
        )
        same_url = bool(existing and existing.get("base_url") == norm_base)

        if clear_admin_password:
            eff_admin = ""
        elif (admin_password or "").strip():
            eff_admin = admin_password.strip()
        elif same_url and existing:
            if existing.get("admin_password_state") == "undecryptable":
                raise CfTempEmailError("已保存的管理员密码无法解密，请重新填写后再测试", code="ADMIN_AUTH_INVALID")
            eff_admin = str(existing.get("admin_password") or "")
        else:
            eff_admin = ""

        if clear_site_password:
            eff_site = ""
        elif (site_password or "").strip():
            eff_site = site_password.strip()
        elif same_url and existing:
            if existing.get("site_password_state") == "undecryptable":
                raise CfTempEmailError("已保存的站点访问密码无法解密，请重新填写后再测试", code="SITE_AUTH_INVALID")
            eff_site = str(existing.get("site_password") or "")
        else:
            eff_site = ""

        try:
            probe = await self.cf_client.test_connection(
                norm_base,
                admin_password=eff_admin,
                site_password=eff_site,
            )
        except Exception as exc:
            if same_url and existing:
                self.store.update_cf_temp_email_provider_probe(existing["id"], last_error=str(exc))
            raise

        if same_url and existing:
            default_dom = existing.get("default_domain") or (probe["default_domains"][0] if probe["default_domains"] else "")
            self.store.update_cf_temp_email_provider_probe(
                existing["id"],
                domains=probe["domains"],
                random_subdomain_domains=probe["random_subdomain_domains"],
                default_domain=default_dom,
                server_version=probe["version"],
                disable_admin_password_check=probe["disable_admin_password_check"],
                last_error="",
            )
        return probe

    async def create_cf_email_address(
        self,
        provider_id: str,
        *,
        name: str = "",
        domain: str = "",
        label: str = "",
        enable_prefix: bool | None = None,
        enable_random_subdomain: bool | None = None,
        initial_status: str = "ready",
    ) -> dict[str, Any]:
        provider = self.store.get_cf_temp_email_provider(provider_id, include_secrets=True)
        if not provider:
            raise ValueError("未找到指定的域名邮箱服务配置")
        if provider.get("admin_password_state") == "undecryptable":
            raise RuntimeError("该域名邮箱服务的管理员密码无法解密，请重新保存后再试")
        if not provider.get("admin_password") and not provider.get("disable_admin_password_check"):
            raise RuntimeError("该域名邮箱服务未配置管理员密码（x-admin-auth），无法自动新建地址")

        target_domain = normalize_domain_name(domain) if domain else (provider.get("default_domain") or "")
        if not target_domain and provider.get("domains"):
            target_domain = provider["domains"][0]
        use_prefix = provider.get("enable_prefix", True) if enable_prefix is None else bool(enable_prefix)
        rand_allowed = set(provider.get("random_subdomain_domains") or [])
        if enable_random_subdomain is None:
            # Only enable random subdomain automatically when the server explicitly advertises support for this domain.
            use_rand_sub = bool(provider.get("enable_random_subdomain", False)) and (
                not provider.get("domains") or target_domain in rand_allowed
            )
        else:
            use_rand_sub = bool(enable_random_subdomain)

        created = await self.cf_client.create_address(
            provider["base_url"],
            admin_password=str(provider.get("admin_password") or ""),
            site_password=str(provider.get("site_password") or ""),
            name=name,
            domain=target_domain,
            enable_prefix=use_prefix,
            enable_random_subdomain=use_rand_sub,
            name_prefix=str(provider.get("name_prefix") or ""),
            name_length=int(provider.get("name_length") or 10),
        )
        addr = created["address"]
        addr_domain = addr.rsplit("@", 1)[1] if "@" in addr else target_domain
        final_label = (label or "").strip()[:60] or (f"域名邮箱 · {addr_domain}" if addr_domain else "域名邮箱")
        cred_payload: dict[str, Any] = {
            "kind": "cf_temp_email",
            "provider_id": provider["id"],
            "base_url": provider["base_url"],
            "remote_address_id": created.get("address_id"),
            "jwt_enc": self.store.encrypt_secret(created["jwt"]) if created.get("jwt") else "",
        }
        now = time.time()
        init_st = "pending_lease" if initial_status == "pending_lease" else "ready"
        with self.store._lock:
            self.store.upsert_mailbox_credentials([(addr, cred_payload)])
            with self.store._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO mail_accounts (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
                    VALUES (?, 'domain', 'cf_temp_email', ?, ?, ?, '', 1, ?)
                    ON CONFLICT(email) DO UPDATE SET
                        source='domain',
                        kind='cf_temp_email',
                        master_email=excluded.master_email,
                        label=CASE WHEN excluded.label != '' THEN excluded.label ELSE mail_accounts.label END,
                        status=excluded.status,
                        last_error='',
                        has_token=1,
                        synced_at=excluded.synced_at
                    """,
                    (addr, provider["host"], final_label, init_st, now),
                )
        self.store.log_audit(
            "mailbox",
            "create_cf_address",
            {"email": addr, "provider_id": provider["id"], "domain": addr_domain},
        )
        return {
            "email": addr,
            "address_id": created.get("address_id"),
            "provider_id": provider["id"],
            "domain": addr_domain,
            "label": final_label,
        }

    async def sync_cf_email_addresses(self, provider_id: str, *, max_count: int = 200) -> dict[str, Any]:
        provider = self.store.get_cf_temp_email_provider(provider_id, include_secrets=True)
        if not provider:
            raise ValueError("未找到指定的域名邮箱服务配置")
        if provider.get("admin_password_state") == "undecryptable":
            raise RuntimeError("该域名邮箱服务的管理员密码无法解密，请重新保存后再试")
        if not provider.get("admin_password") and not provider.get("disable_admin_password_check"):
            raise RuntimeError("该域名邮箱服务未配置管理员密码（x-admin-auth），无法同步地址列表")

        cap = max(1, min(int(max_count or 200), 500))
        offset = 0
        remote_total = 0
        collected: list[tuple[str, int | None]] = []
        seen_addrs: set[str] = set()
        pages = 0
        max_pages = max(20, (cap // 25) + 5)

        while len(collected) < cap and pages < max_pages:
            pages += 1
            page_size = min(100, cap - len(collected))
            res = await self.cf_client.list_addresses(
                provider["base_url"],
                admin_password=str(provider.get("admin_password") or ""),
                site_password=str(provider.get("site_password") or ""),
                limit=page_size,
                offset=offset,
            )
            if offset == 0:
                remote_total = int(res.get("count") or 0)
            rows = res.get("results") or []
            if not rows:
                break
            page_added = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                addr = str(row.get("name") or "").strip().lower()
                if not addr or "@" not in addr or len(addr) > 254 or addr in seen_addrs:
                    continue
                seen_addrs.add(addr)
                raw_id = row.get("id")
                rid = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
                collected.append((addr, rid))
                page_added += 1
            offset += len(rows)
            if page_added == 0 or len(rows) < page_size:
                break
            if remote_total and offset >= remote_total:
                break

        now = time.time()
        synced = 0
        if collected:
            emails = [a for a, _ in collected]
            existing_creds: dict[str, dict[str, Any]] = {}
            with self.store._lock, self.store._connect_mail_vault() as vconn:
                placeholders = ",".join("?" for _ in emails)
                for vr in vconn.execute(
                    f"SELECT email, cred_json FROM mail_credentials WHERE email IN ({placeholders})",
                    emails,
                ).fetchall():
                    try:
                        parsed = json.loads(vr["cred_json"])
                        if isinstance(parsed, dict):
                            existing_creds[str(vr["email"])] = parsed
                    except Exception:
                        continue

            cred_items: list[tuple[str, dict[str, Any]]] = []
            db_rows: list[tuple[str, str, str, str, str, int, float]] = []
            for addr, rid in collected:
                prev = existing_creds.get(addr, {})
                addr_domain = addr.rsplit("@", 1)[1] if "@" in addr else ""
                cred_items.append(
                    (
                        addr,
                        {
                            "kind": "cf_temp_email",
                            "provider_id": provider["id"],
                            "base_url": provider["base_url"],
                            "remote_address_id": rid if rid is not None else prev.get("remote_address_id"),
                            "jwt_enc": str(prev.get("jwt_enc") or ""),
                        },
                    )
                )
                lbl = f"域名邮箱 · {addr_domain}" if addr_domain else "域名邮箱"
                db_rows.append((addr, "domain", "cf_temp_email", provider["host"], lbl, 1, now))
                synced += 1

            with self.store._lock:
                self.store.upsert_mailbox_credentials(cred_items)
                with self.store._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (email, source, kind, master_email, label, status, last_error, has_token, synced_at)
                        VALUES (?, ?, ?, ?, ?, 'ready', '', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source='domain',
                            kind='cf_temp_email',
                            master_email=excluded.master_email,
                            label=CASE WHEN mail_accounts.label != '' THEN mail_accounts.label ELSE excluded.label END,
                            status='ready',
                            last_error='',
                            has_token=1,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )

        self.store.log_audit(
            "mailbox",
            "sync_cf_addresses",
            {"provider_id": provider["id"], "synced": synced, "remote_total": remote_total},
        )
        return {"provider_id": provider["id"], "synced": synced, "remote_total": remote_total}

    async def delete_mailbox(self, email: str, *, delete_remote: bool = False) -> dict[str, Any]:
        addr = email.strip().lower()
        remote_deleted = False
        if delete_remote:
            _, cred = self.store.get_mailbox_credential(addr)
            if cred.get("kind") == "cf_temp_email":
                rid = cred.get("remote_address_id")
                pid = str(cred.get("provider_id") or "")
                provider = self.store.get_cf_temp_email_provider(pid, include_secrets=True) if pid else None
                if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
                    raise CfTempEmailError("该地址缺少远端地址 ID，无法同步删除远端记录", code="INVALID_ADDRESS_ID")
                if not provider:
                    raise CfTempEmailError(
                        "所属域名邮箱服务已移除，无法删除远端地址（请取消勾选远端删除以仅删本地）",
                        code="ADMIN_AUTH_REQUIRED",
                    )
                if provider.get("admin_password_state") == "undecryptable":
                    raise CfTempEmailError(
                        "所属域名邮箱服务的管理员密码无法解密，无法删除远端地址",
                        code="ADMIN_AUTH_INVALID",
                    )
                if not (provider.get("admin_password") or provider.get("disable_admin_password_check")):
                    raise CfTempEmailError(
                        "所属域名邮箱服务未配置管理员密码，无法删除远端地址",
                        code="ADMIN_AUTH_REQUIRED",
                    )
                remote_deleted = await self.cf_client.delete_address_admin(
                    provider["base_url"],
                    address_id=rid,
                    admin_password=str(provider.get("admin_password") or ""),
                    site_password=str(provider.get("site_password") or ""),
                )
        report = self.store.delete_mailbox_with_report(addr)
        self._last_mailbox_status.pop(addr, None)
        deleted = bool(report["deleted"])
        if deleted or remote_deleted:
            self.store.log_audit(
                "mailbox",
                "delete",
                {
                    "email": addr,
                    "deleted": deleted,
                    "remote_deleted": remote_deleted,
                    "preserved_usage_count": report["preserved_usage_count"],
                },
            )
        out_del: dict[str, Any] = {
            "deleted": deleted,
            "remote_deleted": remote_deleted,
        }
        if report["preserved_usage_count"] > 0:
            out_del["preserved_usage_count"] = report["preserved_usage_count"]
            out_del["active_usage_count"] = report["active_usage_count"]
        return out_del

    async def _cleanup_race_created_address(self, email: str, provider_id: str, remote_address_id: Any) -> bool:
        """Delete an auto-created race-loser address ONLY after proving it has no active owner.

        Two-phase: verify ownership and mark `cleanup_pending` BEFORE calling remote delete,
        and remove local metadata/credentials ONLY AFTER remote cleanup succeeds so failed
        remote deletions retain local state and `remote_address_id` for manual recovery.
        """
        addr = email.strip().lower()
        clean_pid = str(provider_id or "").strip()
        remote_cleaned = False
        try:
            staged = self.store.stage_unowned_mailbox_for_cleanup(
                addr,
                expected_provider_id=clean_pid,
                expected_remote_address_id=remote_address_id,
            )
            if not staged.get("staged"):
                self.store.log_audit(
                    "mailbox",
                    "cleanup_skipped",
                    {
                        "email": addr,
                        "reason": str(staged.get("reason") or "ownership_unverified"),
                        "provider_id": clean_pid,
                    },
                )
                return False

            verified_rid = staged.get("remote_address_id")
            if isinstance(verified_rid, int) and not isinstance(verified_rid, bool) and verified_rid > 0:
                provider = self.store.get_cf_temp_email_provider(provider_id, include_secrets=True)
                if provider and (provider.get("admin_password") or provider.get("disable_admin_password_check")):
                    remote_cleaned = await self.cf_client.delete_address_admin(
                        provider["base_url"],
                        address_id=verified_rid,
                        admin_password=str(provider.get("admin_password") or ""),
                        site_password=str(provider.get("site_password") or ""),
                    )

            claim = self.store.claim_and_delete_unowned_mailbox(
                addr,
                expected_provider_id=clean_pid,
                expected_remote_address_id=verified_rid,
            )
            if not claim.get("deleted"):
                self.store.log_audit(
                    "mailbox",
                    "cleanup_skipped",
                    {
                        "email": addr,
                        "reason": str(claim.get("reason") or "ownership_unverified"),
                        "provider_id": clean_pid,
                    },
                )
                return False
            self.store.log_audit(
                "mailbox",
                "cleanup",
                {"email": addr, "reason": "lease_race", "remote_deleted": remote_cleaned},
            )
            return True
        except Exception as exc:
            self.store.mark_mailbox_cleanup_failed(addr, str(exc))
            self.store.log_audit(
                "mailbox",
                "cleanup_failed",
                {"email": addr, "reason": "lease_race", "error": str(exc)[:200]},
            )
            return False

    # --- Atomic Mailbox Leasing ---
    async def lease_address(
        self,
        *,
        target_scope: str = "general",
        strategy: str = "cursor",
        specific_email: str = "",
        provider: str = "any",
        domain: str = "",
        site_key: str = "",
        purpose: str = "register",
        include_tag_ids: list[str] | None = None,
        exclude_tag_ids: list[str] | None = None,
        run_id: str = "",
        browser_id: str = "",
        reuse_existing: bool = True,
    ) -> dict[str, Any]:
        """Atomically allocate 1 unused email address with optional structured `(site_key, purpose)` deduplication."""
        scope = (target_scope or "general").strip().lower()
        prov = (provider or "any").strip().lower()
        raw_domain = (domain or "").strip().lstrip("@")
        req_domain = normalize_domain_name(raw_domain) if raw_domain else ""
        if raw_domain and not req_domain:
            raise ValueError(f"指定的邮箱域名格式无效: {domain}")
        eff_site_key = normalize_site_key(site_key) if str(site_key or "").strip() else try_parse_legacy_scope_to_site_key(scope)
        eff_purpose = normalize_purpose(purpose)
        spec = specific_email.strip().lower()

        # First: ALWAYS try same-run resume and idle local pool allocation atomically inside SQLite
        # (never holds a DB lock during external calls). External auto-creation runs only when exhausted.
        res = self.store.acquire_mail_lease_atomic(
            target_scope=scope,
            site_key=eff_site_key,
            purpose=eff_purpose,
            strategy=strategy,
            specific_email=spec,
            provider=prov,
            domain=req_domain,
            include_tag_ids=include_tag_ids,
            exclude_tag_ids=exclude_tag_ids,
            run_id=run_id,
            browser_id=browser_id,
            reuse_existing=reuse_existing,
        )
        if not res.get("exhausted"):
            res.pop("exhausted", None)
            if res.get("first_allocated"):
                self.store.log_audit(
                    "mailbox",
                    "lease",
                    {
                        "lease_id": res["lease_id"],
                        "usage_id": res.get("usage_id", ""),
                        "email": res["email"],
                        "scope": scope,
                        "site_key": res.get("site_key", ""),
                        "purpose": res.get("purpose", ""),
                        "auto_created": False,
                    },
                )
            return res

        # External auto-creation runs OUTSIDE any DB transaction; uniqueness is enforced in the subsequent
        # short `BEGIN IMMEDIATE` transaction, with best-effort cleanup if a concurrent race wins.
        # Never auto-create an untagged address when caller explicitly required `include_tag_ids`.
        if prov in ("any", "domain", "cf_temp_email", "cloudflare") and not spec and not include_tag_ids:
            cf_provider = self._select_auto_create_cf_provider(domain=req_domain)
            if cf_provider is not None:
                created = await self.create_cf_email_address(
                    cf_provider["id"],
                    domain=req_domain,
                    label=f"自动租用 · {(eff_site_key or scope)[:24]}",
                    initial_status="pending_lease",
                )
                created_email = created["email"]
                try:
                    res = self.store.acquire_mail_lease_atomic(
                        target_scope=scope,
                        site_key=eff_site_key,
                        purpose=eff_purpose,
                        strategy=strategy,
                        candidate_email=created_email,
                        provider=prov,
                        domain=req_domain,
                        include_tag_ids=include_tag_ids,
                        exclude_tag_ids=exclude_tag_ids,
                        run_id=run_id,
                        browser_id=browser_id,
                        auto_created=True,
                        reuse_existing=False,
                    )
                except MailSiteUsageConflictError:
                    await self._cleanup_race_created_address(
                        created_email, cf_provider["id"], created.get("address_id")
                    )
                    raise
                if not res.get("exhausted"):
                    res.pop("exhausted", None)
                    self.store.log_audit(
                        "mailbox",
                        "lease",
                        {
                            "lease_id": res["lease_id"],
                            "usage_id": res.get("usage_id", ""),
                            "email": res["email"],
                            "scope": scope,
                            "site_key": res.get("site_key", ""),
                            "purpose": res.get("purpose", ""),
                            "auto_created": True,
                        },
                    )
                    return res

        site_hint = f"站点: {eff_site_key}，用途: {eff_purpose}" if eff_site_key else f"作用域: {scope}（未启用站点防重）"
        raise RuntimeError(
            f"邮箱库中暂无可用的未占用邮箱（分类: {prov}，{site_hint}）。请检查标签筛选条件、核实待确认占用记录，或在「邮箱管理」导入账号/配置域名邮箱服务。"
        )

    # --- Engine 1: Native Microsoft Graph OAuth2 Token Exchange & Mail Reading ---
    def _get_ms_lock(self, email_addr: str) -> asyncio.Lock:
        lock = self._ms_token_locks.get(email_addr)
        if lock is None:
            lock = asyncio.Lock()
            self._ms_token_locks[email_addr] = lock
        return lock

    async def _get_microsoft_access_token(
        self,
        email_addr: str,
        client_id: str,
        refresh_token: str,
        *,
        preferred_scope: str = "",
        force_refresh: bool = False,
        stale_access_token: str = "",
    ) -> str:
        addr = email_addr.strip().lower()
        lock = self._get_ms_lock(addr)
        async with lock:
            # Re-read the latest persisted refresh_token / learned scope inside the lock so
            # concurrent callers never submit an already-rotated refresh_token and re-importing
            # an account with a new token immediately invalidates any cached access_token.
            _, latest_cred = self.store.get_mailbox_credential(addr)
            current_rt = str(latest_cred.get("refresh_token") or refresh_token or "").strip()
            stored_scope = str(latest_cred.get("oauth_scope") or latest_cred.get("scope") or "").strip()

            cached = self._ms_token_cache.get(addr)
            now = time.time()
            # If another concurrent folder fetch already refreshed past `stale_access_token`, reuse it!
            already_refreshed = bool(
                force_refresh
                and stale_access_token
                and cached
                and cached.get("access_token") != stale_access_token
            )
            if (
                (not force_refresh or already_refreshed)
                and cached
                and cached["expires_at"] > now + 60
                and cached.get("client_id") == client_id
                and cached.get("source_rt") == current_rt
            ):
                return cached["access_token"]

            candidates: list[str] = []
            for raw_cand in (preferred_scope, stored_scope, *MS_GRAPH_SCOPE_CANDIDATES):
                norm = _normalize_ms_scope_candidate(raw_cand)
                if norm and norm not in candidates:
                    candidates.append(norm)

            last_err_code = ""
            last_err_desc = ""
            saw_scope_error = False
            non_mail_granted_scope = ""

            async with self._acquire_http_client(timeout=20.0, trust_env=True, follow_redirects=False) as client:
                for cand in candidates:
                    form_data: dict[str, str] = {
                        "client_id": client_id,
                        "grant_type": "refresh_token",
                        "refresh_token": current_rt,
                    }
                    if cand != MS_GRAPH_SCOPE_OMIT:
                        form_data["scope"] = cand
                    resp = await client.post(
                        MS_TOKEN_ENDPOINT,
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        data=form_data,
                    )
                    try:
                        payload = resp.json() if resp.content else {}
                        if not isinstance(payload, dict):
                            payload = {}
                    except Exception:
                        payload = {}

                    if resp.status_code == 200 and payload.get("access_token"):
                        new_rt = str(payload.get("refresh_token") or "").strip()
                        if new_rt and new_rt != current_rt:
                            # Persist rotated refresh token immediately before checking granted scope
                            # so a rotated token is never lost even if we try another scope.
                            self.store.update_microsoft_refresh_token(addr, new_rt)
                            current_rt = new_rt

                        granted_scope = str(payload.get("scope") or "").strip()
                        if cand == MS_GRAPH_SCOPE_OMIT and not _ms_granted_scope_supports_graph_mail(granted_scope):
                            non_mail_granted_scope = granted_scope
                            saw_scope_error = True
                            continue

                        self.store.update_microsoft_refresh_token(addr, new_rt, oauth_scope=cand)
                        expires_in = float(payload.get("expires_in") or 3600)
                        access_tok = str(payload["access_token"])
                        self._ms_token_cache[addr] = {
                            "access_token": access_tok,
                            "expires_at": time.time() + expires_in,
                            "scope": cand,
                            "client_id": client_id,
                            "source_rt": current_rt,
                        }
                        return access_tok

                    err_code = str(payload.get("error") or f"http_{resp.status_code}")
                    err_desc = _summarize_ms_oauth_error(str(payload.get("error_description") or ""))
                    last_err_code = err_code
                    last_err_desc = err_desc
                    if err_code == "invalid_scope" or _MS_SCOPE_ERR_RE.search(err_desc):
                        saw_scope_error = True

                    # Stop immediately only on definitive non-scope terminal failures or 5xx outages.
                    if (
                        resp.status_code >= 500
                        or err_code == "invalid_client"
                        or bool(_MS_TERMINAL_AADSTS_RE.search(err_desc))
                    ):
                        break

            detail_suffix = f": {last_err_desc}" if last_err_desc else ""
            if non_mail_granted_scope:
                msg = f"账号授权 scope 不含 Graph 读信权限（实际授权: {non_mail_granted_scope[:120]}）"
                self._update_mailbox_status_if_changed(addr, status="error", last_error=msg)
                raise RuntimeError(f"微软邮箱 {addr} {msg}")
            if saw_scope_error and not _MS_TERMINAL_AADSTS_RE.search(last_err_desc):
                msg = f"OAuth scope 不匹配（已尝试 Mail.Read / Mail.ReadWrite / 默认 scope）{detail_suffix}"
                self._update_mailbox_status_if_changed(addr, status="error", last_error=msg)
                raise RuntimeError(f"微软令牌换取失败 ({last_err_code}): {msg}")
            if last_err_code == "invalid_grant":
                self._update_mailbox_status_if_changed(
                    addr,
                    status="invalid",
                    last_error=last_err_desc or "Refresh Token 已过期或失效",
                )
                raise RuntimeError(f"微软刷新令牌已失效 (invalid_grant){detail_suffix}，请更新账号: {addr}")
            self._update_mailbox_status_if_changed(addr, status="error", last_error=last_err_desc or last_err_code)
            raise RuntimeError(f"微软令牌换取失败 ({last_err_code}){detail_suffix}")

    async def _fetch_microsoft_native(
        self,
        email_addr: str,
        cred: dict[str, Any],
        *,
        folders: tuple[str, ...],
        top: int,
        include_sanitized_body: bool,
        since_epoch: float = 0.0,
    ) -> list[dict[str, Any]]:
        client_id = str(cred.get("client_id") or "").strip()
        refresh_token = str(cred.get("refresh_token") or "").strip()
        if not client_id or not refresh_token:
            raise RuntimeError(f"账号 {email_addr} 缺少 Client ID 或 Refresh Token")
        preferred_scope = str(cred.get("oauth_scope") or cred.get("scope") or "").strip()

        access_tok = await self._get_microsoft_access_token(
            email_addr,
            client_id,
            refresh_token,
            preferred_scope=preferred_scope,
        )

        async def _fetch_one_folder(client: Any, folder: str) -> tuple[str, list[dict[str, Any]]]:
            tok = access_tok
            g_url = build_graph_folder_url(folder=folder, top=top, include_body=True, since_epoch=since_epoch)
            resp = await client.get(
                g_url,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Prefer": 'outlook.body-content-type="html"',
                },
            )
            if resp.status_code == 401:
                _, fresh_cred = self.store.get_mailbox_credential(email_addr)
                tok = await self._get_microsoft_access_token(
                    email_addr,
                    client_id,
                    str(fresh_cred.get("refresh_token") or refresh_token),
                    preferred_scope=str(fresh_cred.get("oauth_scope") or fresh_cred.get("scope") or preferred_scope),
                    force_refresh=True,
                    stale_access_token=tok,
                )
                resp = await client.get(
                    g_url,
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Prefer": 'outlook.body-content-type="html"',
                    },
                )
            if resp.status_code != 200:
                raise RuntimeError(f"Microsoft Graph 读取失败 ({resp.status_code}): {resp.text[:240]}")
            data = resp.json()
            raw_list = data.get("value", []) if isinstance(data, dict) else []
            return folder, raw_list if isinstance(raw_list, list) else []

        async with self._acquire_http_client(timeout=25.0, trust_env=True, follow_redirects=False) as client:
            folder_batches = await asyncio.gather(*(_fetch_one_folder(client, f) for f in folders))

        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for folder, raw_list in folder_batches:
            for msg in raw_list:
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

        self._update_mailbox_status_if_changed(email_addr, status="active", last_error="")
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
        since_epoch: float = 0.0,
        seen_nonmatching_uids: set[tuple[str, str, str]] | None = None,
        folders: tuple[str, ...] = ("inbox", "junkemail"),
        imap_pool: _ImapConnPool | None = None,
        subject_keyword: str = "",
        sender_keyword: str = "",
    ) -> list[dict[str, Any]]:
        target_low = target_email.strip().lower()
        master_low = master_email.strip().lower()
        filter_by_alias = target_low != master_low
        subj_kw_low = (subject_keyword or "").lower()
        sender_kw = (sender_keyword or "").strip()
        has_kw_filter = bool(subj_kw_low or sender_kw)

        def _message_matches_keywords(msg_obj: Any) -> bool:
            if subj_kw_low:
                subj_val = _decode_mime_header(msg_obj.get("Subject"))
                if subj_kw_low not in subj_val.lower():
                    return False
            if sender_kw:
                from_raw = _decode_mime_header(msg_obj.get("From"))
                _, from_addr = py_email.utils.parseaddr(from_raw)
                from_display = from_addr or from_raw
                if not _sender_matches_keyword(from_display, sender_kw):
                    return False
            return True

        if since_epoch > 0:
            since_dt = datetime.fromtimestamp(max(since_epoch - 86400.0, 0.0), tz=timezone.utc)
        else:
            since_dt = datetime.now(timezone.utc) - timedelta(days=14)
        imap_since = f"{since_dt.day:02d}-{_IMAP_MONTHS[since_dt.month - 1]}-{since_dt.year}"

        req_folders = {str(f or "").strip().lower() for f in (folders or ()) if str(f or "").strip()}
        folder_specs: list[tuple[str, str]] = []
        if not req_folders or "inbox" in req_folders:
            folder_specs.append(("INBOX", "inbox"))
        if not req_folders or req_folders.intersection({"junkemail", "junk", "spam"}):
            folder_specs.append(("Junk", "junkemail"))
        if not folder_specs:
            folder_specs = [("INBOX", "inbox"), ("Junk", "junkemail")]

        def _extract_uid_from_meta(meta: bytes, expected_uids: list[bytes]) -> bytes:
            m = _IMAP_UID_RE.search(meta or b"")
            if m:
                return m.group(1)
            if len(expected_uids) == 1:
                return expected_uids[0]
            return b""

        def _iter_imap_fetch_items(parts: list[Any]) -> list[tuple[bytes, bytes]]:
            items: list[tuple[bytes, bytes]] = []
            i = 0
            n = len(parts)
            while i < n:
                part = parts[i]
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    meta_b = bytes(part[0]) if isinstance(part[0], (bytes, bytearray)) else b""
                    payload_b = bytes(part[1])
                    if i + 1 < n and isinstance(parts[i + 1], (bytes, bytearray)):
                        meta_b = meta_b + b" " + bytes(parts[i + 1])
                        i += 1
                    items.append((meta_b, payload_b))
                i += 1
            return items

        def _format_imap_status_err(
            folder: str,
            command: str,
            status: Any,
            data: Any,
            *,
            label: str = "",
        ) -> imaplib.IMAP4.error:
            detail = ""
            if isinstance(data, (list, tuple)) and data:
                first = data[0]
                if isinstance(first, (bytes, bytearray)):
                    detail = first.decode("utf-8", errors="replace").strip()
                elif first is not None:
                    detail = str(first).strip()
            elif isinstance(data, (bytes, bytearray)):
                detail = data.decode("utf-8", errors="replace").strip()
            cmd_desc = f"{command} ({label})" if label else command
            suffix = f": {detail}" if detail else ""
            return imaplib.IMAP4.error(f"IMAP {folder} {cmd_desc} returned {status}{suffix}")

        def _run_on_conn(conn: Any) -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            seen_keys: set[str] = set()
            failed_folder_errors: list[tuple[str, imaplib.IMAP4.error]] = []

            def _uid_search(
                folder: str, label: str, *criteria: Any
            ) -> tuple[bool, list[bytes], imaplib.IMAP4.error | None]:
                try:
                    st, data = conn.uid("SEARCH", None, *criteria)
                except (imaplib.IMAP4.abort, OSError):
                    raise
                except imaplib.IMAP4.error as exc:
                    return False, [], exc
                if st == "OK":
                    uids = data[0].split() if (data and data[0]) else []
                    return True, uids, None
                return False, [], _format_imap_status_err(folder, "SEARCH", st, data, label=label)

            for folder_name, folder_label in folder_specs:
                try:
                    sel_status, sel_data = conn.select(f'"{folder_name}"', readonly=True)
                except (imaplib.IMAP4.abort, OSError):
                    raise
                except imaplib.IMAP4.error as exc:
                    failed_folder_errors.append((folder_name, exc))
                    continue
                if sel_status != "OK":
                    failed_folder_errors.append(
                        (folder_name, _format_imap_status_err(folder_name, "SELECT", sel_status, sel_data))
                    )
                    continue
                if sel_data and sel_data[0] == b"0":
                    continue
                folder_search_err: imaplib.IMAP4.error | None = None
                folder_fetch_err: imaplib.IMAP4.error | None = None
                uidvalidity = ""
                resp_fn = getattr(conn, "response", None)
                if callable(resp_fn):
                    try:
                        _uv_typ, uv_vals = resp_fn("UIDVALIDITY")
                        if uv_vals and uv_vals[0]:
                            raw_uv = uv_vals[0]
                            uidvalidity = (
                                raw_uv.decode("ascii", errors="ignore").strip()
                                if isinstance(raw_uv, (bytes, bytearray))
                                else str(raw_uv).strip()
                            )
                    except Exception:
                        uidvalidity = ""
                to_uids: list[bytes] = []
                hme_uids: list[bytes] = []
                if filter_by_alias and target_low and not any(ch in target_low for ch in ('"', "\\", "\r", "\n")):
                    # Apple IMAP returns NO [UNAVAILABLE] on OR (TO ...) (HEADER X-iCloud-HME ...)
                    # for large INBOXes and enforces a ~6s tarpit after 5 NOs on a pooled connection.
                    # Run indexed TO and independent HEADER X-iCloud-HME searches separately (never OR),
                    # then merge with a bounded recent SINCE scan so older TO/HME hits can never shadow
                    # a newer HME or forwarded (X-Original-To / Delivered-To / Cc / X-Forwarded-To) mail.
                    _t_ok, to_uids, t_err = _uid_search(
                        folder_name,
                        "TO",
                        "SINCE",
                        imap_since,
                        "TO",
                        f'"{target_low}"',
                    )
                    if t_err is not None:
                        folder_search_err = folder_search_err or t_err
                    _h_ok, hme_uids, h_err = _uid_search(
                        folder_name,
                        "HEADER X-iCloud-HME",
                        "SINCE",
                        imap_since,
                        "HEADER",
                        "X-iCloud-HME",
                        f'"{target_low}"',
                    )
                    if h_err is not None:
                        folder_search_err = folder_search_err or h_err

                def _append_full_message(uid_bytes: bytes, raw_bytes: bytes) -> bool:
                    parsed_msg = py_email.message_from_bytes(raw_bytes)
                    uid_str = uid_bytes.decode("ascii", errors="ignore")
                    if filter_by_alias and not _imap_recipient_matches(parsed_msg, target_low):
                        if seen_nonmatching_uids is not None and uid_str:
                            seen_nonmatching_uids.add((folder_name, uidvalidity, uid_str))
                        return False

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
                    if since_epoch > 0 and recv_ts > 0 and recv_ts < (since_epoch - 15):
                        if seen_nonmatching_uids is not None and uid_str:
                            seen_nonmatching_uids.add((folder_name, uidvalidity, uid_str))
                        return False

                    subj = _decode_mime_header(parsed_msg.get("Subject"))
                    if subj_kw_low and subj_kw_low not in subj.lower():
                        return False
                    from_raw = _decode_mime_header(parsed_msg.get("From"))
                    _, from_addr = py_email.utils.parseaddr(from_raw)
                    from_display = from_addr or from_raw
                    if sender_kw and not _sender_matches_keyword(from_display, sender_kw):
                        return False

                    msg_id = str(parsed_msg.get("Message-ID") or f"{folder_name}:{uid_str}").strip()
                    if msg_id in seen_keys:
                        return False
                    seen_keys.add(msg_id)

                    html_body, text_body, preview = _extract_mime_parts(parsed_msg)
                    raw_content = html_body or text_body
                    extra_artifact_text = text_body if (html_body and text_body) else ""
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
                            extra_artifact_text=extra_artifact_text,
                        )
                    )
                    return True

                def _fetch_folder_uids(
                    cand_uids: list[bytes],
                    limit_window: int,
                    *,
                    priority_uids: set[bytes] | None = None,
                ) -> int:
                    recent_all = list(reversed(cand_uids[-limit_window:]))
                    if seen_nonmatching_uids is not None:
                        recent = [
                            u
                            for u in recent_all
                            if (folder_name, uidvalidity, u.decode("ascii", errors="ignore")) not in seen_nonmatching_uids
                        ]
                    else:
                        recent = recent_all
                    if not recent:
                        return 0

                    # Phase 1: batch-fetch headers only in ONE UID FETCH command to filter locally
                    # by recipient alias, timestamp, subject, and sender before downloading bodies
                    # or truncating to [:top].
                    uids_to_download: list[bytes] | None = None
                    header_filtered = False
                    header_fallback_reason = ""
                    if filter_by_alias or since_epoch > 0 or has_kw_filter or len(recent) > top:
                        batch_spec = b",".join(recent)
                        try:
                            h_st, h_parts = conn.uid("FETCH", batch_spec, _IMAP_HEADER_FETCH_SPEC)
                        except (imaplib.IMAP4.abort, OSError):
                            raise
                        except imaplib.IMAP4.error as exc:
                            h_st, h_parts = "ERR", []
                            header_fallback_reason = f"error={exc}"
                        if h_st == "OK" and h_parts:
                            matched_set: set[bytes] = set()
                            parsed_header_uids: set[bytes] = set()
                            for meta_b, hdr_b in _iter_imap_fetch_items(h_parts):
                                uid_b = _extract_uid_from_meta(meta_b, recent)
                                if not uid_b:
                                    continue
                                parsed_header_uids.add(uid_b)
                                uid_str = uid_b.decode("ascii", errors="ignore")
                                hdr_msg = py_email.message_from_bytes(hdr_b)
                                if filter_by_alias and not _imap_recipient_matches(hdr_msg, target_low):
                                    if seen_nonmatching_uids is not None and uid_str:
                                        seen_nonmatching_uids.add((folder_name, uidvalidity, uid_str))
                                    continue
                                if since_epoch > 0:
                                    hdr_ts = _parse_email_timestamp(str(hdr_msg.get("Date") or ""))
                                    if hdr_ts <= 0:
                                        hdr_ts = _parse_imap_internaldate(meta_b)
                                    if hdr_ts > 0 and hdr_ts < (since_epoch - 15):
                                        if seen_nonmatching_uids is not None and uid_str:
                                            seen_nonmatching_uids.add((folder_name, uidvalidity, uid_str))
                                        continue
                                if has_kw_filter and not _message_matches_keywords(hdr_msg):
                                    continue
                                matched_set.add(uid_b)
                            if parsed_header_uids:
                                missing_header_uids = [u for u in recent if u not in parsed_header_uids]
                                if not missing_header_uids:
                                    uids_to_download = [u for u in recent if u in matched_set][:top]
                                    header_filtered = True
                                else:
                                    # Partial HEADER.FIELDS OK: discard UIDs whose headers were parsed
                                    # and rejected, while keeping matched UIDs plus unparsed UIDs in
                                    # newest-first order so Phase 2 verifies missing UIDs locally.
                                    candidates = [
                                        u for u in recent if (u in matched_set or u not in parsed_header_uids)
                                    ]
                                    if not (filter_by_alias or has_kw_filter or since_epoch > 0):
                                        uids_to_download = candidates[:top]
                                    else:
                                        fallback_total_cap = max(top * 6, 80)
                                        uids_to_download = candidates[:fallback_total_cap]
                                        if priority_uids and len(candidates) > fallback_total_cap:
                                            extra_priority = [
                                                u for u in candidates[fallback_total_cap:] if u in priority_uids
                                            ][: max(top * 3, 30)]
                                            uids_to_download = uids_to_download + extra_priority
                                    _log.debug(
                                        "iCloud IMAP %s HEADER.FIELDS returned partial OK (%d/%d parsed); verifying %d candidate(s) in Phase 2",
                                        folder_name,
                                        len(parsed_header_uids),
                                        len(recent),
                                        len(uids_to_download),
                                    )
                            else:
                                header_fallback_reason = "unparseable_headers"
                        elif not header_fallback_reason:
                            header_fallback_reason = f"status={h_st}"

                    needs_local_body_filter = bool(filter_by_alias or has_kw_filter or since_epoch > 0)
                    if uids_to_download is None:
                        if not needs_local_body_filter:
                            uids_to_download = recent[:top]
                        else:
                            # When HEADER.FIELDS is unavailable (NO / BAD / unparseable), progressively
                            # scan newest-first in small chunks up to the full bounded scan window
                            # (matching HEADER.FIELDS coverage, e.g. max(top*6, 80)), plus any server-
                            # matched TO/HME priority UIDs beyond that cap, stopping as soon as `top`
                            # matches are found.
                            fallback_total_cap = max(top * 6, 80)
                            fallback_list = recent[:fallback_total_cap]
                            if priority_uids and len(recent) > fallback_total_cap:
                                extra_priority = [
                                    u for u in recent[fallback_total_cap:] if u in priority_uids
                                ][: max(top * 3, 30)]
                                fallback_list = fallback_list + extra_priority
                            uids_to_download = fallback_list
                            if header_fallback_reason:
                                _log.debug(
                                    "iCloud IMAP %s HEADER.FIELDS unavailable (%s); entering progressive chunked BODY.PEEK[] fallback (%d candidates)",
                                    folder_name,
                                    header_fallback_reason,
                                    len(uids_to_download),
                                )

                    if not uids_to_download:
                        return 0

                    def _fetch_body_chunk(chunk: list[bytes], remaining: int) -> int:
                        nonlocal folder_fetch_err
                        if not chunk:
                            return 0
                        added = 0
                        body_by_uid: dict[bytes, bytes] = {}
                        if len(chunk) > 1:
                            try:
                                b_st, b_parts = conn.uid("FETCH", b",".join(chunk), "(UID BODY.PEEK[])")
                            except (imaplib.IMAP4.abort, OSError):
                                raise
                            except imaplib.IMAP4.error:
                                b_st, b_parts = "ERR", []
                            if b_st == "OK" and b_parts:
                                for meta_b, payload_b in _iter_imap_fetch_items(b_parts):
                                    uid_b = _extract_uid_from_meta(meta_b, chunk)
                                    if uid_b and payload_b:
                                        body_by_uid[uid_b] = payload_b
                        # Process chunk in newest-first order: reuse bodies already returned by
                        # batch FETCH and backfill any UID missing from a partial batch OK response
                        # via single-UID FETCH so no candidate UID is silently skipped.
                        for uid_bytes in chunk:
                            if added >= remaining:
                                break
                            raw_bytes = body_by_uid.get(uid_bytes, b"")
                            if not raw_bytes:
                                try:
                                    f_st, msg_parts = conn.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
                                except (imaplib.IMAP4.abort, OSError):
                                    raise
                                except imaplib.IMAP4.error as exc:
                                    folder_fetch_err = folder_fetch_err or exc
                                    continue
                                if f_st != "OK":
                                    folder_fetch_err = folder_fetch_err or _format_imap_status_err(
                                        folder_name, "FETCH", f_st, msg_parts, label="BODY.PEEK[]"
                                    )
                                    continue
                                if not msg_parts:
                                    continue
                                for part in msg_parts:
                                    if isinstance(part, tuple) and isinstance(part[1], (bytes, bytearray)):
                                        raw_bytes = bytes(part[1])
                                        break
                            if raw_bytes and _append_full_message(uid_bytes, raw_bytes):
                                added += 1
                        return added

                    # Phase 2: fetch BODY.PEEK[] for matched UIDs. If Phase 1 already filtered
                    # headers, fetch all <= top UIDs together; otherwise progressively expand
                    # in small chunks (4-8 UIDs) and stop immediately once `top` matches arrive.
                    matched_cnt = 0
                    if header_filtered or not needs_local_body_filter:
                        matched_cnt += _fetch_body_chunk(uids_to_download, top)
                    else:
                        chunk_size = min(max(top * 2, 4), 8)
                        for start in range(0, len(uids_to_download), chunk_size):
                            if matched_cnt >= top:
                                break
                            chunk = uids_to_download[start : start + chunk_size]
                            matched_cnt += _fetch_body_chunk(chunk, top - matched_cnt)
                    return matched_cnt

                def _uid_sort_key(uid_b: bytes) -> tuple[int, bytes]:
                    try:
                        return (int(uid_b), uid_b)
                    except ValueError:
                        return (0, uid_b)

                folder_matches = 0
                # Always include a bounded recent SINCE scan alongside indexed TO and
                # HEADER X-iCloud-HME searches so a newer forwarded message matched only
                # via X-Original-To / Delivered-To / X-Forwarded-To / Cc can NEVER be
                # shadowed by an older TO or HME hit.
                # Treat both protocol NO and BAD/IMAP4.error uniformly as folder-level
                # search failures so already-obtained TO/HME UIDs are preserved, while
                # connection aborts / socket errors still propagate to pool retry.
                recent_since_ok, recent_since_uids, r_err = _uid_search(
                    folder_name, "SINCE", f"(SINCE {imap_since})"
                )
                if r_err is not None:
                    folder_search_err = folder_search_err or r_err

                folder_broad_ok = recent_since_ok

                if filter_by_alias:
                    to_tail = sorted(set(to_uids), key=_uid_sort_key)[-max(top * 3, 30) :] if to_uids else []
                    hme_tail = sorted(set(hme_uids), key=_uid_sort_key)[-max(top * 6, 80) :] if hme_uids else []
                    recent_tail = (
                        sorted(set(recent_since_uids), key=_uid_sort_key)[-max(top * 6, 80) :]
                        if recent_since_uids
                        else []
                    )
                    merged_uids = sorted(
                        set(to_tail) | set(hme_tail) | set(recent_tail),
                        key=_uid_sort_key,
                    )
                    if merged_uids:
                        folder_matches = _fetch_folder_uids(
                            merged_uids,
                            len(merged_uids),
                            priority_uids=set(to_tail) | set(hme_tail),
                        )
                elif recent_since_uids:
                    sorted_recent = sorted(set(recent_since_uids), key=_uid_sort_key)
                    recent_window = max(top * 6, 80) if (has_kw_filter or since_epoch > 0) else top
                    folder_matches = _fetch_folder_uids(sorted_recent, recent_window)

                if folder_matches == 0 and not recent_since_ok:
                    all_ok, all_uids, all_err = _uid_search(folder_name, "ALL", "ALL")
                    if all_err is not None:
                        folder_search_err = folder_search_err or all_err
                    if all_ok:
                        folder_broad_ok = True
                        if all_uids:
                            broad_uids = sorted(set(all_uids), key=_uid_sort_key)
                            scan_window = (
                                max(top * 6, 80)
                                if (filter_by_alias or has_kw_filter or since_epoch > 0)
                                else top
                            )
                            folder_matches = _fetch_folder_uids(broad_uids, scan_window)

                # Track per-folder search/fetch failure independently so an empty OK in another
                # folder (e.g., Junk) or an unrelated successfully fetched UID can never mask
                # a failed INBOX operation (NO or BAD).
                if folder_matches == 0 and not folder_broad_ok and folder_search_err is not None:
                    failed_folder_errors.append((folder_name, folder_search_err))
                elif folder_fetch_err is not None:
                    failed_folder_errors.append((folder_name, folder_fetch_err))

            if failed_folder_errors:
                if not results:
                    raise failed_folder_errors[0][1]
                _log.warning(
                    "iCloud IMAP partial folder failure while returning %d matched message(s): %s",
                    len(results),
                    "; ".join(f"{fn}: {err}" for fn, err in failed_folder_errors),
                )
            return results

        use_pool = imap_pool is not None and (
            imap_pool._factory is not None or imaplib.IMAP4_SSL is _ORIG_IMAP4_SSL
        )
        if not use_pool:
            conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=20)
            try:
                conn.login(master_low, app_password)
                return _run_on_conn(conn)
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass

        assert imap_pool is not None
        for attempt in range(2):
            conn, reused = imap_pool.acquire(imap_host, imap_port, master_low, app_password, timeout=20)
            try:
                out = _run_on_conn(conn)
            except (imaplib.IMAP4.error, OSError):
                imap_pool.discard(conn)
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                imap_pool.discard(conn)
                raise
            imap_pool.release(imap_host, imap_port, master_low, app_password, conn)
            return out
        return []

    # --- Engine 2B & 2C: iCloud Fixed Pickup URL & iCloud Prime API ---
    async def _fetch_icloud_pickup_or_prime(
        self,
        email_addr: str,
        cred: dict[str, Any],
        *,
        top: int,
        include_sanitized_body: bool,
        since_epoch: float = 0.0,
        folders: tuple[str, ...] = ("inbox", "junkemail"),
    ) -> list[dict[str, Any]]:
        kind = str(cred.get("kind") or "").strip().lower()
        pickup_url = self._docker_host_url(str(cred.get("pickup_url") or ""))
        prime_acc_id = str(cred.get("prime_account_id") or "").strip()

        if since_epoch > 0:
            age_days = int(max(0.0, time.time() - since_epoch) // 86400.0) + 1
            days_window = max(1, min(14, age_days))
        else:
            days_window = 7

        norm_folders = {str(f or "").strip().lower() for f in (folders or ()) if str(f or "").strip()}
        if norm_folders == {"inbox"}:
            prime_folder = "inbox"
        elif norm_folders in ({"junkemail"}, {"junk"}, {"spam"}):
            prime_folder = "junk"
        else:
            prime_folder = "all"

        raw_messages: list[dict[str, Any]] = []
        fetched_via_prime = False

        # For icloud_prime accounts that have both prime_account_id and a public pickup_url,
        # prefer the directly configured icloud_prime /api/inbox first to skip public proxy hops
        # and alias-list verification stalls, with automatic fallback + cooldown to pickup_url.
        prefer_prime_inbox = bool(prime_acc_id) and (not pickup_url or kind == "icloud_prime")
        if prefer_prime_inbox:
            if len(self._prime_inbox_cooldown) > 256:
                now_cd = time.monotonic()
                self._prime_inbox_cooldown = {
                    k: v for k, v in self._prime_inbox_cooldown.items() if v > now_cd
                }
            raw_base = ""
            eff_url = ""
            headers: dict[str, str] = {}
            prime_prep_err: Exception | None = None
            try:
                raw_base = self._raw_icloud_prime_url
                eff_url = self._docker_host_url(raw_base)
                headers = self._icloud_prime_headers(base_url=raw_base, target_url=eff_url)
            except Exception as exc:
                prime_prep_err = exc
            auth_fp = hashlib.sha256((headers.get("Authorization") or "").encode("utf-8")).hexdigest()[:8]
            cooldown_key = (raw_base, prime_acc_id, auth_fp)
            in_cooldown = bool(pickup_url) and (time.monotonic() < self._prime_inbox_cooldown.get(cooldown_key, 0.0))

            if prime_prep_err is not None:
                if not pickup_url:
                    raise prime_prep_err
                self._prime_inbox_cooldown[cooldown_key] = time.monotonic() + 60.0
            elif not in_cooldown:
                prime_timeout: float | httpx.Timeout = (
                    httpx.Timeout(25.0, connect=3.0) if pickup_url else 30.0
                )
                try:
                    async with self._acquire_http_client(
                        timeout=prime_timeout, trust_env=False, follow_redirects=False
                    ) as client:
                        resp = await client.get(
                            f"{eff_url}/api/inbox",
                            params={
                                "account_id": prime_acc_id,
                                "alias": email_addr,
                                "folder": prime_folder,
                                "limit": str(min(max(top, 1), 30)),
                                "days": str(days_window),
                                "body": "1",
                            },
                            headers=headers,
                        )
                    payload = self._parse_json_dict(resp, context="iCloud Prime 取件失败：")
                    if resp.status_code == 200 and payload.get("success"):
                        self._prime_inbox_cooldown.pop(cooldown_key, None)
                        data_obj = payload.get("data")
                        raw_messages = (data_obj.get("messages") if isinstance(data_obj, dict) else None) or []
                        fetched_via_prime = True
                    else:
                        err_msg = payload.get("message") or f"iCloud Prime 取件失败 ({resp.status_code})"
                        if not pickup_url:
                            raise RuntimeError(err_msg)
                        if resp.status_code in (401, 403, 404):
                            self._prime_inbox_cooldown[cooldown_key] = time.monotonic() + 60.0
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as exc:
                    if not pickup_url:
                        if isinstance(exc, httpx.TimeoutException):
                            raise RuntimeError(
                                f"iCloud Prime 取件请求超时 ({type(exc).__name__})，请稍后重试"
                            ) from exc
                        detail = str(exc).strip() or type(exc).__name__
                        raise RuntimeError(f"iCloud Prime 取件网络请求失败: {detail}") from exc
                    self._prime_inbox_cooldown[cooldown_key] = time.monotonic() + 60.0
                except httpx.TimeoutException as exc:
                    raise RuntimeError(f"iCloud Prime 取件请求超时 ({type(exc).__name__})，请稍后重试") from exc
                except httpx.HTTPError as exc:
                    if not pickup_url:
                        detail = str(exc).strip() or type(exc).__name__
                        raise RuntimeError(f"iCloud Prime 取件网络请求失败: {detail}") from exc
                    self._prime_inbox_cooldown[cooldown_key] = time.monotonic() + 30.0
                except RuntimeError:
                    if not pickup_url:
                        raise

        if not fetched_via_prime and pickup_url:
            if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in pickup_url):
                raise RuntimeError("iCloud 取件链接包含非法控制或空白字符")
            parsed_pick = urllib.parse.urlsplit(pickup_url)
            if (parsed_pick.scheme or "").lower() not in ("http", "https") or not parsed_pick.netloc:
                raise RuntimeError("iCloud 取件链接格式无效")
            # Strip URL fragment before issuing HTTP request.
            if parsed_pick.fragment:
                pickup_url = urllib.parse.urlunsplit(
                    (parsed_pick.scheme, parsed_pick.netloc, parsed_pick.path, parsed_pick.query, "")
                )
            # Validate scheme/host/port against the same SSRF boundary (preserving pickup query params).
            try:
                normalize_icloud_prime_url(f"{parsed_pick.scheme}://{parsed_pick.netloc}")
            except ValueError as exc:
                raise RuntimeError(f"iCloud 取件链接不安全: {exc}") from exc
            pick_host = (parsed_pick.hostname or "").strip().lower()
            await _validate_external_pickup_dns(pick_host)
            use_trust_env = pick_host not in ("127.0.0.1", "localhost", "::1", "host.docker.internal")
            qs_map = urllib.parse.parse_qs(parsed_pick.query, keep_blank_values=True) if parsed_pick.query else {}
            fmt_param = (qs_map.get("f") or qs_map.get("format") or [""])[0].strip().lower()
            prefer_html = fmt_param == "html" or (pick_host == "api.wdmail.top" and fmt_param != "json")
            has_existing_query = bool(parsed_pick.query)
            req_headers = {"Accept": "text/html, application/json;q=0.9"} if prefer_html else {"Accept": "application/json, text/html;q=0.8"}
            req_params: dict[str, str] | None = None
            if not (prefer_html or has_existing_query or pick_host == "api.wdmail.top"):
                req_params = {
                    "limit": str(min(max(top, 1), 30)),
                    "days": str(days_window),
                    "body": "1",
                    "format": "json",
                }
                if prime_folder != "all":
                    req_params["folder"] = prime_folder
            try:
                async with self._acquire_http_client(
                    timeout=30.0, trust_env=use_trust_env, follow_redirects=False
                ) as client:
                    async with client.stream("GET", pickup_url, headers=req_headers, params=req_params) as resp:
                        resp_status = resp.status_code
                        resp_ct = (resp.headers.get("content-type") or "").lower()
                        is_html_resp = "text/html" in resp_ct or (prefer_html and "json" not in resp_ct)
                        byte_cap = _MAX_PICKUP_HTML_BYTES if is_html_resp else _MAX_PICKUP_JSON_BYTES
                        chunks: list[bytes] = []
                        total_bytes = 0
                        async for chunk in resp.aiter_bytes():
                            if not chunk:
                                continue
                            total_bytes += len(chunk)
                            if total_bytes > byte_cap:
                                raise RuntimeError(
                                    f"iCloud 取件响应体超过上限（>{byte_cap // 1048576} MB），已中止读取"
                                )
                            chunks.append(chunk)
                        raw_bytes = b"".join(chunks)
                        resp_text = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")
            except httpx.TimeoutException as exc:
                raise RuntimeError(f"iCloud 取件链接请求超时 ({type(exc).__name__})，请稍后重试") from exc
            except httpx.HTTPError as exc:
                detail = _redact_pickup_error(str(exc).strip() or type(exc).__name__)
                raise RuntimeError(f"iCloud 取件链接网络请求失败: {detail}") from exc

            if 300 <= resp_status < 400:
                raise RuntimeError(f"iCloud 取件链接返回重定向 ({resp_status})，为防止 SSRF 已拒绝跟随")
            if resp_status != 200:
                detail = ""
                if not is_html_resp and resp_text:
                    try:
                        err_body = json.loads(resp_text)
                        if isinstance(err_body, dict):
                            detail = _redact_pickup_error(
                                str(err_body.get("message") or err_body.get("detail") or err_body.get("error") or "").strip()
                            )[:300]
                    except ValueError:
                        pass
                raise RuntimeError(
                    f"iCloud 取件链接请求失败 ({resp_status}): {detail}"
                    if detail
                    else f"iCloud 取件链接请求失败 ({resp_status})"
                )

            if is_html_resp:
                raw_messages = _parse_wdmail_html_messages(resp_text)
            else:
                try:
                    payload = json.loads(resp_text)
                except ValueError as exc:
                    raise RuntimeError(f"iCloud 取件链接请求失败：服务端返回非 JSON 响应 ({resp_ct or 'unknown'})") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError("iCloud 取件链接请求失败：服务端返回 JSON 格式异常")
                if payload.get("success") is False:
                    detail = str(payload.get("message") or "").strip()
                    raise RuntimeError(
                        f"iCloud 取件链接请求失败 ({resp_status}): {detail}"
                        if detail
                        else f"iCloud 取件链接请求失败 ({resp_status})"
                    )
                data_obj = payload.get("data") if "data" in payload else payload
                raw_messages = (data_obj.get("messages") if isinstance(data_obj, dict) else None) or []
        elif not fetched_via_prime:
            raise RuntimeError(f"iCloud 邮箱 {email_addr} 未配置 IMAP 应用专用密码或取件链接")

        if not isinstance(raw_messages, list):
            raw_messages = []
        out: list[dict[str, Any]] = []
        for row in raw_messages:
            if not isinstance(row, dict):
                continue
            subj = str(row.get("subject") or "")
            from_field = row.get("from")
            if isinstance(from_field, dict):
                from_addr = ((from_field.get("emailAddress") or {}).get("address")) or ""
            else:
                _, parsed_f = py_email.utils.parseaddr(str(from_field or ""))
                from_addr = parsed_f or str(from_field or "")
            recv_str = str(row.get("date") or row.get("receivedDateTime") or "")
            recv_ts = _parse_email_timestamp(recv_str)

            body_val = row.get("body")
            if isinstance(body_val, dict):
                body_text = str(body_val.get("content") or "")
            else:
                body_text = str(body_val or "")

            html_val = row.get("html") or row.get("body_html") or row.get("html_body")
            if isinstance(html_val, dict):
                html_content = str(html_val.get("content") or "")
            else:
                html_content = str(html_val or "")

            preview = str(row.get("preview") or row.get("bodyPreview") or "")
            raw_content = html_content or body_text or preview
            extra_artifact_text = "\n".join(
                part for part in (body_text, preview) if part and part != raw_content
            )

            raw_links = row.get("links") or row.get("verification_links") or []
            extra_links = (
                [str(u).strip() for u in raw_links if isinstance(u, str) and u.strip()]
                if isinstance(raw_links, list)
                else []
            )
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
                    extra_links=extra_links,
                    extra_artifact_text=extra_artifact_text,
                )
            )

        self._update_mailbox_status_if_changed(email_addr, status="active", last_error="")
        return out

    async def _fetch_cf_temp_email(
        self,
        email_addr: str,
        cred: dict[str, Any],
        *,
        top: int,
        include_sanitized_body: bool,
    ) -> list[dict[str, Any]]:
        kind = str(cred.get("kind") or "")
        fetch_limit = min(max(int(top or 10), 10), 100)

        if kind == "cf_temp_email":
            pid = str(cred.get("provider_id") or "")
            provider = self.store.get_cf_temp_email_provider(pid, include_secrets=True) if pid else None
            if provider and provider.get("admin_password_state") == "undecryptable":
                raise CfTempEmailError("所属域名邮箱服务的管理员密码无法解密，请重新配置", code="ADMIN_AUTH_INVALID")
            if provider and (provider.get("admin_password") or provider.get("disable_admin_password_check")):
                raw_rows = await self.cf_client.fetch_mails_admin(
                    provider["base_url"],
                    address=email_addr,
                    admin_password=str(provider.get("admin_password") or ""),
                    site_password=str(provider.get("site_password") or ""),
                    limit=fetch_limit,
                    offset=0,
                )
            else:
                # Fallback to cached per-address JWT if admin provider was removed or has no admin password.
                base_url = str(cred.get("base_url") or (provider.get("base_url") if provider else "") or "")
                jwt_tok = str(cred.get("jwt") or "")
                site_pwd = str(cred.get("site_password") or (provider.get("site_password") if provider else "") or "")
                if not base_url or not jwt_tok:
                    raise CfTempEmailError(
                        "所属域名邮箱服务已移除或缺少管理员密码，请检查「域名邮箱」配置",
                        code="ADMIN_AUTH_INVALID",
                    )
                raw_rows = await self.cf_client.fetch_mails_jwt(
                    base_url,
                    jwt=jwt_tok,
                    site_password=site_pwd,
                    limit=fetch_limit,
                    offset=0,
                )
        else:
            if cred.get("jwt_unreadable"):
                raise CfTempEmailError("该邮箱的 JWT 密文无法使用当前主密钥解密，请重新导入", code="JWT_INVALID")
            base_url = str(cred.get("base_url") or "")
            jwt_tok = str(cred.get("jwt") or "")
            site_pwd = str(cred.get("site_password") or "")
            if not base_url or not jwt_tok:
                raise CfTempEmailError("该域名邮箱缺少服务地址或 JWT 凭证", code="JWT_INVALID")
            raw_rows = await self.cf_client.fetch_mails_jwt(
                base_url,
                jwt=jwt_tok,
                site_password=site_pwd,
                limit=fetch_limit,
                offset=0,
            )

        parsed = self._parse_cf_raw_rows(raw_rows, include_sanitized_body=include_sanitized_body)
        self._update_mailbox_status_if_changed(email_addr, status="active", last_error="")
        return parsed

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
        seen_nonmatching_uids: set[tuple[str, str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Natively read Inbox + JunkEmail for Microsoft Graph, iCloud, or Cloudflare Temp Email mailboxes."""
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
                since_epoch=since_epoch,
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
                    since_epoch=since_epoch,
                    seen_nonmatching_uids=seen_nonmatching_uids,
                    folders=folders,
                    imap_pool=self._imap_pool,
                    subject_keyword=subject_keyword,
                    sender_keyword=sender_keyword,
                )
                self._update_mailbox_status_if_changed(addr, status="active", last_error="")
            except Exception as exc:
                self._update_mailbox_status_if_changed(addr, status="error", last_error=str(exc))
                raise RuntimeError(f"iCloud IMAP 取件失败: {exc}") from exc
        elif kind in ("icloud_pickup", "icloud_prime"):
            try:
                collected = await self._fetch_icloud_pickup_or_prime(
                    addr,
                    cred,
                    top=top,
                    include_sanitized_body=include_sanitized_body,
                    since_epoch=since_epoch,
                    folders=folders,
                )
            except Exception as exc:
                self._update_mailbox_status_if_changed(addr, status="error", last_error=str(exc))
                raise
        elif kind in ("cf_temp_email", "cf_temp_email_jwt"):
            try:
                collected = await self._fetch_cf_temp_email(
                    addr,
                    cred,
                    top=top,
                    include_sanitized_body=include_sanitized_body,
                )
            except CfTempEmailError as exc:
                st = "invalid" if exc.code in ("JWT_INVALID", "ADMIN_AUTH_INVALID", "SITE_AUTH_INVALID") else "error"
                self._update_mailbox_status_if_changed(addr, status=st, last_error=str(exc))
                raise RuntimeError(f"域名邮箱取件失败: {exc}") from exc
            except Exception as exc:
                self._update_mailbox_status_if_changed(addr, status="error", last_error=str(exc))
                raise RuntimeError(f"域名邮箱取件失败: {exc}") from exc
        else:
            catchall_provider = self._find_catchall_cf_provider(addr)
            if catchall_provider is not None:
                try:
                    raw_rows = await self.cf_client.fetch_mails_admin(
                        catchall_provider["base_url"],
                        address=addr,
                        admin_password=str(catchall_provider.get("admin_password") or ""),
                        site_password=str(catchall_provider.get("site_password") or ""),
                        limit=min(max(int(top or 10), 10), 100),
                        offset=0,
                    )
                    collected = self._parse_cf_raw_rows(raw_rows, include_sanitized_body=include_sanitized_body)
                except Exception as exc:
                    raise RuntimeError(f"域名邮箱 Catch-All 取件失败: {exc}") from exc
            else:
                raise RuntimeError(f"本地未找到邮箱 {addr} 的有效凭据，请在「邮箱管理」中导入该账号或配置域名邮箱服务")

        filtered: list[dict[str, Any]] = []
        for item in collected:
            recv_ts = float(item.get("received_epoch") or 0.0)
            if since_epoch > 0 and recv_ts > 0 and recv_ts < (since_epoch - 15):
                continue
            if subject_keyword and subject_keyword.lower() not in (item.get("subject") or "").lower():
                continue
            if sender_keyword and not _sender_matches_keyword(str(item.get("from") or ""), sender_keyword):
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
        seen_nonmatching_uids: set[tuple[str, str, str]] = set()
        backoff_steps = (2.0, 3.0, 4.0, 6.0)
        attempt = 0

        addr_low = email.strip().lower()
        acct_meta, acct_cred = self.store.get_mailbox_credential(addr_low)
        acct_kind = str((acct_cred.get("kind") if acct_cred else None) or (acct_meta.get("kind") if acct_meta else "") or "")
        is_icloud_acct = acct_kind in ("icloud_prime", "icloud_pickup", "icloud_imap")

        while time.time() < deadline:
            try:
                # For iCloud mailboxes, check INBOX first on even attempts (fast path for 95%+ of OTPs)
                # and widen to INBOX + Junk on odd attempts so spam-folder OTPs are caught within 1 poll.
                poll_folders = ("inbox",) if (is_icloud_acct and attempt % 2 == 0) else ("inbox", "junkemail")
                poll_top = 5 if is_icloud_acct else 10
                msgs = await self.fetch_messages(
                    email,
                    folders=poll_folders,
                    top=poll_top,
                    subject_keyword=subject_keyword,
                    sender_keyword=sender_keyword,
                    since_epoch=since_epoch,
                    include_sanitized_body=True,
                    seen_nonmatching_uids=seen_nonmatching_uids,
                )
                if msgs:
                    top_msg = msgs[0]
                    with self.store._lock, self.store._connect() as conn:
                        lease_scope_row = conn.execute(
                            "SELECT target_scope FROM mail_leases WHERE email = ? ORDER BY leased_at DESC LIMIT 1",
                            (email.strip().lower(),),
                        ).fetchone()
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
                    if lease_scope_row and "@" in email:
                        mail_dom = email.strip().lower().rsplit("@", 1)[-1]
                        self.store.record_site_resource_outcome(
                            "mail_domain",
                            mail_dom,
                            str(lease_scope_row["target_scope"] or ""),
                            ok=True,
                            reason="verification_received",
                        )
                    return {"found": True, "email": email, "message": top_msg}
            except Exception as exc:
                last_error = str(exc)
                if _is_terminal_mail_error(exc):
                    return {
                        "found": False,
                        "email": email,
                        "last_error": last_error,
                        "terminal_error": True,
                    }

            remaining = max(0.0, deadline - time.time())
            if remaining <= 0.0:
                break
            if poll_interval_sec >= 2.0:
                step_interval = backoff_steps[min(attempt, len(backoff_steps) - 1)]
            else:
                step_interval = max(0.01, float(poll_interval_sec))
            attempt += 1
            await asyncio.sleep(min(step_interval, remaining))

        return {"found": False, "email": email, "last_error": last_error}

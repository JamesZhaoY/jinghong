"""Outbound webhook and bot notifications for Jinghong.

Supports 6 channels using only the Python standard library and ``httpx``:
- ``generic``: JSON POST with optional ``X-Jinghong-Signature: sha256=<hex>``
- ``feishu``: Feishu custom bot text message with optional v2 HMAC-SHA256 signing
- ``wecom``: WeCom group bot markdown message
- ``dingtalk``: DingTalk group bot markdown message with optional query signing
- ``telegram``: Telegram Bot API ``sendMessage``
- ``bark``: Bark push POST

All webhook URLs are strictly validated against SSRF (``https://`` only, public
hostnames/IPs only, no embedded credentials, no fragments, no redirects), and no
raw secret, webhook URL, bot token, or untrusted upstream body is ever reflected
in raised errors.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import socket
import time
from typing import Any, Awaitable, Callable
from urllib.parse import quote, urlsplit, urlunsplit

import httpcore
import httpx

NOTIFICATION_CHANNELS: tuple[str, ...] = (
    "generic",
    "feishu",
    "wecom",
    "dingtalk",
    "telegram",
    "bark",
)
DEFAULT_NOTIFICATION_CHANNEL = "generic"

NOTIFICATION_EVENTS: tuple[str, ...] = (
    "waiting_for_human",
    "reference_requested",
    "proposal_created",
    "run_finished",
    "source_exec_failed",
)
DEFAULT_NOTIFICATION_EVENTS: dict[str, bool] = {event: True for event in NOTIFICATION_EVENTS}

DEFAULT_TIMEOUT_SEC = 8.0
ALLOWED_WEBHOOK_PORTS: frozenset[int] = frozenset({443, 8443})
SIGNING_CHANNELS: frozenset[str] = frozenset({"generic", "feishu", "dingtalk"})
MAX_CONCURRENT_DELIVERIES = 8
MAX_PENDING_TASKS = 64

_INTERNAL_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "sandbox",
        "proxy-gateway",
        "workbench",
        "caddy",
        "redis",
        "postgres",
    }
)
_INTERNAL_SUFFIXES = (".local", ".internal", ".localhost")
_VALID_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_VALID_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SAFE_PATH_SEGMENT_RE = re.compile(r"^[a-z][a-z0-9-]{0,11}$")
_HEX_LIKE_RE = re.compile(r"^[0-9a-f]{8,}$")
_SAFE_QUERY_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,24}$")
_TELEGRAM_TOKEN_RE = re.compile(r"^\d{3,20}:[A-Za-z0-9_-]{8,128}$")
_TELEGRAM_CHAT_ID_RE = re.compile(r"^(?:-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{3,63})$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")

_MAX_TITLE_LEN = 200
_MAX_SUMMARY_LEN = 2000


class NotificationError(RuntimeError):
    """Raised when notification settings are invalid or outbound delivery fails."""

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def normalize_channel(raw: str) -> str:
    """Validate and normalize a notification channel identifier."""
    channel = (raw or "").strip().lower()
    if channel not in NOTIFICATION_CHANNELS:
        raise NotificationError("不支持的通知渠道", code="INVALID_CHANNEL")
    return channel


def normalize_events(raw: dict[str, Any] | None) -> dict[str, bool]:
    """Return a normalized event-toggle dict covering all supported events."""
    source = raw if isinstance(raw, dict) else {}
    return {
        event: bool(source.get(event, DEFAULT_NOTIFICATION_EVENTS[event]))
        for event in NOTIFICATION_EVENTS
    }


def _is_non_global_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_non_global_ip(ip.ipv4_mapped)
    return False


def normalize_webhook_url(raw: str) -> str:
    """Validate and return a safe ``https://`` public webhook URL.

    Preserves query strings (required by WeCom/DingTalk) and rejects fragments,
    embedded credentials, internal/Docker hostnames, and non-global IP literals.
    """
    url = (raw or "").strip()
    if not url:
        raise NotificationError("Webhook 地址不能为空", code="INVALID_URL")
    if _CONTROL_OR_SPACE_RE.search(url):
        raise NotificationError("Webhook 地址不能包含空白或控制字符", code="INVALID_URL")
    if "#" in url:
        raise NotificationError("Webhook 地址不能包含锚点（#）", code="INVALID_URL")

    try:
        parsed = urlsplit(url)
    except ValueError:
        raise NotificationError("Webhook 地址格式无效", code="INVALID_URL") from None

    if parsed.scheme.lower() != "https":
        raise NotificationError("Webhook 地址必须使用 https:// 协议", code="INVALID_SCHEME")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise NotificationError("Webhook 地址不能包含用户名或密码", code="INVALID_URL")
    if parsed.fragment:
        raise NotificationError("Webhook 地址不能包含锚点（#）", code="INVALID_URL")

    try:
        port = parsed.port
    except ValueError:
        raise NotificationError("Webhook 地址端口无效", code="INVALID_URL") from None
    if port is not None and not (1 <= port <= 65535):
        raise NotificationError("Webhook 地址端口超出合法范围", code="INVALID_URL")
    if port is not None and port not in ALLOWED_WEBHOOK_PORTS:
        raise NotificationError("Webhook 地址仅允许使用 443 或 8443 端口", code="INVALID_PORT")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host:
        raise NotificationError("Webhook 地址缺少有效主机名", code="INVALID_HOST")
    if host in _INTERNAL_HOSTNAMES or host.endswith(_INTERNAL_SUFFIXES):
        raise NotificationError("Webhook 地址禁止指向本机或内网服务", code="SSRF_BLOCKED")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise NotificationError("Webhook 地址必须使用公网 HTTPS 域名", code="SSRF_BLOCKED") from None
        labels = host.split(".")
        if any(not _VALID_LABEL_RE.fullmatch(label) for label in labels) or not _VALID_TLD_RE.fullmatch(labels[-1]):
            raise NotificationError("Webhook 主机名格式无效", code="INVALID_HOST") from None
        host_for_netloc = host
    else:
        if _is_non_global_ip(ip):
            raise NotificationError("Webhook 地址禁止指向私有、回环或非公网 IP", code="SSRF_BLOCKED")
        host_for_netloc = f"[{host}]" if ":" in host else host

    netloc = f"{host_for_netloc}:{port}" if port is not None else host_for_netloc
    return urlunsplit(("https", netloc, parsed.path, parsed.query, ""))


def _is_safe_route_segment(segment: str) -> bool:
    if not _SAFE_PATH_SEGMENT_RE.fullmatch(segment):
        return False
    if _HEX_LIKE_RE.fullmatch(segment):
        return False
    digit_count = sum(ch.isdigit() for ch in segment)
    return digit_count <= 1


def mask_webhook_url(raw: str) -> str:
    """Return a masked preview keeping ``https://<host>`` while redacting secret path tails and query values."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return "***"

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not scheme or not host:
        return "***"

    host_for_netloc = f"[{host}]" if ":" in host else host
    netloc = f"{host_for_netloc}:{port}" if port is not None else host_for_netloc
    origin = f"{scheme}://{netloc}"

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        masked_path = "/" if parsed.path.startswith("/") else ""
    elif len(segments) == 1:
        masked_path = "/***"
    else:
        kept: list[str] = []
        for seg in segments[:-1]:
            if _is_safe_route_segment(seg):
                kept.append(seg)
            else:
                break
        masked_path = "/" + "/".join((*kept, "***"))

    masked_query = ""
    if parsed.query:
        parts: list[str] = []
        for item in parsed.query.split("&"):
            if not item:
                continue
            if "=" in item:
                key, _ = item.split("=", 1)
                if _SAFE_QUERY_KEY_RE.fullmatch(key):
                    parts.append(f"{key}=***")
                else:
                    parts.append("***")
            else:
                parts.append("***")
        if parts:
            masked_query = "?" + "&".join(parts)

    return f"{origin}{masked_path}{masked_query}"


def validate_telegram_token(raw: str) -> str:
    """Validate a Telegram Bot API token (``<bot_id>:<secret>``) without echoing it in errors."""
    token = (raw or "").strip()
    if not token or not _TELEGRAM_TOKEN_RE.fullmatch(token):
        raise NotificationError("Telegram Bot Token 格式无效", code="INVALID_TELEGRAM_TOKEN")
    return token


def validate_telegram_chat_id(raw: str) -> str:
    """Validate a Telegram numeric chat ID or public ``@channel`` username."""
    chat_id = (raw or "").strip()
    if not chat_id or not _TELEGRAM_CHAT_ID_RE.fullmatch(chat_id):
        raise NotificationError("Telegram Chat ID 格式无效", code="INVALID_TELEGRAM_CHAT_ID")
    return chat_id


def normalize_public_base_url(raw: str) -> str:
    """Validate an optional external base URL used to mint mobile remote-approval links."""
    url = (raw or "").strip()
    if not url:
        return ""
    if _CONTROL_OR_SPACE_RE.search(url):
        raise NotificationError("外部访问地址不能包含空白或控制字符", code="INVALID_PUBLIC_URL")
    if "?" in url or "#" in url:
        raise NotificationError("外部访问地址不能包含查询参数或锚点", code="INVALID_PUBLIC_URL")
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise NotificationError("外部访问地址格式无效", code="INVALID_PUBLIC_URL") from None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise NotificationError("外部访问地址仅支持 http:// 或 https:// 协议", code="INVALID_PUBLIC_URL")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise NotificationError("外部访问地址不能包含用户名或密码", code="INVALID_PUBLIC_URL")
    if not (parsed.hostname or "").strip():
        raise NotificationError("外部访问地址缺少有效主机名", code="INVALID_PUBLIC_URL")
    try:
        port = parsed.port
    except ValueError:
        raise NotificationError("外部访问地址端口无效", code="INVALID_PUBLIC_URL") from None
    if port is not None and not (1 <= port <= 65535):
        raise NotificationError("外部访问地址端口超出合法范围", code="INVALID_PUBLIC_URL")
    clean_path = parsed.path.rstrip("/")
    return urlunsplit((scheme, parsed.netloc, clean_path, "", "")).rstrip("/")


def _clean_text(value: str, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _format_plain_text(
    *,
    event: str,
    title: str,
    summary: str,
    run_id: str,
    site: str,
    status: str,
    action_url: str = "",
) -> str:
    lines: list[str] = [f"[jinghong] {title}" if title else "[jinghong] 通知"]
    if summary:
        lines.append(summary)
    meta: list[str] = []
    if event:
        meta.append(f"事件: {event}")
    if site:
        meta.append(f"站点: {site}")
    if status:
        meta.append(f"状态: {status}")
    if run_id:
        meta.append(f"运行 ID: {run_id}")
    if meta:
        lines.append(" | ".join(meta))
    if action_url:
        lines.append(f"快捷处理: {action_url}")
    return "\n".join(lines)


def _format_markdown_text(
    *,
    event: str,
    title: str,
    summary: str,
    run_id: str,
    site: str,
    status: str,
    action_url: str = "",
) -> str:
    heading = f"### {title}" if title else "### Jinghong 通知"
    lines: list[str] = [heading]
    if summary:
        lines.append(summary)
    meta: list[str] = []
    if event:
        meta.append(f"- **事件**: `{event}`")
    if site:
        meta.append(f"- **站点**: {site}")
    if status:
        meta.append(f"- **状态**: `{status}`")
    if run_id:
        meta.append(f"- **运行 ID**: `{run_id}`")
    if action_url:
        meta.append(f"- **快捷处理**: [打开移动端交互审批]({action_url})")
    if meta:
        lines.extend(meta)
    return "\n".join(lines)


def build_request_spec(
    channel: str,
    *,
    webhook_url: str = "",
    bot_token: str = "",
    chat_id: str = "",
    signing_secret: str = "",
    event: str,
    title: str,
    summary: str,
    run_id: str = "",
    site: str = "",
    status: str = "",
    action_url: str = "",
    timestamp: float | None = None,
) -> dict[str, Any]:
    """Build ``{url, headers, content_bytes, json_body}`` for the requested channel."""
    norm_channel = normalize_channel(channel)
    secret = (signing_secret or "").strip()
    now_ts = float(time.time() if timestamp is None else timestamp)
    ts_sec = int(now_ts)

    clean_event = _clean_text(event, 80)
    clean_title = _clean_text(title, _MAX_TITLE_LEN)
    clean_summary = _clean_text(summary, _MAX_SUMMARY_LEN)
    clean_run_id = _clean_text(run_id, 128)
    clean_site = _clean_text(site, 256)
    clean_status = _clean_text(status, 64)
    clean_action_url = ""
    if action_url and str(action_url).strip():
        raw_act = str(action_url).strip()
        if not _CONTROL_OR_SPACE_RE.search(raw_act) and raw_act.startswith(("http://", "https://")):
            clean_action_url = raw_act[:1024]

    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "jinghong-notifier/1.0",
    }

    if norm_channel == "telegram":
        clean_token = validate_telegram_token(bot_token)
        clean_chat = validate_telegram_chat_id(chat_id)
        url = f"https://api.telegram.org/bot{clean_token}/sendMessage"
        json_body: dict[str, Any] = {
            "chat_id": clean_chat,
            "text": _format_plain_text(
                event=clean_event,
                title=clean_title,
                summary=clean_summary,
                run_id=clean_run_id,
                site=clean_site,
                status=clean_status,
                action_url=clean_action_url,
            ),
            "disable_web_page_preview": True,
        }
        if clean_action_url.startswith("https://"):
            json_body["reply_markup"] = {
                "inline_keyboard": [[{"text": "立即处理审批 / 验证", "url": clean_action_url}]]
            }
    else:
        url = normalize_webhook_url(webhook_url)
        if norm_channel == "generic":
            json_body = {
                "event": clean_event,
                "title": clean_title,
                "summary": clean_summary,
                "run_id": clean_run_id,
                "site": clean_site,
                "status": clean_status,
                "ts": ts_sec,
                "source": "jinghong",
            }
            if clean_action_url:
                json_body["action_url"] = clean_action_url
        elif norm_channel == "feishu":
            json_body = {
                "msg_type": "text",
                "content": {
                    "text": _format_plain_text(
                        event=clean_event,
                        title=clean_title,
                        summary=clean_summary,
                        run_id=clean_run_id,
                        site=clean_site,
                        status=clean_status,
                        action_url=clean_action_url,
                    )
                },
            }
            if secret:
                ts_str = str(ts_sec)
                sign_bytes = hmac.new(
                    f"{ts_str}\n{secret}".encode("utf-8"),
                    msg=b"",
                    digestmod=hashlib.sha256,
                ).digest()
                json_body["timestamp"] = ts_str
                json_body["sign"] = base64.b64encode(sign_bytes).decode("ascii")
        elif norm_channel == "wecom":
            json_body = {
                "msgtype": "markdown",
                "markdown": {
                    "content": _format_markdown_text(
                        event=clean_event,
                        title=clean_title,
                        summary=clean_summary,
                        run_id=clean_run_id,
                        site=clean_site,
                        status=clean_status,
                        action_url=clean_action_url,
                    )
                },
            }
        elif norm_channel == "dingtalk":
            json_body = {
                "msgtype": "markdown",
                "markdown": {
                    "title": clean_title or "Jinghong 通知",
                    "text": _format_markdown_text(
                        event=clean_event,
                        title=clean_title,
                        summary=clean_summary,
                        run_id=clean_run_id,
                        site=clean_site,
                        status=clean_status,
                        action_url=clean_action_url,
                    ),
                },
            }
            if secret:
                ts_ms = str(int(now_ts * 1000))
                sign_digest = hmac.new(
                    secret.encode("utf-8"),
                    f"{ts_ms}\n{secret}".encode("utf-8"),
                    digestmod=hashlib.sha256,
                ).digest()
                sign_b64 = base64.b64encode(sign_digest).decode("ascii")
                sign_qs = f"timestamp={ts_ms}&sign={quote(sign_b64, safe='')}"
                parsed = urlsplit(url)
                merged_query = f"{parsed.query}&{sign_qs}" if parsed.query else sign_qs
                url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, merged_query, ""))
        else:  # bark
            bark_parts: list[str] = []
            if clean_summary:
                bark_parts.append(clean_summary)
            meta_bits = [bit for bit in (clean_site, clean_status, clean_run_id) if bit]
            if meta_bits:
                bark_parts.append(" · ".join(meta_bits))
            json_body = {
                "title": clean_title or "Jinghong 通知",
                "body": "\n".join(bark_parts) if bark_parts else (clean_title or "Jinghong 通知"),
                "group": "jinghong",
            }
            if clean_action_url:
                json_body["url"] = clean_action_url

    content_bytes = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if norm_channel == "generic" and secret:
        sig_hex = hmac.new(secret.encode("utf-8"), content_bytes, hashlib.sha256).hexdigest()
        headers["X-Jinghong-Signature"] = f"sha256={sig_hex}"

    return {
        "url": url,
        "headers": headers,
        "content_bytes": content_bytes,
        "json_body": json_body,
    }


def _is_exact_int(value: Any, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _safe_int_label(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool) and -10**9 <= value <= 10**9:
        return str(value)
    return "invalid"


def _validate_channel_response(channel: str, resp: httpx.Response) -> None:
    if channel == "generic":
        return

    if channel == "feishu":
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("飞书返回了非 JSON 响应", code="FEISHU_INVALID_RESPONSE") from None
        if not isinstance(data, dict):
            raise NotificationError("飞书返回格式无效", code="FEISHU_INVALID_RESPONSE")
        if "code" in data and not _is_exact_int(data["code"], 0):
            raise NotificationError(
                f"飞书返回错误（code={_safe_int_label(data['code'])}）",
                code="FEISHU_ERROR",
            )
        if "StatusCode" in data and not _is_exact_int(data["StatusCode"], 0):
            raise NotificationError(
                f"飞书返回错误（StatusCode={_safe_int_label(data['StatusCode'])}）",
                code="FEISHU_ERROR",
            )
        return

    if channel == "wecom":
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("企业微信返回了非 JSON 响应", code="WECOM_INVALID_RESPONSE") from None
        if not isinstance(data, dict) or "errcode" not in data:
            raise NotificationError("企业微信返回格式无效", code="WECOM_INVALID_RESPONSE")
        if not _is_exact_int(data["errcode"], 0):
            raise NotificationError(
                f"企业微信返回错误（errcode={_safe_int_label(data['errcode'])}）",
                code="WECOM_ERROR",
            )
        return

    if channel == "dingtalk":
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("钉钉返回了非 JSON 响应", code="DINGTALK_INVALID_RESPONSE") from None
        if not isinstance(data, dict) or "errcode" not in data:
            raise NotificationError("钉钉返回格式无效", code="DINGTALK_INVALID_RESPONSE")
        if not _is_exact_int(data["errcode"], 0):
            raise NotificationError(
                f"钉钉返回错误（errcode={_safe_int_label(data['errcode'])}）",
                code="DINGTALK_ERROR",
            )
        return

    if channel == "telegram":
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("Telegram 返回了非 JSON 响应", code="TELEGRAM_INVALID_RESPONSE") from None
        if not isinstance(data, dict):
            raise NotificationError("Telegram 返回格式无效", code="TELEGRAM_INVALID_RESPONSE")
        if data.get("ok") is not True:
            err_code = _safe_int_label(data.get("error_code")) if "error_code" in data else ""
            detail = f"（error_code={err_code}）" if err_code and err_code != "invalid" else ""
            raise NotificationError(f"Telegram 返回错误{detail}", code="TELEGRAM_ERROR")
        return

    if channel == "bark":
        try:
            data = resp.json()
        except ValueError:
            raise NotificationError("Bark 返回了非 JSON 响应", code="BARK_INVALID_RESPONSE") from None
        if not isinstance(data, dict):
            raise NotificationError("Bark 返回格式无效", code="BARK_INVALID_RESPONSE")
        if "code" in data and not _is_exact_int(data["code"], 200):
            raise NotificationError(
                f"Bark 返回错误（code={_safe_int_label(data['code'])}）",
                code="BARK_ERROR",
            )


DNSResolver = Callable[[str, int], Awaitable[list[str]]]


async def resolve_public_ips(
    host: str,
    port: int,
    *,
    dns_resolver: DNSResolver | None = None,
) -> list[str]:
    """Resolve ``host`` and verify EVERY resolved IP is globally routable.

    Defeats DNS-based SSRF (wildcard DNS / split-horizon internal A/AAAA records).
    """
    clean_host = (host or "").strip().lower().rstrip(".")
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    if not clean_host or "%" in clean_host:
        raise NotificationError("Webhook 地址缺少有效主机名", code="INVALID_HOST")
    if clean_host in _INTERNAL_HOSTNAMES or clean_host.endswith(_INTERNAL_SUFFIXES):
        raise NotificationError("Webhook 地址禁止指向本机或内网服务", code="SSRF_BLOCKED")

    try:
        literal_ip = ipaddress.ip_address(clean_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_non_global_ip(literal_ip):
            raise NotificationError("Webhook 地址禁止指向私有、回环或非公网 IP", code="SSRF_BLOCKED")
        return [str(literal_ip)]

    if dns_resolver is not None:
        try:
            raw_ips = list(await dns_resolver(clean_host, port))
        except NotificationError:
            raise
        except Exception:
            raise NotificationError("Webhook 主机名解析失败", code="DNS_FAILED") from None
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise NotificationError("Webhook 主机名解析失败", code="DNS_FAILED") from None
        raw_ips = [str(info[4][0]) for info in infos if info and len(info) >= 5 and info[4]]

    if not raw_ips:
        raise NotificationError("Webhook 主机名未解析到有效地址", code="DNS_FAILED")

    validated: list[str] = []
    seen: set[str] = set()
    for raw_ip in raw_ips:
        cand = str(raw_ip or "").strip()
        if "%" in cand:
            raise NotificationError("Webhook 地址解析到非公网 IP，已拒绝发送", code="SSRF_BLOCKED")
        try:
            ip_obj = ipaddress.ip_address(cand)
        except ValueError:
            raise NotificationError("Webhook 主机名解析结果无效", code="DNS_FAILED") from None
        if _is_non_global_ip(ip_obj):
            raise NotificationError("Webhook 地址解析到非公网 IP，已拒绝发送", code="SSRF_BLOCKED")
        canonical = str(ip_obj)
        if canonical not in seen:
            seen.add(canonical)
            validated.append(canonical)
    return validated


class _PublicIPPinningBackend(httpcore.AnyIOBackend):
    """AnyIO network backend that resolves DNS, rejects non-global IPs, and pins the peer IP."""

    def __init__(self, dns_resolver: DNSResolver | None = None) -> None:
        super().__init__()
        self._dns_resolver = dns_resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        if port not in ALLOWED_WEBHOOK_PORTS:
            raise NotificationError("Webhook 地址仅允许使用 443 或 8443 端口", code="INVALID_PORT")
        ips = await resolve_public_ips(host, port, dns_resolver=self._dns_resolver)
        last_exc: Exception | None = None
        for pinned_ip in ips:
            try:
                return await super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise NotificationError("通知发送失败，请检查目标地址与网络连通性", code="DELIVERY_FAILED")


def _build_safe_transport(*, dns_resolver: DNSResolver | None = None) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    if isinstance(pool, httpcore.AsyncConnectionPool):
        pool._network_backend = _PublicIPPinningBackend(dns_resolver=dns_resolver)
    return transport


async def send_notification(
    channel: str,
    *,
    webhook_url: str = "",
    bot_token: str = "",
    chat_id: str = "",
    signing_secret: str = "",
    event: str,
    title: str,
    summary: str,
    run_id: str = "",
    site: str = "",
    status: str = "",
    action_url: str = "",
    client: httpx.AsyncClient | None = None,
    dns_resolver: DNSResolver | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Send a notification over HTTPS and validate both HTTP status and channel envelope.

    Never reflects raw webhook URLs, bot tokens, signing secrets, transport exception
    messages, or untrusted provider response bodies in any raised ``NotificationError``.
    """
    norm_channel = normalize_channel(channel)
    spec = build_request_spec(
        norm_channel,
        webhook_url=webhook_url,
        bot_token=bot_token,
        chat_id=chat_id,
        signing_secret=signing_secret,
        event=event,
        title=title,
        summary=summary,
        run_id=run_id,
        site=site,
        status=status,
        action_url=action_url,
    )

    owns_client = client is None
    if owns_client:
        http = httpx.AsyncClient(
            transport=_build_safe_transport(dns_resolver=dns_resolver),
            timeout=timeout_sec,
            follow_redirects=False,
            trust_env=False,
        )
    else:
        http = client
    started = time.monotonic()
    try:
        try:
            resp = await http.post(
                spec["url"],
                content=spec["content_bytes"],
                headers=spec["headers"],
                timeout=timeout_sec,
                follow_redirects=False,
            )
        except NotificationError:
            raise
        except httpx.TimeoutException:
            raise NotificationError("通知发送超时", code="DELIVERY_TIMEOUT") from None
        except httpx.HTTPError:
            raise NotificationError("通知发送失败，请检查目标地址与网络连通性", code="DELIVERY_FAILED") from None

        if not (200 <= resp.status_code < 300):
            if 300 <= resp.status_code < 400:
                raise NotificationError(
                    f"通知目标返回重定向（HTTP {resp.status_code}），已拒绝跟随",
                    code=f"HTTP_{resp.status_code}",
                )
            raise NotificationError(
                f"通知发送失败（HTTP {resp.status_code}）",
                code=f"HTTP_{resp.status_code}",
            )

        _validate_channel_response(norm_channel, resp)

        return {
            "ok": True,
            "channel": norm_channel,
            "status_code": resp.status_code,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
        }
    finally:
        if owns_client:
            await http.aclose()


class NotificationDispatcher:
    """Non-blocking notification dispatcher with event filtering and error isolation."""

    def __init__(
        self,
        config_loader: Callable[[], dict[str, Any]],
        on_result: Callable[[str, bool, str], None] | None = None,
        *,
        sender: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        action_url_builder: Callable[[str, str, dict[str, Any]], str] | None = None,
        card_context_builder: Callable[..., dict[str, Any]] | None = None,
        feishu_app_sender: Any | None = None,
    ) -> None:
        self._config_loader = config_loader
        self._on_result = on_result
        self._sender = sender
        self._action_url_builder = action_url_builder
        self._card_context_builder = card_context_builder
        self._feishu_app_sender = feishu_app_sender
        self._feishu_app_client: Any | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _get_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(MAX_CONCURRENT_DELIVERIES)
            self._sem_loop = loop
        return self._sem

    def _get_feishu_app_client(self) -> Any:
        if self._feishu_app_sender is not None:
            return self._feishu_app_sender
        if self._feishu_app_client is None:
            from .feishu_app import FeishuAppClient

            self._feishu_app_client = FeishuAppClient()
        return self._feishu_app_client

    async def aclose(self) -> None:
        """Cancel and drain any pending background notification tasks on shutdown."""
        self._closed = True
        pending = list(self._pending_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._pending_tasks.clear()
        self._feishu_app_client = None

    def _notify_result(self, event: str, ok: bool, detail: str) -> None:
        if self._on_result is None:
            return
        try:
            self._on_result(event, ok, detail)
        except Exception:
            pass

    def _load_config_safe(self) -> dict[str, Any] | None:
        try:
            cfg = self._config_loader()
        except Exception as exc:
            self._notify_result("config", False, f"读取通知配置失败（{type(exc).__name__}）")
            return None
        return cfg if isinstance(cfg, dict) else None

    def emit(
        self,
        event: str,
        *,
        title: str,
        summary: str,
        run_id: str = "",
        site: str = "",
        status: str = "",
        action_url: str = "",
        card_sanitizer: Callable[[Any, int], str] | None = None,
    ) -> asyncio.Task[Any] | None:
        """Schedule a non-blocking notification if enabled and subscribed to ``event``."""
        if self._closed:
            return None
        cfg = self._load_config_safe()
        if not cfg or not cfg.get("enabled"):
            return None

        raw_events = cfg.get("events")
        if isinstance(raw_events, dict):
            enabled_for_event = bool(raw_events.get(event, DEFAULT_NOTIFICATION_EVENTS.get(event, False)))
        else:
            enabled_for_event = event in NOTIFICATION_EVENTS
        if not enabled_for_event:
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        channel = str(cfg.get("channel") or DEFAULT_NOTIFICATION_CHANNEL).strip().lower()
        feishu_mode = str(cfg.get("feishu_mode") or "webhook").strip().lower() if channel == "feishu" else "webhook"
        is_feishu_app = channel == "feishu" and feishu_mode == "app"
        # Fail closed when any stored secret for the active channel cannot be decrypted
        # (never silently downgrade signed webhooks to unsigned delivery).
        if channel == "telegram":
            if cfg.get("bot_token_unreadable"):
                self._notify_result(event, False, "已保存的 Bot Token 无法解密，已跳过推送")
                return None
        elif is_feishu_app:
            if cfg.get("feishu_app_secret_unreadable"):
                self._notify_result(event, False, "已保存的飞书/Lark App Secret 无法解密，已跳过推送")
                return None
        else:
            if cfg.get("webhook_url_unreadable"):
                self._notify_result(event, False, "已保存的 Webhook 地址无法解密，已跳过推送")
                return None
            if channel in SIGNING_CHANNELS and cfg.get("signing_secret_unreadable"):
                self._notify_result(event, False, "已保存的签名密钥无法解密，已阻止无签名发送")
                return None

        if len(self._pending_tasks) >= MAX_PENDING_TASKS:
            self._notify_result(event, False, "通知队列已满，已跳过本次推送")
            return None

        webhook_url = str(cfg.get("webhook_url") or "")
        bot_token = str(cfg.get("bot_token") or "")
        chat_id = str(cfg.get("telegram_chat_id") or cfg.get("chat_id") or "")
        signing_secret = str(cfg.get("signing_secret") or "")
        send_fn = self._sender or send_notification
        sem = self._get_semaphore(loop)

        resolved_action_url = (action_url or "").strip()
        if is_feishu_app and event in ("waiting_for_human", "reference_requested"):
            # Feishu/Lark Self-Built App approvals must stay strictly inside identity-verified cards;
            # never attach an anonymous webpage approval URL that bypasses operator allowlists.
            resolved_action_url = ""
        elif not resolved_action_url and self._action_url_builder is not None and run_id:
            try:
                resolved_action_url = str(self._action_url_builder(event, run_id, cfg) or "").strip()
            except Exception:
                resolved_action_url = ""

        resolved_card_ctx: dict[str, Any] = {}
        if is_feishu_app and self._card_context_builder is not None and run_id:
            try:
                options = {"sanitizer": card_sanitizer} if card_sanitizer is not None else {}
                built = self._card_context_builder(event, run_id, cfg, **options)
                if isinstance(built, dict):
                    resolved_card_ctx = built
            except Exception:
                resolved_card_ctx = {}

        async def _deliver() -> None:
            try:
                async with sem:
                    if is_feishu_app:
                        from .feishu_app import build_notification_card

                        card = build_notification_card(
                            event=event,
                            title=title,
                            summary=summary,
                            run_id=run_id,
                            site=site,
                            status=status,
                            action_url=resolved_action_url,
                            card_ctx=resolved_card_ctx,
                        )
                        app_client = self._get_feishu_app_client()
                        await app_client.send_card(
                            domain=str(cfg.get("feishu_domain") or "lark"),
                            app_id=str(cfg.get("feishu_app_id") or ""),
                            app_secret=str(cfg.get("feishu_app_secret") or ""),
                            receive_id_type=str(cfg.get("feishu_receive_id_type") or "open_id"),
                            receive_id=str(cfg.get("feishu_receive_id") or ""),
                            card=card,
                        )
                    else:
                        extra_kw = {"action_url": resolved_action_url} if resolved_action_url else {}
                        await send_fn(
                            channel,
                            webhook_url=webhook_url,
                            bot_token=bot_token,
                            chat_id=chat_id,
                            signing_secret=signing_secret,
                            event=event,
                            title=title,
                            summary=summary,
                            run_id=run_id,
                            site=site,
                            status=status,
                            **extra_kw,
                        )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                detail = str(exc) if isinstance(exc, NotificationError) else "通知发送失败"
                self._notify_result(event, False, detail)
                return
            self._notify_result(event, True, "feishu_app" if is_feishu_app else channel)

        task = loop.create_task(_deliver())
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    async def send_test(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        """Validate and send a synchronous test notification; raises ``NotificationError`` on failure."""
        try:
            saved = self._config_loader()
            if not isinstance(saved, dict):
                saved = {}
            ov = override if isinstance(override, dict) else {}

            saved_channel = str(saved.get("channel") or DEFAULT_NOTIFICATION_CHANNEL).strip().lower()
            raw_target_channel = ov.get("channel")
            target_channel = normalize_channel(
                str(raw_target_channel)
                if raw_target_channel is not None and str(raw_target_channel).strip()
                else saved_channel
            )
            same_channel = target_channel == saved_channel

            ov_webhook = str(ov.get("webhook_url") or "").strip()
            ov_secret = str(ov.get("signing_secret") or "").strip()
            ov_token = str(ov.get("bot_token") or "").strip()
            if "telegram_chat_id" in ov:
                ov_chat_id = str(ov.get("telegram_chat_id") or "").strip()
            else:
                ov_chat_id = str(ov.get("chat_id") or "").strip()

            ov_feishu_mode = (
                str(ov.get("feishu_mode") or "").strip().lower()
                if "feishu_mode" in ov and ov.get("feishu_mode") is not None
                else (str(saved.get("feishu_mode") or "webhook").strip().lower() if same_channel else "webhook")
            )
            if target_channel == "feishu" and ov_feishu_mode == "app":
                from .feishu_app import (
                    build_notification_card,
                    normalize_feishu_domain,
                    normalize_feishu_receive_id_type,
                )

                saved_domain = str(saved.get("feishu_domain") or "lark").strip().lower() if same_channel else "lark"
                saved_app_id = str(saved.get("feishu_app_id") or "").strip() if same_channel else ""
                saved_recv_type = (
                    str(saved.get("feishu_receive_id_type") or "open_id").strip().lower() if same_channel else "open_id"
                )
                saved_recv_id = str(saved.get("feishu_receive_id") or "").strip() if same_channel else ""

                eff_domain = normalize_feishu_domain(str(ov.get("feishu_domain") or saved_domain))
                eff_app_id = str(ov.get("feishu_app_id") or saved_app_id).strip()
                eff_recv_type = normalize_feishu_receive_id_type(
                    str(ov.get("feishu_receive_id_type") or saved_recv_type)
                )
                eff_recv_id = str(ov.get("feishu_receive_id") or saved_recv_id).strip()
                ov_app_secret = str(ov.get("feishu_app_secret") or "").strip()

                # Never reuse a saved app_secret with a different app_id or domain.
                if ov_app_secret:
                    eff_app_secret = ov_app_secret
                elif same_channel and eff_app_id == saved_app_id and eff_domain == saved_domain:
                    if saved.get("feishu_app_secret_unreadable"):
                        raise NotificationError(
                            "已保存的飞书/Lark App Secret 无法解密，请重新填写或清除",
                            code="SECRET_UNREADABLE",
                        )
                    eff_app_secret = str(saved.get("feishu_app_secret") or "").strip()
                else:
                    eff_app_secret = ""

                test_card = build_notification_card(
                    event="test",
                    title="Jinghong 通知测试",
                    summary="这是一条来自 Jinghong 的飞书/Lark 交互卡片测试通知。配置长连接或 HTTP 回调后，审批通知将支持卡片内一键处理。",
                    status="ok",
                )
                app_client = self._get_feishu_app_client()
                result = await app_client.send_card(
                    domain=eff_domain,
                    app_id=eff_app_id,
                    app_secret=eff_app_secret,
                    receive_id_type=eff_recv_type,
                    receive_id=eff_recv_id,
                    card=test_card,
                )
                self._notify_result("test", True, "feishu_app")
                return result

            if same_channel:
                if target_channel == "telegram":
                    if not ov_token and saved.get("bot_token_unreadable"):
                        raise NotificationError(
                            "已保存的 Bot Token 无法解密，请重新填写或清除", code="SECRET_UNREADABLE"
                        )
                    webhook_url = ""
                    signing_secret = ""
                    bot_token = ov_token or str(saved.get("bot_token") or "")
                    chat_id = ov_chat_id or str(saved.get("telegram_chat_id") or saved.get("chat_id") or "")
                else:
                    if not ov_webhook and saved.get("webhook_url_unreadable"):
                        raise NotificationError(
                            "已保存的 Webhook 地址无法解密，请重新填写或清除", code="SECRET_UNREADABLE"
                        )
                    saved_webhook = str(saved.get("webhook_url") or "")
                    webhook_url = ov_webhook or saved_webhook
                    # Never bind an old saved signing_secret to a different override webhook_url.
                    if ov_webhook:
                        ov_norm = normalize_webhook_url(ov_webhook)
                        saved_norm = ""
                        if saved_webhook:
                            try:
                                saved_norm = normalize_webhook_url(saved_webhook)
                            except NotificationError:
                                saved_norm = ""
                        if ov_norm != saved_norm:
                            signing_secret = ov_secret
                        else:
                            if (
                                not ov_secret
                                and target_channel in ("generic", "feishu", "dingtalk")
                                and saved.get("signing_secret_unreadable")
                            ):
                                raise NotificationError(
                                    "已保存的签名密钥无法解密，请重新填写或清除", code="SECRET_UNREADABLE"
                                )
                            signing_secret = ov_secret or str(saved.get("signing_secret") or "")
                    else:
                        if (
                            not ov_secret
                            and target_channel in ("generic", "feishu", "dingtalk")
                            and saved.get("signing_secret_unreadable")
                        ):
                            raise NotificationError(
                                "已保存的签名密钥无法解密，请重新填写或清除", code="SECRET_UNREADABLE"
                            )
                        signing_secret = ov_secret or str(saved.get("signing_secret") or "")
                    bot_token = ""
                    chat_id = ""
            else:
                # Never inherit saved credentials from a different channel.
                webhook_url = ov_webhook
                signing_secret = ov_secret
                bot_token = ov_token
                chat_id = ov_chat_id

            send_fn = self._sender or send_notification
            result = await send_fn(
                target_channel,
                webhook_url=webhook_url,
                bot_token=bot_token,
                chat_id=chat_id,
                signing_secret=signing_secret,
                event="test",
                title="Jinghong 通知测试",
                summary="这是一条来自 Jinghong 的测试通知，用于验证推送渠道连通性。",
                run_id="",
                site="",
                status="ok",
            )
        except NotificationError as exc:
            self._notify_result("test", False, str(exc))
            raise
        except Exception:
            err = NotificationError("通知发送失败", code="DELIVERY_FAILED")
            self._notify_result("test", False, str(err))
            raise err from None

        self._notify_result("test", True, target_channel)
        return result

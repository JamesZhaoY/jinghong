"""Pure stdlib validation & normalization helpers for mailbox tags and site usage tracking.

Design principles:
- `mail_tags` are user-managed organizational labels (never a uniqueness boundary).
- `mail_site_usages` are system-maintained facts scoped to `(email, site_key, purpose)`.
- `site_key` only accepts structured hostnames or bare HTTP(S) origins (no path, query,
  fragment, credentials, IPs, localhost, or invalid labels).
"""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
from typing import Final

TAG_COLORS: Final[tuple[str, ...]] = (
    "slate",
    "blue",
    "teal",
    "emerald",
    "amber",
    "orange",
    "rose",
    "violet",
)

SYSTEM_TAG_PREFER_ID: Final[str] = "tag_sys_prefer"
SYSTEM_TAG_PAUSE_ID: Final[str] = "tag_sys_pause"
SYSTEM_TAG_PREFER_NAME: Final[str] = "优先使用"
SYSTEM_TAG_PAUSE_NAME: Final[str] = "暂停使用"

MAX_TAG_NAME_LEN: Final[int] = 40
MAX_TAGS_PER_BATCH: Final[int] = 20
MAX_EMAILS_PER_BATCH: Final[int] = 500
MAX_USAGE_NOTE_LEN: Final[int] = 300
MAX_USAGE_EVIDENCE_LEN: Final[int] = 500
MAX_PURPOSE_LEN: Final[int] = 32

VALID_USAGE_STATUSES: Final[tuple[str, ...]] = ("reserved", "registered", "unknown", "failed")
ACTIVE_USAGE_STATUSES: Final[tuple[str, ...]] = ("reserved", "registered", "unknown")

_WHITESPACE_RE = re.compile(r"\s+")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PURPOSE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# Common multi-part public suffixes that must never be accepted alone as a `site_key`
# (and prevent naive last-two-segment truncation from corrupting hosts like `foo.co.uk`).
_MULTI_PART_PUBLIC_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "net.uk",
        "com.cn",
        "net.cn",
        "org.cn",
        "gov.cn",
        "edu.cn",
        "com.hk",
        "com.tw",
        "co.jp",
        "ne.jp",
        "or.jp",
        "go.jp",
        "ac.jp",
        "co.kr",
        "com.au",
        "net.au",
        "org.au",
        "co.nz",
        "com.br",
        "com.mx",
        "co.in",
        "com.sg",
        "co.za",
        "eu.org",
    }
)
_LOCAL_SUFFIXES: Final[tuple[str, ...]] = (".localhost", ".local", ".internal", ".home.arpa", ".lan")


class MailSiteUsageConflictError(ValueError):
    """Raised when an email is already actively reserved/registered/unknown for `(site_key, purpose)`."""

    def __init__(self, message: str, *, email: str = "", site_key: str = "", purpose: str = "", existing_status: str = "") -> None:
        super().__init__(message)
        self.email = email
        self.site_key = site_key
        self.purpose = purpose
        self.existing_status = existing_status


def validate_tag_color(raw: str | None) -> str:
    color = str(raw or "slate").strip().lower()
    if not color:
        return "slate"
    if color not in TAG_COLORS:
        raise ValueError(f"不支持的标签颜色：{color}（可选：{', '.join(TAG_COLORS)}）")
    return color


def normalize_tag_name(raw: str) -> tuple[str, str]:
    """Return `(name_norm, display_name)` after trimming & collapsing internal whitespace."""
    if not isinstance(raw, str):
        raise ValueError("标签名称必须是字符串")
    if _CTRL_CHAR_RE.search(raw):
        raise ValueError("标签名称不能包含控制字符")
    display = _WHITESPACE_RE.sub(" ", raw.strip())
    if not display:
        raise ValueError("标签名称不能为空")
    if len(display) > MAX_TAG_NAME_LEN:
        raise ValueError(f"标签名称长度不能超过 {MAX_TAG_NAME_LEN} 个字符")
    return display.casefold(), display


def normalize_purpose(raw: str | None) -> str:
    val = str(raw if raw is not None else "register").strip().lower()
    if not val:
        return "register"
    if not _PURPOSE_RE.fullmatch(val):
        raise ValueError(f"无效的用途标识：{raw}（仅允许小写字母、数字、下划线或短横线，最长 {MAX_PURPOSE_LEN} 位）")
    return val


def normalize_usage_status(raw: str) -> str:
    val = str(raw or "").strip().lower()
    if val not in VALID_USAGE_STATUSES:
        raise ValueError(f"无效的注册状态：{raw}（仅支持 reserved / registered / unknown / failed）")
    return val


def normalize_site_key(raw: str) -> str:
    """Strictly normalize a trusted structured origin or hostname to a canonical ASCII `site_key`.

    Accepts:
    - Bare hostname (e.g. `example.com`, `www.example.co.uk`, `app.example.com`)
    - Bare HTTP(S) origin with optional trailing `/` (e.g. `https://www.example.com/`)

    Rejects paths, query strings, fragments, userinfo credentials, ports on bare hostnames,
    empty strings, whitespace, IP literals, localhost/local domains, single-label hosts,
    and bare multi-part public suffixes like `co.uk`.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("site_key 不能为空")
    if _CTRL_CHAR_RE.search(text) or any(ch.isspace() for ch in text):
        raise ValueError(f"site_key 不能包含空白或控制字符：{raw}")

    host_raw = ""
    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"site_key 仅支持 http/https origin：{raw}")
        if parsed.username or parsed.password or "@" in parsed.netloc:
            raise ValueError("site_key 不能包含账号或密码信息")
        if parsed.query or parsed.fragment or "?" in text or "#" in text:
            raise ValueError("site_key 不能包含查询参数或片段")
        if parsed.path not in ("", "/"):
            raise ValueError("site_key 不能包含路径，请提交纯 origin 或 hostname")
        host_raw = parsed.hostname or ""
    else:
        if any(sep in text for sep in ("/", "?", "#", "@", "\\", ":")):
            raise ValueError("site_key 不能包含路径、查询参数、端口或账号信息")
        host_raw = text

    if not host_raw:
        raise ValueError(f"site_key 域名无效：{raw}")

    host_stripped = host_raw.rstrip(".")
    if not host_stripped or host_stripped.startswith("."):
        raise ValueError(f"site_key 域名无效：{raw}")

    try:
        ascii_host = host_stripped.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError(f"site_key 域名编码无效：{raw}") from exc

    if len(ascii_host) > 253:
        raise ValueError(f"site_key 域名过长：{raw}")

    # Reject IP literals (both IPv4 and IPv6).
    try:
        ipaddress.ip_address(ascii_host)
        raise ValueError(f"site_key 不支持 IP 地址：{raw}")
    except ValueError as exc:
        if "不支持 IP 地址" in str(exc):
            raise

    if ascii_host == "localhost" or any(ascii_host.endswith(suf) for suf in _LOCAL_SUFFIXES):
        raise ValueError(f"site_key 不支持本地地址：{raw}")

    # Strip common leading `www.` only when remaining host is still a valid multi-label domain.
    if ascii_host.startswith("www."):
        candidate = ascii_host[4:]
        if "." in candidate and candidate not in _MULTI_PART_PUBLIC_SUFFIXES:
            ascii_host = candidate

    labels = ascii_host.split(".")
    if len(labels) < 2:
        raise ValueError(f"site_key 必须是有效域名（至少包含两段）：{raw}")
    for lbl in labels:
        if not lbl or not _LABEL_RE.fullmatch(lbl):
            raise ValueError(f"site_key 包含无效域名标签：{raw}")
    if labels[-1].isdigit():
        raise ValueError(f"site_key 不支持纯数字顶级域或 IP：{raw}")
    if ascii_host in _MULTI_PART_PUBLIC_SUFFIXES:
        raise ValueError(f"site_key 不能仅为公共后缀：{raw}")
    return ascii_host


def try_parse_legacy_scope_to_site_key(target_scope: str) -> str:
    """Best-effort mapping for legacy `target_scope` values.

    Returns canonical `site_key` only when `target_scope` strictly validates as a structured
    domain or bare origin; arbitrary natural language returns `""` so legacy scopes never
    masquerade as verified domains.
    """
    raw = str(target_scope or "").strip()
    if not raw:
        return ""
    try:
        return normalize_site_key(raw)
    except ValueError:
        return ""


def is_pause_tag_norm(name_norm: str, tag_id: str = "") -> bool:
    return tag_id == SYSTEM_TAG_PAUSE_ID or name_norm == SYSTEM_TAG_PAUSE_NAME.casefold()


def is_prefer_tag_norm(name_norm: str, tag_id: str = "") -> bool:
    return tag_id == SYSTEM_TAG_PREFER_ID or name_norm == SYSTEM_TAG_PREFER_NAME.casefold()

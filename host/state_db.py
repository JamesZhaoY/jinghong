"""SQLite state ledger + owner-only (0600) secrets vault on the Host Plane."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .bank_card import (
    build_bank_card_info,
    extract_bank_card_redact_variants,
    mask_bank_card_summary,
    parse_bank_card_secret,
    serialize_bank_card_secret,
)
from .budget import normalize_budget_limits, resolve_context_window
from .cf_temp_email import (
    DEFAULT_LOCAL_PART_LEN,
    CfTempEmailError,
    extract_base_url_host,
    normalize_cf_email_base_url,
    normalize_domain_name,
)
from .document_parser import (
    TEMPLATE_SITE_EN,
    TEMPLATE_SITE_ZH,
    TEMPLATE_SUMMARY_EN,
    TEMPLATE_SUMMARY_ZH,
    TEMPLATE_TITLE_EN,
    TEMPLATE_TITLE_ZH,
    find_archive_secret_hit,
    find_local_evidence_paths,
    normalize_document_site,
    validate_document_fields,
)
from .mail_site_usage import (
    ACTIVE_USAGE_STATUSES,
    MAX_EMAILS_PER_BATCH,
    MAX_TAGS_PER_BATCH,
    MAX_USAGE_EVIDENCE_LEN,
    MAX_USAGE_NOTE_LEN,
    SYSTEM_TAG_PAUSE_ID,
    SYSTEM_TAG_PAUSE_NAME,
    SYSTEM_TAG_PREFER_ID,
    SYSTEM_TAG_PREFER_NAME,
    MailSiteUsageConflictError,
    normalize_purpose,
    normalize_site_key,
    normalize_tag_name,
    normalize_usage_status,
    try_parse_legacy_scope_to_site_key,
    validate_tag_color,
)
from .source_params import (
    infer_language_from_filename,
    inspect_source_parameters,
    normalize_source_filename,
    validate_source_fields,
)
from .llm_gateway import (
    DEFAULT_MAX_TOKENS,
    normalize_reasoning_effort_token,
    normalize_reasoning_efforts,
    resolve_max_tokens,
)
from .feishu_app import (
    DEFAULT_FEISHU_CALLBACK_MODE,
    DEFAULT_FEISHU_DOMAIN,
    DEFAULT_FEISHU_MODE,
    DEFAULT_FEISHU_RECEIVE_ID_TYPE,
    normalize_feishu_allowed_open_ids,
    normalize_feishu_callback_mode,
    normalize_feishu_domain,
    normalize_feishu_mode,
    normalize_feishu_receive_id_type,
    validate_feishu_app_id,
    validate_feishu_receive_id,
)
from .log_utils import _redact as redact_log_patterns
from .notifications import (
    DEFAULT_NOTIFICATION_CHANNEL,
    DEFAULT_NOTIFICATION_EVENTS,
    SIGNING_CHANNELS,
    mask_webhook_url,
    normalize_channel,
    normalize_events,
    normalize_public_base_url,
    normalize_webhook_url,
    validate_telegram_chat_id,
    validate_telegram_token,
)
from .totp import parse_totp_input
from .yescaptcha import DEFAULT_API_BASE as YESCAPTCHA_DEFAULT_API_BASE, normalize_api_base as normalize_yescaptcha_api_base

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("WORKBENCH_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
SANDBOX_HOST_ROOT = DATA_DIR / "sandbox_root"
DB_PATH = DATA_DIR / "host_state.db"
SECRETS_PATH = DATA_DIR / "secrets.json"
VAULT_KEY_ENV = "JINGHONG_VAULT_KEY"
VAULT_KEY_FILENAME = "vault.key"
VAULT_PREFIX = "v1:"
VAULT_TAG_LEN = 16
VAULT_NONCE_LEN = 16


SUPPORTED_PROXY_PROTOCOLS = ("http", "https", "socks5", "socks5h", "socks4", "socks4a")
_UUID_CLIENT_RE = re.compile(r"^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$", re.IGNORECASE)
_EMAIL_BASIC_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


MIN_REDACT_SECRET_LEN = 4
AUDIT_MIN_REDACT_SECRET_LEN = 6
_OTPAUTH_URI_RE = re.compile(r"(?i)otpauth://[^\s\"'<>]+")
_BASE32_ONLY_RE = re.compile(r"^[A-Z2-7]+=*$")

DEFAULT_ICLOUD_PRIME_URL = "http://127.0.0.1:8081"
_ICLOUD_PRIME_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_ICLOUD_PRIME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_OR_HEX_LABEL_RE = re.compile(r"^(?:\d+|0x[0-9a-f]+)$")
_ICLOUD_PRIME_BLOCKED_HOSTS = frozenset(
    {
        "sandbox",
        "proxy-gateway",
        "workbench",
        "caddy",
        "redis",
        "postgres",
        "metadata.google.internal",
        "metadata",
    }
)


_ICLOUD_PRIME_BLOCKED_IPS = frozenset({ipaddress.ip_address("100.100.100.200")})


def _is_blocked_prime_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_prime_ip(ip.ipv4_mapped)
    return bool(ip in _ICLOUD_PRIME_BLOCKED_IPS or ip.is_link_local or ip.is_unspecified or ip.is_multicast)


def normalize_icloud_prime_url(raw: str) -> str:
    """Validate and normalize an iCloud Prime base URL (allows loopback, LAN, and public http/https)."""
    if not isinstance(raw, str):
        raise ValueError("iCloud Prime 服务地址格式无效")
    url = raw.strip()
    if not url:
        raise ValueError("iCloud Prime 服务地址不能为空")
    if _ICLOUD_PRIME_CONTROL_OR_SPACE_RE.search(url):
        raise ValueError("iCloud Prime 服务地址不能包含空白或控制字符")
    if "?" in url or "#" in url:
        raise ValueError("iCloud Prime 服务地址不能包含查询参数或锚点")

    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise ValueError("iCloud Prime 服务地址格式无效") from None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("iCloud Prime 服务地址仅支持 http:// 或 https:// 协议")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("iCloud Prime 服务地址不能包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise ValueError("iCloud Prime 服务地址不能包含查询参数或锚点")

    try:
        port = parsed.port
    except ValueError:
        raise ValueError("iCloud Prime 服务地址端口无效") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("iCloud Prime 服务地址端口无效")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host:
        raise ValueError("iCloud Prime 服务地址缺少有效主机名")
    if host in _ICLOUD_PRIME_BLOCKED_HOSTS or (host.endswith(".internal") and host != "host.docker.internal"):
        raise ValueError("iCloud Prime 服务地址禁止指向容器内网侧车或云元数据主机")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if any(not _ICLOUD_PRIME_LABEL_RE.fullmatch(lbl) for lbl in labels):
            raise ValueError("iCloud Prime 服务主机名格式无效") from None
        if all(_NUMERIC_OR_HEX_LABEL_RE.fullmatch(lbl) for lbl in labels):
            raise ValueError("iCloud Prime 服务主机名不支持非标准数字/十六进制 IP 写法") from None
        host_for_netloc = host
    else:
        if _is_blocked_prime_ip(ip):
            raise ValueError("iCloud Prime 服务地址禁止指向链路本地、云元数据或未指定 IP")
        host_for_netloc = f"[{host}]" if ":" in host else host

    default_port = 443 if scheme == "https" else 80
    netloc = f"{host_for_netloc}:{port}" if (port is not None and port != default_port) else host_for_netloc
    clean_path = (parsed.path or "").rstrip("/")
    return urllib.parse.urlunsplit((scheme, netloc, clean_path, "", "")).rstrip("/")


def validate_icloud_prime_token(raw: str) -> str:
    """Validate an optional iCloud Prime Bearer token for safe HTTP header use."""
    clean = (raw or "").strip()
    if not clean:
        return ""
    if not clean.isascii() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean):
        raise ValueError("iCloud Prime 访问令牌包含非法控制字符或非 ASCII 字符")
    return clean


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***"
    if len(s) <= 14:
        return f"{s[:2]}...{s[-2:]}"
    return f"{s[:4]}...{s[-4:]}"


MAX_PROVIDER_API_KEYS = 64


def validate_provider_api_keys(keys: list[str]) -> list[str]:
    if len(keys) > MAX_PROVIDER_API_KEYS:
        raise ValueError(f"单个供应商最多配置 {MAX_PROVIDER_API_KEYS} 个 API Key")
    for k in keys:
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in k):
            raise ValueError("API Key 包含非法空白、控制字符或非 ASCII 字符")
    return keys


def parse_api_keys(raw: Any) -> list[str]:
    """Parse one or more API keys from a newline/comma/semicolon string or sequence, preserving order."""
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, (list, tuple)):
        for part in raw:
            items.extend(parse_api_keys(part))
    else:
        text = str(raw).strip()
        if text:
            for token in re.split(r"[\r\n,;]+", text):
                cleaned = token.strip()
                if cleaned:
                    items.append(cleaned)
    deduped: list[str] = []
    seen: set[str] = set()
    for k in items:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return deduped


def mask_totp_secret(val: str) -> str:
    """Compact mask for TOTP seeds so standard 80-bit Base32 seeds never lose >10 bits of entropy."""
    s = (val or "").strip()
    if not s:
        return ""
    if s.lower().startswith("otpauth://"):
        return "otpauth://••••"
    if len(s) >= 8:
        return f"{s[:2]}••••"
    return "••••••"


def _extract_totp_seed_variants(raw: str) -> list[str]:
    """Extract raw & canonical Base32 seed variants from otpauth:// URIs or formatted TOTP seeds."""
    extra: list[str] = []
    candidates: list[str] = []
    stripped = raw.strip()
    if stripped.lower().startswith("otpauth://"):
        try:
            parsed = urllib.parse.urlsplit(stripped)
            params = {k.lower(): v for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
            for sv in params.get("secret", []):
                if sv and sv.strip():
                    candidates.append(sv.strip())
        except ValueError:
            pass
    elif any(ch in stripped for ch in (" ", "-", "\t")) or stripped != stripped.upper():
        compact = "".join(stripped.split()).replace("-", "").upper()
        if len(compact) >= 16 and _BASE32_ONLY_RE.fullmatch(compact):
            candidates.append(stripped)

    for cand in candidates:
        compact = "".join(cand.split()).replace("-", "").upper()
        unpadded = compact.rstrip("=")
        for form in (cand, compact, unpadded, compact.lower(), unpadded.lower()):
            if len(form) >= 8 and form not in extra:
                extra.append(form)
        try:
            cfg = parse_totp_input(cand)
            if cfg.secret_b32 not in extra:
                extra.append(cfg.secret_b32)
            low = cfg.secret_b32.lower()
            if low not in extra:
                extra.append(low)
        except ValueError:
            pass
    return extra


def _secret_variants(secret: str, *, min_len: int = MIN_REDACT_SECRET_LEN) -> list[str]:
    """Return raw, TOTP-extracted, and common transport-encoded forms of a secret worth scrubbing."""
    raw = str(secret or "")
    if len(raw) < min_len:
        return []
    bases: list[str] = [raw]
    for extra in _extract_totp_seed_variants(raw):
        if len(extra) >= min_len and extra not in bases:
            bases.append(extra)
    for extra in extract_bank_card_redact_variants(raw):
        if len(extra) >= min_len and extra not in bases:
            bases.append(extra)
    seen: list[str] = []
    for base in bases:
        if base not in seen:
            seen.append(base)
        for candidate in (
            urllib.parse.quote(base, safe=""),
            urllib.parse.quote_plus(base),
            json.dumps(base, ensure_ascii=False)[1:-1],
            json.dumps(base, ensure_ascii=True)[1:-1],
            base64.b64encode(base.encode("utf-8")).decode("ascii"),
        ):
            if len(candidate) >= min_len and candidate not in seen:
                seen.append(candidate)
    return seen


def redact_secret_values(
    value: Any,
    secret_pairs: list[tuple[str, str]],
    *,
    min_len: int = MIN_REDACT_SECRET_LEN,
    apply_patterns: bool = False,
) -> Any:
    """Recursively replace plaintext/encoded secrets with opaque `{{vault:...}}` placeholders."""
    return build_secret_redactor(secret_pairs, min_len=min_len, apply_patterns=apply_patterns)(value)


def build_secret_redactor(
    secret_pairs: list[tuple[str, str]],
    *,
    min_len: int = MIN_REDACT_SECRET_LEN,
    apply_patterns: bool = False,
) -> Callable[[Any], Any]:
    replacements: list[tuple[str, str]] = []
    for entry_id, secret in secret_pairs:
        token = f"{{{{vault:{entry_id}}}}}" if entry_id else "{{vault:redacted}}"
        for variant in _secret_variants(secret, min_len=min_len):
            replacements.append((variant, token))
    replacements.sort(key=lambda item: len(item[0]), reverse=True)

    def _scrub_str(text: str) -> str:
        out = text
        for needle, token in replacements:
            if needle in out:
                out = out.replace(needle, token)
        if apply_patterns:
            out = _OTPAUTH_URI_RE.sub("otpauth://[redacted]", out)
            out = redact_log_patterns(out)
        return out

    _PROPOSAL_SENSITIVE_KEYS = (
        "secret",
        "_raw",
        "card_number",
        "card_cvv",
        "cvv",
        "cvc",
        "security_code",
        "pan",
    )

    def _scrub_proposal_args_str(raw_args: str) -> str:
        try:
            parsed = json.loads(raw_args)
        except Exception:
            # Fail closed on malformed/truncated JSON arguments of vault_propose_credential
            return "{{vault:redacted}}"
        if isinstance(parsed, dict):
            changed = False
            for sk in _PROPOSAL_SENSITIVE_KEYS:
                if parsed.get(sk):
                    parsed[sk] = "{{vault:redacted}}"
                    changed = True
            scrubbed = _walk(parsed)
            if changed or scrubbed != parsed:
                return json.dumps(scrubbed, ensure_ascii=False)
            return _scrub_str(raw_args)
        return "{{vault:redacted}}"

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _scrub_str(node)
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            fn_obj = node.get("function") if isinstance(node.get("function"), dict) else None
            is_proposal_call = (
                node.get("name") == "vault_propose_credential"
                or node.get("tool") == "vault_propose_credential"
                or (fn_obj is not None and fn_obj.get("name") == "vault_propose_credential")
            )
            out: dict[str, Any] = {}
            for k, v in node.items():
                if is_proposal_call and k == "arguments" and isinstance(v, dict):
                    out[k] = {
                        ak: ("{{vault:redacted}}" if ak in _PROPOSAL_SENSITIVE_KEYS and av else _walk(av))
                        for ak, av in v.items()
                    }
                elif is_proposal_call and k == "arguments" and isinstance(v, str):
                    out[k] = _scrub_proposal_args_str(v)
                elif is_proposal_call and k == "function" and isinstance(v, dict):
                    fn = dict(v)
                    if isinstance(fn.get("arguments"), str):
                        fn["arguments"] = _scrub_proposal_args_str(fn["arguments"])
                    elif isinstance(fn.get("arguments"), dict):
                        fn["arguments"] = {
                            ak: ("{{vault:redacted}}" if ak in _PROPOSAL_SENSITIVE_KEYS and av else _walk(av))
                            for ak, av in fn["arguments"].items()
                        }
                    out[k] = fn
                else:
                    out[k] = _walk(v)
            return out
        return node

    return _walk


def _protect_hitl_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    protected = messages
    pending: set[str] = set()
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            pending.clear()
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict) or call.get("name") != "browser_wait_for_human":
                    continue
                args = call.get("arguments")
                if isinstance(args, dict) and args.get("secret") and call.get("id"):
                    pending.add(str(call["id"]))
        if message.get("role") != "tool" or str(message.get("tool_call_id")) not in pending:
            continue
        content = message.get("content")
        try:
            result = json.loads(content) if isinstance(content, str) else content
        except ValueError:
            result = None
        if isinstance(result, dict) and not {"operator_note", "custom_text", "selected"}.intersection(result):
            continue
        if protected is messages:
            protected = list(messages)
        protected[index] = {**message, "content": '{"secret_redacted":true}'}
    return protected


def parse_proxy_pool_line(raw_line: str, default_protocol: str = "socks5h") -> dict[str, Any] | None:
    """Parse a flexible multi-protocol proxy line into `{kind, protocol, label, secret_url, masked}`."""
    line = (raw_line or "").strip()
    if not line or line.startswith("#"):
        return None

    remark = ""
    if " #" in line:
        line, remark = line.split(" #", 1)
        line, remark = line.strip(), remark.strip()

    proto_def = default_protocol.lower().strip()
    if proto_def not in SUPPORTED_PROXY_PROTOCOLS:
        proto_def = "socks5h"

    # Optional backward compatibility with GhostProxies ledger line or bare gp_* token
    if "----" in line:
        parts = [p.strip() for p in line.split("----") if p.strip()]
        gp_match = next((p for p in parts if p.startswith("gp_")), "")
        if gp_match:
            lbl = remark or (parts[0] if "@" in parts[0] else f"GP-{gp_match[:10]}")
            return {
                "kind": "ghostproxies_key",
                "protocol": "socks5h",
                "label": lbl[:80],
                "secret": gp_match,
                "masked": mask_secret(gp_match),
            }
    if line.startswith("gp_") and "://" not in line and ":" not in line:
        tok = line.split()[0]
        return {
            "kind": "ghostproxies_key",
            "protocol": "socks5h",
            "label": (remark or f"GP ({tok[:10]})")[:80],
            "secret": tok,
            "masked": mask_secret(tok),
        }

    # 1. Explicit protocol URI: http://, https://, socks5://, socks5h://, socks4://, socks4a://
    if "://" in line:
        try:
            sp = urllib.parse.urlsplit(line)
            scheme = sp.scheme.lower()
            port_val = sp.port
        except ValueError:
            return None
        if scheme not in SUPPORTED_PROXY_PROTOCOLS or not sp.hostname or not port_val:
            return None
        host_port = f"{sp.hostname}:{port_val}"
        lbl = remark or host_port
        masked_netloc = f"{sp.username}:***@{host_port}" if (sp.username or sp.password) else host_port
        return {
            "kind": "custom_url",
            "protocol": scheme,
            "label": lbl[:80],
            "secret": line,
            "masked": f"{scheme}://{masked_netloc}",
        }

    # 2. host:port or host:port:user:pass (checked before '@' so '@' inside passwords works cleanly)
    segs = line.split(":")
    if len(segs) == 2 and segs[0].strip() and "@" not in segs[0] and segs[1].strip().isdigit():
        host, port_s = segs[0].strip(), segs[1].strip()
        port_n = int(port_s)
        if not (1 <= port_n <= 65535):
            return None
        url = f"{proto_def}://{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": url,
            "masked": url,
        }

    if len(segs) >= 4 and segs[0].strip() and "@" not in segs[0] and segs[1].strip().isdigit():
        host, port_s = segs[0].strip(), segs[1].strip()
        port_n = int(port_s)
        if not (1 <= port_n <= 65535):
            return None
        user = segs[2]
        pwd = ":".join(segs[3:])
        u_enc = urllib.parse.quote(user, safe="")
        p_enc = urllib.parse.quote(pwd, safe="")
        url = f"{proto_def}://{u_enc}:{p_enc}@{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": url,
            "masked": f"{proto_def}://{user}:***@{host}:{port_n}",
        }

    # 3. user:pass@host:port (without scheme; split on last '@' so '@' inside password works)
    if "@" in line:
        creds_part, host_port_part = line.rsplit("@", 1)
        if ":" not in host_port_part:
            return None
        h_raw, p_raw = host_port_part.rsplit(":", 1)
        host = h_raw.strip()
        if not host or not p_raw.strip().isdigit():
            return None
        port_n = int(p_raw.strip())
        if not (1 <= port_n <= 65535):
            return None
        if ":" in creds_part:
            u_raw, pwd_raw = creds_part.split(":", 1)
        else:
            u_raw, pwd_raw = creds_part, ""
        u_enc = urllib.parse.quote(u_raw, safe="")
        p_enc = urllib.parse.quote(pwd_raw, safe="")
        candidate = f"{proto_def}://{u_enc}:{p_enc}@{host}:{port_n}" if pwd_raw else f"{proto_def}://{u_enc}@{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": candidate,
            "masked": f"{proto_def}://{u_raw or '***'}:***@{host}:{port_n}",
        }

    return None


class HostStateStore:
    """Thread-safe SQLite database and 0600 file secret store (secrets never enter sandbox)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.sandbox_root = self.data_dir / "sandbox_root"
        self.db_path = self.data_dir / "host_state.db"
        self.mail_vault_path = self.data_dir / "mail_vault.db"
        self.secrets_path = self.data_dir / "secrets.json"
        self.vault_key_path = self.data_dir / VAULT_KEY_FILENAME
        self._lock = threading.RLock()

        self.data_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("workspace", "tmp", "artifacts"):
            (self.sandbox_root / sub).mkdir(parents=True, exist_ok=True)

        self._vault_master_key = self._load_vault_key()
        self._init_secrets_file()
        self._migrate_plaintext_yescaptcha_key()
        self._migrate_plaintext_icloud_prime_token()
        self._migrate_plaintext_provider_keys()
        self._init_db()
        self._init_mail_vault()

    # --- Vault encryption (stdlib-only HMAC-SHA256 counter stream) ---
    def _load_vault_key(self) -> bytes:
        """Resolve the vault master key: `JINGHONG_VAULT_KEY` (hex/base64) → `data/vault.key` (0600)."""
        raw = (os.environ.get(VAULT_KEY_ENV) or "").strip()
        if raw:
            return self._decode_vault_key(raw)
        with self._lock:
            if not self.vault_key_path.exists():
                tmp = self.vault_key_path.with_suffix(".key.tmp")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(secrets.token_bytes(32))
                os.replace(str(tmp), str(self.vault_key_path))
            os.chmod(self.vault_key_path, 0o600)
            key = self.vault_key_path.read_bytes()
        if len(key) != 32:
            raise ValueError(f"{self.vault_key_path} 内容非法：需要 32 字节主密钥")
        return key

    @staticmethod
    def _decode_vault_key(raw: str) -> bytes:
        """Accept a 64-char hex string or a base64-encoded 32-byte key."""
        if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            return bytes.fromhex(raw)
        try:
            key = base64.b64decode(raw, validate=True)
        except Exception as exc:
            raise ValueError(f"{VAULT_KEY_ENV} 需为 64 位 hex 或 base64 编码的 32 字节密钥") from exc
        if len(key) != 32:
            raise ValueError(f"{VAULT_KEY_ENV} 需为 64 位 hex 或 base64 编码的 32 字节密钥")
        return key

    def _vault_subkeys(self) -> tuple[bytes, bytes]:
        enc_key = hmac.new(self._vault_master_key, b"jinghong-vault-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(self._vault_master_key, b"jinghong-vault-mac-v1", hashlib.sha256).digest()
        return enc_key, mac_key

    def encrypt_secret(self, plaintext: str) -> str:
        """Encrypt to `v1:` + base64(nonce ‖ ciphertext ‖ tag); empty input stays empty."""
        if not plaintext:
            return ""
        enc_key, mac_key = self._vault_subkeys()
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(VAULT_NONCE_LEN)
        out = bytearray()
        for block_idx in range((len(data) + 31) // 32):
            stream = hmac.new(
                enc_key, nonce + block_idx.to_bytes(8, "big"), hashlib.sha256
            ).digest()
            chunk = data[block_idx * 32 : (block_idx + 1) * 32]
            out.extend(b ^ k for b, k in zip(chunk, stream))
        ciphertext = bytes(out)
        tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()[:VAULT_TAG_LEN]
        return VAULT_PREFIX + base64.b64encode(nonce + ciphertext + tag).decode("ascii")

    def decrypt_secret(self, token: str) -> str:
        """Reverse `encrypt_secret`; any tampering or malformed input raises ValueError."""
        raw = (token or "").strip()
        if not raw:
            return ""
        if not raw.startswith(VAULT_PREFIX):
            raise ValueError("密文格式不受支持")
        try:
            blob = base64.b64decode(raw[len(VAULT_PREFIX) :], validate=True)
        except Exception as exc:
            raise ValueError("密文解码失败") from exc
        if len(blob) < VAULT_NONCE_LEN + VAULT_TAG_LEN:
            raise ValueError("密文长度非法")
        nonce = blob[:VAULT_NONCE_LEN]
        tag = blob[-VAULT_TAG_LEN:]
        ciphertext = blob[VAULT_NONCE_LEN:-VAULT_TAG_LEN]
        enc_key, mac_key = self._vault_subkeys()
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()[:VAULT_TAG_LEN]
        if not hmac.compare_digest(tag, expected):
            raise ValueError("密文校验失败（可能已被篡改或密钥不匹配）")
        out = bytearray()
        for block_idx in range((len(ciphertext) + 31) // 32):
            stream = hmac.new(
                enc_key, nonce + block_idx.to_bytes(8, "big"), hashlib.sha256
            ).digest()
            chunk = ciphertext[block_idx * 32 : (block_idx + 1) * 32]
            out.extend(b ^ k for b, k in zip(chunk, stream))
        return bytes(out).decode("utf-8")

    def _init_secrets_file(self) -> None:
        if not self.secrets_path.exists():
            self._write_secrets(
                {
                    "providers": {},
                    "proxies": {},
                    "settings": {},
                    "mail_credentials": {},
                    "icloud_masters": {},
                    "icloud_prime_token": "",
                    "icloud_prime_token_bound_url": "",
                    "cf_temp_email_providers": {},
                    "yescaptcha_client_key": "",
                    "yescaptcha_key_api_base": "",
                    "auth": {},
                    "session_secret": "",
                }
            )
        else:
            os.chmod(self.secrets_path, 0o600)

    def _read_secrets(self) -> dict[str, Any]:
        with self._lock:
            try:
                data = json.loads(self.secrets_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            data.setdefault("providers", {})
            data.setdefault("proxies", {})
            data.setdefault("settings", {})
            data.setdefault("mail_credentials", {})
            data.setdefault("icloud_masters", {})
            data.setdefault("icloud_prime_token", "")
            data.setdefault("icloud_prime_token_bound_url", "")
            data.setdefault("cf_temp_email_providers", {})
            data.setdefault("yescaptcha_client_key", "")
            data.setdefault("yescaptcha_key_api_base", "")
            data.setdefault("auth", {})
            data.setdefault("session_secret", "")
            return data

    def _write_secrets(self, payload: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.secrets_path.with_suffix(".json.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(str(tmp), str(self.secrets_path))
            os.chmod(self.secrets_path, 0o600)

    @staticmethod
    def _configure_sqlite_journal(db_path: Path) -> None:
        """Switch to rollback DELETE journal once on init (avoids Docker VirtioFS WAL -shm/mmap disk I/O errors)."""
        conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        finally:
            conn.close()

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None if immediate else "",
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                else:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
            else:
                with conn:
                    yield conn
        finally:
            conn.close()

    @contextmanager
    def _connect_mail_vault(self) -> Iterator[sqlite3.Connection]:
        if not self.mail_vault_path.exists():
            fd = os.open(str(self.mail_vault_path), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        conn = sqlite3.connect(str(self.mail_vault_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_mail_vault(self) -> None:
        with self._lock:
            if not self.mail_vault_path.exists():
                fd = os.open(str(self.mail_vault_path), os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd)
            self._configure_sqlite_journal(self.mail_vault_path)
            with self._connect_mail_vault() as vconn:
                vconn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS mail_credentials (
                        email TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        cred_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
            os.chmod(self.mail_vault_path, 0o600)

            # One-time migration of legacy mail_credentials from secrets.json into indexed mail_vault.db
            secrets = self._read_secrets()
            legacy_creds = secrets.get("mail_credentials")
            if isinstance(legacy_creds, dict) and legacy_creds:
                now = time.time()
                rows = [
                    (
                        str(addr).strip().lower(),
                        str(cred.get("kind") or "microsoft"),
                        json.dumps(cred, ensure_ascii=False),
                        now,
                    )
                    for addr, cred in legacy_creds.items()
                    if isinstance(cred, dict) and str(addr).strip()
                ]
                if rows:
                    with self._connect_mail_vault() as vconn:
                        vconn.executemany(
                            """
                            INSERT INTO mail_credentials (email, kind, cred_json, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(email) DO UPDATE SET
                                kind=excluded.kind,
                                cred_json=excluded.cred_json,
                                updated_at=excluded.updated_at
                            """,
                            rows,
                        )
                secrets["mail_credentials"] = {}
                self._write_secrets(secrets)

    def _init_db(self) -> None:
        with self._lock:
            self._configure_sqlite_journal(self.db_path)
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ai_providers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    model TEXT NOT NULL,
                    extra_headers_json TEXT NOT NULL DEFAULT '{}',
                    proxy_url TEXT NOT NULL DEFAULT '',
                    temperature REAL NOT NULL DEFAULT 0.2,
                    max_tokens INTEGER NOT NULL DEFAULT 8192,
                    is_vision INTEGER NOT NULL DEFAULT 0,
                    is_utility INTEGER NOT NULL DEFAULT 0,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    reasoning_effort TEXT NOT NULL DEFAULT '',
                    reasoning_efforts_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proxy_entries (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    protocol TEXT NOT NULL DEFAULT 'socks5h',
                    label TEXT NOT NULL,
                    masked_value TEXT NOT NULL,
                    region_default TEXT NOT NULL DEFAULT 'any',
                    status TEXT NOT NULL DEFAULT 'unchecked',
                    quota_remaining_gb REAL DEFAULT NULL,
                    plan_name TEXT NOT NULL DEFAULT '',
                    last_exit_ip TEXT NOT NULL DEFAULT '',
                    last_country TEXT NOT NULL DEFAULT '',
                    last_latency_ms REAL DEFAULT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    checked_at REAL DEFAULT NULL,
                    last_used_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS mail_accounts (
                    email TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'hotmail',
                    kind TEXT NOT NULL DEFAULT 'microsoft',
                    master_email TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready',
                    last_error TEXT NOT NULL DEFAULT '',
                    has_token INTEGER NOT NULL DEFAULT 1,
                    synced_at REAL NOT NULL,
                    last_checked_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_leases (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    target_scope TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'leased',
                    leased_at REAL NOT NULL,
                    last_subject TEXT NOT NULL DEFAULT '',
                    last_code TEXT NOT NULL DEFAULT '',
                    last_link TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_mail_leases_email_scope ON mail_leases(email, target_scope);

                CREATE TABLE IF NOT EXISTS mail_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_tags (
                    id TEXT PRIMARY KEY,
                    name_norm TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    color TEXT NOT NULL DEFAULT 'slate',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    is_system INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_account_tags (
                    email TEXT NOT NULL,
                    tag_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (email, tag_id),
                    FOREIGN KEY (tag_id) REFERENCES mail_tags(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_mail_account_tags_tag ON mail_account_tags(tag_id, email);

                CREATE TABLE IF NOT EXISTS mail_site_usages (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    site_key TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT 'register',
                    status TEXT NOT NULL DEFAULT 'reserved'
                        CHECK (status IN ('reserved', 'registered', 'unknown', 'failed')),
                    run_id TEXT DEFAULT NULL,
                    browser_id TEXT DEFAULT NULL,
                    lease_id TEXT DEFAULT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    evidence TEXT NOT NULL DEFAULT '',
                    registered_at REAL DEFAULT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mail_site_usages_email ON mail_site_usages(email, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_mail_site_usages_site ON mail_site_usages(site_key, purpose, status);
                CREATE INDEX IF NOT EXISTS idx_mail_site_usages_run ON mail_site_usages(run_id, site_key, purpose);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_mail_site_usages_active_unique
                    ON mail_site_usages(email, site_key, purpose)
                    WHERE status IN ('reserved', 'registered', 'unknown');

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watchdog_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    run_id TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL,
                    data_type TEXT NOT NULL DEFAULT '',
                    rule_id TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    digest_sha256 TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'protect',
                    outcome TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_watchdog_events_ts ON watchdog_events(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_watchdog_events_dir ON watchdog_events(direction, action);

                CREATE TABLE IF NOT EXISTS run_folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    sid_hash TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    ua TEXT NOT NULL DEFAULT '',
                    ip TEXT NOT NULL DEFAULT '',
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at);

                CREATE TABLE IF NOT EXISTS agent_runs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    is_archived INTEGER NOT NULL DEFAULT 0,
                    folder_id TEXT NOT NULL DEFAULT '',
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    events_json TEXT NOT NULL DEFAULT '[]',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    checkpoint_json TEXT NOT NULL DEFAULT '{}',
                    plan_json TEXT NOT NULL DEFAULT '{}',
                    compaction_json TEXT NOT NULL DEFAULT '{}'
                );
                DROP INDEX IF EXISTS idx_agent_runs_list;
                CREATE INDEX IF NOT EXISTS idx_agent_runs_list
                    ON agent_runs(is_archived, is_pinned DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS run_analysis (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    selected_json TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS vault_entries (
                    id TEXT PRIMARY KEY,
                    site TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'account',
                    label TEXT NOT NULL DEFAULT '',
                    account TEXT NOT NULL DEFAULT '',
                    secret_enc TEXT NOT NULL DEFAULT '',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    source TEXT NOT NULL DEFAULT 'manual',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_used_at REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_vault_entries_site ON vault_entries(site, updated_at DESC);

                CREATE TABLE IF NOT EXISTS research_documents (
                    id TEXT PRIMARY KEY,
                    site TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    body_md TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    version INTEGER NOT NULL DEFAULT 1,
                    confidence TEXT NOT NULL DEFAULT 'medium',
                    source_run_id TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_research_documents_site ON research_documents(site, updated_at DESC);

                CREATE TABLE IF NOT EXISTS source_scripts (
                    id TEXT PRIMARY KEY,
                    site TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    filename TEXT NOT NULL DEFAULT 'script.py',
                    language TEXT NOT NULL DEFAULT 'python',
                    description TEXT NOT NULL DEFAULT '',
                    code TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    default_use_proxy INTEGER NOT NULL DEFAULT 1,
                    default_proxy_region TEXT NOT NULL DEFAULT 'any',
                    default_use_mail INTEGER NOT NULL DEFAULT 1,
                    default_mail_provider TEXT NOT NULL DEFAULT 'any',
                    default_mail_domain TEXT NOT NULL DEFAULT '',
                    code_lines INTEGER NOT NULL DEFAULT 0,
                    code_bytes INTEGER NOT NULL DEFAULT 0,
                    params_count INTEGER NOT NULL DEFAULT 0,
                    runtime_hints_json TEXT NOT NULL DEFAULT '{}',
                    version INTEGER NOT NULL DEFAULT 1,
                    source_run_id TEXT NOT NULL DEFAULT '',
                    schedule_enabled INTEGER NOT NULL DEFAULT 0,
                    schedule_interval_min INTEGER NOT NULL DEFAULT 0,
                    schedule_params_json TEXT NOT NULL DEFAULT '{}',
                    last_scheduled_at REAL NOT NULL DEFAULT 0,
                    next_run_at REAL NOT NULL DEFAULT 0,
                    last_run_at REAL NOT NULL DEFAULT 0,
                    last_run_status TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_source_scripts_site ON source_scripts(site, updated_at DESC);

                CREATE TABLE IF NOT EXISTS source_revisions (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    filename TEXT NOT NULL DEFAULT 'script.py',
                    language TEXT NOT NULL DEFAULT 'python',
                    description TEXT NOT NULL DEFAULT '',
                    code TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    reason TEXT NOT NULL DEFAULT 'edit',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_source_revisions_src ON source_revisions(source_id, version DESC, created_at DESC);

                CREATE TABLE IF NOT EXISTS source_executions (
                    id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    source_title TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'running',
                    trigger_kind TEXT NOT NULL DEFAULT 'manual',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    extra_args_json TEXT NOT NULL DEFAULT '[]',
                    use_proxy INTEGER NOT NULL DEFAULT 1,
                    proxy_region TEXT NOT NULL DEFAULT 'any',
                    proxy_exit_ip TEXT NOT NULL DEFAULT '',
                    proxy_country TEXT NOT NULL DEFAULT '',
                    use_mail INTEGER NOT NULL DEFAULT 1,
                    mail_provider TEXT NOT NULL DEFAULT 'any',
                    mail_domain TEXT NOT NULL DEFAULT '',
                    outputs_json TEXT NOT NULL DEFAULT '[]',
                    saved_credentials_count INTEGER NOT NULL DEFAULT 0,
                    exit_code INTEGER DEFAULT NULL,
                    log_text TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL DEFAULT 0,
                    duration_ms REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_source_executions_source ON source_executions(source_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS browser_profiles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    site TEXT NOT NULL DEFAULT '',
                    proxy_region TEXT NOT NULL DEFAULT 'any',
                    locale TEXT NOT NULL DEFAULT 'en-US',
                    timezone TEXT NOT NULL DEFAULT 'America/New_York',
                    notes TEXT NOT NULL DEFAULT '',
                    cookie_count INTEGER NOT NULL DEFAULT 0,
                    origin_count INTEGER NOT NULL DEFAULT 0,
                    storage_state_enc TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_browser_profiles_site ON browser_profiles(site, updated_at DESC);

                CREATE TABLE IF NOT EXISTS site_resource_stats (
                    kind TEXT NOT NULL,
                    resource_key TEXT NOT NULL,
                    site TEXT NOT NULL,
                    ok_count INTEGER NOT NULL DEFAULT 0,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    consecutive_fails INTEGER NOT NULL DEFAULT 0,
                    cooldown_until REAL NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_reason TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (kind, resource_key, site)
                );
                CREATE INDEX IF NOT EXISTS idx_site_resource_stats_site ON site_resource_stats(site, kind, updated_at DESC);

                CREATE TABLE IF NOT EXISTS approval_proposals (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    site TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    agent_label TEXT NOT NULL DEFAULT 'Agent',
                    run_id TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    secret_enc TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    target_id TEXT NOT NULL DEFAULT '',
                    review_note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    reviewed_at REAL DEFAULT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_approval_proposals_status ON approval_proposals(status, created_at DESC);
                """
            )
            # Idempotent schema migrations for existing SQLite databases
            px_cols = {r["name"] for r in conn.execute("PRAGMA table_info(proxy_entries)").fetchall()}
            if "protocol" not in px_cols:
                conn.execute("ALTER TABLE proxy_entries ADD COLUMN protocol TEXT NOT NULL DEFAULT 'socks5h'")
            if "last_used_at" not in px_cols:
                conn.execute("ALTER TABLE proxy_entries ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0")

            mail_cols = {r["name"] for r in conn.execute("PRAGMA table_info(mail_accounts)").fetchall()}
            if "kind" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN kind TEXT NOT NULL DEFAULT 'microsoft'")
            if "master_email" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN master_email TEXT NOT NULL DEFAULT ''")
            if "label" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN label TEXT NOT NULL DEFAULT ''")
            if "status" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'")
            if "last_error" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")

            src_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_scripts)").fetchall()}
            if "code_lines" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN code_lines INTEGER NOT NULL DEFAULT 0")
            if "code_bytes" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN code_bytes INTEGER NOT NULL DEFAULT 0")
            if "params_count" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN params_count INTEGER NOT NULL DEFAULT 0")
            if "runtime_hints_json" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN runtime_hints_json TEXT NOT NULL DEFAULT '{}'")
            if "schedule_enabled" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0")
            if "schedule_interval_min" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_interval_min INTEGER NOT NULL DEFAULT 0")
            if "schedule_params_json" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_params_json TEXT NOT NULL DEFAULT '{}'")
            if "last_scheduled_at" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN last_scheduled_at REAL NOT NULL DEFAULT 0")
            if "next_run_at" not in src_cols:
                conn.execute("ALTER TABLE source_scripts ADD COLUMN next_run_at REAL NOT NULL DEFAULT 0")

            exec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_executions)").fetchall()}
            if "outputs_json" not in exec_cols:
                conn.execute("ALTER TABLE source_executions ADD COLUMN outputs_json TEXT NOT NULL DEFAULT '[]'")
            if "saved_credentials_count" not in exec_cols:
                conn.execute("ALTER TABLE source_executions ADD COLUMN saved_credentials_count INTEGER NOT NULL DEFAULT 0")
            if "trigger_kind" not in exec_cols:
                conn.execute("ALTER TABLE source_executions ADD COLUMN trigger_kind TEXT NOT NULL DEFAULT 'manual'")
            backfill_rows = conn.execute(
                "SELECT id, language, code FROM source_scripts WHERE code_bytes = 0 AND LENGTH(code) > 0"
            ).fetchall()
            for bf in backfill_rows:
                bf_code = str(bf["code"] or "")
                bf_lang = str(bf["language"] or "python")
                bf_schema = inspect_source_parameters(bf_code, language=bf_lang)
                conn.execute(
                    """
                    UPDATE source_scripts
                    SET code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?
                    WHERE id = ?
                    """,
                    (
                        len(bf_code.splitlines()),
                        len(bf_code.encode("utf-8")),
                        len(bf_schema.get("params") or []),
                        json.dumps(bf_schema.get("runtime_hints") or {}, ensure_ascii=False),
                        str(bf["id"]),
                    ),
                )
            if "last_checked_at" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_checked_at REAL DEFAULT NULL")

            run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_runs)").fetchall()}
            if "is_pinned" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
            if "is_archived" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0")
            if "folder_id" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN folder_id TEXT NOT NULL DEFAULT ''")
            if "usage_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'")
            if "checkpoint_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN checkpoint_json TEXT NOT NULL DEFAULT '{}'")
            if "plan_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN plan_json TEXT NOT NULL DEFAULT '{}'")
            if "compaction_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN compaction_json TEXT NOT NULL DEFAULT '{}'")

            prov_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_providers)").fetchall()}
            if "is_vision" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN is_vision INTEGER NOT NULL DEFAULT 0")
            if "is_utility" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN is_utility INTEGER NOT NULL DEFAULT 0")
            if "context_window" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN context_window INTEGER NOT NULL DEFAULT 0")
            if "input_price_per_1m" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN input_price_per_1m REAL NOT NULL DEFAULT 0")
            if "output_price_per_1m" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN output_price_per_1m REAL NOT NULL DEFAULT 0")
            if "reasoning_effort" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
            if "reasoning_efforts_json" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN reasoning_efforts_json TEXT NOT NULL DEFAULT '[]'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_ts ON audit_logs(ts DESC, id DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_cat_ts ON audit_logs(category, ts DESC, id DESC)")

            # Legacy vault_entries used title/identifier/notes. CREATE TABLE IF NOT EXISTS never
            # rewrites an existing table, so older databases must be widened in place before any
            # query touches the new column names (otherwise: "no such column: label").
            vault_cols = {r["name"] for r in conn.execute("PRAGMA table_info(vault_entries)").fetchall()}
            vault_additions = {
                "label": "TEXT NOT NULL DEFAULT ''",
                "account": "TEXT NOT NULL DEFAULT ''",
                "secret_enc": "TEXT NOT NULL DEFAULT ''",
                "meta_json": "TEXT NOT NULL DEFAULT '{}'",
                "note": "TEXT NOT NULL DEFAULT ''",
                "status": "TEXT NOT NULL DEFAULT 'active'",
                "source": "TEXT NOT NULL DEFAULT 'manual'",
                "created_at": "REAL NOT NULL DEFAULT 0",
                "updated_at": "REAL NOT NULL DEFAULT 0",
                "last_used_at": "REAL NOT NULL DEFAULT 0",
            }
            for column, ddl in vault_additions.items():
                if column not in vault_cols:
                    conn.execute(f"ALTER TABLE vault_entries ADD COLUMN {column} {ddl}")
            if "title" in vault_cols:
                conn.execute(
                    "UPDATE vault_entries SET label = title WHERE label = '' AND title IS NOT NULL AND title <> ''"
                )
            if "identifier" in vault_cols:
                conn.execute(
                    "UPDATE vault_entries SET account = identifier WHERE account = '' AND identifier IS NOT NULL AND identifier <> ''"
                )
            if "notes" in vault_cols:
                conn.execute(
                    "UPDATE vault_entries SET note = notes WHERE note = '' AND notes IS NOT NULL AND notes <> ''"
                )
            # The legacy table declares title/identifier/notes as NOT NULL, so any INSERT that
            # only fills the new columns fails with "NOT NULL constraint failed: vault_entries.title".
            # Defaults cannot be added to existing columns in SQLite; rebuild the table once.
            legacy_cols = {"title", "identifier", "notes"} & vault_cols
            if legacy_cols:
                conn.execute(
                    """
                    CREATE TABLE vault_entries_new (
                        id TEXT PRIMARY KEY,
                        site TEXT NOT NULL DEFAULT '',
                        kind TEXT NOT NULL DEFAULT 'account',
                        label TEXT NOT NULL DEFAULT '',
                        account TEXT NOT NULL DEFAULT '',
                        secret_enc TEXT NOT NULL DEFAULT '',
                        meta_json TEXT NOT NULL DEFAULT '{}',
                        note TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'active',
                        source TEXT NOT NULL DEFAULT 'manual',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_used_at REAL NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO vault_entries_new (
                        id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                        created_at, updated_at, last_used_at
                    )
                    SELECT id, coalesce(site, ''), coalesce(kind, 'account'), coalesce(label, ''),
                           coalesce(account, ''), coalesce(secret_enc, ''), coalesce(meta_json, '{}'),
                           coalesce(note, ''),
                           coalesce(status, 'active'), coalesce(source, 'manual'),
                           coalesce(created_at, 0), coalesce(updated_at, 0), coalesce(last_used_at, 0)
                    FROM vault_entries
                    """
                )
                conn.execute("DROP TABLE vault_entries")
                conn.execute("ALTER TABLE vault_entries_new RENAME TO vault_entries")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_vault_entries_site ON vault_entries(site, updated_at DESC)")

    @staticmethod
    def _insert_audit_in_conn(
        conn: sqlite3.Connection, category: str, action: str, detail: dict[str, Any], ts: float | None = None
    ) -> None:
        conn.execute(
            "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
            (time.time() if ts is None else ts, category, action, json.dumps(detail, ensure_ascii=False)),
        )

    def log_audit(self, category: str, action: str, detail: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            self._insert_audit_in_conn(conn, category, action, detail)

    def _collect_audit_redaction_pairs(self) -> list[tuple[str, str]]:
        """Gather vault, proposal, and system secrets for defense-in-depth audit log redaction."""
        pairs: list[tuple[str, str]] = [
            (eid, sec)
            for eid, sec in self.get_vault_secret_pairs()
            if len(sec) >= AUDIT_MIN_REDACT_SECRET_LEN
        ]
        seen_vals: set[str] = {sec for _, sec in pairs}

        def _add(val: Any) -> None:
            s = str(val or "").strip()
            if len(s) >= AUDIT_MIN_REDACT_SECRET_LEN and s not in seen_vals:
                seen_vals.add(s)
                pairs.append(("", s))

        with self._lock, self._connect() as conn:
            prop_rows = conn.execute(
                "SELECT secret_enc FROM approval_proposals WHERE secret_enc <> ''"
            ).fetchall()
        for r in prop_rows:
            enc = str(r["secret_enc"] or "")
            if not enc:
                continue
            try:
                _add(self.decrypt_secret(enc))
            except ValueError:
                continue

        sec_data = self._read_secrets()
        if isinstance(sec_data, dict):
            notif = sec_data.get("notifications")
            if isinstance(notif, dict):
                for field in (
                    "webhook_url_enc",
                    "signing_secret_enc",
                    "bot_token_enc",
                    "feishu_app_secret_enc",
                    "feishu_verification_token_enc",
                    "feishu_encrypt_key_enc",
                ):
                    plain, _, _ = self._inspect_encrypted_field(notif.get(field))
                    _add(plain)
            providers = sec_data.get("providers")
            if isinstance(providers, dict):
                for pkey in providers.values():
                    plain_blob, _, _ = self._inspect_encrypted_field(pkey)
                    for single_key in parse_api_keys(plain_blob):
                        _add(single_key)
            yc_plain, _, _ = self._inspect_encrypted_field(sec_data.get("yescaptcha_client_key"))
            _add(yc_plain)
            prime_plain, _, _ = self._inspect_encrypted_field(sec_data.get("icloud_prime_token"))
            _add(prime_plain)
            masters = sec_data.get("icloud_masters")
            if isinstance(masters, dict):
                for item in masters.values():
                    if isinstance(item, dict):
                        pw_plain, _, _ = self._inspect_encrypted_field(item.get("app_password"))
                        _add(pw_plain)
            cf_providers = sec_data.get("cf_temp_email_providers")
            if isinstance(cf_providers, dict):
                for item in cf_providers.values():
                    if isinstance(item, dict):
                        for field in ("admin_password_enc", "site_password_enc"):
                            cf_plain, _, _ = self._inspect_encrypted_field(item.get(field))
                            _add(cf_plain)
            proxies = sec_data.get("proxies")
            if isinstance(proxies, dict):
                for pval in proxies.values():
                    s_val = str(pval or "").strip()
                    if "@" in s_val or s_val.startswith("gp_"):
                        _add(s_val)
        return pairs

    def list_audit_logs(
        self,
        *,
        category: str = "",
        action: str = "",
        query: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        cat_val = (category or "").strip()
        act_val = (action or "").strip()
        q_val = (query or "").strip()
        safe_limit = max(1, min(int(limit or 60), 200))
        safe_offset = max(0, min(int(offset or 0), 1_000_000))
        clauses: list[str] = []
        params: list[Any] = []
        if cat_val:
            clauses.append("category = ?")
            params.append(cat_val)
        if act_val:
            clauses.append("action = ?")
            params.append(act_val)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock, self._connect() as conn:
            cats = [
                str(r["category"])
                for r in conn.execute(
                    "SELECT DISTINCT category FROM audit_logs WHERE category <> '' ORDER BY category ASC"
                ).fetchall()
            ]
            if not q_val:
                total = int(conn.execute(f"SELECT COUNT(*) FROM audit_logs {where_sql}", params).fetchone()[0])
                rows = conn.execute(
                    f"""
                    SELECT id, ts, category, action, detail_json
                    FROM audit_logs
                    {where_sql}
                    ORDER BY ts DESC, id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*params, safe_limit, safe_offset],
                ).fetchall()
            else:
                # Never filter against unredacted detail_json in SQL (prevents raw-secret search oracle
                # and avoids SQLite LIKE wildcard ambiguity on '_' and '%').
                rows = conn.execute(
                    f"""
                    SELECT id, ts, category, action, detail_json
                    FROM audit_logs
                    {where_sql}
                    ORDER BY ts DESC, id DESC
                    LIMIT 10000
                    """,
                    params,
                ).fetchall()
                total = 0

        if not rows:
            return {"logs": [], "total": 0 if q_val else total, "categories": cats}

        secret_pairs = self._collect_audit_redaction_pairs()
        raw_details: list[dict[str, Any]] = []
        for r in rows:
            detail = self._json_load(r["detail_json"], {})
            if not isinstance(detail, dict):
                detail = {"value": detail}
            raw_details.append(detail)
        # Redact all parsed detail dicts in ONE batched call so secret variants & TOTP
        # parsing are built once per query rather than once per audit row.
        redacted_details: list[dict[str, Any]] = redact_secret_values(
            raw_details,
            secret_pairs,
            min_len=AUDIT_MIN_REDACT_SECRET_LEN,
            apply_patterns=True,
        )
        if not q_val:
            logs: list[dict[str, Any]] = [
                {
                    "id": int(r["id"]),
                    "ts": float(r["ts"]),
                    "category": str(r["category"]),
                    "action": str(r["action"]),
                    "detail": detail,
                }
                for r, detail in zip(rows, redacted_details)
            ]
            return {"logs": logs, "total": total, "categories": cats}

        q_lower = q_val.lower()
        matched: list[dict[str, Any]] = []
        for r, detail in zip(rows, redacted_details):
            cat_s = str(r["category"])
            act_s = str(r["action"])
            detail_s = json.dumps(detail, ensure_ascii=False).lower()
            if q_lower in cat_s.lower() or q_lower in act_s.lower() or q_lower in detail_s:
                matched.append(
                    {
                        "id": int(r["id"]),
                        "ts": float(r["ts"]),
                        "category": cat_s,
                        "action": act_s,
                        "detail": detail,
                    }
                )
        return {
            "logs": matched[safe_offset : safe_offset + safe_limit],
            "total": len(matched),
            "categories": cats,
        }

    @staticmethod
    def _clean_nonneg_int(raw: Any, *, cap: int = 10_000_000) -> int:
        if isinstance(raw, bool) or raw is None or raw == "":
            return 0
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 0
        return max(0, min(val, cap))

    @staticmethod
    def _clean_nonneg_float(raw: Any, *, cap: float = 10_000.0) -> float:
        if isinstance(raw, bool) or raw is None or raw == "":
            return 0.0
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(val) or val < 0:
            return 0.0
        return min(round(val, 6), cap)

    # --- AI Providers CRUD ---
    def upsert_provider(
        self,
        *,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        api_key: str = "",
        api_keys: list[str] | None = None,
        extra_headers: dict[str, str] | None = None,
        proxy_url: str = "",
        max_tokens: int = 0,
        context_window: int = 0,
        input_price_per_1m: float = 0.0,
        output_price_per_1m: float = 0.0,
        is_default: bool = False,
        is_vision: bool = False,
        is_utility: bool | None = None,
        reasoning_effort: str = "",
        reasoning_efforts: list[str] | None = None,
        provider_id: str = "",
    ) -> dict[str, Any]:
        pid = provider_id or f"prov_{uuid.uuid4().hex[:10]}"
        now = time.time()
        headers_json = json.dumps(extra_headers or {}, ensure_ascii=False)
        clean_effort = normalize_reasoning_effort_token(reasoning_effort)
        clean_efforts = normalize_reasoning_efforts(reasoning_efforts) if reasoning_efforts is not None else []
        if clean_efforts and clean_effort and clean_effort not in clean_efforts:
            raise ValueError(
                f"所选思考强度 `{clean_effort}` 不在该模型供应商声明的选项中（{', '.join(clean_efforts)}）"
            )
        efforts_json = json.dumps(clean_efforts, ensure_ascii=False)

        # 0 means "not specified": preserve the existing budget when editing the same model.
        requested_max = int(max_tokens or 0)
        if requested_max <= 0:
            existing = self.get_provider(pid) if provider_id else None
            if existing and existing["model"] == model.strip():
                requested_max = int(existing.get("max_tokens") or 0)
            requested_max = requested_max if requested_max > 0 else DEFAULT_MAX_TOKENS
        requested_max = resolve_max_tokens({"max_tokens": requested_max})
        clean_ctx = self._clean_nonneg_int(context_window, cap=10_000_000)
        clean_in_price = self._clean_nonneg_float(input_price_per_1m, cap=10_000.0)
        clean_out_price = self._clean_nonneg_float(output_price_per_1m, cap=10_000.0)
        merged_keys = validate_provider_api_keys(parse_api_keys([*(api_keys or []), api_key]))

        with self._lock:
            secrets = self._read_secrets()
            existing_saved_keys = self._decrypt_provider_keys(secrets.get("providers", {}).get(pid, ""))
            if not merged_keys and existing_saved_keys:
                with self._connect() as conn:
                    existing_row = conn.execute(
                        "SELECT protocol, base_url, proxy_url, extra_headers_json FROM ai_providers WHERE id = ?",
                        (pid,),
                    ).fetchone()
                if existing_row is not None:
                    old_proto = str(existing_row["protocol"] or "").strip().lower()
                    old_base = str(existing_row["base_url"] or "").strip().rstrip("/")
                    old_proxy = str(existing_row["proxy_url"] or "").strip()
                    try:
                        old_headers = json.loads(existing_row["extra_headers_json"] or "{}")
                        if not isinstance(old_headers, dict):
                            old_headers = {}
                    except Exception:
                        old_headers = {}
                    new_proto = protocol.strip().lower()
                    new_base = base_url.strip().rstrip("/")
                    new_proxy = proxy_url.strip()
                    new_headers = dict(extra_headers or {})
                    if (
                        new_proto != old_proto
                        or new_base != old_base
                        or new_proxy != old_proxy
                        or (bool(new_headers) and new_headers != old_headers)
                    ):
                        raise ValueError(
                            "已修改 Base URL、协议类型、代理地址或自定义请求头，请重新输入 API Key 后再保存，以防密钥发送至新地址。"
                        )
            if merged_keys:
                secrets["providers"][pid] = self.encrypt_secret("\n".join(merged_keys))
            elif pid not in secrets["providers"]:
                secrets["providers"][pid] = ""
            self._write_secrets(secrets)

            with self._connect() as conn:
                existing_count = conn.execute("SELECT COUNT(*) FROM ai_providers").fetchone()[0]
                make_def = 1 if (is_default or existing_count == 0) else 0
                if make_def:
                    conn.execute("UPDATE ai_providers SET is_default = 0")
                if is_utility is True:
                    conn.execute("UPDATE ai_providers SET is_utility = 0 WHERE id != ?", (pid,))
                insert_util = 1 if is_utility else 0
                update_util_arg = None if is_utility is None else (1 if is_utility else 0)
                conn.execute(
                    """
                    INSERT INTO ai_providers (
                        id, name, protocol, base_url, model, extra_headers_json,
                        proxy_url, temperature, max_tokens, context_window,
                        input_price_per_1m, output_price_per_1m,
                        is_vision, is_utility, is_default, reasoning_effort, reasoning_efforts_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        protocol=excluded.protocol,
                        base_url=excluded.base_url,
                        model=excluded.model,
                        extra_headers_json=excluded.extra_headers_json,
                        proxy_url=excluded.proxy_url,
                        temperature=excluded.temperature,
                        max_tokens=excluded.max_tokens,
                        context_window=excluded.context_window,
                        input_price_per_1m=excluded.input_price_per_1m,
                        output_price_per_1m=excluded.output_price_per_1m,
                        is_vision=excluded.is_vision,
                        is_utility=CASE WHEN ? IS NULL THEN ai_providers.is_utility ELSE ? END,
                        is_default=CASE WHEN excluded.is_default=1 THEN 1 ELSE ai_providers.is_default END,
                        reasoning_effort=excluded.reasoning_effort,
                        reasoning_efforts_json=excluded.reasoning_efforts_json
                    """,
                    (
                        pid,
                        name.strip(),
                        protocol.strip(),
                        base_url.strip().rstrip("/"),
                        model.strip(),
                        headers_json,
                        proxy_url.strip(),
                        0.0,
                        requested_max,
                        clean_ctx,
                        clean_in_price,
                        clean_out_price,
                        1 if is_vision else 0,
                        insert_util,
                        make_def,
                        clean_effort,
                        efforts_json,
                        now,
                        update_util_arg,
                        update_util_arg,
                    ),
                )
        self.log_audit("ai_provider", "upsert", {"provider_id": pid, "name": name, "protocol": protocol, "model": model})
        return self.get_provider(pid, include_secret=False)  # type: ignore[return-value]

    def set_default_provider(self, provider_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM ai_providers WHERE id = ?", (provider_id,)).fetchone() is None:
                return False
            conn.execute(
                "UPDATE ai_providers SET is_default = (id = ?) WHERE is_default = 1 OR id = ?",
                (provider_id, provider_id),
            )
        self.log_audit("ai_provider", "set_default", {"provider_id": provider_id})
        return True

    def _decrypt_provider_keys(self, raw_stored: Any) -> list[str]:
        plain_blob, _, _ = self._inspect_encrypted_field(raw_stored)
        return parse_api_keys(plain_blob)

    def _migrate_plaintext_provider_keys(self) -> int:
        """One-time migration: encrypt legacy plaintext `secrets['providers'][pid]` entries at rest."""
        migrated = 0
        with self._lock:
            sec = self._read_secrets()
            provs = sec.get("providers")
            if not isinstance(provs, dict):
                return 0
            changed = False
            for pid, raw in list(provs.items()):
                s = str(raw or "").strip()
                if not s or s.startswith(VAULT_PREFIX):
                    continue
                provs[pid] = self.encrypt_secret(s)
                migrated += 1
                changed = True
            if changed:
                self._write_secrets(sec)
        return migrated

    def get_provider_secret_pairs(self) -> list[tuple[str, str]]:
        """Return `(provider_id, api_key)` pairs solely for in-memory output/trace redaction."""
        provs = self._read_secrets().get("providers", {})
        if not isinstance(provs, dict):
            return []
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for pid, raw in provs.items():
            for single_key in self._decrypt_provider_keys(raw):
                if len(single_key) >= MIN_REDACT_SECRET_LEN and single_key not in seen:
                    seen.add(single_key)
                    pairs.append((f"provider:{pid}", single_key))
        return pairs

    def update_provider_context_window(
        self, provider_id: str, context_window: int, *, only_if_unset: bool = True
    ) -> bool:
        clean_ctx = self._clean_nonneg_int(context_window, cap=10_000_000)
        if clean_ctx < 1024:
            return False
        with self._lock, self._connect() as conn:
            if only_if_unset:
                cur = conn.execute(
                    "UPDATE ai_providers SET context_window = ? WHERE id = ? AND COALESCE(context_window, 0) <= 0",
                    (clean_ctx, provider_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE ai_providers SET context_window = ? WHERE id = ?",
                    (clean_ctx, provider_id),
                )
            return cur.rowcount > 0

    def list_providers(self, *, include_key_list: bool = False) -> list[dict[str, Any]]:
        secrets = self._read_secrets().get("providers", {})
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM ai_providers ORDER BY is_default DESC, created_at ASC").fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item.pop("temperature", None)
            item["is_default"] = bool(item["is_default"])
            item["is_vision"] = bool(item.get("is_vision", 0))
            item["is_utility"] = bool(item.get("is_utility", 0))
            res_win, res_est = resolve_context_window(
                str(item.get("model") or ""), int(item.get("context_window") or 0)
            )
            item["resolved_context_window"] = res_win
            item["context_window_estimated"] = res_est
            item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
            try:
                item["reasoning_efforts"] = normalize_reasoning_efforts(
                    json.loads(item.pop("reasoning_efforts_json", "[]") or "[]")
                )
            except (TypeError, ValueError):
                item["reasoning_efforts"] = []
            keys = self._decrypt_provider_keys(secrets.get(item["id"], ""))
            item["has_api_key"] = bool(keys)
            item["key_count"] = len(keys)
            item["masked_api_keys"] = [mask_secret(k) for k in keys[:10]]
            item["masked_api_key"] = (
                f"{mask_secret(keys[0])} ({len(keys)} keys)"
                if len(keys) > 1
                else (mask_secret(keys[0]) if keys else "")
            )
            if include_key_list:
                item["_keys_internal"] = keys
            result.append(item)
        return result

    def get_provider(self, provider_id: str = "", *, include_secret: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            if provider_id:
                row = conn.execute("SELECT * FROM ai_providers WHERE id = ?", (provider_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM ai_providers ORDER BY is_default DESC, created_at ASC LIMIT 1").fetchone()
        if not row:
            return None
        item = dict(row)
        item.pop("temperature", None)
        item["is_default"] = bool(item["is_default"])
        item["is_vision"] = bool(item.get("is_vision", 0))
        item["is_utility"] = bool(item.get("is_utility", 0))
        res_win, res_est = resolve_context_window(
            str(item.get("model") or ""), int(item.get("context_window") or 0)
        )
        item["resolved_context_window"] = res_win
        item["context_window_estimated"] = res_est
        item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
        try:
            item["reasoning_efforts"] = normalize_reasoning_efforts(
                json.loads(item.pop("reasoning_efforts_json", "[]") or "[]")
            )
        except (TypeError, ValueError):
            item["reasoning_efforts"] = []
        keys = self._decrypt_provider_keys(self._read_secrets().get("providers", {}).get(item["id"], ""))
        item["has_api_key"] = bool(keys)
        item["key_count"] = len(keys)
        item["masked_api_keys"] = [mask_secret(k) for k in keys[:10]]
        item["masked_api_key"] = (
            f"{mask_secret(keys[0])} ({len(keys)} keys)"
            if len(keys) > 1
            else (mask_secret(keys[0]) if keys else "")
        )
        if include_secret:
            item["api_key"] = keys[0] if keys else ""
            item["api_keys"] = keys
        return item

    def get_vision_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated auxiliary vision provider, or None when the operator has not set one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM ai_providers WHERE is_vision = 1 ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return self.get_provider(str(row["id"]), include_secret=include_secret)

    def get_utility_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated lightweight utility provider (used for context compaction & summaries)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM ai_providers WHERE is_utility = 1 ORDER BY created_at ASC"
            ).fetchall()
        for row in rows:
            prov = self.get_provider(str(row["id"]), include_secret=include_secret)
            if prov and prov.get("has_api_key"):
                return prov
        return None

    def delete_provider(self, provider_id: str) -> bool:
        with self._lock:
            secrets = self._read_secrets()
            secrets["providers"].pop(provider_id, None)
            self._write_secrets(secrets)
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM ai_providers WHERE id = ?", (provider_id,))
                deleted = cur.rowcount > 0
                if deleted:
                    rem = conn.execute("SELECT id FROM ai_providers ORDER BY created_at ASC LIMIT 1").fetchone()
                    has_def = conn.execute("SELECT COUNT(*) FROM ai_providers WHERE is_default = 1").fetchone()[0]
                    if rem and not has_def:
                        conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (rem["id"],))
                return deleted

    # --- Multi-Protocol Custom Proxy Pool Vault ---
    def add_proxy_entries_bulk(
        self,
        raw_text: str,
        region_default: str = "any",
        default_protocol: str = "socks5h",
    ) -> dict[str, Any]:
        """Parse multi-line custom proxy pool supporting:
        - `http://`, `https://`, `socks5://`, `socks5h://`, `socks4://`, `socks4a://`
        - `host:port`
        - `host:port:username:password`
        - `username:password@host:port`
        - Optional `# remark` suffix & legacy `gp_*` tokens
        """
        added = 0
        skipped = 0
        invalid_lines: list[int] = []
        now = time.time()
        with self._lock:
            secrets = self._read_secrets()
            existing_raw = set(secrets["proxies"].values())
            with self._connect() as conn:
                for idx, raw_line in enumerate((raw_text or "").splitlines(), start=1):
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    parsed = parse_proxy_pool_line(stripped, default_protocol=default_protocol)
                    if not parsed:
                        skipped += 1
                        invalid_lines.append(idx)
                        continue
                    secret_val = parsed["secret"]
                    if secret_val in existing_raw:
                        skipped += 1
                        continue

                    pid = f"px_{uuid.uuid4().hex[:10]}"
                    secrets["proxies"][pid] = secret_val
                    existing_raw.add(secret_val)
                    conn.execute(
                        """
                        INSERT INTO proxy_entries (
                            id, kind, protocol, label, masked_value, region_default, status, created_at, last_used_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'unchecked', ?, 0)
                        """,
                        (
                            pid,
                            parsed["kind"],
                            parsed["protocol"],
                            parsed["label"],
                            parsed["masked"],
                            region_default or "any",
                            now,
                        ),
                    )
                    added += 1
            self._write_secrets(secrets)
        self.log_audit("proxy_pool", "import", {"added": added, "skipped": skipped, "default_protocol": default_protocol})
        return {"added": added, "skipped": skipped, "invalid_lines": invalid_lines[:20]}

    def list_proxies(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM proxy_entries ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if not d.get("protocol"):
                d["protocol"] = "socks5h" if d.get("kind") == "ghostproxies_key" else "http"
            out.append(d)
        return out

    def get_proxy_secret(self, proxy_id: str) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM proxy_entries WHERE id = ?", (proxy_id,)).fetchone()
        if not row:
            return None, ""
        secret = self._read_secrets().get("proxies", {}).get(proxy_id, "")
        return dict(row), secret

    def pick_usable_proxy(self, strategy: str = "", *, site: str = "") -> tuple[dict[str, Any] | None, str]:
        strat = (strategy or self.get_settings().get("proxy_rotation_strategy") or "round_robin").strip().lower()
        base_order = (
            "CASE WHEN proxy_entries.status='active' THEN 0 ELSE 1 END, RANDOM()"
            if strat == "random"
            else "proxy_entries.last_used_at ASC, CASE WHEN proxy_entries.status='active' THEN 0 ELSE 1 END, proxy_entries.created_at ASC"
        )
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()[:120]) if raw_site else ""
        if clean_site in ("通用", "general", "manual", "default"):
            clean_site = ""
        now = time.time()
        with self._lock, self._connect() as conn:
            if clean_site:
                row = conn.execute(
                    f"""
                    SELECT proxy_entries.*
                    FROM proxy_entries
                    LEFT JOIN site_resource_stats srs
                      ON srs.kind = 'proxy'
                     AND srs.resource_key = proxy_entries.id
                     AND LOWER(srs.site) = LOWER(?)
                    WHERE proxy_entries.status IN ('active', 'unchecked')
                    ORDER BY
                        CASE WHEN COALESCE(srs.cooldown_until, 0) > ? THEN 1 ELSE 0 END ASC,
                        COALESCE(srs.consecutive_fails, 0) ASC,
                        COALESCE(srs.ok_count, 0) DESC,
                        {base_order}
                    LIMIT 1
                    """,
                    (clean_site, now),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""
                    SELECT * FROM proxy_entries
                    WHERE status IN ('active', 'unchecked')
                    ORDER BY {base_order}
                    LIMIT 1
                    """
                ).fetchone()
            if not row:
                return None, ""
            d = dict(row)
            conn.execute("UPDATE proxy_entries SET last_used_at = ? WHERE id = ?", (now, d["id"]))
        return d, self._read_secrets().get("proxies", {}).get(d["id"], "")

    def mark_proxy_used(self, proxy_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE proxy_entries SET last_used_at = ? WHERE id = ?", (time.time(), proxy_id))

    def clear_proxies(self, only_failed: bool = False) -> int:
        with self._lock:
            secrets = self._read_secrets()
            with self._connect() as conn:
                if only_failed:
                    rows = conn.execute("SELECT id FROM proxy_entries WHERE status = 'error'").fetchall()
                else:
                    rows = conn.execute("SELECT id FROM proxy_entries").fetchall()
                ids = [r["id"] for r in rows]
                if not ids:
                    return 0
                for pid in ids:
                    secrets["proxies"].pop(pid, None)
                if only_failed:
                    conn.execute("DELETE FROM proxy_entries WHERE status = 'error'")
                else:
                    conn.execute("DELETE FROM proxy_entries")
            self._write_secrets(secrets)
            return len(ids)

    def update_proxy_health(
        self,
        proxy_id: str,
        *,
        status: str,
        quota_remaining_gb: float | None = None,
        plan_name: str = "",
        last_exit_ip: str = "",
        last_country: str = "",
        last_latency_ms: float | None = None,
        last_error: str = "",
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE proxy_entries SET
                    status = ?,
                    quota_remaining_gb = COALESCE(?, quota_remaining_gb),
                    plan_name = CASE WHEN ? != '' THEN ? ELSE plan_name END,
                    last_exit_ip = CASE WHEN ? != '' THEN ? ELSE last_exit_ip END,
                    last_country = CASE WHEN ? != '' THEN ? ELSE last_country END,
                    last_latency_ms = COALESCE(?, last_latency_ms),
                    last_error = ?,
                    checked_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    quota_remaining_gb,
                    plan_name,
                    plan_name,
                    last_exit_ip,
                    last_exit_ip,
                    last_country,
                    last_country,
                    last_latency_ms,
                    last_error[:300],
                    time.time(),
                    proxy_id,
                ),
            )

    def delete_proxy(self, proxy_id: str) -> bool:
        with self._lock:
            secrets = self._read_secrets()
            secrets["proxies"].pop(proxy_id, None)
            self._write_secrets(secrets)
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM proxy_entries WHERE id = ?", (proxy_id,))
                return cur.rowcount > 0

    @staticmethod
    def _normalize_dedupe_exit_ip(raw_ip: Any) -> str:
        text = str(raw_ip or "").strip()
        if not text:
            return ""
        try:
            addr = ipaddress.ip_address(text)
        except ValueError:
            return ""
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if (
            not addr.is_global
            or addr.is_loopback
            or addr.is_private
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or addr.is_reserved
        ):
            return ""
        return addr.compressed

    def dedupe_proxies_by_exit_ip(
        self,
        *,
        protected_ids: set[str] | frozenset[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Atomically deduplicate tested static proxies sharing the same public `last_exit_ip`.

        - Excludes rotating `ghostproxies_key` entries (whose sampled exit IP is transient).
        - Validates and normalizes IPs (skipping private/loopback/link-local/invalid values).
        - Never deletes proxies listed in `protected_ids` (e.g. active gateway slot leases).
        """
        status_rank = {
            "active": 0,
            "ok": 1,
            "ready": 1,
            "unchecked": 2,
            "pending": 2,
            "error": 3,
            "failed": 3,
        }
        protected = {str(pid).strip() for pid in (protected_ids or ()) if str(pid or "").strip()}
        with self._lock, self._connect(immediate=not dry_run) as conn:
            rows = conn.execute(
                """
                SELECT id, kind, status, last_exit_ip, last_latency_ms, checked_at, created_at
                FROM proxy_entries
                WHERE kind != 'ghostproxies_key'
                  AND TRIM(COALESCE(last_exit_ip, '')) != ''
                """
            ).fetchall()
            groups: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                norm_ip = self._normalize_dedupe_exit_ip(r["last_exit_ip"])
                if norm_ip:
                    groups.setdefault(norm_ip, []).append(dict(r))

            to_remove: list[str] = []
            skipped_protected = 0
            for entries in groups.values():
                if len(entries) <= 1:
                    continue

                def _rank(item: dict[str, Any]) -> tuple[int, int, float, float, float, str]:
                    pid = str(item.get("id") or "")
                    is_prot = 0 if pid in protected else 1
                    st = str(item.get("status") or "").strip().lower()
                    lat = item.get("last_latency_ms")
                    lat_val = (
                        float(lat)
                        if isinstance(lat, (int, float))
                        and not isinstance(lat, bool)
                        and math.isfinite(lat)
                        and lat > 0
                        else float("inf")
                    )
                    checked = float(item.get("checked_at") or 0.0)
                    created = float(item.get("created_at") or 0.0)
                    return (is_prot, status_rank.get(st, 3), lat_val, -checked, created, pid)

                entries.sort(key=_rank)
                for candidate in entries[1:]:
                    cid = str(candidate["id"])
                    if cid in protected:
                        skipped_protected += 1
                    else:
                        to_remove.append(cid)

            if to_remove and not dry_run:
                conn.executemany("DELETE FROM proxy_entries WHERE id = ?", [(pid,) for pid in to_remove])
                self._insert_audit_in_conn(
                    conn,
                    "proxy_pool",
                    "dedupe_exit_ip",
                    {
                        "removed": len(to_remove),
                        "unique_ips": len(groups),
                        "skipped_protected": skipped_protected,
                    },
                )
                secrets = self._read_secrets()
                for pid in to_remove:
                    secrets["proxies"].pop(pid, None)
                self._write_secrets(secrets)

            return {
                "removed": len(to_remove),
                "unique_ips": len(groups),
                "kept": len(groups) + skipped_protected,
                "skipped_protected": skipped_protected,
                "dry_run": bool(dry_run),
            }

    def _effective_stored_icloud_prime_url(self, sec: dict[str, Any]) -> str:
        raw_url = str((sec.get("settings") or {}).get("icloud_prime_url") or "").strip()
        if not raw_url:
            raw_url = str(os.environ.get("ICLOUD_PRIME_URL") or "").strip() or DEFAULT_ICLOUD_PRIME_URL
        try:
            return normalize_icloud_prime_url(raw_url)
        except ValueError:
            return DEFAULT_ICLOUD_PRIME_URL

    def _migrate_plaintext_icloud_prime_token(self) -> bool:
        """One-time migration: encrypt legacy plaintext `icloud_prime_token` and bind it to its stored URL."""
        with self._lock:
            sec = self._read_secrets()
            raw = str(sec.get("icloud_prime_token") or "").strip()
            if not raw:
                return False
            changed = False
            if not raw.startswith(VAULT_PREFIX):
                sec["icloud_prime_token"] = self.encrypt_secret(raw)
                changed = True
            if not str(sec.get("icloud_prime_token_bound_url") or "").strip():
                sec["icloud_prime_token_bound_url"] = self._effective_stored_icloud_prime_url(sec)
                changed = True
            if changed:
                self._write_secrets(sec)
            return changed

    def _effective_stored_yescaptcha_base(self, sec: dict[str, Any]) -> str:
        raw_base = str((sec.get("settings") or {}).get("yescaptcha_api_base") or "").strip()
        if not raw_base:
            return YESCAPTCHA_DEFAULT_API_BASE
        try:
            return normalize_yescaptcha_api_base(raw_base)
        except Exception:
            return raw_base.rstrip("/")

    def _migrate_plaintext_yescaptcha_key(self) -> bool:
        """One-time migration: encrypt legacy plaintext `yescaptcha_client_key` and bind it to its stored base."""
        with self._lock:
            sec = self._read_secrets()
            raw = str(sec.get("yescaptcha_client_key") or "").strip()
            if not raw:
                return False
            changed = False
            if not raw.startswith(VAULT_PREFIX):
                sec["yescaptcha_client_key"] = self.encrypt_secret(raw)
                changed = True
            if not str(sec.get("yescaptcha_key_api_base") or "").strip():
                sec["yescaptcha_key_api_base"] = self._effective_stored_yescaptcha_base(sec)
                changed = True
            if changed:
                self._write_secrets(sec)
            return changed

    def _inspect_yescaptcha_key(self, raw_stored: Any) -> tuple[str, str]:
        """Inspect stored `yescaptcha_client_key` and return `(plaintext_key, status)`.

        Status is one of:
        - `"missing"`: no key stored
        - `"configured"`: stored key decrypted (or legacy plaintext) and usable
        - `"corrupted"`: ciphertext is stored (`v1:...`) but cannot be decrypted (e.g. vault master key rotated)
        """
        raw = str(raw_stored or "").strip()
        if not raw:
            return "", "missing"
        if raw.startswith(VAULT_PREFIX):
            try:
                plain = self.decrypt_secret(raw).strip()
            except ValueError:
                return "", "corrupted"
            return (plain, "configured") if plain else ("", "missing")
        # Legacy plaintext fallback if file was edited outside startup migration.
        return raw, "configured"

    def _unseal_yescaptcha_key(self, raw_stored: Any) -> str:
        plain, _ = self._inspect_yescaptcha_key(raw_stored)
        return plain

    def get_yescaptcha_key_api_base(self) -> str:
        """Return the normalized API Base the currently saved YesCaptcha key is bound to."""
        sec = self._read_secrets()
        if not self._unseal_yescaptcha_key(sec.get("yescaptcha_client_key")):
            return ""
        bound = str(sec.get("yescaptcha_key_api_base") or "").strip()
        if bound:
            try:
                return normalize_yescaptcha_api_base(bound)
            except Exception:
                return bound.rstrip("/")
        return self._effective_stored_yescaptcha_base(sec)

    # --- Settings ---
    def get_settings(self) -> dict[str, Any]:
        defaults = {
            "icloud_prime_url": DEFAULT_ICLOUD_PRIME_URL,
            "allow_direct_egress_fallback": True,
            "default_proxy_region": "any",
            "default_proxy_protocol": "socks5h",
            "proxy_rotation_strategy": "round_robin",
            "block_heavy_media_default": False,
            "yescaptcha_api_base": YESCAPTCHA_DEFAULT_API_BASE,
            "default_max_steps_per_run": 0,
            "default_max_tokens_per_run": 0,
            "default_max_cost_usd_per_run": 0.0,
            "watchdog_mode": "protect",
            "watchdog_inbound_isolation": True,
            "watchdog_action_gate": True,
            "watchdog_redact_pii": True,
            "watchdog_log_allowed": False,
        }
        sec = self._read_secrets()
        saved = sec.get("settings", {})
        merged = {**defaults, **saved}
        if not str(merged.get("yescaptcha_api_base") or "").strip():
            merged["yescaptcha_api_base"] = YESCAPTCHA_DEFAULT_API_BASE
        current_prime_url = self._effective_stored_icloud_prime_url(sec)
        merged["icloud_prime_url"] = current_prime_url
        prime_tok, _, prime_tok_bad = self._inspect_encrypted_field(sec.get("icloud_prime_token"))
        raw_prime_bound = str(sec.get("icloud_prime_token_bound_url") or "").strip()
        prime_bound_url = ""
        if raw_prime_bound:
            try:
                prime_bound_url = normalize_icloud_prime_url(raw_prime_bound)
            except ValueError:
                prime_bound_url = raw_prime_bound.rstrip("/")
        prime_tok_mismatch = bool(prime_tok) and not prime_tok_bad and bool(
            prime_bound_url and prime_bound_url != current_prime_url
        )
        prime_tok_valid = bool(prime_tok) and not prime_tok_bad and not prime_tok_mismatch
        merged["has_icloud_prime_token"] = prime_tok_valid
        merged["icloud_prime_token_unreadable"] = prime_tok_bad
        merged["icloud_prime_token_mismatch"] = prime_tok_mismatch
        merged["masked_icloud_prime_token"] = mask_secret(prime_tok) if prime_tok_valid else ""
        current_base = self._effective_stored_yescaptcha_base(sec)
        yc_key, yc_status = self._inspect_yescaptcha_key(sec.get("yescaptcha_client_key"))
        raw_bound = str(sec.get("yescaptcha_key_api_base") or "").strip()
        bound_base = ""
        if raw_bound:
            try:
                bound_base = normalize_yescaptcha_api_base(raw_bound)
            except Exception:
                bound_base = raw_bound.rstrip("/")
        if yc_status == "configured" and bound_base and bound_base != current_base:
            yc_status = "base_mismatch"
        merged["has_yescaptcha_key"] = yc_status == "configured"
        merged["yescaptcha_key_status"] = yc_status
        merged["yescaptcha_key_unreadable"] = yc_status == "corrupted"
        merged["yescaptcha_key_bound_base"] = bound_base if yc_status == "base_mismatch" else ""
        merged["masked_yescaptcha_key"] = mask_secret(yc_key) if yc_status == "configured" else ""
        return merged

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            secrets = self._read_secrets()
            cur = secrets.get("settings", {})
            old_base = self._effective_stored_yescaptcha_base(secrets)
            existing_raw_key = str(secrets.get("yescaptcha_client_key") or "").strip()
            existing_key = self._unseal_yescaptcha_key(existing_raw_key)
            existing_bound_base = str(secrets.get("yescaptcha_key_api_base") or "").strip() or (
                old_base if existing_raw_key else ""
            )
            if existing_bound_base:
                try:
                    existing_bound_base = normalize_yescaptcha_api_base(existing_bound_base)
                except Exception:
                    existing_bound_base = existing_bound_base.rstrip("/")

            new_base = old_base
            if "yescaptcha_api_base" in patch:
                new_base = normalize_yescaptcha_api_base(str(patch["yescaptcha_api_base"] or ""))

            clear_yc = bool(patch.get("clear_yescaptcha_client_key"))
            incoming_yc_key = (
                str(patch["yescaptcha_client_key"]).strip()
                if "yescaptcha_client_key" in patch and patch["yescaptcha_client_key"] is not None
                else ""
            )
            if (
                "yescaptcha_api_base" in patch
                and existing_raw_key
                and not clear_yc
                and not incoming_yc_key
                and new_base != existing_bound_base
            ):
                raise ValueError("修改 YesCaptcha API Base 时请重新输入 clientKey 或先清除原密钥，已保存密钥仅绑定原服务地址")

            old_prime_url = self._effective_stored_icloud_prime_url(secrets)
            existing_raw_prime_tok = str(secrets.get("icloud_prime_token") or "").strip()
            existing_prime_tok, _, _ = self._inspect_encrypted_field(existing_raw_prime_tok)
            existing_prime_bound = str(secrets.get("icloud_prime_token_bound_url") or "").strip() or (
                old_prime_url if existing_raw_prime_tok else ""
            )
            if existing_prime_bound:
                try:
                    existing_prime_bound = normalize_icloud_prime_url(existing_prime_bound)
                except ValueError:
                    existing_prime_bound = existing_prime_bound.rstrip("/")

            new_prime_url = old_prime_url
            if "icloud_prime_url" in patch:
                new_prime_url = normalize_icloud_prime_url(patch["icloud_prime_url"])

            clear_prime_tok = bool(patch.get("clear_icloud_prime_token"))
            incoming_prime_tok = (
                validate_icloud_prime_token(str(patch["icloud_prime_token"]))
                if "icloud_prime_token" in patch and patch["icloud_prime_token"] is not None
                else ""
            )
            if (
                "icloud_prime_url" in patch
                and existing_raw_prime_tok
                and not clear_prime_tok
                and not incoming_prime_tok
                and new_prime_url != existing_prime_bound
            ):
                raise ValueError("修改 iCloud Prime 服务地址时请重新输入访问令牌或先清除原令牌，已保存令牌仅绑定原服务地址")

            for k in (
                "allow_direct_egress_fallback",
                "default_proxy_region",
                "default_proxy_protocol",
                "proxy_rotation_strategy",
                "block_heavy_media_default",
            ):
                if k in patch:
                    cur[k] = patch[k]
            if "icloud_prime_url" in patch:
                cur["icloud_prime_url"] = new_prime_url
            if "yescaptcha_api_base" in patch:
                cur["yescaptcha_api_base"] = new_base
            if any(
                k in patch
                for k in ("default_max_steps_per_run", "default_max_tokens_per_run", "default_max_cost_usd_per_run")
            ):
                normalized_budget = normalize_budget_limits(
                    max_steps=patch.get("default_max_steps_per_run", cur.get("default_max_steps_per_run", 0)),
                    max_tokens=patch.get("default_max_tokens_per_run", cur.get("default_max_tokens_per_run", 0)),
                    max_cost_usd=patch.get(
                        "default_max_cost_usd_per_run", cur.get("default_max_cost_usd_per_run", 0.0)
                    ),
                )
                cur["default_max_steps_per_run"] = normalized_budget.max_steps
                cur["default_max_tokens_per_run"] = normalized_budget.max_tokens
                cur["default_max_cost_usd_per_run"] = normalized_budget.max_cost_usd
            if "watchdog_mode" in patch:
                wd_mode = str(patch["watchdog_mode"] or "").strip().lower()
                if wd_mode not in ("protect", "audit", "strict"):
                    raise ValueError(f"无效的看门狗模式：{patch['watchdog_mode']}（仅支持 protect / audit / strict）")
                cur["watchdog_mode"] = wd_mode
            for wk in (
                "watchdog_inbound_isolation",
                "watchdog_action_gate",
                "watchdog_redact_pii",
                "watchdog_log_allowed",
            ):
                if wk in patch:
                    wv = patch[wk]
                    if isinstance(wv, bool):
                        cur[wk] = wv
                    elif isinstance(wv, int) and wv in (0, 1):
                        cur[wk] = bool(wv)
                    else:
                        raise ValueError(f"看门狗开关项 {wk} 须为布尔值")
            if clear_prime_tok:
                secrets["icloud_prime_token"] = ""
                secrets["icloud_prime_token_bound_url"] = ""
            elif incoming_prime_tok:
                secrets["icloud_prime_token"] = self.encrypt_secret(incoming_prime_tok)
                secrets["icloud_prime_token_bound_url"] = new_prime_url
            elif existing_prime_tok:
                if not existing_raw_prime_tok.startswith(VAULT_PREFIX):
                    secrets["icloud_prime_token"] = self.encrypt_secret(existing_prime_tok)
                if not str(secrets.get("icloud_prime_token_bound_url") or "").strip():
                    secrets["icloud_prime_token_bound_url"] = existing_prime_bound
            if clear_yc:
                secrets["yescaptcha_client_key"] = ""
                secrets["yescaptcha_key_api_base"] = ""
            elif incoming_yc_key:
                secrets["yescaptcha_client_key"] = self.encrypt_secret(incoming_yc_key)
                secrets["yescaptcha_key_api_base"] = new_base
            elif existing_key:
                # Also migrate legacy plaintext keys on any settings save.
                if not existing_raw_key.startswith(VAULT_PREFIX):
                    secrets["yescaptcha_client_key"] = self.encrypt_secret(existing_key)
                if not str(secrets.get("yescaptcha_key_api_base") or "").strip():
                    secrets["yescaptcha_key_api_base"] = existing_bound_base
            secrets["settings"] = cur
            self._write_secrets(secrets)
        return self.get_settings()

    def get_icloud_prime_token(self, *, service_url: str = "") -> str:
        sec = self._read_secrets()
        plain, _, unreadable = self._inspect_encrypted_field(sec.get("icloud_prime_token"))
        if unreadable or not plain:
            return ""
        target_url = (
            normalize_icloud_prime_url(service_url)
            if (service_url or "").strip()
            else self._effective_stored_icloud_prime_url(sec)
        )
        raw_bound = str(sec.get("icloud_prime_token_bound_url") or "").strip()
        if raw_bound:
            try:
                bound_url = normalize_icloud_prime_url(raw_bound)
            except ValueError:
                bound_url = raw_bound.rstrip("/")
            if bound_url and bound_url != target_url:
                return ""
        return plain

    def get_yescaptcha_client_key(self, *, api_base: str = "") -> str:
        sec = self._read_secrets()
        key = self._unseal_yescaptcha_key(sec.get("yescaptcha_client_key"))
        if not key:
            return ""
        if (api_base or "").strip():
            target = normalize_yescaptcha_api_base(api_base)
            bound = self.get_yescaptcha_key_api_base()
            if bound and target != bound:
                return ""
        return key

    # --- Outgoing Webhook Notifications (encrypted at rest in secrets.json) ---
    def _inspect_encrypted_field(self, raw_stored: Any) -> tuple[str, bool, bool]:
        """Return `(plaintext, has_stored, unreadable)` for an encrypted secrets.json field."""
        raw = str(raw_stored or "").strip()
        if not raw:
            return "", False, False
        if raw.startswith(VAULT_PREFIX):
            try:
                plain = self.decrypt_secret(raw).strip()
            except ValueError:
                return "", True, True
            return (plain, True, False) if plain else ("", False, False)
        return raw, True, False

    def get_notification_settings(self, *, include_secrets: bool = False) -> dict[str, Any]:
        sec = self._read_secrets()
        raw = sec.get("notifications")
        stored = raw if isinstance(raw, dict) else {}
        try:
            channel = normalize_channel(str(stored.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
        except Exception:
            channel = DEFAULT_NOTIFICATION_CHANNEL
        events = normalize_events(stored.get("events") if isinstance(stored.get("events"), dict) else None)
        url_plain, _, url_bad = self._inspect_encrypted_field(stored.get("webhook_url_enc"))
        sig_plain, _, sig_bad = self._inspect_encrypted_field(stored.get("signing_secret_enc"))
        tok_plain, _, tok_bad = self._inspect_encrypted_field(stored.get("bot_token_enc"))
        f_sec_plain, _, f_sec_bad = self._inspect_encrypted_field(stored.get("feishu_app_secret_enc"))
        f_vtok_plain, _, f_vtok_bad = self._inspect_encrypted_field(stored.get("feishu_verification_token_enc"))
        f_ekey_plain, _, f_ekey_bad = self._inspect_encrypted_field(stored.get("feishu_encrypt_key_enc"))
        try:
            feishu_mode = normalize_feishu_mode(str(stored.get("feishu_mode") or DEFAULT_FEISHU_MODE))
        except Exception:
            feishu_mode = DEFAULT_FEISHU_MODE
        try:
            feishu_domain = normalize_feishu_domain(str(stored.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
        except Exception:
            feishu_domain = DEFAULT_FEISHU_DOMAIN
        try:
            feishu_callback_mode = normalize_feishu_callback_mode(
                str(stored.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE)
            )
        except Exception:
            feishu_callback_mode = DEFAULT_FEISHU_CALLBACK_MODE
        try:
            feishu_receive_id_type = normalize_feishu_receive_id_type(
                str(stored.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE)
            )
        except Exception:
            feishu_receive_id_type = DEFAULT_FEISHU_RECEIVE_ID_TYPE
        try:
            feishu_allowed_open_ids = normalize_feishu_allowed_open_ids(stored.get("feishu_allowed_open_ids"))
        except Exception:
            feishu_allowed_open_ids = []
        feishu_app_id = str(stored.get("feishu_app_id") or "").strip()
        feishu_receive_id = str(stored.get("feishu_receive_id") or "").strip()
        chat_id = str(stored.get("telegram_chat_id") or "").strip()
        pub_url_raw = str(stored.get("public_base_url") or "").strip()
        try:
            pub_url = normalize_public_base_url(pub_url_raw) if pub_url_raw else ""
        except Exception:
            pub_url = ""
        out: dict[str, Any] = {
            "enabled": bool(stored.get("enabled", False)),
            "channel": channel,
            "has_webhook_url": bool(url_plain),
            "masked_webhook_url": mask_webhook_url(url_plain) if url_plain else "",
            "webhook_url_unreadable": url_bad,
            "has_signing_secret": bool(sig_plain),
            "masked_signing_secret": mask_secret(sig_plain) if sig_plain else "",
            "signing_secret_unreadable": sig_bad,
            "has_bot_token": bool(tok_plain),
            "masked_bot_token": mask_secret(tok_plain) if tok_plain else "",
            "bot_token_unreadable": tok_bad,
            "telegram_chat_id": chat_id,
            "feishu_mode": feishu_mode,
            "feishu_domain": feishu_domain,
            "feishu_callback_mode": feishu_callback_mode,
            "feishu_app_id": feishu_app_id,
            "has_feishu_app_secret": bool(f_sec_plain),
            "masked_feishu_app_secret": mask_secret(f_sec_plain) if f_sec_plain else "",
            "feishu_app_secret_unreadable": f_sec_bad,
            "feishu_receive_id_type": feishu_receive_id_type,
            "feishu_receive_id": feishu_receive_id,
            "has_feishu_verification_token": bool(f_vtok_plain),
            "masked_feishu_verification_token": mask_secret(f_vtok_plain) if f_vtok_plain else "",
            "feishu_verification_token_unreadable": f_vtok_bad,
            "has_feishu_encrypt_key": bool(f_ekey_plain),
            "masked_feishu_encrypt_key": mask_secret(f_ekey_plain) if f_ekey_plain else "",
            "feishu_encrypt_key_unreadable": f_ekey_bad,
            "feishu_allowed_open_ids": feishu_allowed_open_ids,
            "public_base_url": pub_url,
            "remote_action_enabled": bool(stored.get("remote_action_enabled", True)),
            "events": events,
        }
        if include_secrets:
            out["webhook_url"] = url_plain
            out["signing_secret"] = sig_plain
            out["bot_token"] = tok_plain
            out["feishu_app_secret"] = f_sec_plain
            out["feishu_verification_token"] = f_vtok_plain
            out["feishu_encrypt_key"] = f_ekey_plain
        return out

    def update_notification_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("通知配置必须是 JSON 对象")
        with self._lock:
            sec = self._read_secrets()
            raw = sec.get("notifications")
            cur = dict(raw) if isinstance(raw, dict) else {}
            try:
                old_channel = normalize_channel(str(cur.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
            except Exception:
                old_channel = DEFAULT_NOTIFICATION_CHANNEL

            next_channel = (
                normalize_channel(str(patch.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
                if "channel" in patch and patch["channel"] is not None
                else old_channel
            )
            channel_changed = next_channel != old_channel

            next_enabled = bool(patch["enabled"]) if "enabled" in patch else bool(cur.get("enabled", False))
            next_events = (
                normalize_events(patch["events"])
                if "events" in patch and isinstance(patch["events"], dict)
                else normalize_events(cur.get("events") if isinstance(cur.get("events"), dict) else DEFAULT_NOTIFICATION_EVENTS)
            )
            next_chat_id = (
                str(patch["telegram_chat_id"]).strip()
                if "telegram_chat_id" in patch and patch["telegram_chat_id"] is not None
                else ("" if channel_changed else str(cur.get("telegram_chat_id") or "").strip())
            )
            if next_channel == "telegram" and next_chat_id:
                next_chat_id = validate_telegram_chat_id(next_chat_id)
            elif next_channel != "telegram":
                next_chat_id = ""

            old_url_plain, _, old_url_bad = self._inspect_encrypted_field(cur.get("webhook_url_enc"))

            # Never reuse stored webhook/secret/token across different channels.
            next_url_enc = "" if channel_changed else str(cur.get("webhook_url_enc") or "")
            next_sig_enc = "" if channel_changed else str(cur.get("signing_secret_enc") or "")
            next_tok_enc = "" if channel_changed else str(cur.get("bot_token_enc") or "")

            next_feishu_mode = (
                normalize_feishu_mode(str(patch.get("feishu_mode") or DEFAULT_FEISHU_MODE))
                if "feishu_mode" in patch and patch["feishu_mode"] is not None
                else (DEFAULT_FEISHU_MODE if channel_changed else str(cur.get("feishu_mode") or DEFAULT_FEISHU_MODE))
            )
            if next_channel != "feishu":
                next_feishu_mode = DEFAULT_FEISHU_MODE
            next_feishu_domain = (
                normalize_feishu_domain(str(patch.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
                if "feishu_domain" in patch and patch["feishu_domain"] is not None
                else (DEFAULT_FEISHU_DOMAIN if channel_changed else str(cur.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
            )
            next_feishu_cb_mode = (
                normalize_feishu_callback_mode(str(patch.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE))
                if "feishu_callback_mode" in patch and patch["feishu_callback_mode"] is not None
                else (
                    DEFAULT_FEISHU_CALLBACK_MODE
                    if channel_changed
                    else str(cur.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE)
                )
            )
            next_feishu_app_id = (
                str(patch.get("feishu_app_id") or "").strip()
                if "feishu_app_id" in patch and patch["feishu_app_id"] is not None
                else ("" if channel_changed else str(cur.get("feishu_app_id") or "").strip())
            )
            if next_channel == "feishu" and next_feishu_app_id:
                next_feishu_app_id = validate_feishu_app_id(next_feishu_app_id)
            elif next_channel != "feishu":
                next_feishu_app_id = ""
            next_feishu_recv_type = (
                normalize_feishu_receive_id_type(str(patch.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE))
                if "feishu_receive_id_type" in patch and patch["feishu_receive_id_type"] is not None
                else (
                    DEFAULT_FEISHU_RECEIVE_ID_TYPE
                    if channel_changed
                    else str(cur.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE)
                )
            )
            next_feishu_recv_id = (
                str(patch.get("feishu_receive_id") or "").strip()
                if "feishu_receive_id" in patch and patch["feishu_receive_id"] is not None
                else ("" if channel_changed else str(cur.get("feishu_receive_id") or "").strip())
            )
            if next_channel == "feishu" and next_feishu_recv_id:
                next_feishu_recv_id = validate_feishu_receive_id(next_feishu_recv_id, next_feishu_recv_type)
            elif next_channel != "feishu":
                next_feishu_recv_id = ""
            next_feishu_allowed = (
                normalize_feishu_allowed_open_ids(patch.get("feishu_allowed_open_ids"))
                if "feishu_allowed_open_ids" in patch
                else ([] if channel_changed else normalize_feishu_allowed_open_ids(cur.get("feishu_allowed_open_ids")))
            )
            if next_channel != "feishu":
                next_feishu_allowed = []

            next_f_sec_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_app_secret_enc") or "")
            next_f_vtok_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_verification_token_enc") or "")
            next_f_ekey_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_encrypt_key_enc") or "")

            old_app_id = str(cur.get("feishu_app_id") or "").strip()
            old_domain = str(cur.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN).strip().lower()
            if next_channel == "feishu" and (next_feishu_app_id != old_app_id or next_feishu_domain != old_domain):
                # Never bind an old app's secret or callback credentials to a different app_id or region.
                next_f_sec_enc = ""
                next_f_vtok_enc = ""
                next_f_ekey_enc = ""

            if patch.get("clear_feishu_app_secret"):
                next_f_sec_enc = ""
            elif "feishu_app_secret" in patch and patch["feishu_app_secret"] is not None:
                raw_fs = str(patch["feishu_app_secret"]).strip()
                if raw_fs:
                    next_f_sec_enc = self.encrypt_secret(raw_fs)

            if patch.get("clear_feishu_verification_token"):
                next_f_vtok_enc = ""
            elif "feishu_verification_token" in patch and patch["feishu_verification_token"] is not None:
                raw_vt = str(patch["feishu_verification_token"]).strip()
                if raw_vt:
                    next_f_vtok_enc = self.encrypt_secret(raw_vt)

            if patch.get("clear_feishu_encrypt_key"):
                next_f_ekey_enc = ""
            elif "feishu_encrypt_key" in patch and patch["feishu_encrypt_key"] is not None:
                raw_ek = str(patch["feishu_encrypt_key"]).strip()
                if raw_ek:
                    next_f_ekey_enc = self.encrypt_secret(raw_ek)

            if patch.get("clear_webhook_url"):
                next_url_enc = ""
                # Never leave an orphaned signing secret bound to a future replacement webhook URL.
                next_sig_enc = ""
            elif "webhook_url" in patch and patch["webhook_url"] is not None:
                raw_url = str(patch["webhook_url"]).strip()
                if raw_url:
                    norm_new_url = normalize_webhook_url(raw_url)
                    if channel_changed or old_url_bad or norm_new_url != old_url_plain:
                        next_sig_enc = ""
                    next_url_enc = self.encrypt_secret(norm_new_url)

            if patch.get("clear_signing_secret"):
                next_sig_enc = ""
            elif "signing_secret" in patch and patch["signing_secret"] is not None:
                raw_sig = str(patch["signing_secret"]).strip()
                if raw_sig:
                    next_sig_enc = self.encrypt_secret(raw_sig)

            if patch.get("clear_bot_token"):
                next_tok_enc = ""
            elif "bot_token" in patch and patch["bot_token"] is not None:
                raw_tok = str(patch["bot_token"]).strip()
                if raw_tok:
                    next_tok_enc = self.encrypt_secret(validate_telegram_token(raw_tok))

            url_plain, _, url_bad = self._inspect_encrypted_field(next_url_enc)
            tok_plain, _, tok_bad = self._inspect_encrypted_field(next_tok_enc)
            _, _, sig_bad = self._inspect_encrypted_field(next_sig_enc)
            f_sec_plain, _, f_sec_bad = self._inspect_encrypted_field(next_f_sec_enc)
            f_vtok_plain, _, f_vtok_bad = self._inspect_encrypted_field(next_f_vtok_enc)
            f_ekey_plain, _, f_ekey_bad = self._inspect_encrypted_field(next_f_ekey_enc)
            if next_enabled:
                if next_channel == "telegram":
                    if tok_bad:
                        raise ValueError("已保存的 Bot Token 无法解密，请先清除或重新填写")
                    if not tok_plain or not next_chat_id:
                        raise ValueError("启用 Telegram 推送前请先填写 Bot Token 与 Chat ID")
                    validate_telegram_chat_id(next_chat_id)
                elif next_channel == "feishu" and next_feishu_mode == "app":
                    if f_sec_bad:
                        raise ValueError("已保存的飞书/Lark App Secret 无法解密，请先清除或重新填写")
                    if not next_feishu_app_id or not f_sec_plain or not next_feishu_recv_id:
                        raise ValueError("启用飞书/Lark 自建应用模式前，请填写 App ID、App Secret 与接收对象 ID")
                    if next_feishu_recv_type != "open_id" and not next_feishu_allowed:
                        raise ValueError("接收对象为群聊、邮箱或 user_id 时，必须填写至少一个允许审批的成员 Open ID")
                    if next_feishu_cb_mode == "webhook":
                        if f_vtok_bad or f_ekey_bad:
                            raise ValueError("已保存的回调凭据无法解密，请先清除或重新填写")
                        if not f_vtok_plain and not f_ekey_plain:
                            raise ValueError("HTTP 回调模式必须配置 Verification Token 或 Encrypt Key")
                else:
                    if url_bad:
                        raise ValueError("已保存的 Webhook 地址无法解密，请先清除或重新填写")
                    if not url_plain:
                        raise ValueError("启用推送前请先配置 Webhook 地址")
                    if next_channel in SIGNING_CHANNELS and sig_bad:
                        raise ValueError("已保存的签名密钥无法解密，请先清除或重新填写")

            next_pub_url = (
                normalize_public_base_url(str(patch.get("public_base_url") or ""))
                if "public_base_url" in patch and patch["public_base_url"] is not None
                else str(cur.get("public_base_url") or "").strip()
            )
            if next_pub_url:
                next_pub_url = normalize_public_base_url(next_pub_url)
            next_remote_action = (
                bool(patch["remote_action_enabled"])
                if "remote_action_enabled" in patch and patch["remote_action_enabled"] is not None
                else bool(cur.get("remote_action_enabled", True))
            )

            sec["notifications"] = {
                "enabled": next_enabled,
                "channel": next_channel,
                "webhook_url_enc": next_url_enc,
                "signing_secret_enc": next_sig_enc,
                "bot_token_enc": next_tok_enc,
                "telegram_chat_id": next_chat_id,
                "feishu_mode": next_feishu_mode,
                "feishu_domain": next_feishu_domain,
                "feishu_callback_mode": next_feishu_cb_mode,
                "feishu_app_id": next_feishu_app_id,
                "feishu_app_secret_enc": next_f_sec_enc,
                "feishu_receive_id_type": next_feishu_recv_type,
                "feishu_receive_id": next_feishu_recv_id,
                "feishu_verification_token_enc": next_f_vtok_enc,
                "feishu_encrypt_key_enc": next_f_ekey_enc,
                "feishu_allowed_open_ids": next_feishu_allowed,
                "public_base_url": next_pub_url,
                "remote_action_enabled": next_remote_action,
                "events": next_events,
            }
            self._write_secrets(sec)
        self.log_audit(
            "notification",
            "update",
            {
                "enabled": next_enabled,
                "channel": next_channel,
                "feishu_mode": next_feishu_mode if next_channel == "feishu" else "",
                "feishu_domain": next_feishu_domain if next_channel == "feishu" else "",
                "feishu_callback_mode": next_feishu_cb_mode if next_channel == "feishu" else "",
                "events": next_events,
            },
        )
        return self.get_notification_settings(include_secrets=False)

    # --- Built-in Mailbox Vault (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
    def upsert_icloud_master(
        self,
        *,
        email: str,
        app_password: str,
        imap_host: str = "imap.mail.me.com",
        imap_port: int = 993,
    ) -> dict[str, Any]:
        addr = email.strip().lower()
        if not _EMAIL_BASIC_RE.match(addr):
            raise ValueError("请输入有效的 iCloud 主邮箱地址")
        clean_pwd = app_password.strip()
        host = (imap_host or "imap.mail.me.com").strip()
        port = int(imap_port or 993)

        with self._lock:
            secrets = self._read_secrets()
            existing = secrets["icloud_masters"].get(addr, {})
            final_pwd = clean_pwd or existing.get("app_password", "")
            if not final_pwd:
                raise ValueError("请输入 iCloud 应用专用密码 (xxxx-xxxx-xxxx-xxxx)")
            secrets["icloud_masters"][addr] = {
                "email": addr,
                "app_password": final_pwd,
                "imap_host": host,
                "imap_port": port,
                "updated_at": time.time(),
            }
            self._write_secrets(secrets)
            # Also register the master address itself as a directly readable mailbox
            self.upsert_mailbox_credentials(
                [
                    (
                        addr,
                        {
                            "kind": "icloud_imap",
                            "master_email": addr,
                            "imap_host": host,
                            "imap_port": port,
                        },
                    )
                ]
            )

            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                    VALUES (?, 'icloud', 'icloud_imap', ?, 'iCloud 主邮箱', 'ready', 1, ?)
                    ON CONFLICT(email) DO UPDATE SET
                        source='icloud',
                        kind='icloud_imap',
                        master_email=excluded.master_email,
                        status='ready',
                        has_token=1,
                        synced_at=excluded.synced_at
                    """,
                    (addr, addr, time.time()),
                )
        return {
            "email": addr,
            "imap_host": host,
            "imap_port": port,
            "masked_password": mask_secret(final_pwd),
        }

    def list_icloud_masters(self) -> list[dict[str, Any]]:
        masters = self._read_secrets().get("icloud_masters", {})
        out = []
        for addr, info in sorted(masters.items()):
            out.append(
                {
                    "email": addr,
                    "imap_host": info.get("imap_host", "imap.mail.me.com"),
                    "imap_port": info.get("imap_port", 993),
                    "masked_password": mask_secret(info.get("app_password", "")),
                    "updated_at": info.get("updated_at", 0),
                }
            )
        return out

    def delete_icloud_master(self, email: str) -> bool:
        addr = email.strip().lower()
        with self._lock:
            secrets = self._read_secrets()
            existed = secrets["icloud_masters"].pop(addr, None) is not None
            self._write_secrets(secrets)
        return existed

    # --- Cloudflare Temp Email (Domain Mailbox) Providers (encrypted at rest in secrets.json) ---
    def _serialize_cf_provider(
        self,
        item: dict[str, Any],
        *,
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        admin_plain, admin_stored, admin_bad = self._inspect_encrypted_field(item.get("admin_password_enc"))
        site_plain, site_stored, site_bad = self._inspect_encrypted_field(item.get("site_password_enc"))

        def _pw_state(plain: str, stored: bool, bad: bool) -> str:
            if bad:
                return "undecryptable"
            if plain:
                return "configured"
            return "missing" if not stored else "missing"

        raw_domains = item.get("domains") if isinstance(item.get("domains"), list) else []
        domains: list[str] = []
        seen_d: set[str] = set()
        for d in raw_domains:
            nd = normalize_domain_name(str(d or ""))
            if nd and nd not in seen_d:
                seen_d.add(nd)
                domains.append(nd)

        raw_rand = item.get("random_subdomain_domains") if isinstance(item.get("random_subdomain_domains"), list) else []
        rand_domains: list[str] = []
        seen_r: set[str] = set()
        for d in raw_rand:
            nd = normalize_domain_name(str(d or ""))
            if nd and nd not in seen_r:
                seen_r.add(nd)
                rand_domains.append(nd)

        default_domain = normalize_domain_name(str(item.get("default_domain") or ""))
        if not default_domain and domains:
            default_domain = domains[0]
        base_url = str(item.get("base_url") or "").strip()
        out: dict[str, Any] = {
            "id": str(item.get("id") or "").strip(),
            "name": str(item.get("name") or "").strip() or extract_base_url_host(base_url),
            "base_url": base_url,
            "host": extract_base_url_host(base_url),
            "default_domain": default_domain,
            "domains": domains,
            "random_subdomain_domains": rand_domains,
            "enable_prefix": bool(item.get("enable_prefix", True)),
            "enable_random_subdomain": bool(item.get("enable_random_subdomain", False)),
            "name_prefix": str(item.get("name_prefix") or "").strip()[:16],
            "name_length": max(4, min(int(item.get("name_length") or DEFAULT_LOCAL_PART_LEN), 30)),
            "auto_create_on_lease": bool(item.get("auto_create_on_lease", True)),
            "enabled": bool(item.get("enabled", True)),
            "disable_admin_password_check": bool(item.get("disable_admin_password_check", False)),
            "server_version": str(item.get("server_version") or "").strip()[:40],
            "last_tested_at": float(item.get("last_tested_at") or 0),
            "last_error": str(item.get("last_error") or "")[:300],
            "created_at": float(item.get("created_at") or 0),
            "updated_at": float(item.get("updated_at") or 0),
            "has_admin_password": bool(admin_plain),
            "admin_password_state": _pw_state(admin_plain, admin_stored, admin_bad),
            "masked_admin_password": mask_secret(admin_plain) if admin_plain else "",
            "has_site_password": bool(site_plain),
            "site_password_state": _pw_state(site_plain, site_stored, site_bad),
            "masked_site_password": mask_secret(site_plain) if site_plain else "",
        }
        if include_secrets:
            out["admin_password"] = admin_plain
            out["site_password"] = site_plain
        return out

    def list_cf_temp_email_providers(self, *, include_secrets: bool = False) -> list[dict[str, Any]]:
        raw = self._read_secrets().get("cf_temp_email_providers")
        if not isinstance(raw, dict):
            return []
        items = [
            self._serialize_cf_provider(v, include_secrets=include_secrets)
            for v in raw.values()
            if isinstance(v, dict) and str(v.get("id") or "").strip()
        ]
        items.sort(key=lambda item: (item.get("created_at") or 0.0, item.get("id") or ""))
        return items

    def get_cf_temp_email_provider(
        self, provider_id: str, *, include_secrets: bool = False
    ) -> dict[str, Any] | None:
        pid = (provider_id or "").strip()
        if not pid:
            return None
        raw = self._read_secrets().get("cf_temp_email_providers")
        if not isinstance(raw, dict):
            return None
        item = raw.get(pid)
        if not isinstance(item, dict):
            return None
        return self._serialize_cf_provider(item, include_secrets=include_secrets)

    def upsert_cf_temp_email_provider(
        self,
        *,
        provider_id: str = "",
        name: str = "",
        base_url: str,
        admin_password: str = "",
        clear_admin_password: bool = False,
        site_password: str = "",
        clear_site_password: bool = False,
        default_domain: str = "",
        domains: list[str] | None = None,
        random_subdomain_domains: list[str] | None = None,
        enable_prefix: bool = True,
        enable_random_subdomain: bool = False,
        name_prefix: str = "",
        name_length: int = DEFAULT_LOCAL_PART_LEN,
        auto_create_on_lease: bool = True,
        enabled: bool = True,
        disable_admin_password_check: bool | None = None,
        server_version: str | None = None,
        last_tested_at: float | None = None,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        try:
            norm_base = normalize_cf_email_base_url(base_url)
        except CfTempEmailError as exc:
            raise ValueError(str(exc)) from exc

        clean_name = (name or "").strip()[:60] or extract_base_url_host(norm_base)
        clean_prefix = re.sub(r"[^a-z0-9]", "", (name_prefix or "").strip().lower())[:16]
        try:
            clean_len = max(4, min(int(name_length or DEFAULT_LOCAL_PART_LEN), 30))
        except (TypeError, ValueError):
            clean_len = DEFAULT_LOCAL_PART_LEN

        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict):
                providers = {}
                sec["cf_temp_email_providers"] = providers

            pid = (provider_id or "").strip()
            existing = providers.get(pid) if (pid and isinstance(providers.get(pid), dict)) else None
            if not pid:
                pid = f"cf_{uuid.uuid4().hex[:8]}"
            now = time.time()
            url_changed = bool(existing and str(existing.get("base_url") or "").strip() != norm_base)

            def _resolve_secret(
                *,
                new_val: str,
                clear_flag: bool,
                existing_enc: Any,
                label: str,
            ) -> str:
                clean_new = (new_val or "").strip()
                if clear_flag:
                    return ""
                if clean_new:
                    return self.encrypt_secret(clean_new)
                if not existing_enc:
                    return ""
                if url_changed:
                    raise ValueError(f"修改服务地址后不可复用旧{label}，请重新填写或先清除")
                _, _, unreadable = self._inspect_encrypted_field(existing_enc)
                if unreadable:
                    raise ValueError(f"已保存的{label}无法使用当前主密钥解密，请重新填写或清除")
                return str(existing_enc)

            next_admin_enc = _resolve_secret(
                new_val=admin_password,
                clear_flag=clear_admin_password,
                existing_enc=existing.get("admin_password_enc") if existing else "",
                label="管理员密码",
            )
            next_site_enc = _resolve_secret(
                new_val=site_password,
                clear_flag=clear_site_password,
                existing_enc=existing.get("site_password_enc") if existing else "",
                label="站点访问密码",
            )

            norm_domains: list[str] = []
            seen_d: set[str] = set()
            src_domains = domains if domains is not None else (existing.get("domains") if (existing and not url_changed) else [])
            if isinstance(src_domains, list):
                for d in src_domains:
                    nd = normalize_domain_name(str(d or ""))
                    if nd and nd not in seen_d:
                        seen_d.add(nd)
                        norm_domains.append(nd)

            norm_rand_domains: list[str] = []
            seen_r: set[str] = set()
            src_rand = (
                random_subdomain_domains
                if random_subdomain_domains is not None
                else (existing.get("random_subdomain_domains") if (existing and not url_changed) else [])
            )
            if isinstance(src_rand, list):
                for d in src_rand:
                    nd = normalize_domain_name(str(d or ""))
                    if nd and nd not in seen_r:
                        seen_r.add(nd)
                        norm_rand_domains.append(nd)

            norm_default = normalize_domain_name(default_domain) if default_domain else ""
            if default_domain.strip() and not norm_default:
                raise ValueError("默认域名格式无效，请输入类似 example.com 的域名")
            if norm_default and norm_default not in seen_d:
                norm_domains.append(norm_default)
                seen_d.add(norm_default)
            if not norm_default and norm_domains:
                norm_default = norm_domains[0]

            record: dict[str, Any] = {
                "id": pid,
                "name": clean_name,
                "base_url": norm_base,
                "admin_password_enc": next_admin_enc,
                "site_password_enc": next_site_enc,
                "default_domain": norm_default,
                "domains": norm_domains,
                "random_subdomain_domains": norm_rand_domains,
                "enable_prefix": bool(enable_prefix),
                "enable_random_subdomain": bool(enable_random_subdomain),
                "name_prefix": clean_prefix,
                "name_length": clean_len,
                "auto_create_on_lease": bool(auto_create_on_lease),
                "enabled": bool(enabled),
                "disable_admin_password_check": (
                    bool(disable_admin_password_check)
                    if disable_admin_password_check is not None
                    else bool(existing.get("disable_admin_password_check", False)) if (existing and not url_changed) else False
                ),
                "server_version": (
                    str(server_version or "").strip()[:40]
                    if server_version is not None
                    else (str(existing.get("server_version") or "").strip()[:40] if (existing and not url_changed) else "")
                ),
                "last_tested_at": (
                    float(last_tested_at)
                    if last_tested_at is not None
                    else (float(existing.get("last_tested_at") or 0.0) if (existing and not url_changed) else 0.0)
                ),
                "last_error": (
                    str(last_error or "")[:300]
                    if last_error is not None
                    else (str(existing.get("last_error") or "")[:300] if (existing and not url_changed) else "")
                ),
                "created_at": float(existing.get("created_at") or now) if existing else now,
                "updated_at": now,
            }
            providers[pid] = record
            self._write_secrets(sec)

        self.log_audit(
            "mail_vault",
            "upsert_cf_provider",
            {"provider_id": pid, "base_url": norm_base, "domains": norm_domains[:10], "enabled": bool(enabled)},
        )
        return self._serialize_cf_provider(record, include_secrets=False)

    def update_cf_temp_email_provider_probe(
        self,
        provider_id: str,
        *,
        domains: list[str] | None = None,
        random_subdomain_domains: list[str] | None = None,
        default_domain: str = "",
        server_version: str = "",
        disable_admin_password_check: bool | None = None,
        last_error: str = "",
    ) -> dict[str, Any] | None:
        pid = (provider_id or "").strip()
        if not pid:
            return None
        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict) or not isinstance(providers.get(pid), dict):
                return None
            rec = dict(providers[pid])
            now = time.time()
            if domains is not None:
                norm_d = [nd for d in domains if (nd := normalize_domain_name(str(d or "")))]
                rec["domains"] = list(dict.fromkeys(norm_d))
            if random_subdomain_domains is not None:
                norm_r = [nd for d in random_subdomain_domains if (nd := normalize_domain_name(str(d or "")))]
                rec["random_subdomain_domains"] = list(dict.fromkeys(norm_r))
            if default_domain:
                nd = normalize_domain_name(default_domain)
                if nd:
                    rec["default_domain"] = nd
            elif rec.get("domains") and not rec.get("default_domain"):
                rec["default_domain"] = rec["domains"][0]
            if server_version:
                rec["server_version"] = server_version.strip()[:40]
            if disable_admin_password_check is not None:
                rec["disable_admin_password_check"] = bool(disable_admin_password_check)
            rec["last_tested_at"] = now
            rec["last_error"] = (last_error or "")[:300]
            rec["updated_at"] = now
            providers[pid] = rec
            self._write_secrets(sec)
        return self._serialize_cf_provider(rec, include_secrets=False)

    def delete_cf_temp_email_provider(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip()
        if not pid:
            return False
        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict):
                return False
            existed = providers.pop(pid, None) is not None
            if existed:
                self._write_secrets(sec)
        if existed:
            self.log_audit("mail_vault", "delete_cf_provider", {"provider_id": pid})
        return existed

    def get_mailbox_meta_map(self, emails: list[str]) -> dict[str, dict[str, Any]]:
        """Return safe non-secret metadata (``provider_id``, ``remote_address_id``) for a page of emails."""
        clean = [e.strip().lower() for e in emails if (e or "").strip()]
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        with self._lock, self._connect_mail_vault() as vconn:
            rows = vconn.execute(
                f"SELECT email, kind, cred_json FROM mail_credentials WHERE email IN ({placeholders})",
                clean,
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                cred = json.loads(r["cred_json"])
            except Exception:
                continue
            if not isinstance(cred, dict):
                continue
            out[str(r["email"])] = {
                "kind": str(cred.get("kind") or r["kind"] or ""),
                "provider_id": str(cred.get("provider_id") or ""),
                "remote_address_id": cred.get("remote_address_id"),
            }
        return out

    def upsert_mailbox_credentials(self, items: list[tuple[str, dict[str, Any]]]) -> int:
        if not items:
            return 0
        now = time.time()
        rows = [
            (
                addr.strip().lower(),
                str(cred.get("kind") or "microsoft"),
                json.dumps(cred, ensure_ascii=False),
                now,
            )
            for addr, cred in items
            if addr.strip()
        ]
        if not rows:
            return 0
        with self._lock, self._connect_mail_vault() as vconn:
            vconn.executemany(
                """
                INSERT INTO mail_credentials (email, kind, cred_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    kind=excluded.kind,
                    cred_json=excluded.cred_json,
                    updated_at=excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def import_maildesk_accounts_records(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        """Fast atomic import of graph-maildesk `accounts.json` records into indexed 0600 vault + mail_accounts."""
        now = time.time()
        cred_items: list[tuple[str, dict[str, Any]]] = []
        db_rows: list[tuple[str, str, str, str, str, int, float]] = []
        skipped = 0

        for row in records:
            if not isinstance(row, dict):
                skipped += 1
                continue
            email_addr = str(row.get("email") or "").strip().lower()
            client_id = str(row.get("client") or row.get("client_id") or "").strip().lower()
            refresh_tok = str(row.get("refreshToken") or row.get("refresh_token") or "").strip()
            if not _EMAIL_BASIC_RE.match(email_addr) or not client_id or not refresh_tok:
                skipped += 1
                continue
            ms_cred: dict[str, Any] = {
                "kind": "microsoft",
                "client_id": client_id,
                "refresh_token": refresh_tok,
            }
            raw_scope = str(row.get("scope") or row.get("oauth_scope") or "").strip()
            if raw_scope:
                ms_cred["oauth_scope"] = raw_scope[:400]
            cred_items.append((email_addr, ms_cred))
            db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))

        with self._lock:
            self.upsert_mailbox_credentials(cred_items)
            if db_rows:
                with self._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (
                            email, source, kind, master_email, label, status, last_error, has_token, synced_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'ready', '', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source=excluded.source,
                            kind=excluded.kind,
                            status='ready',
                            last_error='',
                            has_token=1,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )

        self.log_audit("mail_vault", "import_maildesk_json", {"imported": len(db_rows), "skipped": skipped})
        return {"imported": len(db_rows), "skipped": skipped}

    def import_mailboxes_bulk(
        self,
        raw_text: str,
        *,
        default_kind: str = "auto",
        icloud_master_email: str = "",
    ) -> dict[str, Any]:
        """Import Microsoft Graph OAuth2 records and iCloud Hide-My-Email / IMAP / Pickup mailboxes:
        - Maildesk JSON array: `[{"email", "client", "refreshToken"}, ...]`
        - Microsoft 4-part: `email----password----client_id----refresh_token`
        - Microsoft 3-part: `email----client_id----refresh_token`
        - iCloud Pickup URL: `alias@icloud.com----https://.../api/pickup/<64hex>`
        - iCloud Standalone IMAP: `alias@icloud.com----master@icloud.com----app_password` or `master@icloud.com----app_password`
        - iCloud Alias bound to saved master: `alias@icloud.com` (with `icloud_master_email` selected)
        """
        stripped = (raw_text or "").strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    res = self.import_maildesk_accounts_records(parsed)
                    return {"imported": res["imported"], "invalid_lines": []}
            except Exception:
                pass

        added_or_updated = 0
        invalid_lines: list[int] = []
        now = time.time()
        master_default = icloud_master_email.strip().lower()

        with self._lock:
            secrets = self._read_secrets()
            masters = secrets["icloud_masters"]
            masters_dirty = False
            cred_items: list[tuple[str, dict[str, Any]]] = []
            db_rows: list[tuple[str, str, str, str, str, int, float]] = []

            for idx, raw_line in enumerate((raw_text or "").splitlines(), start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue

                parts = [p.strip() for p in line.split("----")] if "----" in line else [line]
                email_addr = parts[0].lower()
                if not _EMAIL_BASIC_RE.match(email_addr) or len(email_addr) > 254:
                    invalid_lines.append(idx)
                    continue

                # Case A: Microsoft 4-part (email----pwd----client_id----refresh_token)
                if len(parts) >= 4 and _UUID_CLIENT_RE.match(parts[2]) and parts[3]:
                    client_id = parts[2].lower()
                    refresh_tok = "----".join(parts[3:]).strip()
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "microsoft",
                                "client_id": client_id,
                                "refresh_token": refresh_tok,
                            },
                        )
                    )
                    db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))
                    added_or_updated += 1
                    continue

                # Case B: Microsoft 3-part (email----client_id----refresh_token)
                if len(parts) == 3 and _UUID_CLIENT_RE.match(parts[1]) and parts[2]:
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "microsoft",
                                "client_id": parts[1].lower(),
                                "refresh_token": parts[2],
                            },
                        )
                    )
                    db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))
                    added_or_updated += 1
                    continue

                # Case C: iCloud Pickup URL (alias----http(s)://.../api/pickup/...)
                if len(parts) == 2 and parts[1].startswith(("http://", "https://")):
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_pickup",
                                "pickup_url": parts[1],
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_pickup", "", "固定取件链接", 1, now))
                    added_or_updated += 1
                    continue

                # Case C2: Cloudflare Temp Email Single-Address JWT
                # Format: email----https://worker-api.example.com----<jwt>[----<site_password>]
                if (
                    len(parts) in (3, 4)
                    and parts[1].lower().startswith("https://")
                    and parts[2]
                ):
                    try:
                        norm_cf_base = normalize_cf_email_base_url(parts[1])
                    except CfTempEmailError:
                        invalid_lines.append(idx)
                        continue
                    cf_cred: dict[str, Any] = {
                        "kind": "cf_temp_email_jwt",
                        "base_url": norm_cf_base,
                        "jwt_enc": self.encrypt_secret(parts[2]),
                    }
                    if len(parts) == 4 and parts[3]:
                        cf_cred["site_password_enc"] = self.encrypt_secret(parts[3])
                    cred_items.append((email_addr, cf_cred))
                    db_rows.append(
                        (
                            email_addr,
                            "domain",
                            "cf_temp_email_jwt",
                            extract_base_url_host(norm_cf_base),
                            "域名邮箱 JWT",
                            1,
                            now,
                        )
                    )
                    added_or_updated += 1
                    continue

                # Case D: iCloud Alias + Master + App Password (alias----master@icloud.com----xxxx-xxxx-xxxx-xxxx)
                if len(parts) == 3 and _EMAIL_BASIC_RE.match(parts[1].lower()) and parts[2]:
                    m_addr = parts[1].lower()
                    app_pwd = parts[2]
                    masters[m_addr] = {
                        "email": m_addr,
                        "app_password": app_pwd,
                        "imap_host": masters.get(m_addr, {}).get("imap_host", "imap.mail.me.com"),
                        "imap_port": int(masters.get(m_addr, {}).get("imap_port", 993)),
                        "updated_at": now,
                    }
                    masters_dirty = True
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_imap",
                                "master_email": m_addr,
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_imap", m_addr, "iCloud 隐藏邮箱", 1, now))
                    added_or_updated += 1
                    continue

                # Case E: iCloud Master + App Password (master@icloud.com----xxxx-xxxx-xxxx-xxxx)
                if len(parts) == 2 and parts[1] and not _UUID_CLIENT_RE.match(parts[1]):
                    app_pwd = parts[1]
                    masters[email_addr] = {
                        "email": email_addr,
                        "app_password": app_pwd,
                        "imap_host": masters.get(email_addr, {}).get("imap_host", "imap.mail.me.com"),
                        "imap_port": int(masters.get(email_addr, {}).get("imap_port", 993)),
                        "updated_at": now,
                    }
                    masters_dirty = True
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_imap",
                                "master_email": email_addr,
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_imap", email_addr, "iCloud 邮箱", 1, now))
                    added_or_updated += 1
                    continue

                # Case F: Single email address (bind to selected iCloud master if available)
                if len(parts) == 1:
                    chosen_master = master_default
                    if not chosen_master and len(masters) == 1:
                        chosen_master = next(iter(masters.keys()))
                    if chosen_master and chosen_master in masters:
                        cred_items.append(
                            (
                                email_addr,
                                {
                                    "kind": "icloud_imap",
                                    "master_email": chosen_master,
                                },
                            )
                        )
                        db_rows.append(
                            (email_addr, "icloud", "icloud_imap", chosen_master, "iCloud 隐藏邮箱", 1, now)
                        )
                        added_or_updated += 1
                        continue
                    if default_kind == "icloud":
                        invalid_lines.append(idx)
                        continue

                invalid_lines.append(idx)

            if masters_dirty:
                self._write_secrets(secrets)
            if cred_items:
                self.upsert_mailbox_credentials(cred_items)
            if db_rows:
                with self._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (
                            email, source, kind, master_email, label, status, last_error, has_token, synced_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'ready', '', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source=excluded.source,
                            kind=excluded.kind,
                            master_email=excluded.master_email,
                            label=CASE WHEN excluded.label != '' THEN excluded.label ELSE mail_accounts.label END,
                            status='ready',
                            last_error='',
                            has_token=excluded.has_token,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )

        self.log_audit("mail_vault", "import", {"count": added_or_updated, "invalid": len(invalid_lines)})
        return {"imported": added_or_updated, "invalid_lines": invalid_lines[:30]}

    def get_mailbox_credential(self, email: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        addr = email.strip().lower()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
            if not row:
                return None, {}
            meta = dict(row)
            with self._connect_mail_vault() as vconn:
                vrow = vconn.execute("SELECT cred_json FROM mail_credentials WHERE email = ?", (addr,)).fetchone()
        cred: dict[str, Any] = json.loads(vrow["cred_json"]) if vrow else {}
        eff_kind = str(cred.get("kind") or meta.get("kind") or "")
        if eff_kind in ("cf_temp_email", "cf_temp_email_jwt"):
            jwt_plain, _, jwt_bad = self._inspect_encrypted_field(cred.get("jwt_enc") or cred.get("jwt"))
            site_plain, _, site_bad = self._inspect_encrypted_field(
                cred.get("site_password_enc") or cred.get("site_password")
            )
            if jwt_plain:
                cred["jwt"] = jwt_plain
            if jwt_bad:
                cred["jwt_unreadable"] = True
            if site_plain:
                cred["site_password"] = site_plain
            if site_bad:
                cred["site_password_unreadable"] = True
        elif eff_kind == "icloud_imap" or str(meta.get("source") or "").lower() == "icloud":
            m_email = cred.get("master_email") or meta.get("master_email") or ""
            if m_email:
                masters = self._read_secrets().get("icloud_masters", {})
                if m_email in masters:
                    m_info = masters[m_email]
                    cred.setdefault("app_password", m_info.get("app_password", ""))
                    cred.setdefault("imap_host", m_info.get("imap_host", "imap.mail.me.com"))
                    cred.setdefault("imap_port", m_info.get("imap_port", 993))
        return meta, cred

    def update_microsoft_refresh_token(
        self,
        email: str,
        new_refresh_token: str = "",
        *,
        oauth_scope: str | None = None,
    ) -> None:
        addr = email.strip().lower()
        new_rt = (new_refresh_token or "").strip()
        clean_scope = oauth_scope.strip()[:400] if isinstance(oauth_scope, str) else None
        if not new_rt and clean_scope is None:
            return
        with self._lock, self._connect_mail_vault() as vconn:
            vrow = vconn.execute("SELECT kind, cred_json FROM mail_credentials WHERE email = ?", (addr,)).fetchone()
            if not vrow:
                return
            cred = json.loads(vrow["cred_json"])
            if isinstance(cred, dict):
                changed = False
                if new_rt and cred.get("refresh_token") != new_rt:
                    cred["refresh_token"] = new_rt
                    changed = True
                if clean_scope is not None and cred.get("oauth_scope") != clean_scope:
                    if clean_scope:
                        cred["oauth_scope"] = clean_scope
                    else:
                        cred.pop("oauth_scope", None)
                    changed = True
                if changed:
                    vconn.execute(
                        "UPDATE mail_credentials SET cred_json = ?, updated_at = ? WHERE email = ?",
                        (json.dumps(cred, ensure_ascii=False), time.time(), addr),
                    )

    def update_mailbox_status(self, email: str, *, status: str, last_error: str = "") -> None:
        addr = email.strip().lower()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE mail_accounts SET status = ?, last_error = ?, last_checked_at = ? WHERE email = ?",
                (status, last_error[:300], time.time(), addr),
            )

    def delete_mailbox_with_report(self, email: str) -> dict[str, Any]:
        """Delete local mailbox credentials and tag links while preserving `mail_site_usages` history."""
        addr = email.strip().lower()
        with self._lock:
            with self._connect_mail_vault() as vconn:
                vconn.execute("DELETE FROM mail_credentials WHERE email = ?", (addr,))
            with self._connect(immediate=True) as conn:
                usage_stats = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_cnt,
                        COALESCE(SUM(CASE WHEN status IN ('reserved', 'registered', 'unknown') THEN 1 ELSE 0 END), 0) AS active_cnt
                    FROM mail_site_usages
                    WHERE email = ?
                    """,
                    (addr,),
                ).fetchone()
                conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
                cur = conn.execute("DELETE FROM mail_accounts WHERE email = ?", (addr,))
                return {
                    "deleted": cur.rowcount > 0,
                    "preserved_usage_count": int(usage_stats["total_cnt"] or 0) if usage_stats else 0,
                    "active_usage_count": int(usage_stats["active_cnt"] or 0) if usage_stats else 0,
                }

    def delete_mailbox(self, email: str) -> bool:
        return bool(self.delete_mailbox_with_report(email)["deleted"])

    def stage_unowned_mailbox_for_cleanup(
        self,
        email: str,
        *,
        expected_provider_id: str,
        expected_remote_address_id: Any = None,
    ) -> dict[str, Any]:
        """Atomically verify ownership + mark `cleanup_pending` BEFORE remote deletion (preserving credentials)."""
        addr = email.strip().lower()
        exp_pid = str(expected_provider_id or "").strip()
        exp_rid_ok = (
            isinstance(expected_remote_address_id, int)
            and not isinstance(expected_remote_address_id, bool)
            and expected_remote_address_id > 0
        )
        exp_rid = expected_remote_address_id if exp_rid_ok else None
        if not addr or not exp_pid:
            return {"staged": False, "reason": "ownership_unverified"}

        with self._lock:
            with self._connect(immediate=True) as conn:
                acct = conn.execute("SELECT email FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
                if not acct:
                    return {"staged": False, "reason": "missing_local_account"}
                active_usage = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM mail_site_usages
                    WHERE email = ? AND status IN ('reserved', 'registered', 'unknown')
                    """,
                    (addr,),
                ).fetchone()
                if active_usage and int(active_usage["cnt"] or 0) > 0:
                    return {"staged": False, "reason": "active_site_usage"}
                active_lease = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM mail_leases WHERE email = ? AND status != 'released'",
                    (addr,),
                ).fetchone()
                if active_lease and int(active_lease["cnt"] or 0) > 0:
                    return {"staged": False, "reason": "active_lease"}

                with self._connect_mail_vault() as vconn:
                    vrow = vconn.execute(
                        "SELECT cred_json FROM mail_credentials WHERE email = ?",
                        (addr,),
                    ).fetchone()
                if not vrow or not vrow["cred_json"]:
                    return {"staged": False, "reason": "ownership_unverified"}
                try:
                    cred = json.loads(str(vrow["cred_json"]))
                except Exception:
                    return {"staged": False, "reason": "ownership_unverified"}
                if not isinstance(cred, dict):
                    return {"staged": False, "reason": "ownership_unverified"}
                stored_pid = str(cred.get("provider_id") or "").strip()
                if stored_pid != exp_pid:
                    return {"staged": False, "reason": "provider_mismatch"}
                stored_rid = cred.get("remote_address_id")
                if exp_rid is not None and stored_rid != exp_rid:
                    return {"staged": False, "reason": "remote_id_mismatch"}
                verified_rid = (
                    stored_rid
                    if (isinstance(stored_rid, int) and not isinstance(stored_rid, bool) and stored_rid > 0)
                    else exp_rid
                )
                conn.execute(
                    "UPDATE mail_accounts SET status = 'cleanup_pending' WHERE email = ?",
                    (addr,),
                )
        return {"staged": True, "remote_address_id": verified_rid}

    def mark_mailbox_cleanup_failed(self, email: str, error: str) -> None:
        addr = email.strip().lower()
        if not addr:
            return
        with self._lock, self._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE mail_accounts SET status = 'invalid', last_error = ? WHERE email = ?",
                (f"远端清理失败：{str(error or '')[:200]}", addr),
            )

    def claim_and_delete_unowned_mailbox(
        self,
        email: str,
        *,
        expected_provider_id: str,
        expected_remote_address_id: Any = None,
    ) -> dict[str, Any]:
        """Atomically delete a local mailbox ONLY when it has no active owner and matches creation identity."""
        staged = self.stage_unowned_mailbox_for_cleanup(
            email,
            expected_provider_id=expected_provider_id,
            expected_remote_address_id=expected_remote_address_id,
        )
        if not staged.get("staged"):
            return {"deleted": False, "reason": str(staged.get("reason") or "ownership_unverified")}
        addr = email.strip().lower()
        with self._lock:
            with self._connect(immediate=True) as conn:
                conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
                conn.execute("DELETE FROM mail_accounts WHERE email = ?", (addr,))
            with self._connect_mail_vault() as vconn:
                vconn.execute("DELETE FROM mail_credentials WHERE email = ?", (addr,))
        return {"deleted": True, "remote_address_id": staged.get("remote_address_id")}

    # --- Mailbox Tags (User-Managed Metadata; NEVER a Uniqueness Boundary) ---
    def _ensure_system_mail_tags_seeded(self) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            seeded = conn.execute("SELECT value FROM mail_meta WHERE key = 'tags_seeded_v1'").fetchone()
            if seeded:
                return
            now = time.time()
            conn.execute(
                """
                INSERT OR IGNORE INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, 'emerald', -20, 1, ?, ?)
                """,
                (SYSTEM_TAG_PREFER_ID, SYSTEM_TAG_PREFER_NAME.casefold(), SYSTEM_TAG_PREFER_NAME, now, now),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, 'rose', -10, 1, ?, ?)
                """,
                (SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold(), SYSTEM_TAG_PAUSE_NAME, now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO mail_meta (key, value) VALUES ('tags_seeded_v1', '1')"
            )

    @staticmethod
    def _format_mail_tag_row(row: sqlite3.Row | dict[str, Any], *, account_count: int | None = None) -> dict[str, Any]:
        out = {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "name_norm": str(row["name_norm"]),
            "color": str(row["color"] or "slate"),
            "sort_order": int(row["sort_order"] or 0),
            "is_system": bool(row["is_system"]),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if account_count is not None:
            out["account_count"] = int(account_count)
        return out

    def list_mail_tags(self) -> list[dict[str, Any]]:
        self._ensure_system_mail_tags_seeded()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.*,
                    COUNT(at.email) AS account_count
                FROM mail_tags t
                LEFT JOIN mail_account_tags at ON at.tag_id = t.id
                GROUP BY t.id
                ORDER BY t.sort_order ASC, t.created_at ASC, t.name_norm ASC
                """
            ).fetchall()
        return [self._format_mail_tag_row(r, account_count=int(r["account_count"] or 0)) for r in rows]

    def create_mail_tag(self, name: str, *, color: str = "slate", sort_order: int = 0) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        name_norm, display = normalize_tag_name(name)
        clean_color = validate_tag_color(color)
        order = max(-10000, min(int(sort_order or 0), 10000))
        now = time.time()
        tag_id = f"mtag_{uuid.uuid4().hex[:10]}"
        with self._lock, self._connect(immediate=True) as conn:
            dup = conn.execute("SELECT id, name FROM mail_tags WHERE name_norm = ?", (name_norm,)).fetchone()
            if dup:
                raise ValueError(f"标签「{dup['name']}」已存在（名称不区分大小写）")
            conn.execute(
                """
                INSERT INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (tag_id, name_norm, display, clean_color, order, now, now),
            )
            row = conn.execute("SELECT * FROM mail_tags WHERE id = ?", (tag_id,)).fetchone()
        self.log_audit("mail_tag", "create", {"tag_id": tag_id, "name": display, "color": clean_color})
        return self._format_mail_tag_row(row, account_count=0)

    def update_mail_tag(
        self,
        tag_id: str,
        *,
        name: str | None = None,
        color: str | None = None,
        sort_order: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        tid = str(tag_id or "").strip()
        if not tid:
            raise ValueError("标签 ID 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            cur_row = conn.execute("SELECT * FROM mail_tags WHERE id = ?", (tid,)).fetchone()
            if not cur_row:
                raise KeyError(f"标签不存在：{tid}")
            next_name = str(cur_row["name"])
            next_norm = str(cur_row["name_norm"])
            if name is not None:
                next_norm, next_name = normalize_tag_name(name)
                if bool(cur_row["is_system"]) and next_norm != str(cur_row["name_norm"]):
                    raise ValueError("系统预设标签名称不可更改（如需自定义请新建标签）")
                dup = conn.execute(
                    "SELECT id, name FROM mail_tags WHERE name_norm = ? AND id != ?",
                    (next_norm, tid),
                ).fetchone()
                if dup:
                    raise ValueError(f"标签「{dup['name']}」已存在（名称不区分大小写）")
            next_color = validate_tag_color(color) if color is not None else str(cur_row["color"])
            next_order = (
                max(-10000, min(int(sort_order), 10000))
                if sort_order is not None
                else int(cur_row["sort_order"] or 0)
            )
            conn.execute(
                """
                UPDATE mail_tags
                SET name_norm = ?, name = ?, color = ?, sort_order = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_norm, next_name, next_color, next_order, time.time(), tid),
            )
            row = conn.execute(
                """
                SELECT t.*, (SELECT COUNT(*) FROM mail_account_tags WHERE tag_id = t.id) AS account_count
                FROM mail_tags t WHERE t.id = ?
                """,
                (tid,),
            ).fetchone()
        self.log_audit("mail_tag", "update", {"tag_id": tid, "name": next_name, "color": next_color})
        return self._format_mail_tag_row(row, account_count=int(row["account_count"] or 0))

    def delete_mail_tag(self, tag_id: str) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        tid = str(tag_id or "").strip()
        if not tid:
            raise ValueError("标签 ID 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT id, name, is_system FROM mail_tags WHERE id = ?", (tid,)).fetchone()
            if not row:
                raise KeyError(f"标签不存在：{tid}")
            detached = int(
                conn.execute("SELECT COUNT(*) FROM mail_account_tags WHERE tag_id = ?", (tid,)).fetchone()[0]
            )
            # Foreign key `ON DELETE CASCADE` removes `mail_account_tags` only;
            # `mail_site_usages` is completely independent and unaffected.
            conn.execute("DELETE FROM mail_tags WHERE id = ?", (tid,))
        self.log_audit("mail_tag", "delete", {"tag_id": tid, "name": str(row["name"]), "detached_count": detached})
        return {"deleted": True, "tag_id": tid, "detached_count": detached}

    def resolve_mail_tag_ids(self, values: list[str] | None, *, conn: sqlite3.Connection | None = None) -> list[str]:
        """Resolve tag IDs or tag names strictly; raises ValueError for empty or unknown entries."""
        if not values:
            return []
        if conn is None:
            self._ensure_system_mail_tags_seeded()
        cleaned: list[str] = []
        for item in values:
            raw = str(item or "").strip()
            if not raw:
                raise ValueError("标签参数不能包含空值")
            if raw not in cleaned:
                cleaned.append(raw)
        if len(cleaned) > MAX_TAGS_PER_BATCH:
            raise ValueError(f"单次最多指定 {MAX_TAGS_PER_BATCH} 个标签")

        def _query(c: sqlite3.Connection) -> list[str]:
            resolved: list[str] = []
            for raw in cleaned:
                row = c.execute(
                    "SELECT id FROM mail_tags WHERE id = ? OR name_norm = ?",
                    (raw, raw.casefold()),
                ).fetchone()
                if not row:
                    raise ValueError(f"标签不存在：{raw}")
                tid = str(row["id"])
                if tid not in resolved:
                    resolved.append(tid)
            return resolved

        if conn is not None:
            return _query(conn)
        with self._lock, self._connect() as c:
            return _query(c)

    def get_mail_tags_map(self, emails: list[str]) -> dict[str, list[dict[str, Any]]]:
        addrs = [str(e or "").strip().lower() for e in emails if str(e or "").strip()]
        if not addrs:
            return {}
        out: dict[str, list[dict[str, Any]]] = {a: [] for a in addrs}
        with self._lock, self._connect() as conn:
            for idx in range(0, len(addrs), 400):
                chunk = addrs[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT at.email, t.id, t.name, t.name_norm, t.color, t.sort_order, t.is_system, t.created_at, t.updated_at
                    FROM mail_account_tags at
                    JOIN mail_tags t ON t.id = at.tag_id
                    WHERE at.email IN ({placeholders})
                    ORDER BY t.sort_order ASC, t.name_norm ASC
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    em = str(r["email"])
                    out.setdefault(em, []).append(self._format_mail_tag_row(r))
        return out

    def set_mail_account_tags(self, email: str, tag_ids: list[str]) -> list[dict[str, Any]]:
        addr = str(email or "").strip().lower()
        if not addr:
            raise ValueError("邮箱地址不能为空")
        self._ensure_system_mail_tags_seeded()
        with self._lock, self._connect(immediate=True) as conn:
            exists = conn.execute("SELECT 1 FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
            if not exists:
                raise KeyError(f"邮箱不存在：{addr}")
            resolved = self.resolve_mail_tag_ids(tag_ids, conn=conn) if tag_ids else []
            conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
            now = time.time()
            for tid in resolved:
                conn.execute(
                    "INSERT INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                    (addr, tid, now),
                )
        self.log_audit("mail_tag", "set_account_tags", {"email": addr, "tag_count": len(resolved)})
        return self.get_mail_tags_map([addr]).get(addr, [])

    def batch_update_mail_account_tags(
        self,
        *,
        emails: list[str],
        add_tag_ids: list[str] | None = None,
        remove_tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        clean_emails: list[str] = []
        for e in emails or []:
            addr = str(e or "").strip().lower()
            if not addr:
                raise ValueError("批量操作不能包含空邮箱地址")
            if addr not in clean_emails:
                clean_emails.append(addr)
        if not clean_emails:
            raise ValueError("请至少选择一个邮箱地址")
        if len(clean_emails) > MAX_EMAILS_PER_BATCH:
            raise ValueError(f"单次批量操作最多支持 {MAX_EMAILS_PER_BATCH} 个邮箱")
        if not add_tag_ids and not remove_tag_ids:
            raise ValueError("请至少选择一个要添加或移除的标签")

        with self._lock, self._connect(immediate=True) as conn:
            resolved_add = self.resolve_mail_tag_ids(add_tag_ids, conn=conn) if add_tag_ids else []
            resolved_rm = self.resolve_mail_tag_ids(remove_tag_ids, conn=conn) if remove_tag_ids else []
            overlap = set(resolved_add) & set(resolved_rm)
            if overlap:
                raise ValueError("不能在同一次操作中既添加又移除同一个标签")

            missing_emails: list[str] = []
            for idx in range(0, len(clean_emails), 400):
                chunk = clean_emails[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                found = {
                    str(r["email"])
                    for r in conn.execute(
                        f"SELECT email FROM mail_accounts WHERE email IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                }
                missing_emails.extend(e for e in chunk if e not in found)
            if missing_emails:
                raise KeyError(f"以下邮箱不存在，批量操作已整体回滚：{', '.join(missing_emails[:5])}")

            now = time.time()
            added_links = 0
            removed_links = 0
            for addr in clean_emails:
                for tid in resolved_add:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                        (addr, tid, now),
                    )
                    added_links += max(0, cur.rowcount)
                for tid in resolved_rm:
                    cur = conn.execute(
                        "DELETE FROM mail_account_tags WHERE email = ? AND tag_id = ?",
                        (addr, tid),
                    )
                    removed_links += max(0, cur.rowcount)

        self.log_audit(
            "mail_tag",
            "batch_update",
            {
                "emails_count": len(clean_emails),
                "added_links": added_links,
                "removed_links": removed_links,
                "add_tag_ids": resolved_add,
                "remove_tag_ids": resolved_rm,
            },
        )
        return {
            "updated_emails": len(clean_emails),
            "added_links": added_links,
            "removed_links": removed_links,
            "add_tag_ids": resolved_add,
            "remove_tag_ids": resolved_rm,
        }

    # --- Mailbox Site Usages (System-Maintained Dedup Facts; Independent of `mail_leases`) ---
    @staticmethod
    def _format_site_usage_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "email": str(row["email"]),
            "site_key": str(row["site_key"]),
            "purpose": str(row["purpose"]),
            "status": str(row["status"]),
            "run_id": str(row["run_id"] or ""),
            "browser_id": str(row["browser_id"] or ""),
            "lease_id": str(row["lease_id"] or ""),
            "note": str(row["note"] or ""),
            "evidence": str(row["evidence"] or ""),
            "registered_at": float(row["registered_at"]) if row["registered_at"] is not None else None,
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def get_mail_usage_summary_map(self, emails: list[str]) -> dict[str, dict[str, Any]]:
        addrs = [str(e or "").strip().lower() for e in emails if str(e or "").strip()]
        if not addrs:
            return {}
        out: dict[str, dict[str, Any]] = {
            a: {
                "total": 0,
                "reserved": 0,
                "registered": 0,
                "unknown": 0,
                "failed": 0,
                "active": 0,
                "recent_sites": [],
            }
            for a in addrs
        }
        with self._lock, self._connect() as conn:
            for idx in range(0, len(addrs), 400):
                chunk = addrs[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT email, site_key, purpose, status, updated_at
                    FROM mail_site_usages
                    WHERE email IN ({placeholders})
                    ORDER BY updated_at DESC
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    em = str(r["email"])
                    st = str(r["status"])
                    bucket = out.setdefault(
                        em,
                        {
                            "total": 0,
                            "reserved": 0,
                            "registered": 0,
                            "unknown": 0,
                            "failed": 0,
                            "active": 0,
                            "recent_sites": [],
                        },
                    )
                    bucket["total"] += 1
                    if st in bucket:
                        bucket[st] += 1
                    if st in ACTIVE_USAGE_STATUSES:
                        bucket["active"] += 1
                    if len(bucket["recent_sites"]) < 3:
                        sk = str(r["site_key"])
                        if not any(item["site_key"] == sk and item["purpose"] == str(r["purpose"]) for item in bucket["recent_sites"]):
                            bucket["recent_sites"].append(
                                {"site_key": sk, "purpose": str(r["purpose"]), "status": st}
                            )
        return out

    def count_mail_site_usages(self, email: str) -> dict[str, int]:
        addr = str(email or "").strip().lower()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'reserved' THEN 1 ELSE 0 END), 0) AS reserved,
                    COALESCE(SUM(CASE WHEN status = 'registered' THEN 1 ELSE 0 END), 0) AS registered,
                    COALESCE(SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed
                FROM mail_site_usages WHERE email = ?
                """,
                (addr,),
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "reserved": int(row["reserved"] or 0),
            "registered": int(row["registered"] or 0),
            "unknown": int(row["unknown"] or 0),
            "failed": int(row["failed"] or 0),
            "active": int(row["reserved"] or 0) + int(row["registered"] or 0) + int(row["unknown"] or 0),
        }

    def get_mail_site_usage(self, usage_id: str) -> dict[str, Any] | None:
        uid = str(usage_id or "").strip()
        if not uid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
        return self._format_site_usage_row(row) if row else None

    def list_mail_site_usages(
        self,
        *,
        email: str = "",
        site_key: str = "",
        purpose: str = "",
        status: str = "",
        run_id: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(int(limit or 60), 200))
        off = max(0, int(offset or 0))
        clauses: list[str] = []
        params: list[Any] = []
        if email.strip():
            clauses.append("email = ?")
            params.append(email.strip().lower())
        if site_key.strip():
            clauses.append("site_key LIKE ?")
            params.append(f"%{site_key.strip().lower()}%")
        if purpose.strip():
            clauses.append("purpose = ?")
            params.append(normalize_purpose(purpose))
        if status.strip():
            clauses.append("status = ?")
            params.append(normalize_usage_status(status))
        if run_id.strip():
            clauses.append("run_id = ?")
            params.append(run_id.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM mail_site_usages {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM mail_site_usages {where_sql} ORDER BY updated_at DESC, created_at DESC LIMIT ? OFFSET ?",
                [*params, lim, off],
            ).fetchall()
        return {
            "usages": [self._format_site_usage_row(r) for r in rows],
            "total": total,
            "limit": lim,
            "offset": off,
        }

    def release_mail_lease(self, lease_id: str) -> dict[str, Any]:
        """Release a temporary OTP-receiving lease ONLY; never releases `mail_site_usages`."""
        lid = str(lease_id or "").strip()
        if not lid:
            raise ValueError("lease_id 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT id, email, target_scope, status FROM mail_leases WHERE id = ?", (lid,)).fetchone()
            if not row:
                raise KeyError(f"租约不存在：{lid}")
            conn.execute("UPDATE mail_leases SET status = 'released' WHERE id = ?", (lid,))
            active_usages = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM mail_site_usages
                    WHERE email = ? AND status IN ('reserved', 'registered', 'unknown')
                    """,
                    (str(row["email"]),),
                ).fetchone()[0]
            )
        self.log_audit("mailbox", "release_lease", {"lease_id": lid, "email": str(row["email"]), "active_site_usages_kept": active_usages})
        return {"released": True, "lease_id": lid, "email": str(row["email"]), "active_site_usages_kept": active_usages}

    def report_mail_site_usage(
        self,
        *,
        usage_id: str,
        status: str,
        run_id: str = "",
        actor: str = "operator",
        evidence: str = "",
        note: str = "",
        allow_manual_override: bool = False,
    ) -> dict[str, Any]:
        """Idempotently transition a `mail_site_usages` record with authorization & terminal locks."""
        uid = str(usage_id or "").strip()
        if not uid:
            raise ValueError("usage_id 不能为空")
        next_status = normalize_usage_status(status)
        clean_evidence = str(evidence or "").strip()[:MAX_USAGE_EVIDENCE_LEN]
        clean_note = str(note or "").strip()[:MAX_USAGE_NOTE_LEN]
        caller_run = str(run_id or "").strip()

        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
            if not row:
                raise KeyError(f"站点注册记录不存在：{uid}")
            cur_status = str(row["status"])
            row_run = str(row["run_id"] or "")

            # Task-scoped callers MUST present a non-empty `run_id` matching the record's bound `run_id`.
            if not allow_manual_override:
                if not caller_run:
                    raise PermissionError("任务上报必须提供非空 run_id；人工更正请通过操作员接口提交")
                if not row_run:
                    raise PermissionError("该记录未绑定任务 run_id，请通过邮箱管理界面由操作员核实更新")
                if caller_run != row_run:
                    raise PermissionError("无权更新其他任务的站点注册记录")

            # Idempotent repeat report
            if next_status == cur_status:
                if clean_note or clean_evidence:
                    conn.execute(
                        """
                        UPDATE mail_site_usages
                        SET note = CASE WHEN ? != '' THEN ? ELSE note END,
                            evidence = CASE WHEN ? != '' THEN ? ELSE evidence END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (clean_note, clean_note, clean_evidence, clean_evidence, time.time(), uid),
                    )
                    row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
                return {"updated": False, "reason": "idempotent", "usage": self._format_site_usage_row(row)}

            # Strict monotonic one-way transitions for task callers:
            # - `registered` and `failed` are terminal and locked even for the same `run_id`.
            # - `unknown` cannot regress back to `reserved`.
            if not allow_manual_override:
                if cur_status in ("registered", "failed"):
                    return {"updated": False, "reason": "terminal_state_locked", "usage": self._format_site_usage_row(row)}
                if cur_status == "unknown" and next_status == "reserved":
                    return {"updated": False, "reason": "invalid_backward_transition", "usage": self._format_site_usage_row(row)}
                if next_status == "failed" and not clean_evidence:
                    raise ValueError("标记为 failed 必须提供明确未建立账号的证据；结果不确定请上报 unknown")
            else:
                if cur_status == "registered" and not (clean_note or clean_evidence):
                    raise ValueError("操作员更正已注册（registered）终态记录时必须填写原因说明或核实依据")

            now = time.time()
            reg_at = row["registered_at"]
            if next_status == "registered" and reg_at is None:
                reg_at = now
            try:
                conn.execute(
                    """
                    UPDATE mail_site_usages
                    SET status = ?,
                        note = CASE WHEN ? != '' THEN ? ELSE note END,
                        evidence = CASE WHEN ? != '' THEN ? ELSE evidence END,
                        registered_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_status,
                        clean_note,
                        clean_note,
                        clean_evidence,
                        clean_evidence,
                        reg_at,
                        now,
                        uid,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise MailSiteUsageConflictError(
                    f"邮箱 {row['email']} 在 {row['site_key']} ({row['purpose']}) 已存在另一条有效占用记录，无法恢复为 {next_status}",
                    email=str(row["email"]),
                    site_key=str(row["site_key"]),
                    purpose=str(row["purpose"]),
                ) from exc
            updated = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()

        self.log_audit(
            "mail_site_usage",
            "report_status",
            {
                "usage_id": uid,
                "email": str(updated["email"]),
                "site_key": str(updated["site_key"]),
                "purpose": str(updated["purpose"]),
                "prev_status": cur_status,
                "new_status": next_status,
                "actor": actor,
                "manual_override": bool(allow_manual_override),
            },
        )
        return {"updated": True, "prev_status": cur_status, "usage": self._format_site_usage_row(updated)}

    def mark_run_reserved_usages_unknown(self, run_id: str, *, note: str = "") -> int:
        """Transition still-`reserved` records for an interrupted/stopped run to `unknown` (never `failed`)."""
        rid = str(run_id or "").strip()
        if not rid:
            return 0
        clean_note = (note or "任务已中断或结束但未上报结果，请人工核实。").strip()[:MAX_USAGE_NOTE_LEN]
        now = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE mail_site_usages
                SET status = 'unknown',
                    note = CASE WHEN note = '' THEN ? ELSE note END,
                    updated_at = ?
                WHERE run_id = ? AND status = 'reserved'
                """,
                (clean_note, now, rid),
            )
            changed = max(0, cur.rowcount)
        if changed:
            self.log_audit("mail_site_usage", "mark_unknown", {"run_id": rid, "count": changed})
        return changed

    def acquire_mail_lease_atomic(
        self,
        *,
        target_scope: str = "general",
        site_key: str = "",
        purpose: str = "register",
        strategy: str = "cursor",
        specific_email: str = "",
        candidate_email: str = "",
        provider: str = "any",
        domain: str = "",
        include_tag_ids: list[str] | None = None,
        exclude_tag_ids: list[str] | None = None,
        run_id: str = "",
        browser_id: str = "",
        auto_created: bool = False,
        reuse_existing: bool = True,
    ) -> dict[str, Any]:
        """Atomically reserve an email, temporary lease, and site usage inside ONE `BEGIN IMMEDIATE` transaction."""
        self._ensure_system_mail_tags_seeded()
        scope = (target_scope or "general").strip().lower()
        explicit_site = str(site_key or "").strip()
        eff_site_key = normalize_site_key(explicit_site) if explicit_site else try_parse_legacy_scope_to_site_key(scope)
        site_dedup_enabled = bool(eff_site_key)
        eff_purpose = normalize_purpose(purpose)
        prov = (provider or "any").strip().lower()
        raw_domain = (domain or "").strip().lstrip("@")
        req_domain = normalize_domain_name(raw_domain) if raw_domain else ""
        if raw_domain and not req_domain:
            raise ValueError(f"指定的邮箱域名格式无效: {domain}")
        clean_run_id = str(run_id or "").strip()[:80]
        clean_browser_id = str(browser_id or "").strip()[:64]
        spec_email = (specific_email or "").strip().lower()
        cand_email = (candidate_email or "").strip().lower()
        forced_email = spec_email or cand_email

        src_clause = ""
        if prov in ("microsoft", "hotmail", "outlook"):
            src_clause = "AND a.source = 'hotmail'"
        elif prov == "icloud":
            src_clause = "AND a.source = 'icloud'"
        elif prov in ("domain", "cf_temp_email", "cloudflare"):
            src_clause = "AND a.source = 'domain'"

        now_ts = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            inc_ids = self.resolve_mail_tag_ids(include_tag_ids, conn=conn) if include_tag_ids else []
            exc_ids = self.resolve_mail_tag_ids(exclude_tag_ids, conn=conn) if exclude_tag_ids else []

            # 1. Same-run resume: return existing incomplete (`reserved`/`unknown`) reservation instead of grabbing a second mailbox.
            # NEVER reuse `registered` rows (a completed registration must allocate a fresh mailbox for subsequent accounts),
            # and skip entirely when caller passes `reuse_existing=False` (e.g. batch source scripts).
            if reuse_existing and site_dedup_enabled and clean_run_id and not cand_email:
                if spec_email:
                    existing_run_row = conn.execute(
                        """
                        SELECT * FROM mail_site_usages
                        WHERE run_id = ? AND email = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'unknown')
                        LIMIT 1
                        """,
                        (clean_run_id, spec_email, eff_site_key, eff_purpose),
                    ).fetchone()
                else:
                    existing_run_row = conn.execute(
                        """
                        SELECT * FROM mail_site_usages
                        WHERE run_id = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'unknown')
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (clean_run_id, eff_site_key, eff_purpose),
                    ).fetchone()
                if existing_run_row is not None:
                    reused_email = str(existing_run_row["email"])
                    acct_exists = conn.execute(
                        "SELECT 1 FROM mail_accounts WHERE email = ?",
                        (reused_email,),
                    ).fetchone()
                    if acct_exists is None:
                        raise MailSiteUsageConflictError(
                            f"该任务已为站点 {eff_site_key}（用途：{eff_purpose}）占用的邮箱 {reused_email} 已在本地删除，无法继续续用；请先在「邮箱管理」核实后再操作。",
                            email=reused_email,
                            site_key=eff_site_key,
                            purpose=eff_purpose,
                            existing_status=str(existing_run_row["status"]),
                        )
                    reused_lease_id = str(existing_run_row["lease_id"] or "")
                    lease_is_active = False
                    if reused_lease_id:
                        bound_lease = conn.execute(
                            "SELECT id, status FROM mail_leases WHERE id = ?",
                            (reused_lease_id,),
                        ).fetchone()
                        lease_is_active = bound_lease is not None and str(bound_lease["status"]) != "released"
                    if not lease_is_active:
                        lease_row = conn.execute(
                            """
                            SELECT id FROM mail_leases
                            WHERE email = ? AND target_scope = ? AND status != 'released'
                            ORDER BY leased_at DESC LIMIT 1
                            """,
                            (reused_email, scope),
                        ).fetchone()
                        if lease_row:
                            reused_lease_id = str(lease_row["id"])
                        else:
                            reused_lease_id = f"mail_{uuid.uuid4().hex[:10]}"
                            conn.execute(
                                "INSERT INTO mail_leases (id, email, target_scope, status, leased_at) VALUES (?, ?, ?, 'leased', ?)",
                                (reused_lease_id, reused_email, scope, now_ts),
                            )
                        conn.execute(
                            "UPDATE mail_site_usages SET lease_id = ?, updated_at = ? WHERE id = ?",
                            (reused_lease_id, now_ts, str(existing_run_row["id"])),
                        )
                    return {
                        "exhausted": False,
                        "lease_id": reused_lease_id,
                        "email": reused_email,
                        "target_scope": scope,
                        "auto_created": False,
                        "usage_id": str(existing_run_row["id"]),
                        "site_key": eff_site_key,
                        "purpose": eff_purpose,
                        "usage_status": str(existing_run_row["status"]),
                        "site_dedup_enabled": True,
                        "first_allocated": False,
                        "reused": True,
                    }

            chosen_email = ""
            if forced_email:
                if spec_email:
                    acct_row = conn.execute(
                        "SELECT email, status, has_token FROM mail_accounts WHERE email = ?",
                        (spec_email,),
                    ).fetchone()
                    if acct_row is None:
                        raise ValueError(f"指定的邮箱 {spec_email} 不存在，请先在「邮箱管理」导入后再分配。")
                    if int(acct_row["has_token"] or 0) != 1 or str(acct_row["status"] or "") in (
                        "invalid",
                        "pending_lease",
                        "cleanup_pending",
                    ):
                        raise ValueError(f"指定的邮箱 {spec_email} 当前不可用（状态：{acct_row['status']}）。")
                    paused_hit = conn.execute(
                        """
                        SELECT 1 FROM mail_account_tags pat
                        JOIN mail_tags pt ON pt.id = pat.tag_id
                        WHERE pat.email = ? AND (pt.id = ? OR pt.name_norm = ?)
                        LIMIT 1
                        """,
                        (spec_email, SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold()),
                    ).fetchone()
                    if paused_hit is not None:
                        raise ValueError(f"指定的邮箱 {spec_email} 已标记「暂停使用」，无法分配。")
                    for tid in inc_ids:
                        has_inc = conn.execute(
                            "SELECT 1 FROM mail_account_tags WHERE email = ? AND tag_id = ? LIMIT 1",
                            (spec_email, tid),
                        ).fetchone()
                        if has_inc is None:
                            raise ValueError(f"指定的邮箱 {spec_email} 不满足所选包含标签条件。")
                    for tid in exc_ids:
                        has_exc = conn.execute(
                            "SELECT 1 FROM mail_account_tags WHERE email = ? AND tag_id = ? LIMIT 1",
                            (spec_email, tid),
                        ).fetchone()
                        if has_exc is not None:
                            raise ValueError(f"指定的邮箱 {spec_email} 命中了排除标签条件，无法分配。")
                    if not site_dedup_enabled:
                        active_l = conn.execute(
                            "SELECT id FROM mail_leases WHERE email = ? AND target_scope = ? AND status != 'released' LIMIT 1",
                            (spec_email, scope),
                        ).fetchone()
                        if active_l is not None:
                            raise MailSiteUsageConflictError(
                                f"邮箱 {spec_email} 在作用域 {scope} 已有未释放租约，不能重复分配。",
                                email=spec_email,
                                site_key=eff_site_key,
                                purpose=eff_purpose,
                                existing_status="leased",
                            )
                if site_dedup_enabled:
                    dup = conn.execute(
                        """
                        SELECT id, status, run_id FROM mail_site_usages
                        WHERE email = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'registered', 'unknown')
                        LIMIT 1
                        """,
                        (forced_email, eff_site_key, eff_purpose),
                    ).fetchone()
                    if dup is not None:
                        raise MailSiteUsageConflictError(
                            f"邮箱 {forced_email} 在站点 {eff_site_key}（用途：{eff_purpose}）已被占用（状态：{dup['status']}），不能重复分配。",
                            email=forced_email,
                            site_key=eff_site_key,
                            purpose=eff_purpose,
                            existing_status=str(dup["status"]),
                        )
                chosen_email = forced_email
            else:
                where_parts: list[str] = [
                    "a.has_token = 1",
                    "a.status NOT IN ('invalid', 'pending_lease', 'cleanup_pending')",
                ]
                params: list[Any] = []
                stats_site = eff_site_key or (normalize_document_site(scope) or scope).strip().lower()
                if src_clause:
                    where_parts.append(src_clause.removeprefix("AND ").strip())
                if req_domain:
                    where_parts.append("a.email LIKE ?")
                    params.append(f"%@{req_domain}")
                # System preset tag policy: `暂停使用` strictly excludes (higher priority than `优先使用`).
                where_parts.append(
                    """
                    NOT EXISTS (
                        SELECT 1 FROM mail_account_tags pat
                        JOIN mail_tags pt ON pt.id = pat.tag_id
                        WHERE pat.email = a.email AND (pt.id = ? OR pt.name_norm = ?)
                    )
                    """
                )
                params.extend([SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold()])
                for tid in inc_ids:
                    where_parts.append(
                        "EXISTS (SELECT 1 FROM mail_account_tags iat WHERE iat.email = a.email AND iat.tag_id = ?)"
                    )
                    params.append(tid)
                for tid in exc_ids:
                    where_parts.append(
                        "NOT EXISTS (SELECT 1 FROM mail_account_tags eat WHERE eat.email = a.email AND eat.tag_id = ?)"
                    )
                    params.append(tid)
                where_parts.append(
                    "NOT EXISTS (SELECT 1 FROM mail_leases l WHERE l.email = a.email AND l.target_scope = ? AND l.status != 'released')"
                )
                params.append(scope)
                if site_dedup_enabled:
                    where_parts.append(
                        """
                        NOT EXISTS (
                            SELECT 1 FROM mail_site_usages u
                            WHERE u.email = a.email AND u.site_key = ? AND u.purpose = ?
                              AND u.status IN ('reserved', 'registered', 'unknown')
                        )
                        """
                    )
                    params.extend([eff_site_key, eff_purpose])

                order_clause = "RANDOM()" if strategy == "random" else "a.email ASC"
                row = conn.execute(
                    f"""
                    SELECT a.email FROM mail_accounts a
                    LEFT JOIN site_resource_stats srs
                      ON srs.kind = 'mail_domain'
                     AND srs.resource_key = LOWER(SUBSTR(a.email, INSTR(a.email, '@') + 1))
                     AND LOWER(srs.site) = LOWER(?)
                    WHERE {' AND '.join(where_parts)}
                    ORDER BY
                        CASE WHEN EXISTS (
                            SELECT 1 FROM mail_account_tags prat
                            JOIN mail_tags prt ON prt.id = prat.tag_id
                            WHERE prat.email = a.email AND (prt.id = ? OR prt.name_norm = ?)
                        ) THEN 0 ELSE 1 END ASC,
                        CASE WHEN COALESCE(srs.cooldown_until, 0) > ? THEN 1 ELSE 0 END ASC,
                        COALESCE(srs.consecutive_fails, 0) ASC,
                        COALESCE(srs.ok_count, 0) DESC,
                        {order_clause}
                    LIMIT 1
                    """,
                    [
                        stats_site,
                        *params,
                        SYSTEM_TAG_PREFER_ID,
                        SYSTEM_TAG_PREFER_NAME.casefold(),
                        now_ts,
                    ],
                ).fetchone()
                if row:
                    chosen_email = str(row["email"])

            if not chosen_email:
                return {
                    "exhausted": True,
                    "site_key": eff_site_key,
                    "purpose": eff_purpose,
                    "site_dedup_enabled": site_dedup_enabled,
                }

            lease_id = f"mail_{uuid.uuid4().hex[:10]}"
            usage_id = ""
            if site_dedup_enabled:
                usage_id = f"musg_{uuid.uuid4().hex[:12]}"
                try:
                    conn.execute(
                        """
                        INSERT INTO mail_site_usages
                            (id, email, site_key, purpose, status, run_id, browser_id, lease_id, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?)
                        """,
                        (
                            usage_id,
                            chosen_email,
                            eff_site_key,
                            eff_purpose,
                            clean_run_id or None,
                            clean_browser_id or None,
                            lease_id,
                            now_ts,
                            now_ts,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise MailSiteUsageConflictError(
                        f"邮箱 {chosen_email} 在站点 {eff_site_key}（用途：{eff_purpose}）已被并发任务占用，请重试分配其他邮箱。",
                        email=chosen_email,
                        site_key=eff_site_key,
                        purpose=eff_purpose,
                    ) from exc

            if cand_email:
                conn.execute(
                    "UPDATE mail_accounts SET status = 'ready' WHERE email = ? AND status = 'pending_lease'",
                    (cand_email,),
                )
            conn.execute(
                """
                INSERT INTO mail_leases (id, email, target_scope, status, leased_at)
                VALUES (?, ?, ?, 'leased', ?)
                """,
                (lease_id, chosen_email, scope, now_ts),
            )

        return {
            "exhausted": False,
            "lease_id": lease_id,
            "email": chosen_email,
            "target_scope": scope,
            "auto_created": auto_created,
            "usage_id": usage_id,
            "site_key": eff_site_key,
            "purpose": eff_purpose,
            "usage_status": "reserved" if site_dedup_enabled else "",
            "site_dedup_enabled": site_dedup_enabled,
            "first_allocated": True,
            "reused": False,
        }

    # --- Conversation Folders ---
    def list_run_folders(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    f.id, f.name, f.sort_order, f.created_at, f.updated_at,
                    COALESCE(SUM(CASE WHEN r.is_archived = 0 THEN 1 ELSE 0 END), 0) AS run_count
                FROM run_folders f
                LEFT JOIN agent_runs r ON r.folder_id = f.id
                GROUP BY f.id
                ORDER BY f.sort_order ASC, f.created_at ASC
                """
            ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "sort_order": int(r["sort_order"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "run_count": int(r["run_count"] or 0),
            }
            for r in rows
        ]

    def create_run_folder(self, name: str) -> dict[str, Any]:
        cleaned = (name or "").strip()[:60]
        if not cleaned:
            raise ValueError("目录名称不能为空")
        fid = f"fld_{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self._lock, self._connect() as conn:
            max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM run_folders").fetchone()[0]
            conn.execute(
                "INSERT INTO run_folders (id, name, sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (fid, cleaned, int(max_ord) + 1, now, now),
            )
        self.log_audit("run_folder", "create", {"folder_id": fid, "name": cleaned})
        return {
            "id": fid,
            "name": cleaned,
            "sort_order": int(max_ord) + 1,
            "created_at": now,
            "updated_at": now,
            "run_count": 0,
        }

    def rename_run_folder(self, folder_id: str, name: str) -> dict[str, Any] | None:
        cleaned = (name or "").strip()[:60]
        if not cleaned:
            raise ValueError("目录名称不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE run_folders SET name = ?, updated_at = ? WHERE id = ?",
                (cleaned, now, folder_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT
                    f.id, f.name, f.sort_order, f.created_at, f.updated_at,
                    COALESCE(SUM(CASE WHEN r.is_archived = 0 THEN 1 ELSE 0 END), 0) AS run_count
                FROM run_folders f
                LEFT JOIN agent_runs r ON r.folder_id = f.id
                WHERE f.id = ?
                GROUP BY f.id
                """,
                (folder_id,),
            ).fetchone()
        self.log_audit("run_folder", "rename", {"folder_id": folder_id, "name": cleaned})
        return dict(row) if row else None

    def delete_run_folder(self, folder_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE agent_runs SET folder_id = '' WHERE folder_id = ?", (folder_id,))
            cur = conn.execute("DELETE FROM run_folders WHERE id = ?", (folder_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("run_folder", "delete", {"folder_id": folder_id})
        return deleted

    # --- Agent Run Persistence ---
    def save_agent_run(
        self,
        run_id: str,
        *,
        title: str,
        provider_id: str,
        status: str,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        folder_id: str | None = None,
        usage: dict[str, Any] | None = None,
        checkpoint: dict[str, Any] | None = None,
        workflow_plan: dict[str, Any] | None = None,
        compaction: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        clean_folder = (folder_id or "").strip()
        with self._lock, self._connect() as conn:
            if clean_folder:
                exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (clean_folder,)).fetchone()
                if not exists:
                    clean_folder = ""
            conn.execute(
                """
                INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, folder_id, messages_json, events_json, usage_json, checkpoint_json, plan_json, compaction_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at,
                    messages_json=excluded.messages_json,
                    events_json=excluded.events_json,
                    usage_json=excluded.usage_json,
                    checkpoint_json=CASE WHEN excluded.checkpoint_json = '{}' THEN agent_runs.checkpoint_json ELSE excluded.checkpoint_json END,
                    plan_json=CASE WHEN excluded.plan_json = '{}' THEN agent_runs.plan_json ELSE excluded.plan_json END,
                    compaction_json=CASE WHEN excluded.compaction_json = '{}' THEN agent_runs.compaction_json ELSE excluded.compaction_json END
                """,
                (
                    run_id,
                    title[:120],
                    provider_id,
                    status,
                    now,
                    now,
                    clean_folder,
                    json.dumps(_protect_hitl_history(messages), ensure_ascii=False),
                    json.dumps(events[-300:], ensure_ascii=False),
                    json.dumps(usage or {}, ensure_ascii=False),
                    json.dumps(checkpoint or {}, ensure_ascii=False),
                    json.dumps(workflow_plan or {}, ensure_ascii=False),
                    json.dumps(compaction or {}, ensure_ascii=False),
                ),
            )

    def update_agent_run_compaction(self, run_id: str, compaction: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET compaction_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(compaction or {}, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def commit_run_compaction(
        self,
        run_id: str,
        *,
        expected_msg_count: int,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        usage: dict[str, Any],
        compaction: dict[str, Any],
    ) -> str:
        """Atomically commit manual compaction to an existing idle SQLite run (UPDATE only).

        Returns `"ok"`, `"not_found"`, `"busy"`, or `"changed"` so concurrent deletion or
        run startup can never resurrect a deleted row or clobber a newly started run.
        """
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, messages_json FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return "not_found"
            if str(row["status"] or "") in ("running", "waiting_for_human"):
                return "busy"
            try:
                cur_msgs = json.loads(row["messages_json"] or "[]")
            except (TypeError, ValueError):
                cur_msgs = []
            if not isinstance(cur_msgs, list) or len(cur_msgs) != expected_msg_count:
                return "changed"
            conn.execute(
                """
                UPDATE agent_runs
                SET messages_json = ?, events_json = ?, usage_json = ?, compaction_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(_protect_hitl_history(messages), ensure_ascii=False),
                    json.dumps(events[-300:], ensure_ascii=False),
                    json.dumps(usage or {}, ensure_ascii=False),
                    json.dumps(compaction or {}, ensure_ascii=False),
                    time.time(),
                    run_id,
                ),
            )
            return "ok"

    def update_agent_run_checkpoint(self, run_id: str, checkpoint: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET checkpoint_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(checkpoint, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def update_agent_run_plan(self, run_id: str, workflow_plan: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET plan_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(workflow_plan or {}, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def list_interrupted_agent_runs(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, provider_id, status FROM agent_runs WHERE status IN ('running', 'waiting_for_human')"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _format_run_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["is_pinned"] = bool(d.get("is_pinned", 0))
        d["is_archived"] = bool(d.get("is_archived", 0))
        d["folder_id"] = str(d.get("folder_id") or "")
        return d

    def list_agent_runs(
        self,
        *,
        archived: bool = False,
        include_all: bool = False,
        search: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_all:
            clauses.append("is_archived = ?")
            params.append(1 if archived else 0)
        kw = search.strip()
        if kw:
            clauses.append("title LIKE ?")
            params.append(f"%{kw}%")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id
                FROM agent_runs
                {where_sql}
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._format_run_row(r) for r in rows]

    def count_agent_runs(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END), 0) AS active_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END), 0) AS archived_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 0 AND is_pinned = 1 THEN 1 ELSE 0 END), 0) AS pinned_cnt
                FROM agent_runs
                """
            ).fetchone()
        return {
            "active": int(row["active_cnt"] if row else 0),
            "archived": int(row["archived_cnt"] if row else 0),
            "pinned": int(row["pinned_cnt"] if row else 0),
        }

    def get_agent_run_meta(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        return self._format_run_row(row) if row else None

    def get_agent_run(self, run_id: str, *, include_messages: bool = True) -> dict[str, Any] | None:
        message_column = ", messages_json" if include_messages else ""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id, events_json, usage_json, checkpoint_json, plan_json, compaction_json{message_column} FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        d = self._format_run_row(row)
        if include_messages:
            d["messages"] = _protect_hitl_history(json.loads(d.pop("messages_json", "[]")))
        d["events"] = json.loads(d.pop("events_json", "[]"))
        try:
            d["usage"] = json.loads(d.pop("usage_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["usage"] = {}
        try:
            d["checkpoint"] = json.loads(d.pop("checkpoint_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["checkpoint"] = {}
        try:
            d["workflow_plan"] = json.loads(d.pop("plan_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["workflow_plan"] = {}
        try:
            d["compaction"] = json.loads(d.pop("compaction_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["compaction"] = {}
        return d

    def update_agent_run_meta(
        self,
        run_id: str,
        *,
        title: str | None = None,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any] | None:
        cleaned_title: str | None = None
        if title is not None:
            cleaned_title = title.strip()[:120]
            if not cleaned_title:
                raise ValueError("会话名称不能为空")

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if not row:
                return None

            next_title = cleaned_title if cleaned_title is not None else row["title"]
            next_pinned = int(bool(is_pinned)) if is_pinned is not None else int(row["is_pinned"])
            next_archived = int(bool(is_archived)) if is_archived is not None else int(row["is_archived"])
            next_folder = str(row["folder_id"] or "")
            if folder_id is not None:
                cand = folder_id.strip()
                if cand:
                    exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (cand,)).fetchone()
                    if not exists:
                        raise ValueError("目标目录不存在")
                next_folder = cand

            if is_archived is True and is_pinned is None:
                next_pinned = 0
            elif is_pinned is True and is_archived is None:
                next_archived = 0

            conn.execute(
                "UPDATE agent_runs SET title = ?, is_pinned = ?, is_archived = ?, folder_id = ? WHERE id = ?",
                (next_title, next_pinned, next_archived, next_folder, run_id),
            )
            updated = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()

        result = self._format_run_row(updated)
        self.log_audit(
            "agent_run",
            "update_meta",
            {
                "run_id": run_id,
                "title": result["title"],
                "is_pinned": result["is_pinned"],
                "is_archived": result["is_archived"],
                "folder_id": result["folder_id"],
            },
        )
        return result

    def get_run_analysis(self, run_id: str) -> tuple[str, list[str]]:
        with self._connect() as conn:
            row = conn.execute('SELECT mode, selected_json FROM run_analysis WHERE run_id=?', (run_id,)).fetchone()
        return (row['mode'], self._json_load(row['selected_json'], [])) if row else ('auto', [])

    def set_run_analysis(self, run_id: str, mode: str, selected: list[str]) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            if not conn.execute('SELECT 1 FROM agent_runs WHERE id=?', (run_id,)).fetchone():
                raise KeyError(run_id)
            conn.execute(
                'INSERT INTO run_analysis VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET '
                'mode=excluded.mode, selected_json=excluded.selected_json',
                (run_id, mode, json.dumps(selected)),
            )

    def delete_agent_run(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM agent_runs WHERE id = ?", (run_id,))
            deleted = cur.rowcount > 0
            conn.execute('DELETE FROM run_analysis WHERE run_id=?', (run_id,))
            for doc in conn.execute(
                "SELECT id, evidence_json, source_run_id FROM research_documents WHERE evidence_json != '[]'"
            ).fetchall():
                refs = self._json_load(doc['evidence_json'], [])
                kept = [ref for ref in refs if self.document_reference(ref, doc['source_run_id'])[0] != run_id]
                if len(kept) != len(refs):
                    conn.execute('UPDATE research_documents SET evidence_json=? WHERE id=?', (json.dumps(kept), doc['id']))
        if deleted:
            self.log_audit("agent_run", "delete", {"run_id": run_id})
        return deleted

    # --- Vault Entries (ciphertext at rest, plaintext only on explicit reveal) ---
    VAULT_KINDS = ("account", "api_key", "token", "cookie", "totp", "bank_card")
    VAULT_STATUSES = ("active", "review", "expired")
    VAULT_SOURCES = ("manual", "agent", "source_exec", "backup")
    CONFIDENCE_LEVELS = ("low", "medium", "high")
    PROPOSAL_KINDS = ("document", "credential", "source_code")
    PROPOSAL_STATUSES = ("pending", "approved", "rejected")

    @staticmethod
    def _json_load(raw: Any, fallback: Any) -> Any:
        try:
            value = json.loads(raw or "")
        except (TypeError, ValueError):
            return fallback
        return value if isinstance(value, type(fallback)) else fallback

    @staticmethod
    def _format_vault_row(row: Any, *, reveal: bool = False) -> dict[str, Any]:
        d = dict(row)
        enc = d.pop("secret_enc", "")
        meta_raw = d.pop("meta_json", "{}")
        d["has_secret"] = bool(enc)
        if str(d.get("kind") or "") == "bank_card":
            meta = HostStateStore._json_load(meta_raw, {})
            if isinstance(meta, dict):
                d["card_info"] = {
                    "masked_number": str(meta.get("masked_number") or "•••• ••••"),
                    "last4": str(meta.get("last4") or ""),
                    "expiry": str(meta.get("expiry") or ""),
                    "brand": str(meta.get("brand") or ""),
                    "has_cvv": bool(meta.get("has_cvv")),
                }
        if reveal:
            d["secret"] = enc
        return d

    def _format_vault_entry(self, row: Any, *, reveal: bool = False) -> dict[str, Any]:
        item = self._format_vault_row(row)
        if reveal:
            plain = self.decrypt_secret(str(dict(row).get("secret_enc") or ""))
            item["secret"] = plain
            if str(item.get("kind") or "") == "bank_card" and plain:
                try:
                    card = parse_bank_card_secret(plain, require_cvv=False)
                    item["card_info"] = build_bank_card_info(card)
                    item["card_secret"] = {
                        "card_number": card.card_number,
                        "card_number_formatted": card.formatted_number,
                        "expiry": card.expiry,
                        "cvv": card.cvv,
                    }
                except ValueError:
                    pass
        return item

    def list_vault_entries(self, site: str = "", kind: str = "", query: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        site_val = (site or "").strip()
        kind_val = (kind or "").strip()
        kw = (query or "").strip()
        if site_val:
            clauses.append("site = ?")
            params.append(site_val)
        if kind_val:
            clauses.append("kind = ?")
            params.append(kind_val)
        if kw:
            clauses.append(
                "("
                "label LIKE ? OR account LIKE ? OR site LIKE ? OR note LIKE ? "
                "OR json_extract(meta_json, '$.last4') LIKE ? "
                "OR json_extract(meta_json, '$.brand') LIKE ? "
                "OR json_extract(meta_json, '$.expiry') LIKE ?"
                ")"
            )
            params.extend([f"%{kw}%"] * 7)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries
                {where_sql}
                ORDER BY updated_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_vault_row(r) for r in rows]

    def get_vault_secret_pairs(self) -> list[tuple[str, str]]:
        """Return `(entry_id, plaintext_secret)` pairs solely for in-memory output redaction."""
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT id, secret_enc FROM vault_entries WHERE secret_enc != ''").fetchall()
        pairs: list[tuple[str, str]] = []
        for r in rows:
            enc = str(r["secret_enc"] or "")
            if not enc:
                continue
            try:
                sec = self.decrypt_secret(enc)
            except ValueError:
                continue
            if len(sec) >= MIN_REDACT_SECRET_LEN:
                pairs.append((str(r["id"]), sec))
        return pairs

    def scrub_vault_secrets_from_runs(self, run_ids: list[str] | None = None) -> dict[str, int]:
        """Scrub persisted run transcripts, events, checkpoints, and retained tool evidence."""
        pairs = self.get_vault_secret_pairs()
        scrubbed_runs = 0
        scrubbed_evidence = 0

        with self._lock, self._connect() as conn:
            if run_ids:
                placeholders = ",".join("?" for _ in run_ids)
                rows = conn.execute(
                    f"SELECT id, messages_json, events_json, checkpoint_json, plan_json, compaction_json FROM agent_runs WHERE id IN ({placeholders})",
                    tuple(run_ids),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, messages_json, events_json, checkpoint_json, plan_json, compaction_json FROM agent_runs"
                ).fetchall()

            for row in rows:
                rid = str(row["id"])
                changed = False
                next_fields: dict[str, str] = {}
                for col in ("messages_json", "events_json", "checkpoint_json", "plan_json", "compaction_json"):
                    raw_str = str(row[col] or "")
                    if not raw_str:
                        next_fields[col] = raw_str
                        continue
                    try:
                        parsed = json.loads(raw_str)
                    except (TypeError, ValueError):
                        cleaned = redact_secret_values(raw_str, pairs)
                        if cleaned != raw_str:
                            changed = True
                        next_fields[col] = cleaned
                        continue
                    cleaned_obj = redact_secret_values(parsed, pairs)
                    cleaned_str = json.dumps(cleaned_obj, ensure_ascii=False)
                    if cleaned_str != raw_str:
                        changed = True
                    next_fields[col] = cleaned_str
                if changed:
                    conn.execute(
                        "UPDATE agent_runs SET messages_json = ?, events_json = ?, checkpoint_json = ?, plan_json = ?, compaction_json = ? WHERE id = ?",
                        (
                            next_fields["messages_json"],
                            next_fields["events_json"],
                            next_fields["checkpoint_json"],
                            next_fields["plan_json"],
                            next_fields["compaction_json"],
                            rid,
                        ),
                    )
                    scrubbed_runs += 1

        evidence_root = self.data_dir / "tool_evidence"
        if pairs and evidence_root.is_dir():
            target_dirs = (
                [evidence_root / rid for rid in run_ids if (evidence_root / rid).is_dir()]
                if run_ids
                else [p for p in evidence_root.iterdir() if p.is_dir()]
            )
            for run_dir in target_dirs:
                for ev_file in run_dir.glob("*.json"):
                    try:
                        raw = ev_file.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                        cleaned_obj = redact_secret_values(parsed, pairs)
                        cleaned_str = json.dumps(cleaned_obj, ensure_ascii=False)
                        if cleaned_str != raw:
                            ev_file.write_text(cleaned_str, encoding="utf-8")
                            scrubbed_evidence += 1
                    except Exception:
                        continue

        if scrubbed_runs or scrubbed_evidence:
            self.log_audit(
                "vault",
                "scrub_run_secrets",
                {"scrubbed_runs": scrubbed_runs, "scrubbed_evidence": scrubbed_evidence},
            )
        return {"scrubbed_runs": scrubbed_runs, "scrubbed_evidence": scrubbed_evidence}

    def get_vault_entry(self, entry_id: str, *, reveal: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            if not row:
                return None
            item = self._format_vault_entry(row, reveal=reveal)
            if reveal:
                conn.execute("UPDATE vault_entries SET last_used_at = ? WHERE id = ?", (time.time(), entry_id))
        return item

    def _insert_vault_entry_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str,
        kind: str,
        label: str,
        account: str,
        secret: str = "",
        card_number: str = "",
        card_expiry: str = "",
        card_cvv: str = "",
        note: str = "",
        status: str = "active",
        source: str = "manual",
        now: float | None = None,
        entry_id: str = "",
        created_at: float | None = None,
        updated_at: float | None = None,
        last_used_at: float = 0.0,
    ) -> tuple[str, str, str]:
        site_val = (site or "").strip()
        kind_val = (kind or "").strip() or "account"
        label_val = (label or "").strip()
        status_val = (status or "").strip() or "active"
        source_val = (source or "").strip() or "manual"
        if not site_val:
            raise ValueError("站点不能为空")
        if kind_val not in self.VAULT_KINDS:
            raise ValueError(f"无效的凭据类型: {kind_val}")
        if not label_val:
            raise ValueError("条目名称不能为空")
        if status_val not in self.VAULT_STATUSES:
            raise ValueError(f"无效的状态: {status_val}")
        if source_val not in self.VAULT_SOURCES:
            raise ValueError(f"无效的来源: {source_val}")
        clean_secret = (secret or "").strip()
        meta_json = "{}"
        if kind_val == "totp":
            parse_totp_input(clean_secret)
        elif kind_val == "bank_card":
            if (card_number or "").strip() or (card_expiry or "").strip() or (card_cvv or "").strip():
                clean_secret, card = serialize_bank_card_secret(
                    card_number=card_number,
                    expiry=card_expiry,
                    cvv=card_cvv,
                    require_cvv=True,
                )
            else:
                card = parse_bank_card_secret(clean_secret, require_cvv=True)
                clean_secret, card = serialize_bank_card_secret(
                    card_number=card.card_number,
                    expiry=card.expiry,
                    cvv=card.cvv,
                    require_cvv=True,
                )
            meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)

        resolved_id = (entry_id or "").strip() or f"vault_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        used_ts = max(0.0, float(last_used_at or 0.0))
        conn.execute(
            """
            INSERT INTO vault_entries (
                id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                created_at, updated_at, last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                kind_val,
                label_val,
                (account or "").strip(),
                self.encrypt_secret(clean_secret),
                meta_json,
                (note or "").strip(),
                status_val,
                source_val,
                created_ts,
                updated_ts,
                used_ts,
            ),
        )
        return resolved_id, site_val, source_val

    def create_vault_entry(
        self,
        *,
        site: str,
        kind: str,
        label: str,
        account: str,
        secret: str = "",
        card_number: str = "",
        card_expiry: str = "",
        card_cvv: str = "",
        note: str = "",
        status: str = "active",
        source: str = "manual",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            entry_id, site_val, source_val = self._insert_vault_entry_in_conn(
                conn,
                site=site,
                kind=kind,
                label=label,
                account=account,
                secret=secret,
                card_number=card_number,
                card_expiry=card_expiry,
                card_cvv=card_cvv,
                note=note,
                status=status,
                source=source,
            )
            self._insert_audit_in_conn(conn, "vault", "create", {"entry_id": entry_id, "site": site_val, "source": source_val})
        created = self.get_vault_entry(entry_id)
        assert created is not None
        return created

    def update_vault_entry(self, entry_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
            if not row:
                return None

            prev_kind = str(row["kind"])
            next_site = str(patch["site"]).strip() if "site" in patch else str(row["site"])
            next_kind = str(patch["kind"]).strip() if "kind" in patch else prev_kind
            next_label = str(patch["label"]).strip() if "label" in patch else str(row["label"])
            next_status = str(patch["status"]).strip() if "status" in patch else str(row["status"])
            if not next_site:
                raise ValueError("站点不能为空")
            if next_kind not in self.VAULT_KINDS:
                raise ValueError(f"无效的凭据类型: {next_kind}")
            if not next_label:
                raise ValueError("条目名称不能为空")
            if next_status not in self.VAULT_STATUSES:
                raise ValueError(f"无效的状态: {next_status}")

            next_account = str(patch["account"]).strip() if "account" in patch else str(row["account"])
            next_note = str(patch["note"]).strip() if "note" in patch else str(row["note"])
            # 空字符串表示「不修改密钥」，避免编辑元数据时把密文清空。
            raw_secret = str(patch.get("secret") or "").strip()
            next_secret_enc = str(row["secret_enc"])
            next_meta_json = str(row["meta_json"] or "{}")

            if next_kind == "bank_card":
                raw_num = str(patch.get("card_number") or "").strip()
                raw_exp = str(patch.get("card_expiry") or "").strip()
                raw_cvv = str(patch.get("card_cvv") or "").strip()
                has_card_fields = bool(raw_num or raw_exp or raw_cvv)
                if raw_secret and has_card_fields:
                    raise ValueError("请勿同时传递 secret 与银行卡分段字段")
                if raw_secret:
                    parsed_card = parse_bank_card_secret(raw_secret, require_cvv=True)
                    canon_secret, card = serialize_bank_card_secret(
                        card_number=parsed_card.card_number,
                        expiry=parsed_card.expiry,
                        cvv=parsed_card.cvv,
                        require_cvv=True,
                    )
                    next_secret_enc = self.encrypt_secret(canon_secret)
                    next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                elif raw_num and raw_exp and raw_cvv:
                    # Full replacement succeeds even if the previous stored ciphertext was corrupted.
                    canon_secret, card = serialize_bank_card_secret(
                        card_number=raw_num,
                        expiry=raw_exp,
                        cvv=raw_cvv,
                        require_cvv=True,
                    )
                    next_secret_enc = self.encrypt_secret(canon_secret)
                    next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                elif prev_kind == "bank_card":
                    existing_enc = str(row["secret_enc"] or "")
                    existing_plain = self.decrypt_secret(existing_enc) if existing_enc else ""
                    existing_card = parse_bank_card_secret(existing_plain, require_cvv=False)
                    if has_card_fields:
                        canon_secret, card = serialize_bank_card_secret(
                            card_number=raw_num or existing_card.card_number,
                            expiry=raw_exp or existing_card.expiry,
                            cvv=raw_cvv or existing_card.cvv,
                            require_cvv=True,
                        )
                        next_secret_enc = self.encrypt_secret(canon_secret)
                        next_meta_json = json.dumps(build_bank_card_info(card), ensure_ascii=False)
                    else:
                        next_meta_json = json.dumps(build_bank_card_info(existing_card), ensure_ascii=False)
                else:
                    raise ValueError("切换为银行卡类型时请填写卡号、有效日期与 CVV")
            else:
                if prev_kind == "bank_card" and not raw_secret:
                    raise ValueError("变更银行卡为其他凭据类型时请填写新的密钥值")
                if next_kind == "totp":
                    if raw_secret:
                        parse_totp_input(raw_secret)
                    else:
                        existing_enc = str(row["secret_enc"] or "")
                        existing_plain = self.decrypt_secret(existing_enc) if existing_enc else ""
                        parse_totp_input(existing_plain)
                if raw_secret:
                    next_secret_enc = self.encrypt_secret(raw_secret)
                next_meta_json = "{}"

            conn.execute(
                """
                UPDATE vault_entries
                SET site = ?, kind = ?, label = ?, account = ?, secret_enc = ?, meta_json = ?, note = ?,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_kind,
                    next_label,
                    next_account,
                    next_secret_enc,
                    next_meta_json,
                    next_note,
                    next_status,
                    time.time(),
                    entry_id,
                ),
            )
        self.log_audit("vault", "update", {"entry_id": entry_id, "fields": sorted(patch.keys())})
        return self.get_vault_entry(entry_id)

    def delete_vault_entry(self, entry_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM vault_entries WHERE id = ?", (entry_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("vault", "delete", {"entry_id": entry_id})
        return deleted

    def list_vault_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT site, COUNT(*) AS count, MAX(updated_at) AS last_updated
                FROM vault_entries
                GROUP BY site
                ORDER BY last_updated DESC
                """
            ).fetchall()
        return [
            {"site": str(r["site"]), "count": int(r["count"]), "last_updated": float(r["last_updated"] or 0)}
            for r in rows
        ]

    # --- Research Documents ---
    @staticmethod
    def _format_document_row(row: Any, *, include_body: bool) -> dict[str, Any]:
        d = dict(row)
        d["tags"] = HostStateStore._json_load(d.pop("tags_json", "[]"), [])
        d["evidence"] = HostStateStore._json_load(d.pop("evidence_json", "[]"), [])
        d["version"] = int(d.get("version") or 1)
        body = str(d.pop("body_md", "") or "")
        if include_body:
            d["body_md"] = body
        else:
            d["body_chars"] = len(body)
            d["has_body"] = bool(body.strip())
        return d

    def list_documents(self, site: str = "", query: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        site_val = (site or "").strip()
        kw = (query or "").strip()
        if site_val:
            clauses.append("site = ?")
            params.append(site_val)
        if kw:
            clauses.append("(title LIKE ? OR summary LIKE ? OR site LIKE ? OR body_md LIKE ?)")
            params.extend([f"%{kw}%"] * 4)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, title, summary, body_md, tags_json, version, confidence,
                       source_run_id, evidence_json, created_at, updated_at
                FROM research_documents
                {where_sql}
                ORDER BY updated_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_document_row(r, include_body=False) for r in rows]

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, site, title, summary, body_md, tags_json, version, confidence,
                       source_run_id, evidence_json, created_at, updated_at
                FROM research_documents WHERE id = ?
                """,
                (doc_id,),
            ).fetchone()
        return self._format_document_row(row, include_body=True) if row else None

    def _insert_document_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str,
        title: str,
        summary: str = "",
        body_md: str = "",
        tags: list[str] | None = None,
        confidence: str = "medium",
        source_run_id: str = "",
        evidence: list[Any] | None = None,
        now: float | None = None,
        doc_id: str = "",
        version: int = 1,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> tuple[str, str]:
        title_val = (title or "").strip()
        summary_val = (summary or "").strip()
        confidence_val = (confidence or "").strip() or "medium"
        raw_site = (site or "").strip()
        site_val = normalize_document_site(raw_site) if raw_site else ""
        if not raw_site:
            raise ValueError("文档站点不能为空，请填写有效域名（如 example.com）")
        if not site_val:
            raise ValueError("文档站点格式无效，请填写有效域名（如 example.com）")
        if not title_val:
            raise ValueError("文档标题不能为空")
        if not (body_md or "").strip():
            raise ValueError("文档正文不能为空")
        if confidence_val not in self.CONFIDENCE_LEVELS:
            raise ValueError(f"无效的置信度: {confidence_val}")
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        field_errors = validate_document_fields(title=title_val, summary=summary_val, tags=clean_tags)
        if field_errors:
            raise ValueError("；".join(field_errors))
        resolved_id = (doc_id or "").strip() or f"doc_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        ver_val = max(1, int(version or 1))
        conn.execute(
            """
            INSERT INTO research_documents (
                id, site, title, summary, body_md, tags_json, version, confidence,
                source_run_id, evidence_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                title_val,
                (summary or "").strip(),
                body_md or "",
                json.dumps(clean_tags, ensure_ascii=False),
                ver_val,
                confidence_val,
                (source_run_id or "").strip(),
                json.dumps(evidence or [], ensure_ascii=False),
                created_ts,
                updated_ts,
            ),
        )
        return resolved_id, site_val

    def create_document(
        self,
        *,
        site: str,
        title: str,
        summary: str = "",
        body_md: str = "",
        tags: list[str] | None = None,
        confidence: str = "medium",
        source_run_id: str = "",
        evidence: list[Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            doc_id, site_val = self._insert_document_in_conn(
                conn,
                site=site,
                title=title,
                summary=summary,
                body_md=body_md,
                tags=tags,
                confidence=confidence,
                source_run_id=source_run_id,
                evidence=evidence,
            )
            self._insert_audit_in_conn(conn, "document", "create", {"doc_id": doc_id, "site": site_val})
        created = self.get_document(doc_id)
        assert created is not None
        return created

    def update_document(self, doc_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM research_documents WHERE id = ?",
                (doc_id,),
            ).fetchone()
            if not row:
                return None

            raw_next_site = str(patch["site"]).strip() if "site" in patch else str(row["site"]).strip()
            next_site = normalize_document_site(raw_next_site) if raw_next_site else ""
            next_title = str(patch["title"]).strip() if "title" in patch else str(row["title"])
            next_confidence = (
                str(patch["confidence"]).strip() if "confidence" in patch else str(row["confidence"])
            )
            if not raw_next_site:
                raise ValueError("文档站点不能为空，请填写有效域名（如 example.com）")
            if not next_site:
                raise ValueError("文档站点格式无效，请填写有效域名（如 example.com）")
            if not next_title:
                raise ValueError("文档标题不能为空")
            if next_confidence not in self.CONFIDENCE_LEVELS:
                raise ValueError(f"无效的置信度: {next_confidence}")

            next_summary = str(patch["summary"]).strip() if "summary" in patch else str(row["summary"])
            next_body = str(patch["body_md"]) if "body_md" in patch else str(row["body_md"])
            if not next_body.strip():
                raise ValueError("文档正文不能为空")
            next_source_run = (
                str(patch["source_run_id"]).strip() if "source_run_id" in patch else str(row["source_run_id"])
            )
            if "tags" in patch:
                next_tags = [str(t).strip() for t in (patch["tags"] or []) if str(t).strip()]
            else:
                next_tags = self._json_load(row["tags_json"], [])
            field_errors = validate_document_fields(title=next_title, summary=next_summary, tags=next_tags)
            if field_errors:
                raise ValueError("；".join(field_errors))
            if "evidence" in patch:
                next_evidence = list(patch["evidence"] or [])
            else:
                next_evidence = self._json_load(row["evidence_json"], [])
            next_version = int(row["version"] or 1) + (1 if next_body != str(row["body_md"]) else 0)

            conn.execute(
                """
                UPDATE research_documents
                SET site = ?, title = ?, summary = ?, body_md = ?, tags_json = ?, version = ?,
                    confidence = ?, source_run_id = ?, evidence_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_title,
                    next_summary,
                    next_body,
                    json.dumps(next_tags, ensure_ascii=False),
                    next_version,
                    next_confidence,
                    next_source_run,
                    json.dumps(next_evidence, ensure_ascii=False),
                    time.time(),
                    doc_id,
                ),
            )
        self.log_audit("document", "update", {"doc_id": doc_id, "version": next_version})
        return self.get_document(doc_id)

    @staticmethod
    def document_reference(ref: Any, source: str) -> tuple[str, str]:
        run_id = ref.get('run_id', source) if isinstance(ref, dict) else source
        evidence_id = ref.get('evidence_id') if isinstance(ref, dict) else ref
        if not re.fullmatch(r'ev_[A-Za-z0-9]{8,40}', str(evidence_id)):
            return '', ''
        return str(run_id), str(evidence_id)

    def evidence_documents(self, run_id: str) -> dict[str, list[dict[str, str]]]:
        links: dict[str, list[dict[str, str]]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, source_run_id, evidence_json FROM research_documents "
                "WHERE evidence_json != '[]' AND (source_run_id=? OR instr(evidence_json,?)>0)", (run_id, run_id)
            ).fetchall()
        for row in rows:
            for ref in self._json_load(row['evidence_json'], []):
                owner, evidence_id = self.document_reference(ref, row['source_run_id'])
                if owner == run_id:
                    links.setdefault(evidence_id, []).append({'id': row['id'], 'title': row['title']})
        return links

    def link_document(self, doc_id: str, run_id: str, evidence_id: str, linked: bool) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute('SELECT source_run_id, evidence_json FROM research_documents WHERE id=?', (doc_id,)).fetchone()
            if not row or not conn.execute('SELECT 1 FROM agent_runs WHERE id=?', (run_id,)).fetchone():
                raise KeyError(doc_id)
            refs = [ref for ref in self._json_load(row['evidence_json'], [])
                    if self.document_reference(ref, row['source_run_id']) != (run_id, evidence_id)]
            if linked:
                refs.append({'run_id': run_id, 'evidence_id': evidence_id})
            conn.execute('UPDATE research_documents SET evidence_json=?, updated_at=? WHERE id=?',
                         (json.dumps(refs, ensure_ascii=False), time.time(), doc_id))

    def delete_document(self, doc_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM research_documents WHERE id = ?", (doc_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("document", "delete", {"doc_id": doc_id})
        return deleted

    def list_document_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT site, COUNT(*) AS count, MAX(updated_at) AS last_updated
                FROM research_documents
                GROUP BY site
                ORDER BY last_updated DESC
                """
            ).fetchall()
        return [
            {"site": str(r["site"]), "count": int(r["count"]), "last_updated": float(r["last_updated"] or 0)}
            for r in rows
        ]

    def document_template(self, lang: str = "") -> str:
        if (lang or "").strip().lower().startswith("en"):
            return (
                f"# {TEMPLATE_TITLE_EN}\n\n"
                f"## Site\n\n> {TEMPLATE_SITE_EN}\n\n"
                f"## Summary\n\n> {TEMPLATE_SUMMARY_EN}\n\n"
                "## Key Details\n\n"
                "- Account model / sign-in flow:\n"
                "- Core endpoints & protocol mechanism:\n"
                "- Quotas, thresholds, or limits:\n\n"
                "## Core Code Implementation\n\n"
                "```python\n"
                "# Reusable core protocol / signing / reproduction snippet\n"
                "# Reference vault IDs (e.g. vault_xxx) or placeholders (<API_KEY>), never plaintext secrets\n"
                "```\n\n"
                "## Steps\n\n"
                "1. Step 1\n"
                "2. Step 2\n\n"
                "## Risks & Notes\n\n"
                "- Reference vault entry IDs only; never paste plaintext secrets or local /sandbox/... evidence paths.\n\n"
                "## Confidence\n\n"
                "low | medium | high (current: medium)\n"
            )
        return (
            f"# {TEMPLATE_TITLE_ZH}\n\n"
            f"## 站点\n\n> {TEMPLATE_SITE_ZH}\n\n"
            f"## 摘要\n\n> {TEMPLATE_SUMMARY_ZH}\n\n"
            "## 关键信息\n\n"
            "- 账号体系 / 登录方式：\n"
            "- 核心接口与协议机制：\n"
            "- 额度、门槛或限制：\n\n"
            "## 核心代码实现\n\n"
            "```python\n"
            "# 可复用的核心协议调用 / 签名 / 复现代码片段\n"
            "# 凭据仅使用占位符（如 <API_KEY>）或保险库 ID（vault_xxx），禁止明文\n"
            "```\n\n"
            "## 操作步骤\n\n"
            "1. 步骤一\n"
            "2. 步骤二\n\n"
            "## 风险与备注\n\n"
            "- 仅写关键分析与结论；凭据只登记保险库条目 ID，不写明文，不留存 `/sandbox/...` 本地证据路径。\n\n"
            "## 置信度\n\n"
            "low | medium | high（当前：medium）\n"
        )

    # --- Approval Proposals (Agent 只能提案，批准后由用户落库) ---
    @staticmethod
    def _normalize_tags(raw: Any) -> list[str]:
        """Normalize document tags from list, JSON array string, or delimited string into `list[str]`."""
        if raw is None:
            return []
        items: list[str]
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                    items = [str(v) for v in parsed] if isinstance(parsed, list) else [text]
                except ValueError:
                    items = re.split(r"[,，、;；]+", text)
            else:
                items = re.split(r"[,，、;；]+", text)
        elif isinstance(raw, (list, tuple, set)):
            items = [str(v) for v in raw]
        else:
            items = [str(raw)]

        clean: list[str] = []
        seen: set[str] = set()
        for item in items:
            for part in re.split(r"[,，、;；]+", item):
                tag = part.strip().lstrip("#").strip("`\"' ")
                if tag and tag.lower() not in seen:
                    seen.add(tag.lower())
                    clean.append(tag)
        return clean

    @staticmethod
    def _proposal_hash(
        kind: str,
        payload_json: str,
        secret_enc: str,
        *,
        title: str = "",
        site: str = "",
        summary: str = "",
    ) -> str:
        raw = "\n".join((kind, title, site, summary, payload_json, secret_enc))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _format_proposal(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        secret_enc = str(d.pop("secret_enc", "") or "")
        d["payload"] = self._json_load(d.pop("payload_json", "{}"), {})
        d["has_secret"] = bool(secret_enc)
        if secret_enc:
            try:
                plain = self.decrypt_secret(secret_enc)
                cred_kind = (
                    str(d["payload"].get("kind") or "").strip().lower()
                    if d.get("kind") == "credential" and isinstance(d["payload"], dict)
                    else ""
                )
                if cred_kind == "totp":
                    d["secret_masked"] = mask_totp_secret(plain)
                elif cred_kind == "bank_card":
                    d["secret_masked"] = mask_bank_card_summary(plain)
                else:
                    d["secret_masked"] = mask_secret(plain)
            except ValueError:
                d["secret_masked"] = "••••••••"
        else:
            d["secret_masked"] = ""
        return d

    def _find_matching_pending_proposal(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        kind: str,
        title: str,
        site: str,
        summary: str,
        payload_json: str,
        secret: str = "",
        content_hash: str = "",
    ) -> dict[str, str] | None:
        """Find an exact-duplicate pending proposal from the same run.

        Automatic deduplication only collapses identical submissions (both documents and
        credentials). Modifying or replacing an existing pending proposal requires passing
        `replace_proposal_id` explicitly so distinct keys on the same account never overwrite
        each other.
        """
        if not run_id:
            return None
        rows = conn.execute(
            """
            SELECT id, title, site, summary, payload_json, secret_enc, content_hash
            FROM approval_proposals
            WHERE run_id = ? AND kind = ? AND status = 'pending'
            ORDER BY updated_at DESC, created_at DESC
            """,
            (run_id, kind),
        ).fetchall()
        if not rows:
            return None

        if kind in ("document", "source_code"):
            if not content_hash:
                return None
            for row in rows:
                if str(row["content_hash"] or "") == content_hash:
                    return {
                        "id": str(row["id"]),
                        "secret_enc": str(row["secret_enc"] or ""),
                        "content_hash": str(row["content_hash"] or ""),
                    }
            return None

        if kind == "credential":
            clean_secret = (secret or "").strip()
            for row in rows:
                if (
                    str(row["title"] or "") != title
                    or str(row["site"] or "") != site
                    or str(row["summary"] or "") != summary
                    or str(row["payload_json"] or "") != payload_json
                ):
                    continue
                old_enc = str(row["secret_enc"] or "")
                try:
                    old_secret = self.decrypt_secret(old_enc) if old_enc else ""
                except ValueError:
                    continue
                if hmac.compare_digest(old_secret, clean_secret):
                    return {
                        "id": str(row["id"]),
                        "secret_enc": old_enc,
                        "content_hash": str(row["content_hash"] or ""),
                    }
        return None

    def create_proposal(
        self,
        *,
        kind: str,
        title: str,
        site: str,
        summary: str,
        payload: dict[str, Any],
        secret: str = "",
        agent_label: str = "Agent",
        run_id: str = "",
        replace_proposal_id: str = "",
        dedupe_pending: bool = True,
        append_mode: bool = False,
    ) -> dict[str, Any]:
        kind_val = (kind or "").strip()
        title_val = (title or "").strip()
        if kind_val not in self.PROPOSAL_KINDS:
            raise ValueError(f"无效的提案类型: {kind_val}")
        if not title_val and not append_mode:
            raise ValueError("提案标题不能为空")
        clean_payload = dict(payload) if isinstance(payload, dict) else {}
        site_val = (site or "").strip()
        summary_val = (summary or "").strip()
        run_id_val = (run_id or "").strip()
        replace_id = (replace_proposal_id or "").strip()
        if append_mode and not replace_id:
            raise ValueError("追加写入必须提供 replace_proposal_id 以合并到同一待审核提案")

        def _normalize_kind_payload(
            p_kind: str,
            p_title: str,
            p_site: str,
            p_summary: str,
            p_payload: dict[str, Any],
            p_secret: str,
        ) -> tuple[str, str, str, dict[str, Any], str]:
            out_payload = dict(p_payload)
            out_title = p_title
            out_site = p_site
            out_summary = p_summary
            out_secret = (p_secret or "").strip()
            if p_kind == "document":
                if not out_summary and "summary" in out_payload:
                    out_summary = str(out_payload.get("summary") or "").strip()
                if not out_site and "site" in out_payload:
                    out_site = str(out_payload.get("site") or "").strip()
                clean_tags = self._normalize_tags(out_payload.get("tags")) if "tags" in out_payload else []
                field_errors = validate_document_fields(title=out_title, summary=out_summary, tags=clean_tags)
                if field_errors:
                    raise ValueError("；".join(field_errors))
                out_payload["title"] = out_title
                out_payload["site"] = out_site
                out_payload["summary"] = out_summary
                if "tags" in out_payload:
                    out_payload["tags"] = clean_tags
                if "evidence" in out_payload and not isinstance(out_payload.get("evidence"), list):
                    out_payload["evidence"] = []
            elif p_kind == "source_code":
                if not out_summary and "description" in out_payload:
                    out_summary = str(out_payload.get("description") or "").strip()
                if not out_site and "site" in out_payload:
                    out_site = str(out_payload.get("site") or "").strip()
                norm_site = normalize_document_site(out_site) if out_site else ""
                out_site = norm_site or out_site[:120]
                raw_lang = str(out_payload.get("language") or "").strip()
                raw_fname = str(out_payload.get("filename") or "").strip()
                lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
                fname = normalize_source_filename(raw_fname, language=lang, title=out_title)
                code_str = str(out_payload.get("code") or "")
                clean_tags = self._normalize_tags(out_payload.get("tags")) if "tags" in out_payload else []
                src_errors = validate_source_fields(
                    title=out_title,
                    filename=fname,
                    language=lang,
                    description=out_summary,
                    code=code_str,
                    tags=clean_tags,
                )
                if src_errors:
                    raise ValueError("；".join(src_errors))
                out_payload["title"] = out_title
                out_payload["site"] = out_site
                out_payload["filename"] = fname
                out_payload["language"] = lang
                out_payload["description"] = out_summary
                out_payload["code"] = code_str
                out_payload["tags"] = clean_tags
                raw_up = out_payload.get("default_use_proxy")
                out_payload["default_use_proxy"] = True if raw_up is None else bool(raw_up)
                out_payload["default_proxy_region"] = str(out_payload.get("default_proxy_region") or "any").strip() or "any"
                raw_um = out_payload.get("default_use_mail")
                out_payload["default_use_mail"] = True if raw_um is None else bool(raw_um)
                out_payload["default_mail_provider"] = str(out_payload.get("default_mail_provider") or "any").strip().lower() or "any"
                out_payload["default_mail_domain"] = str(out_payload.get("default_mail_domain") or "").strip().lower()
                out_payload["params_schema"] = inspect_source_parameters(code_str, language=lang)
            elif p_kind == "credential":
                for forbidden in ("card_number", "card_cvv", "cvv", "cvc", "security_code", "pan", "secret"):
                    out_payload.pop(forbidden, None)
                cred_kind = str(out_payload.get("kind") or "account").strip().lower()
                if cred_kind not in self.VAULT_KINDS:
                    raise ValueError(f"无效的凭据类型: {cred_kind}")
                out_payload["kind"] = cred_kind
                if cred_kind == "totp":
                    parse_totp_input(out_secret)
                elif cred_kind == "bank_card":
                    card = parse_bank_card_secret(out_secret, require_cvv=True)
                    out_secret, card = serialize_bank_card_secret(
                        card_number=card.card_number,
                        expiry=card.expiry,
                        cvv=card.cvv,
                        require_cvv=True,
                    )
                    out_payload["card_masked"] = card.masked_number
                    out_payload["card_expiry"] = card.expiry
                    if card.brand:
                        out_payload["card_brand"] = card.brand
                    else:
                        out_payload.pop("card_brand", None)
            return out_title, out_site, out_summary, out_payload, out_secret

        if not append_mode:
            title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                kind_val, title_val, site_val, summary_val, clean_payload, secret
            )
        else:
            clean_secret = (secret or "").strip()

        agent_label_val = (agent_label or "").strip() or "Agent"
        now = time.time()
        replaced = False
        with self._lock, self._connect(immediate=True) as conn:
            target_id = ""
            if replace_id:
                existing = conn.execute(
                    "SELECT id, kind, status, run_id, title, site, summary, payload_json FROM approval_proposals WHERE id = ?",
                    (replace_id,),
                ).fetchone()
                if not existing:
                    raise KeyError(f"待替换提案不存在: {replace_id}")
                if str(existing["status"]) != "pending":
                    raise ValueError("该提案已处理，无法覆盖替换")
                if str(existing["kind"]) != kind_val:
                    raise ValueError("提案类型不匹配，无法覆盖替换")
                existing_run = str(existing["run_id"] or "").strip()
                if run_id_val and existing_run != run_id_val:
                    raise ValueError("只能覆盖当前会话提交的待审核提案")
                target_id = str(existing["id"])
                if append_mode:
                    prev_payload = self._json_load(existing["payload_json"], {})
                    if kind_val == "source_code":
                        prev_code = str(prev_payload.get("code") or "")
                        add_code = str(clean_payload.get("code") or "")
                        merged_code = (
                            f"{prev_code.rstrip()}\n{add_code.lstrip(chr(10))}"
                            if prev_code.strip() and add_code.strip()
                            else (prev_code + add_code)
                        )
                        merged_payload = dict(prev_payload)
                        for k, v in clean_payload.items():
                            if k == "code":
                                continue
                            if v is not None and v != "" and v != []:
                                merged_payload[k] = v
                        merged_payload["code"] = merged_code
                        title_val = title_val or str(existing["title"] or "")
                        site_val = site_val if site_val else str(existing["site"] or "")
                        summary_val = summary_val if summary_val else str(existing["summary"] or "")
                        scan_hit = find_archive_secret_hit("\n".join((title_val, summary_val, merged_code)))
                        if scan_hit:
                            raise ValueError(
                                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），合并后的源码不能包含明文凭据。"
                            )
                        title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                            kind_val, title_val, site_val, summary_val, merged_payload, clean_secret
                        )
                    elif kind_val == "document":
                        prev_body = str(prev_payload.get("body_md") or "")
                        add_body = str(clean_payload.get("body_md") or "")
                        merged_body = (
                            f"{prev_body.rstrip()}\n\n{add_body.lstrip()}"
                            if prev_body.strip() and add_body.strip()
                            else (prev_body + add_body)
                        )
                        merged_payload = dict(prev_payload)
                        for k, v in clean_payload.items():
                            if k == "body_md":
                                continue
                            if v is not None and v != "" and v != []:
                                merged_payload[k] = v
                        merged_payload["body_md"] = merged_body
                        title_val = title_val or str(existing["title"] or "")
                        site_val = site_val if site_val else str(existing["site"] or "")
                        summary_val = summary_val if summary_val else str(existing["summary"] or "")
                        ev_hits = find_local_evidence_paths("\n".join((title_val, summary_val, merged_body)))
                        if ev_hits:
                            raise ValueError(
                                f"合并后的文档包含禁止的本地/沙盒证据路径（命中：{'、'.join(ev_hits[:4])}）。"
                            )
                        scan_hit = find_archive_secret_hit("\n".join((title_val, summary_val, merged_body)))
                        if scan_hit:
                            raise ValueError(
                                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），合并后的文档不能包含明文凭据。"
                            )
                        title_val, site_val, summary_val, clean_payload, clean_secret = _normalize_kind_payload(
                            kind_val, title_val, site_val, summary_val, merged_payload, clean_secret
                        )
                    else:
                        raise ValueError("当前提案类型不支持追加合并")

            payload_json = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
            secret_enc = self.encrypt_secret(clean_secret)
            content_hash = self._proposal_hash(
                kind_val,
                payload_json,
                secret_enc,
                title=title_val,
                site=site_val,
                summary=summary_val,
            )

            if not target_id and dedupe_pending and run_id_val:
                matched = self._find_matching_pending_proposal(
                    conn,
                    run_id=run_id_val,
                    kind=kind_val,
                    title=title_val,
                    site=site_val,
                    summary=summary_val,
                    payload_json=payload_json,
                    secret=clean_secret,
                    content_hash=content_hash,
                )
                if matched:
                    target_id = matched["id"]
                    secret_enc = matched["secret_enc"]
                    content_hash = matched["content_hash"]

            if target_id:
                cur = conn.execute(
                    """
                    UPDATE approval_proposals
                    SET title = ?, site = ?, summary = ?, agent_label = ?, payload_json = ?,
                        secret_enc = ?, content_hash = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (
                        title_val,
                        site_val,
                        summary_val,
                        agent_label_val,
                        payload_json,
                        secret_enc,
                        content_hash,
                        now,
                        target_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError("待替换提案已处理或变更，请重新检查")
                proposal_id = target_id
                replaced = True
                self._insert_audit_in_conn(
                    conn,
                    "approval",
                    "replace",
                    {"proposal_id": proposal_id, "kind": kind_val, "explicit": bool(replace_id)},
                    ts=now,
                )
            else:
                proposal_id = f"prop_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO approval_proposals (
                        id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                        content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', ?, ?, NULL)
                    """,
                    (
                        proposal_id,
                        kind_val,
                        title_val,
                        site_val,
                        summary_val,
                        agent_label_val,
                        run_id_val,
                        payload_json,
                        secret_enc,
                        content_hash,
                        now,
                        now,
                    ),
                )
                self._insert_audit_in_conn(
                    conn,
                    "approval",
                    "create",
                    {"proposal_id": proposal_id, "kind": kind_val},
                    ts=now,
                )
        created = self.get_proposal(proposal_id)
        assert created is not None
        if replaced:
            created["replaced"] = True
        return created

    def list_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        status_val = (status or "").strip()
        if status_val:
            if status_val not in self.PROPOSAL_STATUSES:
                raise ValueError(f"无效的状态: {status_val}")
            clauses.append("status = ?")
            params.append(status_val)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                       content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                FROM approval_proposals
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                """,
                tuple(params),
            ).fetchall()
        return [self._format_proposal(r) for r in rows]

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, title, site, summary, agent_label, run_id, payload_json, secret_enc,
                       content_hash, status, target_id, review_note, created_at, updated_at, reviewed_at
                FROM approval_proposals WHERE id = ?
                """,
                (proposal_id,),
            ).fetchone()
        return self._format_proposal(row) if row else None

    def reveal_proposal_secret(self, proposal_id: str, *, field: str = "all") -> dict[str, Any]:
        """解密单条凭据提案的密钥值供人工核对；调用方必须已做二次确认并写审计。"""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, kind, site, title, payload_json, secret_enc, status FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
        if not row:
            raise KeyError(proposal_id)
        if str(row["kind"]) != "credential":
            raise ValueError("该提案不包含密钥值")
        if str(row["status"]) != "pending":
            raise ValueError("该提案已处理，无法再查看密钥")
        secret_enc = str(row["secret_enc"] or "")
        if not secret_enc:
            raise ValueError("该提案没有可核对的密钥值")
        plain = self.decrypt_secret(secret_enc)
        res: dict[str, Any] = {
            "id": str(row["id"]),
            "site": str(row["site"] or ""),
            "title": str(row["title"] or ""),
            "secret": plain,
        }
        payload_obj = self._json_load(row["payload_json"], {})
        if isinstance(payload_obj, dict) and str(payload_obj.get("kind") or "").strip().lower() == "bank_card":
            try:
                card = parse_bank_card_secret(plain, require_cvv=False)
            except ValueError as exc:
                raise ValueError("银行卡密文数据损坏，无法解析指定字段") from exc
            res["cred_kind"] = "bank_card"
            if field == "card_number":
                res["secret"] = card.card_number
                res["card_secret"] = {
                    "card_number": card.card_number,
                    "card_number_formatted": card.formatted_number,
                    "expiry": card.expiry,
                }
            elif field == "cvv":
                res["secret"] = card.cvv
                res["card_secret"] = {"cvv": card.cvv}
            else:
                res["card_secret"] = {
                    "card_number": card.card_number,
                    "card_number_formatted": card.formatted_number,
                    "expiry": card.expiry,
                    "cvv": card.cvv,
                }
                res["secret"] = f"{card.formatted_number} · {card.expiry} · CVV {card.cvv or '—'}"
        return res

    def update_proposal(
        self,
        proposal_id: str,
        payload: dict[str, Any],
        summary: str | None = None,
        *,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT kind, title, site, payload_json, secret_enc, content_hash, status, summary FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法再编辑")
            current_hash = str(row["content_hash"])
            if expected_hash is not None and not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")
            kind_val = str(row["kind"])
            clean_payload = dict(payload) if isinstance(payload, dict) else {}
            next_title = (
                str(clean_payload.get("title") or "").strip()
                if kind_val in ("document", "source_code")
                else str(clean_payload.get("label") or "").strip()
            ) or str(row["title"])
            next_site = (
                str(clean_payload.get("site") or "").strip()
                if (kind_val == "source_code" and "site" in clean_payload and clean_payload.get("site") is not None)
                else (str(clean_payload.get("site") or "").strip() or str(row["site"]))
            )
            # Distinguish an explicitly cleared summary ("") from an omitted field (None / key absent),
            # and keep row summary + payload["summary"] strictly synchronized as one source of truth.
            if summary is not None:
                next_summary = summary.strip()
            elif kind_val == "document" and "summary" in clean_payload and clean_payload.get("summary") is not None:
                next_summary = str(clean_payload.get("summary") or "").strip()
            elif kind_val == "source_code" and "description" in clean_payload and clean_payload.get("description") is not None:
                next_summary = str(clean_payload.get("description") or "").strip()
            else:
                next_summary = str(row["summary"])
            if kind_val == "document":
                clean_tags = self._normalize_tags(clean_payload.get("tags")) if "tags" in clean_payload else []
                field_errors = validate_document_fields(title=next_title, summary=next_summary, tags=clean_tags)
                if field_errors:
                    raise ValueError("；".join(field_errors))
                if "tags" in clean_payload:
                    clean_payload["tags"] = clean_tags
                if "evidence" in clean_payload and not isinstance(clean_payload.get("evidence"), list):
                    clean_payload["evidence"] = []
                clean_payload["title"] = next_title
                clean_payload["site"] = next_site
                clean_payload["summary"] = next_summary
            if kind_val == "source_code":
                prev_payload = self._json_load(row["payload_json"], {})
                norm_site = normalize_document_site(next_site) if next_site else ""
                next_site = norm_site or next_site[:120]
                raw_lang = str(clean_payload.get("language") or prev_payload.get("language") or "").strip()
                raw_fname = str(clean_payload.get("filename") or prev_payload.get("filename") or "").strip()
                lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
                fname = normalize_source_filename(raw_fname, language=lang, title=next_title)
                code_str = (
                    str(clean_payload["code"])
                    if ("code" in clean_payload and clean_payload["code"] is not None)
                    else str(prev_payload.get("code") or "")
                )
                clean_tags = (
                    self._normalize_tags(clean_payload.get("tags"))
                    if ("tags" in clean_payload and clean_payload.get("tags") is not None)
                    else self._normalize_tags(prev_payload.get("tags"))
                )
                src_errors = validate_source_fields(
                    title=next_title,
                    filename=fname,
                    language=lang,
                    description=next_summary,
                    code=code_str,
                    tags=clean_tags,
                )
                if src_errors:
                    raise ValueError("；".join(src_errors))
                clean_payload["title"] = next_title
                clean_payload["site"] = next_site
                clean_payload["filename"] = fname
                clean_payload["language"] = lang
                clean_payload["description"] = next_summary
                clean_payload["code"] = code_str
                clean_payload["tags"] = clean_tags
                raw_up = clean_payload.get("default_use_proxy")
                clean_payload["default_use_proxy"] = (
                    bool(prev_payload.get("default_use_proxy", True)) if raw_up is None else bool(raw_up)
                )
                clean_payload["default_proxy_region"] = (
                    str(clean_payload.get("default_proxy_region") or prev_payload.get("default_proxy_region") or "any").strip()
                    or "any"
                )
                raw_um = clean_payload.get("default_use_mail")
                clean_payload["default_use_mail"] = (
                    bool(prev_payload.get("default_use_mail", True)) if raw_um is None else bool(raw_um)
                )
                clean_payload["default_mail_provider"] = (
                    str(clean_payload.get("default_mail_provider") or prev_payload.get("default_mail_provider") or "any")
                    .strip()
                    .lower()
                    or "any"
                )
                raw_md = (
                    clean_payload.get("default_mail_domain")
                    if ("default_mail_domain" in clean_payload and clean_payload.get("default_mail_domain") is not None)
                    else prev_payload.get("default_mail_domain")
                )
                clean_payload["default_mail_domain"] = str(raw_md or "").strip().lower()
                preserved_source_id = str(clean_payload.get("source_id") or prev_payload.get("source_id") or "").strip()
                if preserved_source_id:
                    clean_payload["source_id"] = preserved_source_id
                preserved_run_id = str(clean_payload.get("source_run_id") or prev_payload.get("source_run_id") or "").strip()
                if preserved_run_id:
                    clean_payload["source_run_id"] = preserved_run_id
                clean_payload["params_schema"] = inspect_source_parameters(code_str, language=lang)
            if kind_val == "credential":
                for forbidden in ("card_number", "card_cvv", "cvv", "cvc", "security_code", "pan", "secret"):
                    clean_payload.pop(forbidden, None)
                prev_payload = self._json_load(row["payload_json"], {})
                prev_cred_kind = str(prev_payload.get("kind") or "account").strip().lower()
                next_cred_kind = str(clean_payload.get("kind") or prev_cred_kind).strip().lower()
                if next_cred_kind not in self.VAULT_KINDS:
                    raise ValueError(f"无效的凭据类型: {next_cred_kind}")
                if (prev_cred_kind == "bank_card") != (next_cred_kind == "bank_card"):
                    raise ValueError("禁止在审核阶段变更银行卡凭据类型")
                clean_payload["kind"] = next_cred_kind
                if next_cred_kind == "bank_card":
                    sec_plain = self.decrypt_secret(str(row["secret_enc"] or ""))
                    card = parse_bank_card_secret(sec_plain, require_cvv=False)
                    clean_payload["card_masked"] = card.masked_number
                    clean_payload["card_expiry"] = card.expiry
                    if card.brand:
                        clean_payload["card_brand"] = card.brand
                    else:
                        clean_payload.pop("card_brand", None)
            payload_json = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
            next_hash = self._proposal_hash(
                kind_val,
                payload_json,
                str(row["secret_enc"]),
                title=next_title,
                site=next_site,
                summary=next_summary,
            )
            now = time.time()
            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET title = ?, site = ?, payload_json = ?, summary = ?, content_hash = ?, updated_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                (
                    next_title,
                    next_site,
                    payload_json,
                    next_summary,
                    next_hash,
                    now,
                    proposal_id,
                    current_hash,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(conn, "approval", "update", {"proposal_id": proposal_id}, ts=now)
        updated = self.get_proposal(proposal_id)
        assert updated is not None
        return updated

    def approve_proposal(
        self, proposal_id: str, *, expected_hash: str, note: str = ""
    ) -> dict[str, Any]:
        # Acquire SQLite write lock upfront (`BEGIN IMMEDIATE`) before reading the proposal so
        # concurrent connections cannot modify the proposal between SELECT and COMMIT.
        run_id_to_scrub = ""
        kind_val = ""
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法重复批准")
            current_hash = str(row["content_hash"])
            if not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")

            kind_val = str(row["kind"])
            payload = self._json_load(row["payload_json"], {})
            now = time.time()

            if kind_val == "document":
                raw_evidence = payload.get("evidence")
                # Row summary & payload["summary"] are kept synchronized on create/update;
                # prefer row["summary"] as the canonical reviewed summary when present.
                doc_summary = str(row["summary"] or "").strip()
                target_id, doc_site = self._insert_document_in_conn(
                    conn,
                    site=str(payload.get("site") or row["site"] or ""),
                    title=str(payload.get("title") or row["title"]),
                    summary=doc_summary,
                    body_md=str(payload.get("body_md") or ""),
                    tags=self._normalize_tags(payload.get("tags")),
                    confidence=str(payload.get("confidence") or "medium"),
                    source_run_id=str(row["run_id"] or ""),
                    evidence=list(raw_evidence) if isinstance(raw_evidence, list) else [],
                    now=now,
                )
                self._insert_audit_in_conn(conn, "document", "create", {"doc_id": target_id, "site": doc_site}, ts=now)
            elif kind_val == "source_code":
                src_desc = str(row["summary"] or payload.get("description") or "").strip()
                existing_src_id = str(payload.get("source_id") or "").strip()
                existing_src_row = (
                    conn.execute("SELECT * FROM source_scripts WHERE id = ?", (existing_src_id,)).fetchone()
                    if existing_src_id
                    else None
                )
                if existing_src_row is not None:
                    raw_site = str(payload.get("site") or row["site"] or existing_src_row["site"] or "").strip()
                    src_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
                    title_val = str(payload.get("title") or row["title"] or existing_src_row["title"]).strip()
                    raw_lang = str(payload.get("language") or existing_src_row["language"] or "python").strip()
                    raw_fname = str(payload.get("filename") or existing_src_row["filename"] or "").strip()
                    lang_val = infer_language_from_filename(raw_fname, explicit=raw_lang)
                    fname_val = normalize_source_filename(raw_fname, language=lang_val, title=title_val)
                    code_val = str(payload.get("code") or "")
                    clean_tags = self._normalize_tags(payload.get("tags"))
                    errors = validate_source_fields(
                        title=title_val,
                        filename=fname_val,
                        language=lang_val,
                        description=src_desc,
                        code=code_val,
                        tags=clean_tags,
                    )
                    if errors:
                        raise ValueError("；".join(errors))
                    self._snapshot_source_revision_in_conn(conn, existing_src_row, reason="proposal", now=now)
                    next_ver = int(existing_src_row["version"] or 1) + 1
                    schema = inspect_source_parameters(code_val, language=lang_val)
                    conn.execute(
                        """
                        UPDATE source_scripts
                        SET site = ?, title = ?, filename = ?, language = ?, description = ?, code = ?, tags_json = ?,
                            default_use_proxy = ?, default_proxy_region = ?, default_use_mail = ?,
                            default_mail_provider = ?, default_mail_domain = ?,
                            code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?,
                            source_run_id = ?, version = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            src_site,
                            title_val,
                            fname_val,
                            lang_val,
                            src_desc,
                            code_val,
                            json.dumps(clean_tags, ensure_ascii=False),
                            1 if bool(payload.get("default_use_proxy", existing_src_row["default_use_proxy"])) else 0,
                            str(payload.get("default_proxy_region") or existing_src_row["default_proxy_region"] or "any").strip().lower() or "any",
                            1 if bool(payload.get("default_use_mail", existing_src_row["default_use_mail"])) else 0,
                            str(payload.get("default_mail_provider") or existing_src_row["default_mail_provider"] or "any").strip().lower() or "any",
                            str(payload.get("default_mail_domain") if payload.get("default_mail_domain") is not None else existing_src_row["default_mail_domain"] or "").strip().lower(),
                            len(code_val.splitlines()),
                            len(code_val.encode("utf-8")),
                            len(schema.get("params") or []),
                            json.dumps(schema.get("runtime_hints") or {}, ensure_ascii=False),
                            str(row["run_id"] or existing_src_row["source_run_id"] or ""),
                            next_ver,
                            now,
                            existing_src_id,
                        ),
                    )
                    target_id = existing_src_id
                    self._insert_audit_in_conn(
                        conn, "source", "proposal_update", {"source_id": target_id, "site": src_site, "version": next_ver}, ts=now
                    )
                else:
                    target_id, src_site = self._insert_source_script_in_conn(
                        conn,
                        site=str(payload.get("site") or row["site"] or ""),
                        title=str(payload.get("title") or row["title"]),
                        filename=str(payload.get("filename") or ""),
                        language=str(payload.get("language") or "python"),
                        description=src_desc,
                        code=str(payload.get("code") or ""),
                        tags=self._normalize_tags(payload.get("tags")),
                        default_use_proxy=bool(payload.get("default_use_proxy", True)),
                        default_proxy_region=str(payload.get("default_proxy_region") or "any"),
                        default_use_mail=bool(payload.get("default_use_mail", True)),
                        default_mail_provider=str(payload.get("default_mail_provider") or "any"),
                        default_mail_domain=str(payload.get("default_mail_domain") or ""),
                        source_run_id=str(row["run_id"] or ""),
                        now=now,
                    )
                    self._insert_audit_in_conn(
                        conn, "source", "create", {"source_id": target_id, "site": src_site}, ts=now
                    )
            elif kind_val == "credential":
                secret_plain = self.decrypt_secret(str(row["secret_enc"] or ""))
                if not secret_plain:
                    raise ValueError("凭据提案缺少密钥内容")
                target_id, entry_site, entry_source = self._insert_vault_entry_in_conn(
                    conn,
                    site=str(payload.get("site") or row["site"] or ""),
                    kind=str(payload.get("kind") or "account"),
                    label=str(payload.get("label") or row["title"]),
                    account=str(payload.get("account") or ""),
                    secret=secret_plain,
                    note=str(payload.get("note") or ""),
                    status=str(payload.get("status") or "active"),
                    source="agent",
                    now=now,
                )
                self._insert_audit_in_conn(
                    conn, "vault", "create", {"entry_id": target_id, "site": entry_site, "source": entry_source}, ts=now
                )
                run_id_to_scrub = str(row["run_id"] or "").strip()
            else:
                raise ValueError(f"无效的提案类型: {kind_val}")

            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET status = 'approved', target_id = ?, review_note = ?, updated_at = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                (target_id, (note or "").strip(), now, now, proposal_id, current_hash),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(
                conn,
                "approval",
                "approve",
                {"proposal_id": proposal_id, "kind": kind_val, "target_id": target_id},
                ts=now,
            )

        if kind_val == "credential" and run_id_to_scrub:
            self.scrub_vault_secrets_from_runs([run_id_to_scrub])
        approved = self.get_proposal(proposal_id)
        assert approved is not None
        return approved

    def reject_proposal(
        self, proposal_id: str, *, note: str = "", expected_hash: str | None = None
    ) -> dict[str, Any]:
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, content_hash FROM approval_proposals WHERE id = ?",
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)
            if str(row["status"]) != "pending":
                raise ValueError("该提案已处理，无法重复驳回")
            current_hash = str(row["content_hash"])
            if expected_hash is not None and not hmac.compare_digest(current_hash, str(expected_hash or "")):
                raise ValueError("提案内容已变更，请刷新后重新核对")
            now = time.time()
            cur = conn.execute(
                """
                UPDATE approval_proposals
                SET status = 'rejected', review_note = ?, updated_at = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending' AND content_hash = ?
                """,
                ((note or "").strip(), now, now, proposal_id, current_hash),
            )
            if cur.rowcount != 1:
                raise ValueError("提案内容已变更，请刷新后重新核对")
            self._insert_audit_in_conn(conn, "approval", "reject", {"proposal_id": proposal_id}, ts=now)
        rejected = self.get_proposal(proposal_id)
        assert rejected is not None
        return rejected

    def count_pending_proposals(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM approval_proposals WHERE status = 'pending'"
            ).fetchone()
        return int(row[0] if row else 0)

    def overview_counts(self) -> dict[str, int]:
        now = time.time()
        local_midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM agent_runs
                        WHERE is_archived = 0 AND status IN ('running', 'waiting_for_human')) AS runs_active,
                    (SELECT COUNT(*) FROM agent_runs
                        WHERE created_at >= ? OR updated_at >= ?) AS runs_today,
                    (SELECT COUNT(*) FROM agent_runs) AS runs_total,
                    (SELECT COUNT(*) FROM approval_proposals WHERE status = 'pending') AS pending_approvals,
                    (SELECT COUNT(*) FROM research_documents) AS documents,
                    (SELECT COUNT(*) FROM source_scripts) AS source_scripts,
                    (SELECT COUNT(*) FROM vault_entries) AS vault_entries,
                    (SELECT COUNT(DISTINCT site) FROM vault_entries) AS vault_sites
                """,
                (local_midnight, local_midnight),
            ).fetchone()
        return {
            "runs_active": int(row["runs_active"] or 0),
            "runs_today": int(row["runs_today"] or 0),
            "runs_total": int(row["runs_total"] or 0),
            "pending_approvals": int(row["pending_approvals"] or 0),
            "documents": int(row["documents"] or 0),
            "source_scripts": int(row["source_scripts"] or 0),
            "vault_entries": int(row["vault_entries"] or 0),
            "vault_sites": int(row["vault_sites"] or 0),
        }

    # --- Source Code Management (源码管理 & 执行历史) ---
    def _row_to_source_script(self, row: sqlite3.Row, *, include_code: bool = True) -> dict[str, Any]:
        lang = str(row["language"] or "python")
        keys = set(row.keys())
        if include_code:
            code_str = str(row["code"] or "")
            schema = inspect_source_parameters(code_str, language=lang)
            code_lines = len(code_str.splitlines())
            code_bytes = len(code_str.encode("utf-8"))
            params_count = len(schema.get("params") or [])
            executable = bool(schema.get("executable"))
            runtime_hints = schema.get("runtime_hints") or {}
        else:
            code_str = ""
            schema = None
            code_lines = int(row["code_lines"] or 0) if "code_lines" in keys else 0
            code_bytes = int(row["code_bytes"] or 0) if "code_bytes" in keys else 0
            params_count = int(row["params_count"] or 0) if "params_count" in keys else 0
            executable = lang in ("python", "bash")
            runtime_hints = self._json_load(row["runtime_hints_json"], {}) if "runtime_hints_json" in keys else {}
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "site": str(row["site"] or ""),
            "title": str(row["title"] or ""),
            "filename": str(row["filename"] or "script.py"),
            "language": lang,
            "description": str(row["description"] or ""),
            "tags": self._json_load(row["tags_json"], []),
            "default_use_proxy": bool(row["default_use_proxy"]),
            "default_proxy_region": str(row["default_proxy_region"] or "any"),
            "default_use_mail": bool(row["default_use_mail"]),
            "default_mail_provider": str(row["default_mail_provider"] or "any"),
            "default_mail_domain": str(row["default_mail_domain"] or ""),
            "version": int(row["version"] or 1),
            "source_run_id": str(row["source_run_id"] or ""),
            "schedule_enabled": bool(row["schedule_enabled"]) if "schedule_enabled" in keys else False,
            "schedule_interval_min": int(row["schedule_interval_min"] or 0) if "schedule_interval_min" in keys else 0,
            "last_scheduled_at": float(row["last_scheduled_at"] or 0.0) if "last_scheduled_at" in keys else 0.0,
            "next_run_at": float(row["next_run_at"] or 0.0) if "next_run_at" in keys else 0.0,
            "last_run_at": float(row["last_run_at"] or 0.0),
            "last_run_status": str(row["last_run_status"] or ""),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
            "code_lines": code_lines,
            "code_bytes": code_bytes,
            "params_count": params_count,
            "executable": executable,
            "runtime_hints": runtime_hints,
        }
        if include_code:
            item["schedule_params"] = (
                self._decode_schedule_params(row["schedule_params_json"])
                if "schedule_params_json" in keys
                else {}
            )
            if schema is not None:
                item["code"] = code_str
                item["params_schema"] = schema
        return item

    def _decode_schedule_params(self, raw_stored: Any) -> dict[str, Any]:
        raw_str = str(raw_stored or "").strip()
        if not raw_str or raw_str == "{}":
            return {}
        plain, _, unreadable = self._inspect_encrypted_field(raw_str)
        if unreadable or not plain:
            return {}
        parsed = self._json_load(plain, {})
        return parsed if isinstance(parsed, dict) else {}

    def _insert_source_script_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        site: str = "",
        title: str,
        filename: str = "",
        language: str = "python",
        description: str = "",
        code: str = "",
        tags: list[str] | None = None,
        default_use_proxy: bool = True,
        default_proxy_region: str = "any",
        default_use_mail: bool = True,
        default_mail_provider: str = "any",
        default_mail_domain: str = "",
        source_run_id: str = "",
        now: float | None = None,
        source_id: str = "",
        version: int = 1,
        schedule_enabled: bool = False,
        schedule_interval_min: int = 0,
        schedule_params: dict[str, Any] | None = None,
        last_scheduled_at: float = 0.0,
        next_run_at: float = 0.0,
        last_run_at: float = 0.0,
        last_run_status: str = "",
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> tuple[str, str]:
        raw_site = (site or "").strip()
        site_val = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
        title_val = (title or "").strip()
        lang_val = infer_language_from_filename(filename, explicit=language)
        fname_val = normalize_source_filename(filename, language=lang_val, title=title_val)
        desc_val = (description or "").strip()
        code_val = code or ""
        clean_tags = self._normalize_tags(tags)
        errors = validate_source_fields(
            title=title_val,
            filename=fname_val,
            language=lang_val,
            description=desc_val,
            code=code_val,
            tags=clean_tags,
        )
        if errors:
            raise ValueError("；".join(errors))
        resolved_id = (source_id or "").strip() or f"src_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        created_ts = ts if created_at is None else float(created_at)
        updated_ts = ts if updated_at is None else float(updated_at)
        ver_val = max(1, int(version or 1))
        sched_enabled_val = bool(schedule_enabled)
        sched_interval_val = self._clean_nonneg_int(schedule_interval_min, cap=43200)
        if sched_enabled_val and sched_interval_val < 5:
            sched_interval_val = 60
        sched_params_dict = dict(schedule_params) if isinstance(schedule_params, dict) else {}
        sched_params_raw = json.dumps(sched_params_dict, ensure_ascii=False)
        if len(sched_params_raw.encode("utf-8")) > 65536:
            raise ValueError("定时调度参数体积超出上限（最大 64KB）")
        stored_sched_params = self.encrypt_secret(sched_params_raw) if sched_params_dict else "{}"
        if not sched_enabled_val or sched_interval_val <= 0:
            resolved_next_run = 0.0
        elif next_run_at and float(next_run_at) > 0:
            resolved_next_run = float(next_run_at)
        else:
            resolved_next_run = ts + sched_interval_val * 60.0
        schema = inspect_source_parameters(code_val, language=lang_val)
        conn.execute(
            """
            INSERT INTO source_scripts (
                id, site, title, filename, language, description, code, tags_json,
                default_use_proxy, default_proxy_region, default_use_mail,
                default_mail_provider, default_mail_domain,
                code_lines, code_bytes, params_count, runtime_hints_json,
                schedule_enabled, schedule_interval_min, schedule_params_json,
                last_scheduled_at, next_run_at,
                version, source_run_id, last_run_at, last_run_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_id,
                site_val,
                title_val,
                fname_val,
                lang_val,
                desc_val,
                code_val,
                json.dumps(clean_tags, ensure_ascii=False),
                1 if default_use_proxy else 0,
                (default_proxy_region or "any").strip().lower() or "any",
                1 if default_use_mail else 0,
                (default_mail_provider or "any").strip().lower() or "any",
                (default_mail_domain or "").strip().lower(),
                len(code_val.splitlines()),
                len(code_val.encode("utf-8")),
                len(schema.get("params") or []),
                json.dumps(schema.get("runtime_hints") or {}, ensure_ascii=False),
                1 if sched_enabled_val else 0,
                sched_interval_val,
                stored_sched_params,
                max(0.0, float(last_scheduled_at or 0.0)),
                resolved_next_run,
                ver_val,
                (source_run_id or "").strip(),
                max(0.0, float(last_run_at or 0.0)),
                str(last_run_status or "")[:40],
                created_ts,
                updated_ts,
            ),
        )
        return resolved_id, site_val

    def create_source_script(
        self,
        *,
        site: str = "",
        title: str,
        filename: str = "",
        language: str = "python",
        description: str = "",
        code: str = "",
        tags: list[str] | None = None,
        default_use_proxy: bool = True,
        default_proxy_region: str = "any",
        default_use_mail: bool = True,
        default_mail_provider: str = "any",
        default_mail_domain: str = "",
        source_run_id: str = "",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            src_id, site_val = self._insert_source_script_in_conn(
                conn,
                site=site,
                title=title,
                filename=filename,
                language=language,
                description=description,
                code=code,
                tags=tags,
                default_use_proxy=default_use_proxy,
                default_proxy_region=default_proxy_region,
                default_use_mail=default_use_mail,
                default_mail_provider=default_mail_provider,
                default_mail_domain=default_mail_domain,
                source_run_id=source_run_id,
            )
            self._insert_audit_in_conn(conn, "source", "create", {"source_id": src_id, "site": site_val})
        created = self.get_source_script(src_id)
        assert created is not None
        return created

    def get_source_script(self, source_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_scripts WHERE id = ?", (source_id,)).fetchone()
        if not row:
            return None
        return self._row_to_source_script(row, include_code=True)

    def list_source_scripts(self, *, site: str = "", query: str = "", language: str = "") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if (site or "").strip():
            raw_site = site.strip()
            if raw_site in ("通用", "general"):
                clauses.append("(TRIM(site) = '' OR LOWER(site) IN ('通用', 'general'))")
            else:
                norm = normalize_document_site(raw_site) or raw_site
                clauses.append("LOWER(site) = LOWER(?)")
                params.append(norm)
        if (language or "").strip():
            clauses.append("LOWER(language) = LOWER(?)")
            params.append(language.strip())
        if (query or "").strip():
            like = f"%{query.strip()}%"
            clauses.append("(title LIKE ? OR filename LIKE ? OR site LIKE ? OR description LIKE ? OR tags_json LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, site, title, filename, language, description, tags_json,
                       default_use_proxy, default_proxy_region, default_use_mail,
                       default_mail_provider, default_mail_domain,
                       code_lines, code_bytes, params_count, runtime_hints_json,
                       schedule_enabled, schedule_interval_min,
                       last_scheduled_at, next_run_at,
                       version, source_run_id, last_run_at, last_run_status, created_at, updated_at
                FROM source_scripts
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC
                """,
                params,
            ).fetchall()
        return [self._row_to_source_script(r, include_code=False) for r in rows]

    def list_source_sites(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(TRIM(site), ''), '通用') AS site, COUNT(*) AS count
                FROM source_scripts
                GROUP BY COALESCE(NULLIF(TRIM(site), ''), '通用')
                ORDER BY count DESC, site ASC
                """
            ).fetchall()
        return [{"site": str(r["site"]), "count": int(r["count"])} for r in rows]

    def update_source_script(self, source_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_scripts WHERE id = ?", (source_id,)).fetchone()
            if not row:
                return None
            raw_site = (
                str(patch["site"]).strip()
                if patch.get("site") is not None
                else str(row["site"] or "").strip()
            )
            next_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
            next_title = (
                str(patch["title"]).strip()
                if patch.get("title") is not None
                else str(row["title"])
            )
            raw_lang = (
                str(patch["language"]).strip()
                if patch.get("language") is not None
                else str(row["language"] or "python")
            )
            raw_fname = (
                str(patch["filename"]).strip()
                if patch.get("filename") is not None
                else str(row["filename"] or "")
            )
            next_lang = infer_language_from_filename(raw_fname, explicit=raw_lang)
            next_fname = normalize_source_filename(raw_fname, language=next_lang, title=next_title)
            next_desc = (
                str(patch["description"]).strip()
                if patch.get("description") is not None
                else str(row["description"] or "")
            )
            next_code = (
                str(patch["code"])
                if patch.get("code") is not None
                else str(row["code"] or "")
            )
            next_tags = (
                self._normalize_tags(patch.get("tags"))
                if patch.get("tags") is not None
                else self._json_load(row["tags_json"], [])
            )
            errors = validate_source_fields(
                title=next_title,
                filename=next_fname,
                language=next_lang,
                description=next_desc,
                code=next_code,
                tags=next_tags,
            )
            if errors:
                raise ValueError("；".join(errors))
            next_use_proxy = (
                bool(patch["default_use_proxy"])
                if patch.get("default_use_proxy") is not None
                else bool(row["default_use_proxy"])
            )
            next_proxy_region = (
                str(patch["default_proxy_region"] or "any").strip().lower() or "any"
                if patch.get("default_proxy_region") is not None
                else str(row["default_proxy_region"] or "any").strip().lower() or "any"
            )
            next_use_mail = (
                bool(patch["default_use_mail"])
                if patch.get("default_use_mail") is not None
                else bool(row["default_use_mail"])
            )
            next_mail_provider = (
                str(patch["default_mail_provider"] or "any").strip().lower() or "any"
                if patch.get("default_mail_provider") is not None
                else str(row["default_mail_provider"] or "any").strip().lower() or "any"
            )
            next_mail_domain = (
                str(patch["default_mail_domain"] or "").strip().lower()
                if patch.get("default_mail_domain") is not None
                else str(row["default_mail_domain"] or "").strip().lower()
            )
            row_keys = set(row.keys())
            old_sched_enabled = bool(row["schedule_enabled"]) if "schedule_enabled" in row_keys else False
            old_sched_interval = int(row["schedule_interval_min"] or 0) if "schedule_interval_min" in row_keys else 0
            old_sched_params = self._decode_schedule_params(row["schedule_params_json"]) if "schedule_params_json" in row_keys else {}
            old_next_run = float(row["next_run_at"] or 0.0) if "next_run_at" in row_keys else 0.0

            next_sched_enabled = (
                bool(patch["schedule_enabled"])
                if patch.get("schedule_enabled") is not None
                else old_sched_enabled
            )
            next_sched_interval = (
                self._clean_nonneg_int(patch["schedule_interval_min"], cap=43200)
                if patch.get("schedule_interval_min") is not None
                else old_sched_interval
            )
            if next_sched_enabled and next_sched_interval < 5:
                next_sched_interval = 60
            raw_sched_params = patch.get("schedule_params")
            next_sched_params = (
                dict(raw_sched_params)
                if isinstance(raw_sched_params, dict)
                else (old_sched_params if isinstance(old_sched_params, dict) else {})
            )
            sched_params_raw_json = json.dumps(next_sched_params, ensure_ascii=False)
            if len(sched_params_raw_json.encode("utf-8")) > 65536:
                raise ValueError("定时调度参数体积超出上限（最大 64KB）")
            stored_sched_params = self.encrypt_secret(sched_params_raw_json) if next_sched_params else "{}"
            now = time.time()
            if not next_sched_enabled or next_sched_interval <= 0:
                next_run_at = 0.0
            elif not old_sched_enabled or next_sched_interval != old_sched_interval or old_next_run <= 0.0:
                next_run_at = now + next_sched_interval * 60.0
            else:
                next_run_at = old_next_run

            code_changed = next_code != str(row["code"] or "")
            if code_changed:
                self._snapshot_source_revision_in_conn(conn, row, reason=str(patch.get("_revision_reason") or "edit"), now=now)
            next_version = int(row["version"] or 1) + (1 if code_changed else 0)
            next_schema = inspect_source_parameters(next_code, language=next_lang)
            conn.execute(
                """
                UPDATE source_scripts
                SET site = ?, title = ?, filename = ?, language = ?, description = ?, code = ?, tags_json = ?,
                    default_use_proxy = ?, default_proxy_region = ?, default_use_mail = ?,
                    default_mail_provider = ?, default_mail_domain = ?,
                    schedule_enabled = ?, schedule_interval_min = ?, schedule_params_json = ?, next_run_at = ?,
                    code_lines = ?, code_bytes = ?, params_count = ?, runtime_hints_json = ?,
                    version = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    next_site,
                    next_title,
                    next_fname,
                    next_lang,
                    next_desc,
                    next_code,
                    json.dumps(next_tags, ensure_ascii=False),
                    1 if next_use_proxy else 0,
                    next_proxy_region,
                    1 if next_use_mail else 0,
                    next_mail_provider,
                    next_mail_domain,
                    1 if next_sched_enabled else 0,
                    next_sched_interval,
                    stored_sched_params,
                    next_run_at,
                    len(next_code.splitlines()),
                    len(next_code.encode("utf-8")),
                    len(next_schema.get("params") or []),
                    json.dumps(next_schema.get("runtime_hints") or {}, ensure_ascii=False),
                    next_version,
                    now,
                    source_id,
                ),
            )
            self._insert_audit_in_conn(conn, "source", "update", {"source_id": source_id, "version": next_version}, ts=now)
        return self.get_source_script(source_id)

    def _snapshot_source_revision_in_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        reason: str = "edit",
        now: float | None = None,
    ) -> str:
        rev_id = f"srev_{uuid.uuid4().hex[:12]}"
        ts = time.time() if now is None else now
        conn.execute(
            """
            INSERT INTO source_revisions (
                id, source_id, version, title, filename, language, description, code, tags_json, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rev_id,
                str(row["id"]),
                int(row["version"] or 1),
                str(row["title"] or ""),
                str(row["filename"] or "script.py"),
                str(row["language"] or "python"),
                str(row["description"] or ""),
                str(row["code"] or ""),
                str(row["tags_json"] or "[]"),
                (reason or "edit")[:40],
                ts,
            ),
        )
        conn.execute(
            """
            DELETE FROM source_revisions
            WHERE source_id = ? AND id NOT IN (
                SELECT id FROM source_revisions
                WHERE source_id = ?
                ORDER BY version DESC, created_at DESC
                LIMIT 25
            )
            """,
            (str(row["id"]), str(row["id"])),
        )
        return rev_id

    def list_source_revisions(self, source_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 25), 50))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, source_id, version, title, filename, language, description,
                       LENGTH(code) AS code_chars, reason, created_at
                FROM source_revisions
                WHERE source_id = ?
                ORDER BY version DESC, created_at DESC
                LIMIT ?
                """,
                (source_id, capped),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "source_id": str(r["source_id"]),
                "version": int(r["version"] or 1),
                "title": str(r["title"] or ""),
                "filename": str(r["filename"] or ""),
                "language": str(r["language"] or "python"),
                "description": str(r["description"] or ""),
                "code_chars": int(r["code_chars"] or 0),
                "reason": str(r["reason"] or "edit"),
                "created_at": float(r["created_at"] or 0.0),
            }
            for r in rows
        ]

    def get_source_revision(self, source_id: str, rev_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_revisions WHERE source_id = ? AND id = ?",
                (source_id, rev_id),
            ).fetchone()
        if not row:
            return None
        return {
            "id": str(row["id"]),
            "source_id": str(row["source_id"]),
            "version": int(row["version"] or 1),
            "title": str(row["title"] or ""),
            "filename": str(row["filename"] or ""),
            "language": str(row["language"] or "python"),
            "description": str(row["description"] or ""),
            "code": str(row["code"] or ""),
            "tags": self._json_load(row["tags_json"], []),
            "reason": str(row["reason"] or "edit"),
            "created_at": float(row["created_at"] or 0.0),
        }

    def restore_source_revision(self, source_id: str, rev_id: str) -> dict[str, Any] | None:
        rev = self.get_source_revision(source_id, rev_id)
        if not rev:
            return None
        return self.update_source_script(
            source_id,
            {
                "title": rev["title"],
                "filename": rev["filename"],
                "language": rev["language"],
                "description": rev["description"],
                "code": rev["code"],
                "tags": rev["tags"],
                "_revision_reason": f"rollback_v{rev['version']}",
            },
        )

    def claim_due_scheduled_sources(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Atomically advance `next_run_at` for due scheduled scripts and return their full specs."""
        ts = time.time() if now is None else now
        claimed_ids: list[str] = []
        with self._lock, self._connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT id, schedule_interval_min
                FROM source_scripts
                WHERE schedule_enabled = 1
                  AND schedule_interval_min >= 5
                  AND next_run_at > 0
                  AND next_run_at <= ?
                  AND language IN ('python', 'bash')
                ORDER BY next_run_at ASC
                LIMIT 10
                """,
                (ts,),
            ).fetchall()
            for r in rows:
                sid = str(r["id"])
                interval_sec = max(300.0, float(int(r["schedule_interval_min"] or 60) * 60))
                conn.execute(
                    "UPDATE source_scripts SET last_scheduled_at = ?, next_run_at = ? WHERE id = ?",
                    (ts, ts + interval_sec, sid),
                )
                claimed_ids.append(sid)
        out: list[dict[str, Any]] = []
        for sid in claimed_ids:
            item = self.get_source_script(sid)
            if item:
                out.append(item)
        return out

    def delete_source_script(self, source_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM source_scripts WHERE id = ?", (source_id,))
            if cur.rowcount > 0:
                conn.execute("DELETE FROM source_executions WHERE source_id = ?", (source_id,))
                conn.execute("DELETE FROM source_revisions WHERE source_id = ?", (source_id,))
                self._insert_audit_in_conn(conn, "source", "delete", {"source_id": source_id})
                return True
        return False

    def create_source_execution(
        self,
        *,
        exec_id: str,
        source_id: str,
        source_title: str,
        filename: str,
        params: dict[str, Any],
        extra_args: list[str],
        use_proxy: bool,
        proxy_region: str,
        use_mail: bool,
        mail_provider: str,
        mail_domain: str,
        trigger_kind: str = "manual",
    ) -> dict[str, Any]:
        now = time.time()
        clean_trigger = (trigger_kind or "manual").strip().lower()[:32] or "manual"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO source_executions (
                    id, source_id, source_title, filename, status, trigger_kind, params_json, extra_args_json,
                    use_proxy, proxy_region, use_mail, mail_provider, mail_domain, started_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exec_id,
                    source_id,
                    source_title,
                    filename,
                    clean_trigger,
                    json.dumps(params or {}, ensure_ascii=False),
                    json.dumps(extra_args or [], ensure_ascii=False),
                    1 if use_proxy else 0,
                    proxy_region or "any",
                    1 if use_mail else 0,
                    mail_provider or "any",
                    mail_domain or "",
                    now,
                ),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_at = ?, last_run_status = 'running' WHERE id = ?",
                (now, source_id),
            )
            self._insert_audit_in_conn(
                conn,
                "source_exec",
                "start",
                {"exec_id": exec_id, "source_id": source_id, "use_proxy": use_proxy, "use_mail": use_mail},
                ts=now,
            )
        rec = self.get_source_execution(exec_id)
        assert rec is not None
        return rec

    def update_source_execution_proxy(self, exec_id: str, *, exit_ip: str = "", country: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE source_executions SET proxy_exit_ip = ?, proxy_country = ? WHERE id = ?",
                (exit_ip or "", country or "", exec_id),
            )

    def finish_source_execution(
        self,
        exec_id: str,
        *,
        status: str,
        exit_code: int | None,
        log_text: str,
        duration_ms: float,
        error_message: str = "",
        outputs: list[dict[str, Any]] | None = None,
        saved_credentials_count: int = 0,
    ) -> dict[str, Any] | None:
        now = time.time()
        capped_log = (log_text or "")[-524288:]
        safe_outputs = list(outputs or [])[:500]
        outputs_json = json.dumps(safe_outputs, ensure_ascii=False)
        if len(outputs_json) > 524288:
            outputs_json = json.dumps(safe_outputs[:50], ensure_ascii=False)
        cred_cnt = max(0, int(saved_credentials_count or 0))
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT source_id FROM source_executions WHERE id = ?", (exec_id,)).fetchone()
            if not row:
                return None
            source_id = str(row["source_id"])
            conn.execute(
                """
                UPDATE source_executions
                SET status = ?, exit_code = ?, log_text = ?, error_message = ?,
                    outputs_json = ?, saved_credentials_count = ?, ended_at = ?, duration_ms = ?
                WHERE id = ?
                """,
                (
                    status,
                    exit_code,
                    capped_log,
                    (error_message or "")[:1000],
                    outputs_json,
                    cred_cnt,
                    now,
                    float(duration_ms or 0.0),
                    exec_id,
                ),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_at = ?, last_run_status = ? WHERE id = ?",
                (now, status, source_id),
            )
            self._insert_audit_in_conn(
                conn,
                "source_exec",
                "finish",
                {
                    "exec_id": exec_id,
                    "source_id": source_id,
                    "status": status,
                    "exit_code": exit_code,
                    "outputs_count": len(safe_outputs),
                    "saved_credentials_count": cred_cnt,
                },
                ts=now,
            )
        return self.get_source_execution(exec_id)

    def _row_to_source_execution(
        self, row: sqlite3.Row, *, include_log: bool = True, include_outputs: bool = False
    ) -> dict[str, Any]:
        keys = set(row.keys())
        parsed_outputs = self._json_load(row["outputs_json"], []) if "outputs_json" in keys else []
        if not isinstance(parsed_outputs, list):
            parsed_outputs = []
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "source_id": str(row["source_id"]),
            "source_title": str(row["source_title"] or ""),
            "filename": str(row["filename"] or ""),
            "status": str(row["status"] or "running"),
            "trigger_kind": str(row["trigger_kind"] or "manual") if "trigger_kind" in keys else "manual",
            "params": self._json_load(row["params_json"], {}),
            "extra_args": self._json_load(row["extra_args_json"], []),
            "use_proxy": bool(row["use_proxy"]),
            "proxy_region": str(row["proxy_region"] or "any"),
            "proxy_exit_ip": str(row["proxy_exit_ip"] or ""),
            "proxy_country": str(row["proxy_country"] or ""),
            "use_mail": bool(row["use_mail"]),
            "mail_provider": str(row["mail_provider"] or "any"),
            "mail_domain": str(row["mail_domain"] or ""),
            "outputs_count": len(parsed_outputs),
            "saved_credentials_count": int(row["saved_credentials_count"] or 0) if "saved_credentials_count" in keys else 0,
            "exit_code": row["exit_code"],
            "error_message": str(row["error_message"] or ""),
            "started_at": float(row["started_at"] or 0.0),
            "ended_at": float(row["ended_at"] or 0.0),
            "duration_ms": float(row["duration_ms"] or 0.0),
        }
        if include_outputs:
            item["outputs"] = parsed_outputs
        if include_log:
            item["log_text"] = str(row["log_text"] or "")
        return item

    def get_source_execution(self, exec_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM source_executions WHERE id = ?", (exec_id,)).fetchone()
        if not row:
            return None
        return self._row_to_source_execution(row, include_log=True, include_outputs=True)

    def list_source_executions(self, source_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 20), 100))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM source_executions
                WHERE source_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (source_id, capped),
            ).fetchall()
        return [self._row_to_source_execution(r, include_log=False) for r in rows]

    def mark_stale_source_executions_stopped(self) -> int:
        now = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            stale_rows = conn.execute(
                "SELECT id FROM source_executions WHERE status = 'running'"
            ).fetchall()
            stale_ids = [str(r["id"]) for r in stale_rows if r["id"]]
            cur = conn.execute(
                """
                UPDATE source_executions
                SET status = 'stopped', error_message = '服务重启，执行已中断', ended_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            conn.execute(
                "UPDATE source_scripts SET last_run_status = 'stopped' WHERE last_run_status = 'running'"
            )
            if stale_ids:
                placeholders = ",".join("?" for _ in stale_ids)
                conn.execute(
                    f"""
                    UPDATE mail_site_usages
                    SET status = 'unknown',
                        note = CASE WHEN COALESCE(note, '') = '' THEN '服务重启，源码执行已中断，请人工核实。' ELSE note END,
                        updated_at = ?
                    WHERE status = 'reserved' AND run_id IN ({placeholders})
                    """,
                    [now, *stale_ids],
                )
            return int(cur.rowcount or 0)

    @staticmethod
    def _escape_like(text: str) -> str:
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def global_search(self, query: str, *, limit: int = 6) -> dict[str, Any]:
        """Cross-entity search across runs, documents, source scripts, and vault metadata.

        Strictly never queries, matches, or returns `secret_enc` or plaintext secrets.
        """
        kw = (query or "").strip()[:120]
        capped = max(1, min(int(limit or 6), 20))
        if not kw:
            return {"query": "", "runs": [], "documents": [], "sources": [], "vault": []}

        like_pat = f"%{self._escape_like(kw)}%"
        with self._lock, self._connect() as conn:
            run_rows = conn.execute(
                """
                SELECT id, title, status, folder_id, is_pinned, updated_at
                FROM agent_runs
                WHERE is_archived = 0
                  AND (title LIKE ? ESCAPE '\\' OR id LIKE ? ESCAPE '\\')
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, capped),
            ).fetchall()

            doc_rows = conn.execute(
                """
                SELECT id, site, title, summary, version, updated_at
                FROM research_documents
                WHERE title LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR summary LIKE ? ESCAPE '\\'
                   OR EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value LIKE ? ESCAPE '\\')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

            src_rows = conn.execute(
                """
                SELECT id, site, title, filename, language, version, updated_at
                FROM source_scripts
                WHERE title LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR filename LIKE ? ESCAPE '\\'
                   OR description LIKE ? ESCAPE '\\'
                   OR EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value LIKE ? ESCAPE '\\')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

            # Deliberately omit `secret_enc` from SELECT and WHERE so secrets are never touched.
            vault_rows = conn.execute(
                """
                SELECT id, site, kind, label, account, meta_json, status, updated_at
                FROM vault_entries
                WHERE label LIKE ? ESCAPE '\\'
                   OR site LIKE ? ESCAPE '\\'
                   OR account LIKE ? ESCAPE '\\'
                   OR note LIKE ? ESCAPE '\\'
                   OR json_extract(meta_json, '$.brand') LIKE ? ESCAPE '\\'
                   OR json_extract(meta_json, '$.last4') LIKE ? ESCAPE '\\'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, like_pat, like_pat, capped),
            ).fetchall()

        vault_items: list[dict[str, Any]] = []
        for r in vault_rows:
            kind = str(r["kind"] or "account")
            entry: dict[str, Any] = {
                "id": str(r["id"]),
                "site": str(r["site"] or ""),
                "kind": kind,
                "label": str(r["label"] or ""),
                "account": str(r["account"] or ""),
                "status": str(r["status"] or "active"),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            if kind == "bank_card":
                meta = self._json_load(r["meta_json"], {})
                if isinstance(meta, dict):
                    entry["card_info"] = {
                        "masked_number": str(meta.get("masked_number") or "•••• ••••"),
                        "last4": str(meta.get("last4") or ""),
                        "expiry": str(meta.get("expiry") or ""),
                        "brand": str(meta.get("brand") or ""),
                        "has_cvv": bool(meta.get("has_cvv")),
                    }
            vault_items.append(entry)

        return {
            "query": kw,
            "runs": [
                {
                    "id": str(r["id"]),
                    "title": str(r["title"] or ""),
                    "status": str(r["status"] or "idle"),
                    "folder_id": str(r["folder_id"] or ""),
                    "is_pinned": bool(r["is_pinned"]),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in run_rows
            ],
            "documents": [
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": str(r["title"] or ""),
                    "summary": str(r["summary"] or "")[:160],
                    "version": int(r["version"] or 1),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in doc_rows
            ],
            "sources": [
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": str(r["title"] or ""),
                    "filename": str(r["filename"] or ""),
                    "language": str(r["language"] or "python"),
                    "version": int(r["version"] or 1),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
                for r in src_rows
            ],
            "vault": vault_items,
        }

    _GENERIC_SOURCE_FILENAMES = frozenset({
        "script.py",
        "main.py",
        "index.js",
        "script.sh",
        "script.js",
        "script.ts",
        "script.txt",
    })

    def get_proposal_baseline(self, proposal_id: str) -> dict[str, Any] | None:
        """Return the closest existing archived document/source version for read-only diff review.

        Always returns None for credential proposals so secrets are never compared or exposed.
        Raises KeyError when the proposal itself does not exist.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, title, site, payload_json, status, target_id, reviewed_at
                FROM approval_proposals
                WHERE id = ?
                """,
                (proposal_id,),
            ).fetchone()
            if not row:
                raise KeyError(proposal_id)

            kind = str(row["kind"] or "")
            if kind not in ("document", "source_code"):
                return None

            payload = self._json_load(row["payload_json"], {})
            if not isinstance(payload, dict):
                payload = {}
            is_approved = str(row["status"] or "") == "approved"
            exclude_id = str(row["target_id"] or "").strip() if is_approved else ""
            reviewed_cutoff = (
                float(row["reviewed_at"])
                if is_approved and row["reviewed_at"] is not None
                else None
            )
            cutoff_sql = " AND created_at <= ?" if reviewed_cutoff is not None else ""
            cutoff_params: tuple[Any, ...] = (reviewed_cutoff,) if reviewed_cutoff is not None else ()

            raw_site = str(payload.get("site") or row["site"] or "").strip()
            site = normalize_document_site(raw_site) or raw_site

            if kind == "document":
                title = str(payload.get("title") or row["title"] or "").strip()
                doc = None
                match_kind = "exact"
                if title and site:
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE LOWER(site) = LOWER(?) AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (site, title, exclude_id, *cutoff_params),
                    ).fetchone()
                elif title:
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE site = '' AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (title, exclude_id, *cutoff_params),
                    ).fetchone()
                if not doc and site:
                    match_kind = "same_site"
                    doc = conn.execute(
                        f"""
                        SELECT id, site, title, summary, body_md, tags_json, version, updated_at
                        FROM research_documents
                        WHERE LOWER(site) = LOWER(?) AND id != ?{cutoff_sql}
                        ORDER BY updated_at DESC, version DESC
                        LIMIT 1
                        """,
                        (site, exclude_id, *cutoff_params),
                    ).fetchone()
                if not doc:
                    return None
                return {
                    "kind": "document",
                    "match_kind": match_kind,
                    "id": str(doc["id"]),
                    "site": str(doc["site"] or ""),
                    "title": str(doc["title"] or ""),
                    "summary": str(doc["summary"] or ""),
                    "body_md": str(doc["body_md"] or ""),
                    "tags": self._json_load(doc["tags_json"], []),
                    "version": int(doc["version"] or 1),
                    "updated_at": float(doc["updated_at"] or 0.0),
                }

            # kind == "source_code"
            target_source_id = str(payload.get("source_id") or "").strip()
            if target_source_id:
                if is_approved:
                    rev = conn.execute(
                        f"""
                        SELECT source_id, version, title, filename, language, description, code, tags_json, created_at
                        FROM source_revisions
                        WHERE source_id = ?{cutoff_sql}
                        ORDER BY created_at DESC, version DESC
                        LIMIT 1
                        """,
                        (target_source_id, *cutoff_params),
                    ).fetchone()
                    if rev:
                        return {
                            "kind": "source_code",
                            "match_kind": "exact",
                            "id": str(rev["source_id"]),
                            "site": site,
                            "title": str(rev["title"] or ""),
                            "filename": str(rev["filename"] or ""),
                            "language": str(rev["language"] or "python"),
                            "description": str(rev["description"] or ""),
                            "code": str(rev["code"] or ""),
                            "tags": self._json_load(rev["tags_json"], []),
                            "version": int(rev["version"] or 1),
                            "updated_at": float(rev["created_at"] or 0.0),
                        }
                else:
                    direct_src = conn.execute(
                        """
                        SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                        FROM source_scripts
                        WHERE id = ?
                        LIMIT 1
                        """,
                        (target_source_id,),
                    ).fetchone()
                    if direct_src:
                        return {
                            "kind": "source_code",
                            "match_kind": "exact",
                            "id": str(direct_src["id"]),
                            "site": str(direct_src["site"] or ""),
                            "title": str(direct_src["title"] or ""),
                            "filename": str(direct_src["filename"] or ""),
                            "language": str(direct_src["language"] or "python"),
                            "description": str(direct_src["description"] or ""),
                            "code": str(direct_src["code"] or ""),
                            "tags": self._json_load(direct_src["tags_json"], []),
                            "version": int(direct_src["version"] or 1),
                            "updated_at": float(direct_src["updated_at"] or 0.0),
                        }

            title = str(payload.get("title") or row["title"] or "").strip()
            filename = str(payload.get("filename") or "").strip()
            is_generic_filename = filename.lower() in self._GENERIC_SOURCE_FILENAMES
            src = None
            match_kind = "exact"
            if site and filename and not is_generic_filename:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND LOWER(filename) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, filename, exclude_id, *cutoff_params),
                ).fetchone()
            elif filename and not site and not is_generic_filename:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE site = '' AND LOWER(filename) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (filename, exclude_id, *cutoff_params),
                ).fetchone()
            if not src and title and site:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, title, exclude_id, *cutoff_params),
                ).fetchone()
            elif not src and title and not site:
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE site = '' AND LOWER(title) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (title, exclude_id, *cutoff_params),
                ).fetchone()
            if not src and site:
                match_kind = "same_site"
                src = conn.execute(
                    f"""
                    SELECT id, site, title, filename, language, description, code, tags_json, version, updated_at
                    FROM source_scripts
                    WHERE LOWER(site) = LOWER(?) AND id != ?{cutoff_sql}
                    ORDER BY updated_at DESC, version DESC
                    LIMIT 1
                    """,
                    (site, exclude_id, *cutoff_params),
                ).fetchone()
            if not src:
                return None
            return {
                "kind": "source_code",
                "match_kind": match_kind,
                "id": str(src["id"]),
                "site": str(src["site"] or ""),
                "title": str(src["title"] or ""),
                "filename": str(src["filename"] or ""),
                "language": str(src["language"] or "python"),
                "description": str(src["description"] or ""),
                "code": str(src["code"] or ""),
                "tags": self._json_load(src["tags_json"], []),
                "version": int(src["version"] or 1),
                "updated_at": float(src["updated_at"] or 0.0),
            }

    # --- Per-run live budget update ---
    def update_agent_run_budget(
        self,
        run_id: str,
        *,
        max_steps: int = 0,
        max_tokens: int = 0,
        max_cost_usd: float = 0.0,
    ) -> dict[str, Any] | None:
        normalized = normalize_budget_limits(
            max_steps=max_steps,
            max_tokens=max_tokens,
            max_cost_usd=max_cost_usd,
        )
        limits_dict = {
            "max_steps": normalized.max_steps,
            "max_tokens": normalized.max_tokens,
            "max_cost_usd": normalized.max_cost_usd,
        }
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT usage_json FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            usage = self._json_load(row["usage_json"], {})
            if not isinstance(usage, dict):
                usage = {}
            usage["budget_limits"] = limits_dict
            usage["budget_limits_custom"] = True
            conn.execute(
                "UPDATE agent_runs SET usage_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(usage, ensure_ascii=False), time.time(), run_id),
            )
        return usage

    # --- Persistent Browser Profiles (encrypted storage_state at rest) ---
    def upsert_browser_profile(
        self,
        *,
        profile_id: str = "",
        name: str,
        site: str = "",
        proxy_region: str = "any",
        locale: str = "en-US",
        timezone: str = "America/New_York",
        notes: str = "",
        storage_state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:120]
        if not clean_name:
            raise ValueError("环境档案名称不能为空")
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
        clean_region = (proxy_region or "any").strip().lower()[:32] or "any"
        clean_locale = (locale or "en-US").strip()[:32] or "en-US"
        clean_tz = (timezone or "America/New_York").strip()[:64] or "America/New_York"
        clean_notes = (notes or "").strip()[:1000]
        pid = (profile_id or "").strip() or f"bprof_{uuid.uuid4().hex[:12]}"
        now = time.time()

        with self._lock, self._connect(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
            if storage_state is not None:
                if not isinstance(storage_state, dict):
                    raise ValueError("storage_state 必须为 JSON 对象")
                raw_cookies = storage_state.get("cookies")
                raw_origins = storage_state.get("origins")
                cookies = [c for c in raw_cookies if isinstance(c, dict)] if isinstance(raw_cookies, list) else []
                origins = [o for o in raw_origins if isinstance(o, dict)] if isinstance(raw_origins, list) else []
                normalized_state = {"cookies": cookies[:2000], "origins": origins[:200]}
                serialized = json.dumps(normalized_state, ensure_ascii=False)
                if len(serialized.encode("utf-8")) > 2 * 1024 * 1024:
                    raise ValueError("浏览器环境档案存储态超出 2MB 上限")
                state_enc = self.encrypt_secret(serialized)
                cookie_count = len(cookies)
                origin_count = len(origins)
            elif existing is not None:
                state_enc = str(existing["storage_state_enc"] or "")
                cookie_count = int(existing["cookie_count"] or 0)
                origin_count = int(existing["origin_count"] or 0)
            else:
                state_enc = self.encrypt_secret(json.dumps({"cookies": [], "origins": []}))
                cookie_count = 0
                origin_count = 0

            created_at = float(existing["created_at"]) if existing is not None else now
            conn.execute(
                """
                INSERT INTO browser_profiles (
                    id, name, site, proxy_region, locale, timezone, notes,
                    cookie_count, origin_count, storage_state_enc, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    site=excluded.site,
                    proxy_region=excluded.proxy_region,
                    locale=excluded.locale,
                    timezone=excluded.timezone,
                    notes=excluded.notes,
                    cookie_count=excluded.cookie_count,
                    origin_count=excluded.origin_count,
                    storage_state_enc=excluded.storage_state_enc,
                    updated_at=excluded.updated_at
                """,
                (
                    pid,
                    clean_name,
                    clean_site,
                    clean_region,
                    clean_locale,
                    clean_tz,
                    clean_notes,
                    cookie_count,
                    origin_count,
                    state_enc,
                    created_at,
                    now,
                ),
            )
            self._insert_audit_in_conn(
                conn,
                "browser_profile",
                "upsert",
                {"profile_id": pid, "name": clean_name, "site": clean_site, "cookie_count": cookie_count},
                ts=now,
            )
        prof = self.get_browser_profile(pid, include_state=False)
        assert prof is not None
        return prof

    def list_browser_profiles(self, *, site: str = "") -> list[dict[str, Any]]:
        clean_site = (normalize_document_site(site) or site.strip().lower()) if (site or "").strip() else ""
        with self._lock, self._connect() as conn:
            if clean_site:
                rows = conn.execute(
                    "SELECT * FROM browser_profiles WHERE LOWER(site) = LOWER(?) ORDER BY updated_at DESC",
                    (clean_site,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM browser_profiles ORDER BY updated_at DESC"
                ).fetchall()
        return [self._row_to_browser_profile(r, include_state=False) for r in rows]

    def get_browser_profile(self, profile_id: str, *, include_state: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
        if not row:
            return None
        return self._row_to_browser_profile(row, include_state=include_state)

    def _row_to_browser_profile(self, row: sqlite3.Row, *, include_state: bool = False) -> dict[str, Any]:
        enc = str(row["storage_state_enc"] or "")
        plain, _, unreadable = self._inspect_encrypted_field(enc)
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "name": str(row["name"] or ""),
            "site": str(row["site"] or ""),
            "proxy_region": str(row["proxy_region"] or "any"),
            "locale": str(row["locale"] or "en-US"),
            "timezone": str(row["timezone"] or "America/New_York"),
            "notes": str(row["notes"] or ""),
            "cookie_count": int(row["cookie_count"] or 0),
            "origin_count": int(row["origin_count"] or 0),
            "state_unreadable": bool(unreadable),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if include_state:
            if unreadable:
                raise ValueError("浏览器环境档案密钥材料已变更或损坏，无法解密存储态")
            parsed = self._json_load(plain, {"cookies": [], "origins": []}) if plain else {"cookies": [], "origins": []}
            item["storage_state"] = parsed if isinstance(parsed, dict) else {"cookies": [], "origins": []}
        return item

    def delete_browser_profile(self, profile_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM browser_profiles WHERE id = ?", (profile_id,))
            if cur.rowcount > 0:
                self._insert_audit_in_conn(conn, "browser_profile", "delete", {"profile_id": profile_id})
                return True
        return False

    # --- Site-level Resource Risk Profiling & Site Memory ---
    def record_site_resource_outcome(
        self,
        kind: str,
        resource_key: str,
        site: str,
        *,
        ok: bool,
        reason: str = "",
    ) -> None:
        clean_kind = (kind or "").strip().lower()[:32]
        clean_key = (resource_key or "").strip()[:160]
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()[:120]) if raw_site else ""
        if clean_kind not in ("proxy", "mail_domain") or not clean_key or not clean_site:
            return
        if clean_site in ("通用", "general", "manual", "default"):
            return
        now = time.time()
        clean_reason = (reason or "").strip()[:240]
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT ok_count, fail_count, consecutive_fails FROM site_resource_stats WHERE kind = ? AND resource_key = ? AND site = ?",
                (clean_kind, clean_key, clean_site),
            ).fetchone()
            ok_cnt = int(row["ok_count"] or 0) if row else 0
            fail_cnt = int(row["fail_count"] or 0) if row else 0
            consec = int(row["consecutive_fails"] or 0) if row else 0
            if ok:
                ok_cnt += 1
                consec = 0
                cooldown_until = 0.0
                status = "ok"
            else:
                fail_cnt += 1
                consec += 1
                status = "blocked"
                if consec >= 3:
                    cooldown_until = now + min(3600.0, 300.0 * (2 ** min(consec - 3, 4)))
                else:
                    cooldown_until = 0.0
            conn.execute(
                """
                INSERT INTO site_resource_stats (
                    kind, resource_key, site, ok_count, fail_count, consecutive_fails,
                    cooldown_until, last_status, last_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, resource_key, site) DO UPDATE SET
                    ok_count=excluded.ok_count,
                    fail_count=excluded.fail_count,
                    consecutive_fails=excluded.consecutive_fails,
                    cooldown_until=excluded.cooldown_until,
                    last_status=excluded.last_status,
                    last_reason=excluded.last_reason,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_kind,
                    clean_key,
                    clean_site,
                    ok_cnt,
                    fail_cnt,
                    consec,
                    cooldown_until,
                    status,
                    clean_reason,
                    now,
                ),
            )

    def get_site_resource_penalties(self, kind: str, site: str) -> dict[str, dict[str, Any]]:
        clean_kind = (kind or "").strip().lower()
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()) if raw_site else ""
        if not clean_kind or not clean_site:
            return {}
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM site_resource_stats WHERE kind = ? AND LOWER(site) = LOWER(?)",
                (clean_kind, clean_site),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            cd = float(r["cooldown_until"] or 0.0)
            out[str(r["resource_key"])] = {
                "ok_count": int(r["ok_count"] or 0),
                "fail_count": int(r["fail_count"] or 0),
                "consecutive_fails": int(r["consecutive_fails"] or 0),
                "cooling": cd > now,
                "cooldown_until": cd,
                "last_status": str(r["last_status"] or ""),
            }
        return out

    def list_site_resource_stats(self, *, site: str = "", kind: str = "", limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if (kind or "").strip():
            clauses.append("kind = ?")
            params.append(kind.strip().lower())
        if (site or "").strip():
            norm_site = normalize_document_site(site) or site.strip().lower()
            clauses.append("LOWER(site) = LOWER(?)")
            params.append(norm_site)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        capped = max(1, min(int(limit or 100), 300))
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM site_resource_stats {where_sql} ORDER BY updated_at DESC LIMIT ?",
                (*params, capped),
            ).fetchall()
        return [
            {
                "kind": str(r["kind"]),
                "resource_key": str(r["resource_key"]),
                "site": str(r["site"]),
                "ok_count": int(r["ok_count"] or 0),
                "fail_count": int(r["fail_count"] or 0),
                "consecutive_fails": int(r["consecutive_fails"] or 0),
                "cooling": float(r["cooldown_until"] or 0.0) > now,
                "cooldown_until": float(r["cooldown_until"] or 0.0),
                "last_status": str(r["last_status"] or ""),
                "last_reason": str(r["last_reason"] or ""),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            for r in rows
        ]

    def find_site_memory_documents(
        self,
        prompt_text: str,
        *,
        explicit_sites: list[str] | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Match archived site research documents mentioned in `prompt_text` or `explicit_sites`."""
        text_low = (prompt_text or "").lower()
        explicit_norm: set[str] = set()
        for raw_s in explicit_sites or []:
            ns = normalize_document_site(str(raw_s or ""))
            if ns and ns not in ("通用", "general"):
                explicit_norm.add(ns.lower())
        # Extract domain-like tokens from prompt text
        for m in re.finditer(r"(?:https?://)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)", text_low):
            dom = normalize_document_site(m.group(1))
            if dom and dom not in ("通用", "general"):
                explicit_norm.add(dom.lower())

        with self._lock, self._connect() as conn:
            distinct_sites = [
                str(r["site"] or "").strip()
                for r in conn.execute(
                    "SELECT DISTINCT site FROM research_documents WHERE TRIM(site) != '' AND LOWER(TRIM(site)) NOT IN ('通用', 'general')"
                ).fetchall()
            ]
            matched_sites: set[str] = set()
            for ds in distinct_sites:
                ds_low = ds.lower()
                if ds_low in explicit_norm:
                    matched_sites.add(ds_low)
                    continue
                for cand in explicit_norm:
                    if cand == ds_low or cand.endswith(f".{ds_low}") or ds_low.endswith(f".{cand}"):
                        matched_sites.add(ds_low)
                        break
                else:
                    if len(ds_low) >= 4 and ds_low in text_low:
                        matched_sites.add(ds_low)

            if not matched_sites:
                return []
            placeholders = ",".join("?" for _ in matched_sites)
            capped = max(1, min(int(limit or 3), 6))
            rows = conn.execute(
                f"""
                SELECT id, site, title, summary, body_md, confidence, updated_at
                FROM research_documents
                WHERE LOWER(TRIM(site)) IN ({placeholders})
                ORDER BY
                    CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    updated_at DESC
                LIMIT ?
                """,
                (*tuple(matched_sites), capped),
            ).fetchall()

        secret_pairs = [*self.get_vault_secret_pairs(), *self.get_provider_secret_pairs()]
        inline_secret_re = re.compile(
            r"(?:\bsk-[A-Za-z0-9_\-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bBearer\s+[A-Za-z0-9._\-]{20,}\b)"
        )
        results: list[dict[str, Any]] = []
        for r in rows:
            body_excerpt = str(r["body_md"] or "").strip()[:600]
            clean_title = inline_secret_re.sub(
                "[REDACTED]",
                str(redact_secret_values(str(r["title"] or ""), secret_pairs, apply_patterns=True)),
            )
            clean_summary = inline_secret_re.sub(
                "[REDACTED]",
                str(redact_secret_values(str(r["summary"] or ""), secret_pairs, apply_patterns=True)),
            )[:300]
            clean_excerpt = inline_secret_re.sub(
                "[REDACTED]",
                str(redact_secret_values(body_excerpt, secret_pairs, apply_patterns=True)),
            )
            results.append(
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": clean_title,
                    "summary": clean_summary,
                    "excerpt": clean_excerpt,
                    "confidence": str(r["confidence"] or "medium"),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
            )
        return results

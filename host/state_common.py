"""Shared constants and redaction/validation helpers for the host state store."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .bank_card import extract_bank_card_redact_variants
from .log_utils import _redact as redact_log_patterns
from .totp import parse_totp_input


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
PROXY_CHAIN_MODES = ("auto", "always", "off")
_PROXY_CHAIN_BLOCKED_HOSTS = frozenset(
    {
        "sandbox",
        "proxy-gateway",
        "jinghong-sandbox",
        "jinghong-gateway",
        "jinghong-web",
        "autoworkbench-sandbox",
        "autoworkbench-gateway",
        "metadata.google.internal",
    }
)


def normalize_proxy_chain_mode(raw: Any) -> str:
    mode = str(raw or "auto").strip().lower()
    if mode not in PROXY_CHAIN_MODES:
        raise ValueError(f"无效的链式代理模式：{raw}（仅支持 auto / always / off）")
    return mode


def normalize_proxy_chain_url(raw: Any) -> str:
    """Validate an optional Hop-1 local relay URL (empty string uses auto-detected host port)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    if len(text) > 512 or any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise ValueError("前置代理地址包含非法空白或控制字符")
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise ValueError("前置代理地址格式无效") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in SUPPORTED_PROXY_PROTOCOLS:
        raise ValueError("前置代理协议仅支持 http / https / socks5 / socks5h / socks4 / socks4a")
    host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        raise ValueError("前置代理缺少主机名")
    if host in _PROXY_CHAIN_BLOCKED_HOSTS:
        raise ValueError(f"禁止将容器内部服务 {host} 设为前置代理")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("前置代理端口无效") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("前置代理必须指定有效端口（1-65535）")
    return text


def to_container_proxy_url(raw: str) -> str:
    """Rewrite localhost/127.0.0.1/::1 hostnames to host.docker.internal for container dialing."""
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1", "localhost.localdomain"):
        return text
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        userinfo = f"{userinfo}@"
    netloc = f"{userinfo}host.docker.internal"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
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


def json_load(raw: Any, fallback: Any) -> Any:
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError):
        return fallback
    return value if isinstance(value, type(fallback)) else fallback

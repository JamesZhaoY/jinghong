"""Live browser network inspector service, strict redaction, snippet export, and reverse-prompt builder."""

from __future__ import annotations

import json
import pprint
import re
import shlex
import urllib.parse
from typing import Any, Callable

from .orchestrator_models import (
    make_browser_session_key,
    normalize_browser_id,
    parse_browser_session_key,
)
from .state_common import build_secret_redactor

REDACTED_PLACEHOLDER = "<REDACTED>"

SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "apikey",
        "x-auth-token",
        "x-access-token",
        "x-refresh-token",
        "x-session-token",
        "x-csrf-token",
        "x-xsrf-token",
        "csrf-token",
        "xsrf-token",
        "x-token",
        "x-request-token",
        "x-secret",
        "x-secret-key",
        "x-client-secret",
        "x-amz-security-token",
        "x-goog-api-key",
        "x-supabase-auth",
        "access-token",
        "refresh-token",
        "session-token",
        "auth-token",
    }
)

_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)(?:^|[-_])(?:auth|authorization|cookie|token|secret|api[-_]?key|apikey|"
    r"passwd|password|credential|private[-_]?key|session[-_]?id)(?:$|[-_])"
)

_VOLATILE_SNIPPET_HEADERS: frozenset[str] = frozenset(
    {
        "content-length",
        "host",
        "connection",
        "accept-encoding",
        "transfer-encoding",
        "keep-alive",
        "proxy-connection",
        "te",
        "upgrade",
        "http2-settings",
    }
)

_SENSITIVE_QUERY_EXACT: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "auth_token",
        "api_key",
        "apikey",
        "x-api-key",
        "x_api_key",
        "key",
        "secret",
        "client_secret",
        "app_secret",
        "api_secret",
        "password",
        "passwd",
        "pwd",
        "session",
        "session_id",
        "sessionid",
        "sid",
        "jwt",
        "bearer",
        "cookie",
        "csrf",
        "csrf_token",
        "xsrf",
        "xsrf_token",
        "private_key",
        "credential",
        "oauth_token",
        "access_key",
        "secret_key",
        "x-amz-security-token",
        "x-amz-signature",
        "otp",
        "verification_code",
    }
)

_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)(?:^|[-_])(?:token|secret|password|passwd|apikey|api[-_]?key|auth|cookie|"
    r"jwt|bearer|csrf|xsrf|session[-_]?id|access[-_]?key|private[-_]?key|credential)(?:$|[-_])"
)

_SENSITIVE_BODY_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "api_secret",
        "app_secret",
        "secret_key",
        "private_key",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "session_token",
        "csrf_token",
        "xsrf_token",
        "authorization",
        "cookie",
        "cookies",
        "set_cookie",
        "set-cookie",
        "session_id",
        "cvv",
        "cvc",
        "card_number",
        "security_code",
        "pan",
    }
)

_SENSITIVE_BODY_KEY_RE = re.compile(
    r"(?i)(?:^|[-_])(?:password|passwd|secret|token|api[-_]?key|apikey|private[-_]?key|"
    r"authorization|cookie|session[-_]?id|card[-_]?number|cvv|cvc)(?:$|[-_])"
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_KEY_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9._-]{12,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"ASIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|"
    r"xox[baprs]-[0-9A-Za-z-]{16,}|"
    r"glpat-[A-Za-z0-9_-]{16,}|"
    r"ya29\.[0-9A-Za-z_-]{20,}|"
    r"EAAG[0-9A-Za-z]{20,}|"
    r"hf_[A-Za-z0-9]{24,}"
    r")\b"
)
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)(?!<REDACTED>|\[redacted\]|\{\{vault:)[A-Za-z0-9._~+/=-]{8,}")
_OTPAUTH_RE = re.compile(r"(?i)otpauth://[^\s\"'<>]+")
_USERINFO_RE = re.compile(r"((?:https?|wss?|ftp|socks5h?)://[^/\s:@]+:)([^@\s/'\"]+)(@)")
_FORM_SECRET_RE = re.compile(
    r"(?i)((?:^|[&;\s])(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"auth[_-]?token|token|password|passwd|pwd|client[_-]?secret|secret|session[_-]?id|"
    r"csrf[_-]?token|xsrf[_-]?token)=)(?!<REDACTED>|\[redacted\]|\{\{vault:)([^&\s\"'<>]+)"
)

_INACTIVE_BROWSER_HINTS: tuple[str, ...] = (
    "当前没有运行的浏览器",
    "没有运行的浏览器",
    "浏览器抓包实例",
    "no active browser",
    "no running browser",
    "browser not running",
    "browser session not found",
    "session not found",
    "not started",
    "未启动",
    "未运行",
    "connection refused",
    "connecterror",
    "connecttimeout",
    "unreachable",
    "gateway/sandbox error (502)",
    "gateway/sandbox error (503)",
    "gateway/sandbox error (504)",
)

_RESOURCE_TYPE_ALIASES: dict[str, str] = {
    "xhr": "xhr",
    "xmlhttprequest": "xhr",
    "fetch": "fetch",
    "api": "fetch",
    "doc": "document",
    "document": "document",
    "html": "document",
    "js": "script",
    "script": "script",
    "javascript": "script",
    "css": "stylesheet",
    "style": "stylesheet",
    "stylesheet": "stylesheet",
    "img": "image",
    "image": "image",
    "font": "font",
    "media": "media",
    "audio": "media",
    "video": "media",
    "ws": "websocket",
    "websocket": "websocket",
    "wasm": "wasm",
    "other": "other",
}


def resolve_network_session_id(
    session_id: str = "",
    run_id: str = "",
    browser_id: str = "",
) -> tuple[str, str, str]:
    """Resolve `(session_id, eff_run_id, eff_browser_id)` consistently with host browser routes."""
    rid = (run_id or "").strip()
    bid = (browser_id or "").strip()
    sid = (session_id or "").strip()
    if not sid and rid:
        sid = make_browser_session_key(rid, bid or "default")
    if not sid:
        sid = "default"
    parsed_rid, parsed_bid = parse_browser_session_key(sid)
    eff_rid = rid or (parsed_rid if parsed_rid and parsed_rid != "default" else "")
    eff_bid = normalize_browser_id(bid) if bid else parsed_bid
    return sid, eff_rid, eff_bid


def is_sensitive_header(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return low in SENSITIVE_HEADER_NAMES or bool(_SENSITIVE_HEADER_RE.search(low))


def _is_sensitive_query_param(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return low in _SENSITIVE_QUERY_EXACT or bool(_SENSITIVE_QUERY_RE.search(low))


def _is_sensitive_body_key(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return False
    return low in _SENSITIVE_BODY_KEYS or bool(_SENSITIVE_BODY_KEY_RE.search(low))


def _collect_secret_pairs(
    store: Any | None,
    watchdog: Any | None,
    extra_secret_pairs: list[tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(label: Any, val: Any) -> None:
        s = str(val or "")
        if len(s) < 4:
            return
        item = (str(label or "secret"), s)
        if item not in seen:
            seen.add(item)
            pairs.append(item)

    if store is not None:
        for method_name in ("get_vault_secret_pairs", "get_provider_secret_pairs"):
            fn = getattr(store, method_name, None)
            if callable(fn):
                try:
                    for eid, sec in fn() or ():
                        _add(eid, sec)
                except Exception:
                    pass

    if watchdog is not None:
        collect_fn = getattr(watchdog, "collect_known_secrets", None)
        if callable(collect_fn):
            try:
                for lbl, sec in collect_fn() or ():
                    _add(lbl, sec)
            except Exception:
                pass

    if extra_secret_pairs:
        for lbl, sec in extra_secret_pairs:
            _add(lbl, sec)

    return pairs


def _build_text_scrubber(
    secret_pairs: list[tuple[str, str]] | None = None,
) -> Callable[[str], str]:
    vault_redactor = build_secret_redactor(secret_pairs or [], apply_patterns=False)

    def _scrub(text: str) -> str:
        if not text:
            return ""
        out = str(vault_redactor(text))
        out = _PEM_PRIVATE_KEY_RE.sub(REDACTED_PLACEHOLDER, out)
        out = _OTPAUTH_RE.sub("otpauth://<REDACTED>", out)
        out = _USERINFO_RE.sub(rf"\1{REDACTED_PLACEHOLDER}\3", out)
        out = _BEARER_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", out)
        out = _JWT_RE.sub(REDACTED_PLACEHOLDER, out)
        out = _API_KEY_TOKEN_RE.sub(REDACTED_PLACEHOLDER, out)
        out = _FORM_SECRET_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", out)
        return out

    return _scrub


def redact_url(raw_url: str, *, scrub_text: Callable[[str], str] | None = None) -> str:
    """Strictly redact embedded URL credentials, sensitive query parameters, and known secrets."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    scrubber = scrub_text or _build_text_scrubber()
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return scrubber(text)

    netloc = parsed.netloc
    if "@" in netloc and (parsed.username is not None or parsed.password is not None):
        host_part = parsed.hostname or ""
        if ":" in host_part and not host_part.startswith("["):
            host_part = f"[{host_part}]"
        try:
            port_part = f":{parsed.port}" if parsed.port is not None else ""
        except ValueError:
            port_part = ""
        if parsed.password is not None:
            safe_user = scrubber(parsed.username or "")
            netloc = f"{safe_user}:{REDACTED_PLACEHOLDER}@{host_part}{port_part}"
        else:
            netloc = f"{REDACTED_PLACEHOLDER}@{host_part}{port_part}"
    else:
        netloc = scrubber(netloc)

    clean_path = scrubber(parsed.path)
    clean_fragment = scrubber(parsed.fragment)

    clean_query = ""
    if parsed.query:
        query_parts: list[str] = []
        for segment in parsed.query.split("&"):
            if not segment:
                query_parts.append("")
                continue
            if "=" in segment:
                raw_k, raw_v = segment.split("=", 1)
                decoded_k = urllib.parse.unquote_plus(raw_k)
                if _is_sensitive_query_param(decoded_k) and raw_v != "":
                    query_parts.append(f"{raw_k}={REDACTED_PLACEHOLDER}")
                else:
                    scrubbed_v = scrubber(raw_v)
                    query_parts.append(f"{raw_k}={scrubbed_v}")
            else:
                query_parts.append(scrubber(segment))
        clean_query = "&".join(query_parts)

    return urllib.parse.urlunsplit((parsed.scheme, netloc, clean_path, clean_query, clean_fragment))


def _extract_headers_dict(raw_headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            name = str(k or "").strip()
            if not name:
                continue
            if isinstance(v, list):
                val = ", ".join(str(item) for item in v)
            else:
                val = str(v if v is not None else "")
            out[name] = val
    elif isinstance(raw_headers, list):
        for item in raw_headers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            val = str(item.get("value") if item.get("value") is not None else "")
            if name in out and name.lower() != "set-cookie":
                out[name] = f"{out[name]}, {val}"
            else:
                out[name] = val
    return out


def redact_headers(
    raw_headers: Any,
    *,
    scrub_text: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Redact sensitive HTTP headers while preserving original header names."""
    scrubber = scrub_text or _build_text_scrubber()
    extracted = _extract_headers_dict(raw_headers)
    clean: dict[str, str] = {}
    for name, val in extracted.items():
        if is_sensitive_header(name):
            clean[name] = REDACTED_PLACEHOLDER
        else:
            clean[name] = scrubber(val)
    return clean


def _redact_json_node(
    node: Any,
    *,
    scrub_text: Callable[[str], str],
    force_redact: bool = False,
) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            key_str = str(k)
            sensitive = force_redact or _is_sensitive_body_key(key_str)
            if sensitive and isinstance(v, (str, int, float)) and str(v) != "":
                out[key_str] = REDACTED_PLACEHOLDER
            elif sensitive and isinstance(v, (dict, list)):
                out[key_str] = _redact_json_node(v, scrub_text=scrub_text, force_redact=True)
            else:
                out[key_str] = _redact_json_node(v, scrub_text=scrub_text, force_redact=False)
        return out
    if isinstance(node, list):
        return [_redact_json_node(item, scrub_text=scrub_text, force_redact=force_redact) for item in node]
    if isinstance(node, str):
        return REDACTED_PLACEHOLDER if (force_redact and node != "") else scrub_text(node)
    return node


def redact_body(raw_body: Any, *, scrub_text: Callable[[str], str] | None = None) -> str:
    """Strictly redact sensitive JSON fields, form secrets, tokens, and known vault secrets."""
    if raw_body is None:
        return ""
    scrubber = scrub_text or _build_text_scrubber()
    if isinstance(raw_body, (dict, list)):
        redacted = _redact_json_node(raw_body, scrub_text=scrubber)
        return json.dumps(redacted, ensure_ascii=False)

    text = str(raw_body)
    if not text:
        return ""
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            redacted = _redact_json_node(parsed, scrub_text=scrubber)
            return json.dumps(redacted, ensure_ascii=False)
        except Exception:
            pass
    return scrubber(text)


def _classify_resource_type(
    *,
    url: str,
    mime_type: str,
    method: str = "GET",
    explicit_type: str = "",
) -> tuple[str, bool]:
    """Return `(normalized_resource_type, is_explicit)`."""
    raw_explicit = (explicit_type or "").strip().lower()
    if raw_explicit:
        return _RESOURCE_TYPE_ALIASES.get(raw_explicit, raw_explicit), True

    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    path_low = urllib.parse.urlsplit(url or "").path.lower()

    if "wasm" in mime or path_low.endswith(".wasm"):
        return "wasm", False
    if mime.startswith("image/") or path_low.endswith(
        (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".avif")
    ):
        return "image", False
    if mime.startswith("font/") or path_low.endswith((".woff", ".woff2", ".ttf", ".otf", ".eot")):
        return "font", False
    if mime.startswith(("audio/", "video/")) or path_low.endswith((".mp4", ".webm", ".mp3", ".wav")):
        return "media", False
    if "text/css" in mime or path_low.endswith(".css"):
        return "stylesheet", False
    if "javascript" in mime or "ecmascript" in mime or path_low.endswith((".js", ".mjs", ".cjs")):
        return "script", False
    if "text/html" in mime or "application/xhtml" in mime:
        return "document", False
    if any(t in mime for t in ("json", "graphql", "xml", "x-www-form-urlencoded", "event-stream")):
        return "fetch", False
    if method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        return "fetch", False
    if "/api/" in path_low or path_low.endswith("/graphql"):
        return "fetch", False
    return "other", False


def _matches_resource_type_filter(
    *,
    entry_type: str,
    is_explicit: bool,
    mime_type: str,
    filter_raw: str,
) -> bool:
    clean = (filter_raw or "").strip().lower()
    if not clean or clean == "all":
        return True
    tokens = [tok.strip() for tok in re.split(r"[,/|]+", clean) if tok.strip()]
    if not tokens:
        return True
    mime_low = (mime_type or "").lower()
    for tok in tokens:
        norm = _RESOURCE_TYPE_ALIASES.get(tok, tok)
        if entry_type == norm:
            return True
        # Sandbox HAR entries do not differentiate XHR vs fetch; allow xhr/fetch to match inferred API entries.
        if not is_explicit and norm in ("xhr", "fetch") and entry_type in ("xhr", "fetch"):
            return True
        if tok in mime_low:
            return True
    return False


def _normalize_raw_entry(
    raw: dict[str, Any],
    *,
    scrub_text: Callable[[str], str],
    include_detail: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Normalize and strictly redact a single entry from sandbox `browser/network-search` or HAR."""
    req_obj = raw.get("request") if isinstance(raw.get("request"), dict) else {}
    resp_obj = raw.get("response") if isinstance(raw.get("response"), dict) else {}
    templates = raw.get("templates") if isinstance(raw.get("templates"), dict) else {}
    proto_args = (
        templates.get("protocol_http_request_args")
        if isinstance(templates.get("protocol_http_request_args"), dict)
        else {}
    )

    method = str(
        raw.get("method") or req_obj.get("method") or proto_args.get("method") or "GET"
    ).strip().upper() or "GET"
    raw_url = str(raw.get("url") or req_obj.get("url") or proto_args.get("url") or "").strip()
    clean_url = redact_url(raw_url, scrub_text=scrub_text)

    parsed_url = urllib.parse.urlsplit(clean_url)
    host = parsed_url.hostname or ""
    path_with_query = parsed_url.path or "/"
    if parsed_url.query:
        path_with_query = f"{path_with_query}?{parsed_url.query}"

    try:
        entry_index = int(raw.get("entry_index", 0))
    except (TypeError, ValueError):
        entry_index = 0

    try:
        status = int(raw.get("status") if raw.get("status") is not None else (resp_obj.get("status") or 0))
    except (TypeError, ValueError):
        status = 0

    resp_content = resp_obj.get("content") if isinstance(resp_obj.get("content"), dict) else {}
    mime_type = str(raw.get("mime_type") or resp_content.get("mimeType") or "").strip()

    raw_time = raw.get("time_ms") if raw.get("time_ms") is not None else raw.get("time", 0)
    try:
        time_ms = round(float(raw_time or 0), 2)
    except (TypeError, ValueError):
        time_ms = 0.0

    # Gather request headers from explicit fields, HAR request, or sandbox templates
    raw_req_headers: Any = (
        raw.get("request_headers")
        if raw.get("request_headers") is not None
        else (
            raw.get("headers")
            if raw.get("headers") is not None
            else (
                req_obj.get("headers")
                if req_obj.get("headers") is not None
                else proto_args.get("headers")
            )
        )
    )
    redacted_req_headers = redact_headers(raw_req_headers, scrub_text=scrub_text)

    raw_cookies = raw.get("cookies") if isinstance(raw.get("cookies"), dict) else proto_args.get("cookies")
    redacted_cookies: dict[str, str] = {}
    if isinstance(raw_cookies, dict):
        for ck in raw_cookies:
            ck_name = str(ck or "").strip()
            if ck_name:
                redacted_cookies[ck_name] = REDACTED_PLACEHOLDER
        if redacted_cookies and not any(k.lower() == "cookie" for k in redacted_req_headers):
            redacted_req_headers["Cookie"] = REDACTED_PLACEHOLDER

    raw_resp_headers: Any = (
        raw.get("response_headers")
        if raw.get("response_headers") is not None
        else resp_obj.get("headers")
    )
    redacted_resp_headers = redact_headers(raw_resp_headers, scrub_text=scrub_text)

    # Gather request & response bodies
    raw_req_body: Any = raw.get("request_body")
    if raw_req_body is None:
        raw_req_body = raw.get("request_body_preview")
    if raw_req_body is None and isinstance(req_obj.get("postData"), dict):
        raw_req_body = req_obj["postData"].get("text")
    if raw_req_body is None:
        if "json_body" in proto_args and proto_args["json_body"] is not None:
            raw_req_body = proto_args["json_body"]
        elif "body" in proto_args and proto_args["body"] is not None:
            raw_req_body = proto_args["body"]
    clean_req_body = redact_body(raw_req_body, scrub_text=scrub_text)

    raw_resp_body: Any = raw.get("response_body")
    if raw_resp_body is None:
        raw_resp_body = raw.get("response_preview")
    if raw_resp_body is None and resp_content:
        if resp_content.get("encoding") == "base64":
            raw_resp_body = f"[binary base64, {resp_content.get('size', 0)} bytes]"
        else:
            raw_resp_body = resp_content.get("text")
    clean_resp_body = redact_body(raw_resp_body, scrub_text=scrub_text)

    raw_size = (
        raw.get("size")
        if raw.get("size") is not None
        else (
            raw.get("body_size")
            if raw.get("body_size") is not None
            else (
                raw.get("response_size")
                if raw.get("response_size") is not None
                else resp_content.get("size")
            )
        )
    )
    try:
        size = max(0, int(raw_size)) if raw_size is not None else len(clean_resp_body.encode("utf-8"))
    except (TypeError, ValueError):
        size = len(clean_resp_body.encode("utf-8"))

    req_body_size = len(clean_req_body.encode("utf-8")) if clean_req_body else 0

    raw_origins = raw.get("token_origins") if isinstance(raw.get("token_origins"), list) else []
    clean_origins: list[dict[str, Any]] = []
    for item in raw_origins:
        if not isinstance(item, dict):
            continue
        clean_origins.append(
            {
                "target": scrub_text(str(item.get("target") or "")),
                "origin_entry_index": int(item.get("origin_entry_index") or 0),
                "origin_url": redact_url(str(item.get("origin_url") or ""), scrub_text=scrub_text),
                "origin_method": str(item.get("origin_method") or "GET").upper(),
                "found_in": scrub_text(str(item.get("found_in") or "")),
            }
        )

    explicit_rt = str(raw.get("resource_type") or raw.get("_resourceType") or "").strip()
    resource_type, is_explicit_rt = _classify_resource_type(
        url=clean_url,
        mime_type=mime_type,
        method=method,
        explicit_type=explicit_rt,
    )

    has_auth = bool(
        clean_origins
        or redacted_cookies
        or any(is_sensitive_header(h) for h in redacted_req_headers)
    )

    entry: dict[str, Any] = {
        "entry_index": entry_index,
        "method": method,
        "url": clean_url,
        "host": host,
        "path": path_with_query,
        "status": status,
        "mime_type": mime_type,
        "resource_type": resource_type,
        "time_ms": time_ms,
        "size": size,
        "request_body_size": req_body_size,
        "has_request_body": bool(clean_req_body),
        "has_auth": has_auth,
        "redacted": True,
    }

    if include_detail:
        entry.update(
            {
                "request_headers": redacted_req_headers,
                "response_headers": redacted_resp_headers,
                "cookies": redacted_cookies,
                "request_body": clean_req_body,
                "response_body": clean_resp_body,
                "token_origins": clean_origins,
                "started_at": str(raw.get("started_at") or raw.get("startedDateTime") or ""),
            }
        )

    return entry, is_explicit_rt


def _is_inactive_browser_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(hint in msg for hint in _INACTIVE_BROWSER_HINTS)


async def fetch_live_network_entries(
    docker_mgr: Any,
    store: Any,
    watchdog: Any,
    *,
    session_id: str,
    url_keyword: str = "",
    method: str = "",
    status_code: int = 0,
    body_keyword: str = "",
    skip_static: bool = True,
    resource_type: str = "",
    limit: int = 60,
    entry_index: int | None = None,
    extra_secret_pairs: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Fetch captured browser network traffic from sandbox and apply strict redaction."""
    sid = (session_id or "").strip() or "default"
    capped_limit = max(1, min(int(limit or 60), 200))
    is_detail_mode = entry_index is not None and int(entry_index) >= 0
    clean_method = (method or "").strip().upper()
    if clean_method == "ALL":
        clean_method = ""

    inactive_payload: dict[str, Any] = {
        "active": False,
        "session_id": sid,
        "total": 0,
        "total_captured": 0,
        "entries": [],
        "detail": None,
        "message": "当前会话没有运行中的浏览器实例，请先启动浏览器或让 Agent 打开网页后再抓包。",
    }

    if docker_mgr is None or not callable(getattr(docker_mgr, "sandbox_rpc", None)):
        return inactive_payload

    rpc_limit = 1 if is_detail_mode else (min(200, max(capped_limit * 2, 50)) if resource_type.strip() else capped_limit)
    rpc_body = {
        "session_id": sid,
        "url_keyword": str(url_keyword or ""),
        "method": clean_method,
        "status_code": int(status_code or 0),
        "body_keyword": str(body_keyword or ""),
        "skip_static": False if is_detail_mode else bool(skip_static),
        "limit": rpc_limit,
        "entry_index": int(entry_index) if is_detail_mode else -1,
    }

    try:
        raw_resp = await docker_mgr.sandbox_rpc(
            "POST",
            "browser/network-search",
            json_body=rpc_body,
            timeout=15.0,
        )
    except Exception as exc:
        if _is_inactive_browser_error(exc):
            return inactive_payload
        return {
            **inactive_payload,
            "message": f"暂时无法获取实时网络抓包：{type(exc).__name__}",
        }

    if not isinstance(raw_resp, dict):
        return inactive_payload

    if raw_resp.get("active") is False:
        return {
            **inactive_payload,
            "message": str(raw_resp.get("message") or inactive_payload["message"]),
        }

    secret_pairs = _collect_secret_pairs(store, watchdog, extra_secret_pairs=extra_secret_pairs)
    scrubber = _build_text_scrubber(secret_pairs)

    raw_matches = raw_resp.get("matches")
    if not isinstance(raw_matches, list):
        raw_matches = raw_resp.get("entries") if isinstance(raw_resp.get("entries"), list) else []

    try:
        total_captured = max(0, int(raw_resp.get("total_captured", len(raw_matches))))
    except (TypeError, ValueError):
        total_captured = len(raw_matches)

    entries: list[dict[str, Any]] = []
    detail: dict[str, Any] | None = None

    for raw_item in raw_matches:
        if not isinstance(raw_item, dict):
            continue
        norm, is_explicit_rt = _normalize_raw_entry(
            raw_item,
            scrub_text=scrubber,
            include_detail=is_detail_mode,
        )
        if not is_detail_mode and resource_type.strip():
            if not _matches_resource_type_filter(
                entry_type=norm["resource_type"],
                is_explicit=is_explicit_rt,
                mime_type=norm["mime_type"],
                filter_raw=resource_type,
            ):
                continue
        if is_detail_mode and detail is None:
            detail = norm
            entries.append(
                {k: v for k, v in norm.items() if k not in ("request_headers", "response_headers", "cookies", "request_body", "response_body", "token_origins", "started_at")}
            )
            break
        entries.append(norm)
        if len(entries) >= capped_limit:
            break

    return {
        "active": True,
        "session_id": sid,
        "total": len(entries),
        "total_captured": total_captured,
        "entries": entries,
        "detail": detail,
        "message": "" if (not is_detail_mode or detail is not None) else "未找到指定的网络请求记录",
    }


def _prepare_snippet_entry(entry: dict[str, Any]) -> tuple[str, str, dict[str, str], str]:
    """Extract & defensively redact `(method, url, clean_headers, request_body)` for code generation."""
    scrubber = _build_text_scrubber()
    norm, _ = _normalize_raw_entry(entry, scrub_text=scrubber, include_detail=True)
    method = norm["method"]
    url = norm["url"]
    raw_headers: dict[str, str] = norm.get("request_headers") or {}
    clean_headers: dict[str, str] = {}
    for name, val in raw_headers.items():
        hname = name.strip()
        if not hname or hname.startswith(":"):
            continue
        if hname.lower() in _VOLATILE_SNIPPET_HEADERS:
            continue
        clean_headers[hname] = val
    request_body = str(norm.get("request_body") or "")
    return method, url, clean_headers, request_body


def build_curl_snippet(entry: dict[str, Any]) -> str:
    """Generate a POSIX-safe shell-escaped cURL command from a redacted network entry."""
    method, url, headers, request_body = _prepare_snippet_entry(entry)
    parts: list[str] = [f"curl -X {shlex.quote(method)} {shlex.quote(url)}"]
    for name, val in headers.items():
        parts.append(f"-H {shlex.quote(f'{name}: {val}')}")
    if request_body:
        parts.append(f"--data-raw {shlex.quote(request_body)}")
    return " \\\n  ".join(parts)


def build_httpx_snippet(entry: dict[str, Any]) -> str:
    """Generate a runnable Python httpx script snippet from a redacted network entry."""
    method, url, headers, request_body = _prepare_snippet_entry(entry)
    content_type = ""
    for k, v in headers.items():
        if k.lower() == "content-type":
            content_type = v.lower()
            break

    parsed_json: Any = None
    use_json = False
    if request_body and "json" in content_type:
        try:
            parsed_json = json.loads(request_body)
            use_json = True
        except Exception:
            use_json = False

    lines: list[str] = [
        "import httpx",
        "",
        f"url = {repr(url)}",
    ]

    if headers:
        header_lines = ["headers = {"]
        for k, v in headers.items():
            header_lines.append(f"    {repr(k)}: {repr(v)},")
        header_lines.append("}")
        lines.extend(header_lines)
    else:
        lines.append("headers = {}")

    req_kwargs = [f"        {repr(method)},", "        url,", "        headers=headers,"]
    if use_json:
        formatted_payload = pprint.pformat(parsed_json, width=88, sort_dicts=False)
        lines.append(f"payload = {formatted_payload}")
        req_kwargs.append("        json=payload,")
    elif request_body:
        lines.append(f"body = {repr(request_body)}")
        req_kwargs.append("        content=body,")

    lines.extend(
        [
            "",
            "with httpx.Client(follow_redirects=True, timeout=20.0) as client:",
            "    response = client.request(",
            *req_kwargs,
            "    )",
            "    print(response.status_code)",
            "    print(response.text[:1000])",
        ]
    )
    return "\n".join(lines)


def build_reverse_prompt(
    entry: dict[str, Any],
    *,
    session_id: str = "",
    user_goal: str = "",
) -> str:
    """Build a structured, high-signal reverse-engineering prompt for Jinghong Agent."""
    scrubber = _build_text_scrubber()
    norm, _ = _normalize_raw_entry(entry, scrub_text=scrubber, include_detail=True)

    entry_index = norm["entry_index"]
    method = norm["method"]
    url = norm["url"]
    status = norm["status"]
    mime_type = norm["mime_type"] or "unknown"
    resource_type = norm["resource_type"]
    time_ms = norm["time_ms"]
    req_headers: dict[str, str] = norm.get("request_headers") or {}
    req_body = str(norm.get("request_body") or "")
    resp_body = str(norm.get("response_body") or "")
    token_origins = norm.get("token_origins") or []

    clean_goal = scrubber((user_goal or "").strip())

    # Filter out low-signal transport headers while keeping auth, custom X-*, content-type, origin/referer
    key_headers: list[tuple[str, str]] = []
    for k, v in req_headers.items():
        if k.startswith(":") or k.lower() in _VOLATILE_SNIPPET_HEADERS:
            continue
        key_headers.append((k, v))
        if len(key_headers) >= 24:
            break

    lines: list[str] = [
        "请对以下实时浏览器抓包请求进行协议逆向分析与最小化复现 / Reverse-engineer and minimally reproduce the captured request below:",
    ]
    if clean_goal:
        lines.extend(["", "### 目标说明 / Goal", clean_goal])

    lines.extend(
        [
            "",
            "### 抓包目标信息 / Captured Request",
            f"- Entry Index: `#{entry_index}`",
        ]
    )
    if session_id:
        lines.append(f"- Browser Session: `{session_id}`")
    lines.extend(
        [
            f"- Request: `{method} {url}`",
            f"- Status / Type: `{status}` · `{resource_type}` · `{mime_type}` ({time_ms} ms)",
        ]
    )

    if key_headers:
        lines.append("")
        lines.append("### 关键请求头（已脱敏） / Key Request Headers (Redacted)")
        lines.append("```text")
        for k, v in key_headers:
            lines.append(f"{k}: {v}")
        lines.append("```")

    if token_origins:
        lines.append("")
        lines.append("### 上游 Token / Cookie 来源追踪 / Upstream Token Origins")
        for item in token_origins[:8]:
            lines.append(
                f"- `{item.get('target', '')}` ← `#{item.get('origin_entry_index', 0)}` "
                f"`{item.get('origin_method', 'GET')} {item.get('origin_url', '')}` ({item.get('found_in', '')})"
            )

    if req_body:
        lines.append("")
        lines.append("### 请求体片段（已脱敏） / Request Body Snippet (Redacted)")
        lines.append("```text")
        lines.append(req_body[:1500] + ("…" if len(req_body) > 1500 else ""))
        lines.append("```")

    if resp_body:
        lines.append("")
        lines.append("### 响应体片段（已脱敏） / Response Body Snippet (Redacted)")
        lines.append("```text")
        lines.append(resp_body[:1500] + ("…" if len(resp_body) > 1500 else ""))
        lines.append("```")

    lines.extend(
        [
            "",
            "### 逆向分析要求 / Reverse-Engineering Instructions",
            f"1. **鉴权与动态参数分析**：优先使用 `browser_search_network(entry_index={entry_index})` 及上下文请求，识别必需的 Cookie / Authorization / CSRF / 自定义签名（如 sign、nonce、timestamp、x-*）及其上游接口来源。",
            "2. **前端调用链与加密定位**：若存在前端签名、混淆参数或反爬令牌，结合沙箱导出的 `web_bundle`（JS / SourceMap / WASM）与 REA 逆向工具链搜索关键字、定位生成函数与调用栈。",
            "3. **最小化协议复现脚本**：编写可直接运行的最小化协议脚本（优先 Python `httpx` / `curl_cffi`），剔除冗余 Header，验证目标接口能否脱离浏览器稳定复现，并总结完整依赖链路。",
            "",
            "> 注：敏感凭据字段已脱敏为 `<REDACTED>` 或 `{{vault:...}}`，如需实时凭据请通过受控会话/保险库工具获取。",
        ]
    )
    return "\n".join(lines)

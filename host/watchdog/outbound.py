"""Isolated outbound placeholder scope and recursive pre-send sanitizer."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator

from .detectors import (
    CompiledNeedle,
    CompiledSecretMatcher,
    compile_known_secret_needles,
    detect_secrets,
    is_placeholder_token,
    secret_digest,
)
from .policy import RESTORABLE_PLACEHOLDER_PREFIXES, RESTORATION_ALLOWED_ACTIONS


_UNHASHABLE_SENTINEL = object()
_MSG_CACHE_MAX_ENTRIES = 512
_MATCHER_CACHE_MAX_ENTRIES = 32
_DELTA_CACHE_MAX_ENTRIES = 64


def _hash_known_pairs(pairs: list[tuple[str, str]]) -> str:
    h = hashlib.sha256()
    for lbl, val in sorted({(str(k or ""), str(v or "")) for k, v in pairs if v}):
        el = lbl.encode("utf-8", errors="ignore")
        ev = val.encode("utf-8", errors="ignore")
        h.update(len(el).to_bytes(4, "big", signed=False))
        h.update(el)
        h.update(len(ev).to_bytes(4, "big", signed=False))
        h.update(ev)
    return h.hexdigest()[:32]


def _clone_containers(node: Any) -> Any:
    """Shallow-to-deep container copy keeping immutable leaf values shared."""
    t = type(node)
    if t is str or t is int or t is float or t is bool or node is None or t is bytes:
        return node
    if t is dict:
        return {k: _clone_containers(v) for k, v in node.items()}
    if t is list:
        return [_clone_containers(item) for item in node]
    if t is tuple:
        return tuple(_clone_containers(item) for item in node)
    if isinstance(node, dict):
        return {k: _clone_containers(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_clone_containers(item) for item in node]
    if isinstance(node, tuple):
        return tuple(_clone_containers(item) for item in node)
    return node


def _freeze_msg_key(node: Any, budget: list[int]) -> Any:
    """Build a cheap, mutation-sensitive hashable key for a chat message dict."""
    rem = budget[0]
    if rem <= 0:
        return _UNHASHABLE_SENTINEL
    budget[0] = rem - 1
    t = type(node)
    if t is str or node is None or t is bytes:
        return node
    if t is bool or t is int:
        return (t, node)
    if t is float:
        if math.isnan(node):
            return _UNHASHABLE_SENTINEL
        return (t, node)
    if t is dict:
        items: list[tuple[Any, Any]] = []
        for k, v in node.items():
            if type(k) is not str:
                return _UNHASHABLE_SENTINEL
            fv = _freeze_msg_key(v, budget)
            if fv is _UNHASHABLE_SENTINEL:
                return _UNHASHABLE_SENTINEL
            items.append((k, fv))
        return ("__D__", tuple(items))
    if t is list:
        seq: list[Any] = []
        for item in node:
            fi = _freeze_msg_key(item, budget)
            if fi is _UNHASHABLE_SENTINEL:
                return _UNHASHABLE_SENTINEL
            seq.append(fi)
        return ("__L__", tuple(seq))
    if t is tuple:
        seq_t: list[Any] = []
        for item in node:
            fi = _freeze_msg_key(item, budget)
            if fi is _UNHASHABLE_SENTINEL:
                return _UNHASHABLE_SENTINEL
            seq_t.append(fi)
        return ("__T__", tuple(seq_t))
    return _UNHASHABLE_SENTINEL


def _node_hits_needle_delta(
    node: Any,
    delta_needles: tuple[CompiledNeedle, ...],
    delta_blobs: tuple[str, ...],
    *,
    path: str = "",
) -> bool:
    """Return True if any newly added needle/blob might match any string leaf in `node`."""
    if isinstance(node, str):
        if not node:
            return False
        if path.endswith(_PURE_IMAGE_WIRE_PATHS) and _DATA_IMAGE_FULL_RE.fullmatch(node):
            return False
        # Conservative fallback for JSON strings containing unicode (\uXXXX) or slash (\/)
        # escapes, which json.loads decodes before _scrub_maybe_json_str scans inner strings.
        if "\\u" in node or "\\/" in node:
            stripped = node.lstrip()
            if stripped.startswith(("{", "[")):
                return True
        for needle in delta_needles:
            if needle.variant in node:
                if needle.digit_pattern is None or needle.digit_pattern.search(node) is not None:
                    return True
        if delta_blobs and "data:image/" in node.lower():
            for blob_sec in delta_blobs:
                if blob_sec in node:
                    return True
        return False
    if isinstance(node, dict):
        for k, v in node.items():
            sk = str(k)
            if sk in _STRUCTURAL_KEYS_SKIP and isinstance(v, str):
                continue
            if sk == "data_b64" and isinstance(v, str):
                continue
            if sk == "_watchdog":
                continue
            if _node_hits_needle_delta(v, delta_needles, delta_blobs, path=f"{path}.{sk}"):
                return True
        return False
    if isinstance(node, (list, tuple)):
        for item in node:
            if _node_hits_needle_delta(item, delta_needles, delta_blobs, path=path):
                return True
        return False
    return False


@dataclass
class _CachedMsgEntry:
    known_fp: str
    sanitized: dict[str, Any]
    findings: tuple[OutboundFindingRecord, ...]


class WatchdogThinkingIntegrityError(RuntimeError):
    """Raised when redacting a signed Anthropic thinking block would break signature integrity."""

    def __init__(self, message: str, *, findings: list[Any] | None = None) -> None:
        super().__init__(message)
        self.findings = list(findings or [])

_DATA_IMAGE_BLOB_RE = re.compile(
    r"(data:image/[a-zA-Z0-9.+-]+;base64,)([A-Za-z0-9+/]+={0,2})",
    re.IGNORECASE,
)
_DATA_IMAGE_FULL_RE = re.compile(
    r"^data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/]+={0,2}$",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(r"\[(?:EMAIL|CARD|PHONE|KEY|TOKEN|AUTH|COOKIE|SECRET|OTP)_[A-Z]+\d*\]")
_OPAQUE_REF_RE = re.compile(r"^@?[eE]\d+$")
_COMPOUND_SELECTOR_RE = re.compile(r"[,>+~\s]|:(?:not|is|where|has)\s*\(", re.IGNORECASE)
_UNTRUSTED_USER_SUFFIX_RE = re.compile(
    r"(\n\n\[用户上传附件\]|\[附件数据[^\]]*\]|<UPLOADED_FILE_CONTENT\b|<site_experience_reference\b)"
)
_SENSITIVE_DICT_KEY_RE = re.compile(
    r"(?i)^(?:password|passwd|pwd|passphrase|client[_-]?secret|api[_-]?secret|api[_-]?key|apikey|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|session[_-]?token|bearer[_-]?token|"
    r"private[_-]?key|secret[_-]?key|signing[_-]?secret|encrypt[_-]?key|verification[_-]?token|"
    r"authorization|x-api-key|x-auth-token|set-cookie|cookie|cvv|cvc|security[_-]?code|secret)$"
)
_SAFE_DICT_VALUE_WORDS = frozenset(
    {"", "none", "null", "true", "false", "redacted", "[redacted]", "[masked]", "undefined", "unknown", "empty"}
)
_NON_CREDENTIAL_TARGET_RE = re.compile(
    r"(?i)(?:\b(?:search|query|keyword|comment|message|chat|prompt|note|memo|bio|description|textarea|feedback|reply|post|tweet|title|subject)\b|"
    r"搜索|查询|评论|留言|备注|聊天|对话|反馈|回复|发帖|标题|主题)"
)
_EMAIL_TARGET_RE = re.compile(
    r"(?i)(?:\b(?:e-?mail|mail|username|user[_-]?name|user[_-]?id|account|login|signin|sign[_-]?in|identifier)\b|"
    r"邮箱|邮件|账号|用户名|登录名)"
)
_OTP_TARGET_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])(?:otp|verification(?:[_-]?code)?|verify(?:[_-]?code)?|passcode|pin|2fa|mfa|totp|one[_-]?time(?:[_-]?code)?|(?:otp|auth|email|sms|security)[_-]?code)(?![A-Za-z0-9])|\bcode\b|"
    r"验证码|动态码|校验码|安全码)"
)
_PHONE_TARGET_RE = re.compile(r"(?i)(?:\b(?:phone|tel|telephone|mobile|cell|sms)\b|手机|电话)")
_PASSWORD_TARGET_RE = re.compile(r"(?i)(?:\b(?:password|passwd|pwd|passphrase)\b|密码)")
_PURE_IMAGE_WIRE_PATHS = (".image_url.url", ".data_b64", ".inlineData.data", ".source.data")
_PROPOSAL_SENSITIVE_KEYS = frozenset(
    {"secret", "_raw", "card_number", "card_cvv", "cvv", "cvc", "security_code", "pan"}
)
_INFRA_SECRET_LABEL_PREFIXES = ("provider:", "proxy:", "notification:", "yescaptcha:", "icloud_prime:")
_VAULT_SECRET_RESTORE_PREFIXES = frozenset(
    {"SECRET", "KEY", "TOKEN", "AUTH", "COOKIE", "CARD", "OTP", "EMAIL", "PHONE"}
)
_STRUCTURAL_KEYS_SKIP = frozenset(
    {
        "role",
        "type",
        "tool_call_id",
        "id",
        "msg_id",
        "mime_type",
        "media_type",
        "format",
        "finish_reason",
        "stop_reason",
    }
)


def _extract_origin(url: str) -> str:
    raw = str(url or "").strip()
    if not raw or "://" not in raw:
        return ""
    import urllib.parse

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _normalize_bound_origin(bound: str) -> str:
    raw = str(bound or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        return _extract_origin(raw)
    if raw.lower().startswith("site:"):
        host = raw[5:].strip().lower().strip(".")
        return f"site:{host}" if host else ""
    host = raw.lower().strip(".")
    return f"site:{host}" if ("." in host and "/" not in host and " " not in host) else ""


def _url_matches_bound_origin(url: str, bound_origin: str) -> bool:
    if not bound_origin:
        return True
    cur_origin = _extract_origin(url)
    if not cur_origin:
        return False
    if bound_origin.startswith(("http://", "https://")):
        return cur_origin == bound_origin
    if bound_origin.startswith("site:"):
        bound_host = bound_origin[5:].strip().lower().strip(".")
        if not bound_host:
            return False
        import urllib.parse

        cur_host = (urllib.parse.urlsplit(cur_origin).hostname or "").strip().lower().strip(".")
        if not cur_host:
            return False
        return cur_host == bound_host or cur_host.endswith("." + bound_host)
    return False


def _url_matches_meta_origins(
    url: str,
    meta: dict[str, Any],
    *,
    require_origin: bool = False,
) -> bool:
    primary = str(meta.get("bound_origin") or "").strip()
    extra: list[str] = []
    raw_extra = meta.get("allowed_origins")
    if isinstance(raw_extra, (list, tuple, set)):
        for item in raw_extra:
            s = str(item or "").strip()
            if s and s != primary and s not in extra:
                extra.append(s)
    if require_origin:
        origins = ([primary] if primary else []) + extra
        if not origins:
            return False
        return any(_url_matches_bound_origin(url, orig) for orig in origins)
    # When require_origin is False (e.g. typing a mail_list email/OTP into an explicit credential field),
    # an empty primary `bound_origin` remains unrestricted even if extra magic-link origins were recorded.
    if not primary:
        return True
    return _url_matches_bound_origin(url, primary) or any(
        _url_matches_bound_origin(url, orig) for orig in extra
    )


def _is_origin_bound_mail_token(prefix: str, source: str, bound_origin: str, source_trust: str) -> bool:
    return (
        str(prefix or "").upper() == "TOKEN"
        and str(source or "") == "mail_token"
        and bool(_normalize_bound_origin(bound_origin))
        and source_trust != "untrusted_external"
    )


def _classify_target_field_kind(
    target: str,
    element_meta: dict[str, Any] | None = None,
    *,
    has_page_elements: bool = False,
) -> str:
    """Classify the target input strictly from host element metadata + safe simple selector hints.

    - When host DOM metadata (`element_meta`) exists, classify strictly from verified DOM attributes
      (never letting an attacker-controlled CSS selector override a `<textarea>` or search box).
    - Compound CSS selectors (`#box1, #email`, `#box1:not(#email)`, combinators) fail closed to `"unknown"`.
    - Opaque snapshot refs (`e3`, `@e3`) without host element metadata fail closed to `"unknown"`.
    - When the page already has a verified `elements` map and a raw selector is not present in it,
      fail closed to `"unknown"`.
    """
    pieces: list[str] = []
    input_type = ""
    tag_name = ""
    has_meta = isinstance(element_meta, dict) and bool(element_meta)
    if has_meta:
        tag_name = str(element_meta.get("tag") or element_meta.get("role") or "").strip().lower()
        input_type = str(element_meta.get("type") or "").strip().lower()
        for k in ("name", "id", "label", "placeholder", "aria_label", "text", "autocomplete"):
            v = element_meta.get(k)
            if v:
                pieces.append(str(v))
    raw_target = str(target or "").strip()
    is_opaque_ref = bool(_OPAQUE_REF_RE.fullmatch(raw_target))
    if not has_meta:
        if is_opaque_ref:
            return "unknown"
        if not raw_target or _COMPOUND_SELECTOR_RE.search(raw_target):
            return "unknown"
        if has_page_elements:
            return "unknown"
        pieces.append(raw_target)

    combined = " ".join(pieces)
    if input_type == "search" or tag_name == "textarea" or (combined and _NON_CREDENTIAL_TARGET_RE.search(combined)):
        return "non_credential"
    if input_type == "password" or (combined and _PASSWORD_TARGET_RE.search(combined)):
        return "password"
    if input_type == "email" or (combined and _EMAIL_TARGET_RE.search(combined)):
        return "email"
    if input_type == "tel" or (combined and _PHONE_TARGET_RE.search(combined)):
        return "phone"
    if combined and _OTP_TARGET_RE.search(combined):
        return "otp"
    if is_opaque_ref:
        return "unknown"
    return "generic"


def _field_kind_for_prefix(prefix: str) -> str:
    up = str(prefix or "").upper()
    if up == "EMAIL":
        return "email"
    if up == "OTP":
        return "otp"
    if up == "PHONE":
        return "phone"
    return ""


def _suffix_for_index(idx: int) -> str:
    """Convert 0-based counter to compact deterministic suffix: A..Z, AA..AZ, ..."""
    n = idx
    chars: list[str] = []
    while True:
        chars.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(chars))


@dataclass(frozen=True)
class OutboundFindingRecord:
    rule_id: str
    data_type: str
    placeholder: str
    digest_sha256: str
    field_path: str
    action: str


@dataclass
class WatchdogScope:
    """In-memory isolated placeholder mapping bound to one run or request.

    Mappings MUST NEVER be written into model context, run.messages, events,
    ordinary logs, or SQLite. `__repr__` deliberately hides all stored values.
    """

    run_id: str = ""
    known_secrets: list[tuple[str, str]] = field(default_factory=list)
    _value_to_placeholder: dict[str, str] = field(default_factory=dict, repr=False)
    _placeholder_to_value: dict[str, str] = field(default_factory=dict, repr=False)
    _placeholder_meta: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _counters: dict[str, int] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _cached_fp_known_snapshot: list[tuple[str, str]] | None = field(default=None, repr=False)
    _cached_fp_ph_count: int = field(default=-1, repr=False)
    _cached_fp: str = field(default="", repr=False)
    _compiled_known_snapshot: list[tuple[str, str]] | None = field(default=None, repr=False)
    _compiled_known_set: frozenset[tuple[str, str]] = field(default_factory=frozenset, repr=False)
    _compiled_known_fp: str = field(default="", repr=False)
    _compiled_known_matcher: CompiledSecretMatcher | None = field(default=None, repr=False)
    _matcher_by_fp: dict[str, CompiledSecretMatcher] = field(default_factory=dict, repr=False)
    _delta_cache: dict[tuple[str, str], tuple[bool, tuple[CompiledNeedle, ...], tuple[str, ...]]] = field(
        default_factory=dict, repr=False
    )
    _msg_cache: dict[Any, _CachedMsgEntry] = field(default_factory=dict, repr=False)

    def __repr__(self) -> str:
        with self._lock:
            count = len(self._placeholder_to_value)
        return f"WatchdogScope(run_id={self.run_id!r}, mapped_count={count})"

    def merge_known_secrets(self, pairs: list[tuple[str, str]]) -> None:
        if not pairs:
            return
        with self._lock:
            existing = {(lbl, val) for lbl, val in self.known_secrets}
            added = False
            for lbl, val in pairs:
                sval = str(val or "")
                if not sval:
                    continue
                key = (str(lbl or ""), sval)
                if key not in existing:
                    existing.add(key)
                    self.known_secrets.append(key)
                    added = True
            if added:
                self._cached_fp = ""
                self._cached_fp_known_snapshot = None

    def snapshot_known_secrets(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self.known_secrets)

    def secrets_fingerprint(self) -> str:
        """Return a deterministic digest of all secret values tracked in this scope."""
        with self._lock:
            ph_count = len(self._placeholder_to_value)
            if (
                self._cached_fp
                and self._cached_fp_ph_count == ph_count
                and self._cached_fp_known_snapshot == self.known_secrets
            ):
                return self._cached_fp
            vals = sorted({v for _, v in self.known_secrets if v} | {v for v in self._placeholder_to_value.values() if v})
            h = hashlib.sha256()
            for v in vals:
                encoded = v.encode("utf-8", errors="ignore")
                h.update(len(encoded).to_bytes(4, "big", signed=False))
                h.update(encoded)
            digest = h.hexdigest()[:32]
            self._cached_fp = digest
            self._cached_fp_ph_count = ph_count
            self._cached_fp_known_snapshot = list(self.known_secrets)
            return digest

    def get_compiled_needles(
        self,
        extra_known_secrets: list[tuple[str, str]] | None = None,
    ) -> tuple[CompiledSecretMatcher, str]:
        """Return `(CompiledSecretMatcher, known_secrets_fp)` cached safely on this scope."""
        with self._lock:
            if (
                self._compiled_known_matcher is None
                or self._compiled_known_snapshot != self.known_secrets
            ):
                snap = list(self.known_secrets)
                known_fp = _hash_known_pairs(snap)
                matcher = self._matcher_by_fp.get(known_fp)
                if matcher is None:
                    matcher = compile_known_secret_needles(snap)
                    if len(self._matcher_by_fp) >= _MATCHER_CACHE_MAX_ENTRIES:
                        self._matcher_by_fp.clear()
                        self._delta_cache.clear()
                    self._matcher_by_fp[known_fp] = matcher
                self._compiled_known_snapshot = snap
                self._compiled_known_set = frozenset(snap)
                self._compiled_known_fp = known_fp
                self._compiled_known_matcher = matcher

            if not extra_known_secrets:
                return self._compiled_known_matcher, self._compiled_known_fp

            extras_new: list[tuple[str, str]] = []
            seen = set(self._compiled_known_set)
            for lbl, val in extra_known_secrets:
                sval = str(val or "")
                if not sval:
                    continue
                pair = (str(lbl or ""), sval)
                if pair not in seen:
                    seen.add(pair)
                    extras_new.append(pair)
            if not extras_new:
                return self._compiled_known_matcher, self._compiled_known_fp

            merged = [*self._compiled_known_snapshot, *extras_new]
            merged_fp = _hash_known_pairs(merged)
            merged_matcher = self._matcher_by_fp.get(merged_fp)
            if merged_matcher is None:
                merged_matcher = compile_known_secret_needles(merged)
                if len(self._matcher_by_fp) >= _MATCHER_CACHE_MAX_ENTRIES:
                    self._matcher_by_fp.clear()
                    self._delta_cache.clear()
                self._matcher_by_fp[merged_fp] = merged_matcher
            return merged_matcher, merged_fp

    def get_needle_delta(
        self,
        prev_fp: str,
        cur_fp: str,
        cur_matcher: CompiledSecretMatcher,
    ) -> tuple[bool, tuple[CompiledNeedle, ...], tuple[str, ...]]:
        """Compute newly added needles between `prev_fp` and `cur_fp` when monotonic."""
        if prev_fp == cur_fp:
            return True, (), ()
        key = (prev_fp, cur_fp)
        with self._lock:
            cached = self._delta_cache.get(key)
            if cached is not None:
                return cached
            prev_matcher = self._matcher_by_fp.get(prev_fp)
            if prev_matcher is None:
                return False, (), ()
            if not prev_matcher.variant_set.issubset(cur_matcher.variant_set):
                return False, (), ()
            if not prev_matcher.unrestricted_variants.issubset(cur_matcher.unrestricted_variants):
                return False, (), ()
            prev_variants = prev_matcher.variant_set
            prev_unrestricted = prev_matcher.unrestricted_variants
            prev_blobs = set(prev_matcher.raw_blob_secrets)
            if not prev_blobs.issubset(cur_matcher.raw_blob_secrets):
                return False, (), ()
            delta_needles = tuple(
                n
                for n in cur_matcher.needles
                if n.variant not in prev_variants
                or (n.digit_pattern is None and n.variant not in prev_unrestricted)
            )
            delta_blobs = tuple(b for b in cur_matcher.raw_blob_secrets if b not in prev_blobs)
            res = (True, delta_needles, delta_blobs)
            if len(self._delta_cache) >= _DELTA_CACHE_MAX_ENTRIES:
                self._delta_cache.clear()
            self._delta_cache[key] = res
            return res

    def _get_cached_msg(self, cache_key: Any) -> _CachedMsgEntry | None:
        with self._lock:
            return self._msg_cache.get(cache_key)

    def _put_cached_msg(self, cache_key: Any, entry: _CachedMsgEntry) -> None:
        with self._lock:
            if len(self._msg_cache) >= _MSG_CACHE_MAX_ENTRIES and cache_key not in self._msg_cache:
                # Evict oldest quarter to avoid thrashing on long runs.
                drop_n = _MSG_CACHE_MAX_ENTRIES // 4
                for k in list(self._msg_cache.keys())[:drop_n]:
                    self._msg_cache.pop(k, None)
            self._msg_cache[cache_key] = entry

    def _advance_cached_msg_fp(self, entry: _CachedMsgEntry, new_fp: str) -> None:
        with self._lock:
            entry.known_fp = new_fp

    def snapshot_redacted_values(self) -> list[str]:
        """Return raw sensitive strings redacted in this scope solely for exception scrubbing."""
        with self._lock:
            out: list[str] = []
            seen: set[str] = set()
            for val in self._placeholder_to_value.values():
                if val and len(val) >= 6 and val not in seen:
                    seen.add(val)
                    out.append(val)
            for _lbl, val in self.known_secrets:
                if val and len(val) >= 6 and val not in seen:
                    seen.add(val)
                    out.append(val)
            return out

    def register_restorable(
        self,
        prefix: str,
        value: str,
        *,
        kind: str,
        source_trust: str = "trusted_operator",
        source: str = "trusted_operator",
        bound_target: str = "",
        bound_origin: str = "",
        max_uses: int | None = None,
    ) -> str:
        """Explicitly bind a trusted operator, leased/listed mailbox, or mail magic-link value to a placeholder."""
        clean_prefix = str(prefix or "SECRET").upper()
        norm_origin = _normalize_bound_origin(bound_origin) if bound_origin else ""
        can_restore = (
            source_trust != "untrusted_external"
            and (
                clean_prefix in RESTORABLE_PLACEHOLDER_PREFIXES
                or _is_origin_bound_mail_token(clean_prefix, source, norm_origin, source_trust)
            )
        )
        with self._lock:
            existing = self._value_to_placeholder.get(value)
            if existing:
                meta = self._placeholder_meta.get(existing)
                # Never widen a non-restorable placeholder into a restorable one;
                # only attach verified link origins onto an ALREADY-restorable placeholder.
                if (
                    meta is not None
                    and meta.get("restorable")
                    and source_trust == "trusted_operator"
                    and norm_origin
                ):
                    allowed = list(meta.get("allowed_origins") or [])
                    if norm_origin != meta.get("bound_origin") and norm_origin not in allowed:
                        allowed.append(norm_origin)
                        meta["allowed_origins"] = allowed
                return existing
        return self.allocate_placeholder(
            clean_prefix,
            value,
            kind=kind,
            rule_id=f"WD-BOUND-{clean_prefix}",
            restorable=can_restore,
            source_trust=source_trust,
            source=source,
            bound_target=bound_target,
            bound_origin=norm_origin,
            max_uses=max_uses,
        )

    def allocate_placeholder(
        self,
        prefix: str,
        value: str,
        *,
        kind: str,
        rule_id: str,
        restorable: bool = False,
        source_trust: str = "unknown",
        source: str = "",
        bound_target: str = "",
        bound_origin: str = "",
        max_uses: int | None = None,
    ) -> str:
        clean_prefix = str(prefix or "SECRET").upper()
        norm_origin = _normalize_bound_origin(bound_origin) if bound_origin else ""
        with self._lock:
            existing = self._value_to_placeholder.get(value)
            if existing:
                # Never allow an untrusted or later scan to widen/upgrade restoration permissions!
                return existing
            idx = self._counters.get(clean_prefix, 0)
            self._counters[clean_prefix] = idx + 1
            placeholder = f"[{clean_prefix}_{_suffix_for_index(idx)}]"
            self._value_to_placeholder[value] = placeholder
            self._placeholder_to_value[placeholder] = value
            self._placeholder_meta[placeholder] = {
                "prefix": clean_prefix,
                "kind": kind,
                "rule_id": rule_id,
                "restorable": bool(
                    restorable
                    and source_trust != "untrusted_external"
                    and (
                        clean_prefix in RESTORABLE_PLACEHOLDER_PREFIXES
                        or _is_origin_bound_mail_token(clean_prefix, source, norm_origin, source_trust)
                    )
                ),
                "source_trust": source_trust,
                "source": source or source_trust,
                "allowed_field_kind": _field_kind_for_prefix(clean_prefix),
                "bound_target": str(bound_target or "").strip(),
                "bound_origin": norm_origin,
                "allowed_origins": [],
                "remaining_uses": int(max_uses) if max_uses is not None else None,
            }
            return placeholder

    def restore_for_action(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        target_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Restore placeholders ONLY on explicitly allowed tool fields AND matching credential targets.

        Returns `(patched_args, events_metadata)` without ever including plaintext values.
        Placeholders fabricated by the model, targeting disallowed actions/fields, mismatched
        target origins, or non-credential inputs (search box, comment, textarea, opaque refs
        without verified host DOM metadata, compound CSS selectors) stay inert literal text.
        """
        if not isinstance(args, dict):
            return args, []
        clean_tool = str(tool_name or "").strip()
        allowed_fields = RESTORATION_ALLOWED_ACTIONS.get(clean_tool)
        events: list[dict[str, Any]] = []
        patched = dict(args)

        ctx = target_context if isinstance(target_context, dict) else {}
        cur_url = str(ctx.get("url") or "")
        elem_meta = ctx.get("element") if isinstance(ctx.get("element"), dict) else None
        has_page_elements = isinstance(ctx.get("elements"), dict) and bool(ctx.get("elements"))
        raw_target = str(args.get("target") or "").strip()
        req_url = str(args.get("url") or "").strip() if clean_tool == "protocol_http_request" else ""
        nav_url = (
            str(args.get("initial_url") or "").strip()
            if clean_tool == "browser_open_session"
            else (
                str(args.get("url") or "").strip()
                if clean_tool in ("browser_goto", "browser_new_tab")
                else ""
            )
        )
        target_field_kind = (
            _classify_target_field_kind(raw_target, elem_meta, has_page_elements=has_page_elements)
            if clean_tool == "browser_type"
            else ""
        )

        def _restore_str_value(key: str, val: str, infra_secret_vals: set[str]) -> str:
            if "[" not in val:
                return val
            matches = _PLACEHOLDER_RE.findall(val)
            if not matches:
                return val
            if allowed_fields is None or key not in allowed_fields:
                events.append(
                    {
                        "action": "denied_restore",
                        "tool": clean_tool,
                        "field": key,
                        "count": len(matches),
                    }
                )
                return val
            restored_text = val
            restored_count = 0
            for ph in matches:
                meta = self._placeholder_meta.get(ph)
                real_val = self._placeholder_to_value.get(ph)
                if not meta or real_val is None:
                    continue
                rem = meta.get("remaining_uses")
                if rem is not None and rem <= 0:
                    events.append(
                        {
                            "action": "denied_restore_exhausted",
                            "tool": clean_tool,
                            "field": key,
                            "data_type": meta.get("kind", ""),
                            "count": 1,
                        }
                    )
                    continue
                if clean_tool == "vault_propose_credential":
                    # Host-local encrypted proposal sink: allow restoring real run-scoped values
                    # into credential fields while blocking nested/historical proposal placeholders
                    # and host infrastructure secrets (LLM/proxy/notification keys).
                    if (
                        meta.get("rule_id") == "WD-PROPOSAL-FIELD"
                        or is_placeholder_token(real_val)
                        or real_val in infra_secret_vals
                    ):
                        events.append(
                            {
                                "action": "denied_restore_policy",
                                "tool": clean_tool,
                                "field": key,
                                "data_type": meta.get("kind", ""),
                                "count": 1,
                            }
                        )
                        continue
                    prefix = str(meta.get("prefix") or "").upper()
                    if key == "account":
                        if prefix not in ("EMAIL", "PHONE"):
                            events.append(
                                {
                                    "action": "denied_restore",
                                    "tool": clean_tool,
                                    "field": key,
                                    "data_type": meta.get("kind", ""),
                                    "count": 1,
                                }
                            )
                            continue
                    elif prefix not in _VAULT_SECRET_RESTORE_PREFIXES:
                        events.append(
                            {
                                "action": "denied_restore_policy",
                                "tool": clean_tool,
                                "field": key,
                                "data_type": meta.get("kind", ""),
                                "count": 1,
                            }
                        )
                        continue
                else:
                    if not meta.get("restorable"):
                        events.append(
                            {
                                "action": "denied_restore_policy",
                                "tool": clean_tool,
                                "field": key,
                                "data_type": meta.get("kind", ""),
                                "count": 1,
                            }
                        )
                        continue
                    if clean_tool in (
                        "mail_wait_verification",
                        "mail_read_messages",
                        "mail_lease_address",
                        "mail_list_site_usages",
                    ):
                        if meta.get("prefix") != "EMAIL" or meta.get("source") not in (
                            "mail_lease",
                            "mail_list",
                            "mail_link",
                            "trusted_operator",
                        ):
                            events.append(
                                {
                                    "action": "denied_restore_target",
                                    "tool": clean_tool,
                                    "field": key,
                                    "data_type": meta.get("kind", ""),
                                    "count": 1,
                                }
                            )
                            continue
                    elif clean_tool in ("browser_goto", "browser_open_session", "browser_new_tab"):
                        # Allow restoring origin-bound email verification / magic-link tokens, OTPs, and emails
                        # strictly when navigating to an http(s) URL matching a recorded link/site origin.
                        src = str(meta.get("source") or "")
                        if (
                            not nav_url.lower().startswith(("http://", "https://"))
                            or src not in ("mail_token", "mail_code", "mail_lease", "mail_link", "mail_list", "trusted_operator")
                            or not _url_matches_meta_origins(nav_url, meta, require_origin=True)
                        ):
                            events.append(
                                {
                                    "action": "denied_restore",
                                    "tool": clean_tool,
                                    "field": key,
                                    "data_type": meta.get("kind", ""),
                                    "count": 1,
                                }
                            )
                            continue
                    elif clean_tool == "protocol_http_request":
                        # Strictly allow ONLY leased-mailbox EMAIL / mail OTP / origin-bound mail link tokens.
                        src = str(meta.get("source") or "")
                        if (
                            src not in ("mail_lease", "mail_code", "mail_token", "mail_link")
                            or not _url_matches_meta_origins(req_url, meta, require_origin=True)
                        ):
                            events.append(
                                {
                                    "action": "denied_restore",
                                    "tool": clean_tool,
                                    "field": key,
                                    "data_type": meta.get("kind", ""),
                                    "count": 1,
                                }
                            )
                            continue
                    elif clean_tool == "browser_type":
                        req_kind = str(meta.get("allowed_field_kind") or "")
                        bound_target = str(meta.get("bound_target") or "")
                        target_ok = bool(bound_target and bound_target == raw_target) or (
                            bool(req_kind) and target_field_kind == req_kind
                        )
                        origin_ok = _url_matches_meta_origins(cur_url, meta, require_origin=False)
                        if not target_ok or not origin_ok:
                            events.append(
                                {
                                    "action": "denied_restore_target",
                                    "tool": clean_tool,
                                    "field": key,
                                    "data_type": meta.get("kind", ""),
                                    "count": 1,
                                }
                            )
                            continue
                restored_text = restored_text.replace(ph, real_val, 1)
                restored_count += 1
                if rem is not None:
                    meta["remaining_uses"] = rem - 1
            if restored_count > 0:
                events.append(
                    {
                        "action": "restored_controlled",
                        "tool": clean_tool,
                        "field": key,
                        "count": restored_count,
                    }
                )
            return restored_text

        def _restore_nested(key: str, node: Any, infra_secret_vals: set[str]) -> Any:
            if isinstance(node, str):
                return _restore_str_value(key, node, infra_secret_vals)
            if isinstance(node, dict):
                return {nk: _restore_nested(key, nv, infra_secret_vals) for nk, nv in node.items()}
            if isinstance(node, list):
                return [_restore_nested(key, item, infra_secret_vals) for item in node]
            return node

        with self._lock:
            infra_secret_vals = {
                val
                for lbl, val in self.known_secrets
                if val and str(lbl or "").startswith(_INFRA_SECRET_LABEL_PREFIXES)
            }
            for key, val in args.items():
                if isinstance(val, str):
                    patched[key] = _restore_str_value(key, val, infra_secret_vals)
                elif clean_tool == "protocol_http_request" and key in ("json_body", "params") and isinstance(val, (dict, list)):
                    patched[key] = _restore_nested(key, val, infra_secret_vals)
        return patched, events

    def clear(self) -> None:
        with self._lock:
            self.known_secrets.clear()
            self._value_to_placeholder.clear()
            self._placeholder_to_value.clear()
            self._placeholder_meta.clear()
            self._counters.clear()
            self._cached_fp_known_snapshot = None
            self._cached_fp_ph_count = -1
            self._cached_fp = ""
            self._compiled_known_snapshot = None
            self._compiled_known_set = frozenset()
            self._compiled_known_fp = ""
            self._compiled_known_matcher = None
            self._matcher_by_fp.clear()
            self._delta_cache.clear()
            self._msg_cache.clear()


_CURRENT_SCOPE: ContextVar[WatchdogScope | None] = ContextVar("jinghong_watchdog_scope", default=None)


def current_watchdog_scope() -> WatchdogScope | None:
    return _CURRENT_SCOPE.get()


@contextlib.contextmanager
def watchdog_scope(scope: WatchdogScope) -> Iterator[WatchdogScope]:
    """Bind `scope` as the active watchdog memory scope for this task/context."""
    token = _CURRENT_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_SCOPE.reset(token)


def sanitize_for_outbound(
    payload: Any,
    *,
    scope: WatchdogScope,
    mode: str = "protect",
    known_secrets: list[tuple[str, str]] | None = None,
    redact_pii: bool = True,
    field_path: str = "payload",
    source_trust: str = "unknown",
) -> tuple[Any, list[OutboundFindingRecord]]:
    """Return `(sanitized_copy, findings)` without mutating `payload`.

    In `audit` mode, detectors still run and emit findings with `action="flagged"`,
    while the returned copy leaves content untouched.
    """
    compiled_matcher, cur_known_fp = scope.get_compiled_needles(known_secrets)

    findings: list[OutboundFindingRecord] = []
    should_redact = mode in ("protect", "strict")
    eff_redact_pii = True if mode == "strict" else bool(redact_pii)

    def _scrub_plain_segment(text: str, path: str, trust: str) -> str:
        if not text:
            return text
        found = detect_secrets(
            text,
            compiled_needles=compiled_matcher,
            redact_pii=eff_redact_pii,
            source_trust=trust,
        )
        if not found:
            return text
        if not should_redact:
            for f in found:
                findings.append(
                    OutboundFindingRecord(
                        rule_id=f.rule_id,
                        data_type=f.data_type,
                        placeholder="",
                        digest_sha256=secret_digest(f.value),
                        field_path=path,
                        action="flagged",
                    )
                )
            return text
        parts: list[str] = []
        cursor = 0
        for f in found:
            if f.start < cursor:
                continue
            ph = scope.allocate_placeholder(
                f.placeholder_prefix,
                f.value,
                kind=f.data_type,
                rule_id=f.rule_id,
                restorable=f.restorable,
                source_trust=f.source_trust or trust,
            )
            parts.append(text[cursor : f.start])
            parts.append(ph)
            cursor = f.end
            findings.append(
                OutboundFindingRecord(
                    rule_id=f.rule_id,
                    data_type=f.data_type,
                    placeholder=ph,
                    digest_sha256=secret_digest(f.value),
                    field_path=path,
                    action="redacted",
                )
            )
        parts.append(text[cursor:])
        return "".join(parts)

    def _scrub_str(text: str, path: str, trust: str) -> str:
        if not text:
            return text
        # Only a pure validated image URI inside an explicit image wire field skips scanning.
        if path.endswith(_PURE_IMAGE_WIRE_PATHS) and _DATA_IMAGE_FULL_RE.fullmatch(text):
            return text
        if "data:image/" not in text.lower():
            return _scrub_plain_segment(text, path, trust)
        # Preserve strictly the base64 image payload boundary, while ALWAYS scanning
        # every text segment before/between/after image URIs AND checking exact known secrets.
        parts: list[str] = []
        cursor = 0
        for m in _DATA_IMAGE_BLOB_RE.finditer(text):
            if m.start() > cursor:
                parts.append(_scrub_plain_segment(text[cursor : m.start()], path, trust))
            prefix_uri = m.group(1)
            b64_blob = m.group(2)
            # Even inside a glued base64 suffix on a text field, exact known secrets MUST be caught.
            blob_scrubbed = b64_blob
            if compiled_matcher.raw_blob_secrets and not path.endswith(_PURE_IMAGE_WIRE_PATHS):
                for sec in compiled_matcher.raw_blob_secrets:
                    if sec in blob_scrubbed:
                        ph = (
                            scope.allocate_placeholder("SECRET", sec, kind="secret", rule_id="WD-KNOWN-SECRET", restorable=False, source_trust="known_secret")
                            if should_redact
                            else ""
                        )
                        findings.append(
                            OutboundFindingRecord(
                                rule_id="WD-KNOWN-SECRET",
                                data_type="secret",
                                placeholder=ph,
                                digest_sha256=secret_digest(sec),
                                field_path=path,
                                action="redacted" if should_redact else "flagged",
                            )
                        )
                        if should_redact:
                            blob_scrubbed = blob_scrubbed.replace(sec, ph)
            parts.append(prefix_uri + blob_scrubbed)
            cursor = m.end()
        if cursor < len(text):
            parts.append(_scrub_plain_segment(text[cursor:], path, trust))
        return "".join(parts)

    def _scrub_sensitive_kv_value(key: str, raw_val: str, path: str) -> str:
        val = raw_val.strip()
        low_k = key.strip().lower()
        min_len = 3 if low_k in ("cvv", "cvc", "security_code") else 4
        if len(val) < min_len or val.lower() in _SAFE_DICT_VALUE_WORDS or is_placeholder_token(val):
            return raw_val
        if low_k == "authorization":
            parts = val.split(None, 1)
            scheme_prefix = f"{parts[0]} " if len(parts) == 2 and parts[0].lower() in ("bearer", "basic", "token", "digest") else ""
            secret_part = parts[1].strip() if scheme_prefix else val
            if len(secret_part) < 4 or is_placeholder_token(secret_part):
                return raw_val
            ph = (
                scope.allocate_placeholder("AUTH", secret_part, kind="auth_header", rule_id="WD-STRUCT-AUTH", restorable=False, source_trust="known_secret")
                if should_redact
                else ""
            )
            findings.append(
                OutboundFindingRecord(
                    rule_id="WD-STRUCT-AUTH",
                    data_type="auth_header",
                    placeholder=ph,
                    digest_sha256=secret_digest(secret_part),
                    field_path=path,
                    action="redacted" if should_redact else "flagged",
                )
            )
            return f"{scheme_prefix}{ph}" if should_redact else raw_val
        if low_k in ("cookie", "set-cookie"):
            ph = (
                scope.allocate_placeholder("COOKIE", val, kind="cookie", rule_id="WD-STRUCT-COOKIE", restorable=False, source_trust="known_secret")
                if should_redact
                else ""
            )
            findings.append(
                OutboundFindingRecord(
                    rule_id="WD-STRUCT-COOKIE",
                    data_type="cookie",
                    placeholder=ph,
                    digest_sha256=secret_digest(val),
                    field_path=path,
                    action="redacted" if should_redact else "flagged",
                )
            )
            return ph if should_redact else raw_val
        if "token" in low_k:
            prefix, dtype, rid = "TOKEN", "token", "WD-STRUCT-TOKEN"
        elif "key" in low_k:
            prefix, dtype, rid = "KEY", "api_key", "WD-STRUCT-KEY"
        elif low_k in ("cvv", "cvc", "security_code"):
            prefix, dtype, rid = "CARD", "card", "WD-STRUCT-CARD"
        else:
            prefix, dtype, rid = "SECRET", "secret", "WD-STRUCT-SECRET"
        ph = (
            scope.allocate_placeholder(prefix, val, kind=dtype, rule_id=rid, restorable=False, source_trust="known_secret")
            if should_redact
            else ""
        )
        findings.append(
            OutboundFindingRecord(
                rule_id=rid,
                data_type=dtype,
                placeholder=ph,
                digest_sha256=secret_digest(val),
                field_path=path,
                action="redacted" if should_redact else "flagged",
            )
        )
        return ph if should_redact else raw_val

    def _scrub_user_content_with_trust_split(text: str, path: str, trust: str) -> str:
        """Scan operator prompt text as `trusted_operator`, but downgrade appended attachments/references."""
        if not text:
            return text
        m = _UNTRUSTED_USER_SUFFIX_RE.search(text)
        if not m:
            return _scrub_str(text, path, trust)
        prefix = text[: m.start()]
        suffix = text[m.start() :]
        return _scrub_str(prefix, path, trust) + _scrub_str(suffix, f"{path}.untrusted_suffix", "untrusted_external")

    def _walk(node: Any, path: str, trust: str, *, allow_drop_thinking: bool = False) -> Any:
        if isinstance(node, str):
            return _scrub_str(node, path, trust)
        if isinstance(node, list):
            # When walking a chat message list, only assistant messages AFTER the latest
            # user message belong to the active turn and require strict signed-thinking preservation.
            # Historical completed turns may safely omit conflicting thinking blocks without
            # permanently bricking the conversation when policy tightens.
            is_msg_list = bool(node) and all(isinstance(it, dict) and "role" in it for it in node)
            if not is_msg_list:
                return [
                    _walk(item, f"{path}[{idx}]", trust, allow_drop_thinking=allow_drop_thinking)
                    for idx, item in enumerate(node)
                ]
            last_user_idx = -1
            for i, it in enumerate(node):
                if str(it.get("role") or "") == "user":
                    last_user_idx = i
            out_msgs: list[Any] = []
            for idx, item in enumerate(node):
                item_path = f"{path}[{idx}]"
                item_allow_drop = allow_drop_thinking or (last_user_idx >= 0 and idx < last_user_idx)
                frozen = _freeze_msg_key(item, [256])
                if frozen is not _UNHASHABLE_SENTINEL:
                    adt_key = item_allow_drop if "thinking_blocks" in item else False
                    cache_key = (frozen, item_path, trust, mode, eff_redact_pii, adt_key)
                    cached_entry = scope._get_cached_msg(cache_key)
                    if cached_entry is not None:
                        if cached_entry.known_fp == cur_known_fp:
                            if cached_entry.findings:
                                findings.extend(cached_entry.findings)
                            out_msgs.append(_clone_containers(cached_entry.sanitized))
                            continue
                        delta_ok, delta_needles, delta_blobs = scope.get_needle_delta(
                            cached_entry.known_fp, cur_known_fp, compiled_matcher
                        )
                        if delta_ok and (
                            (not delta_needles and not delta_blobs)
                            or not _node_hits_needle_delta(item, delta_needles, delta_blobs, path=item_path)
                        ):
                            scope._advance_cached_msg_fp(cached_entry, cur_known_fp)
                            if cached_entry.findings:
                                findings.extend(cached_entry.findings)
                            out_msgs.append(_clone_containers(cached_entry.sanitized))
                            continue
                    before_len = len(findings)
                    sanitized_item = _walk(item, item_path, trust, allow_drop_thinking=item_allow_drop)
                    if isinstance(sanitized_item, dict):
                        scope._put_cached_msg(
                            cache_key,
                            _CachedMsgEntry(
                                known_fp=cur_known_fp,
                                sanitized=_clone_containers(sanitized_item),
                                findings=tuple(findings[before_len:]),
                            ),
                        )
                    out_msgs.append(sanitized_item)
                else:
                    out_msgs.append(_walk(item, item_path, trust, allow_drop_thinking=item_allow_drop))
            return out_msgs
        if isinstance(node, tuple):
            return tuple(_walk(item, f"{path}[{idx}]", trust, allow_drop_thinking=allow_drop_thinking) for idx, item in enumerate(node))
        if isinstance(node, dict):
            # Inherit trust downgrade when encountering an isolated untrusted tool envelope.
            next_trust = trust
            wd_meta = node.get("_watchdog")
            if isinstance(wd_meta, dict) and wd_meta.get("trust_level") == "untrusted_external":
                next_trust = "untrusted_external"
            role = str(node.get("role") or "")
            if role == "tool":
                next_trust = "untrusted_external"
            elif role == "user" and next_trust == "unknown":
                next_trust = "trusted_operator"

            fn_obj = node.get("function") if isinstance(node.get("function"), dict) else None
            is_proposal = (
                node.get("name") == "vault_propose_credential"
                or node.get("tool") == "vault_propose_credential"
                or (fn_obj is not None and fn_obj.get("name") == "vault_propose_credential")
            )

            out: dict[str, Any] = {}
            for k, v in node.items():
                sk = str(k)
                child_path = f"{path}.{sk}"
                if sk in _STRUCTURAL_KEYS_SKIP and isinstance(v, str):
                    out[k] = v
                elif sk == "data_b64" and isinstance(v, str):
                    out[k] = v
                elif is_proposal and sk == "arguments":
                    out[k] = _scrub_proposal_arguments(v, child_path, next_trust)
                elif is_proposal and sk == "function" and isinstance(v, dict):
                    fn_copy = dict(v)
                    if "arguments" in fn_copy:
                        fn_copy["arguments"] = _scrub_proposal_arguments(fn_copy["arguments"], f"{child_path}.arguments", next_trust)
                    out[k] = fn_copy
                elif sk == "content" and isinstance(v, str) and role == "user":
                    out[k] = _scrub_user_content_with_trust_split(v, child_path, next_trust)
                elif sk == "content" and isinstance(v, str) and role == "tool":
                    out[k] = _scrub_maybe_json_str(v, child_path, next_trust)
                elif sk == "arguments" and isinstance(v, str):
                    out[k] = _scrub_maybe_json_str(v, child_path, next_trust)
                elif sk == "url" and isinstance(v, str) and child_path.endswith(".image_url.url") and _DATA_IMAGE_FULL_RE.fullmatch(v):
                    out[k] = v
                elif _SENSITIVE_DICT_KEY_RE.fullmatch(sk) and isinstance(v, str):
                    out[k] = _scrub_sensitive_kv_value(sk, v, child_path)
                elif sk.lower() == "set-cookie" and isinstance(v, list):
                    out[k] = [
                        _scrub_sensitive_kv_value(sk, item, f"{child_path}[{i}]") if isinstance(item, str) else _walk(item, f"{child_path}[{i}]", next_trust)
                        for i, item in enumerate(v)
                    ]
                elif sk == "thinking_blocks" and isinstance(v, list):
                    # Signed Anthropic thinking blocks are cryptographically immutable:
                    # NEVER mutate `thinking` text while retaining `signature`.
                    # On prior completed turns (`allow_drop_thinking=True`), safely omit the
                    # historical thinking_blocks so policy tightening never bricks old sessions.
                    # On the active turn, fail closed with WatchdogThinkingIntegrityError.
                    safe_blocks: list[Any] = []
                    dropped_history_turn = False
                    for idx, tb in enumerate(v):
                        if not isinstance(tb, dict):
                            continue
                        tb_type = tb.get("type")
                        if tb_type == "redacted_thinking" and tb.get("data"):
                            safe_blocks.append(dict(tb))
                        elif tb_type == "thinking" and tb.get("signature"):
                            raw_th = str(tb.get("thinking") or "")
                            before_hits = len(findings)
                            scrubbed_th = _scrub_str(raw_th, f"{child_path}[{idx}].thinking", next_trust)
                            if should_redact and (scrubbed_th != raw_th or len(findings) > before_hits):
                                if allow_drop_thinking:
                                    findings.append(
                                        OutboundFindingRecord(
                                            rule_id="WD-THINKING-BLOCK-PRUNED",
                                            data_type="signed_thinking",
                                            placeholder="[OMITTED_HISTORICAL_THINKING]",
                                            digest_sha256=secret_digest(raw_th),
                                            field_path=f"{child_path}[{idx}]",
                                            action="redacted",
                                        )
                                    )
                                    dropped_history_turn = True
                                    break
                                findings.append(
                                    OutboundFindingRecord(
                                        rule_id="WD-THINKING-BLOCK-CONFLICT",
                                        data_type="signed_thinking",
                                        placeholder="[BLOCKED_SIGNED_THINKING]",
                                        digest_sha256=secret_digest(raw_th),
                                        field_path=f"{child_path}[{idx}]",
                                        action="blocked",
                                    )
                                )
                                raise WatchdogThinkingIntegrityError(
                                    "看门狗策略命中签名思考块中的敏感内容；为同时保障敏感信息不外泄且不破坏 Anthropic 签名校验，已安全中止本次请求，请新开会话或调整策略后重试。",
                                    findings=findings,
                                )
                            safe_blocks.append(dict(tb))
                    if not dropped_history_turn:
                        out[k] = safe_blocks
                elif sk == "_watchdog":
                    out[k] = v
                else:
                    out[k] = _walk(v, child_path, next_trust, allow_drop_thinking=allow_drop_thinking)
            return out
        return node

    def _scrub_proposal_arguments(val: Any, path: str, trust: str) -> Any:
        if isinstance(val, dict):
            res: dict[str, Any] = {}
            for ak, av in val.items():
                if should_redact and ak in _PROPOSAL_SENSITIVE_KEYS and av:
                    raw_av = str(av)
                    if is_placeholder_token(raw_av):
                        res[ak] = av
                        continue
                    ph = scope.allocate_placeholder(
                        "SECRET",
                        raw_av,
                        kind="proposal_secret",
                        rule_id="WD-PROPOSAL-FIELD",
                        restorable=False,
                        source_trust="known_secret",
                    )
                    findings.append(
                        OutboundFindingRecord(
                            rule_id="WD-PROPOSAL-FIELD",
                            data_type="proposal_secret",
                            placeholder=ph,
                            digest_sha256=secret_digest(raw_av),
                            field_path=f"{path}.{ak}",
                            action="redacted",
                        )
                    )
                    res[ak] = ph
                else:
                    res[ak] = _walk(av, f"{path}.{ak}", trust)
            return res
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
            except (TypeError, ValueError):
                return _scrub_str(val, path, trust)
            if isinstance(parsed, dict):
                scrubbed = _scrub_proposal_arguments(parsed, path, trust)
                if scrubbed != parsed:
                    return json.dumps(scrubbed, ensure_ascii=False)
                return _scrub_str(val, path, trust)
            return _scrub_str(val, path, trust)
        return _walk(val, path, trust)

    def _scrub_maybe_json_str(raw: str, path: str, trust: str) -> str:
        stripped = raw.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]")):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                return _scrub_str(raw, path, trust)
            cleaned = _walk(parsed, path, trust)
            if cleaned == parsed:
                return raw
            return json.dumps(cleaned, ensure_ascii=False)
        return _scrub_str(raw, path, trust)

    result = _walk(payload, field_path, source_trust)
    return result, findings

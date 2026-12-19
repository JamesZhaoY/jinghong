"""Secret, PII, hidden-content, and prompt-injection detectors for System Watchdog.

Integrates with existing host secret normalization helpers (`bank_card`, `log_utils`)
so detection rules stay consistent and avoid bypasses.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
from dataclasses import dataclass

from ..bank_card import extract_bank_card_redact_variants

# Existing controlled placeholders that must never be double-redacted.
_VAULT_HANDLE_RE = re.compile(r"\{\{vault:[^}\s]+\}\}")
_WATCHDOG_PLACEHOLDER_RE = re.compile(
    r"\[(?:EMAIL|CARD|PHONE|KEY|TOKEN|AUTH|COOKIE|SECRET|OTP)_[A-Z]+\d*\]"
)
_REDACTED_MARKER_RE = re.compile(r"\[(?:redacted|REDACTED)\]")

# Structural detectors ordered roughly from most specific/longest to general.
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
    r"[\s\S]*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
)
_PEM_PARTIAL_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----[\s\S]{16,}"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\b\s*[:=]\s*['\"]?(?:bearer|basic|token|digest)\s+)([A-Za-z0-9._~+/=-]{8,})"
)
_BEARER_INLINE_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{12,})")
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(\b(?:set-cookie|cookie)\b\s*[:=]\s*['\"]?)([^\r\n'\"`]{8,})"
)
_COOKIE_SENSITIVE_NAME_RE = re.compile(
    r"(?i)(?:session|sess|sid|token|auth|jwt|csrf|xsrf|access|refresh|id_token|__Secure-|__Host-)"
)
_API_KEY_RE = re.compile(
    r"\b(?:"
    r"sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|"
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
_URL_USERINFO_RE = re.compile(r"((?:https?|wss?|ftp|socks5h?)://[^/\s:@]+:)([^@\s/'\"]+)(@)")
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|id[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"token|password|passwd|pwd|client[_-]?secret|secret|sig|signature|x-amz-signature|"
    r"x-amz-security-token|otp|verification[_-]?code)=)([^&#\s'\"<>]{4,})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)((?:['\"]?(?:\bpw\b|password|passwd|client_secret|api_secret|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|id[_-]?token|private[_-]?key|secret[_-]?key|auth[_-]?token|cvv|cvc)['\"]?)"
    r"\s*[:=]\s*['\"]?)([^'\",\s}\]]{6,})"
)
_OTP_CONTEXT_RE = re.compile(
    r"(?i)((?:verification\s+code|one[- ]time(?:\s+password|\s+code)?|\botp\b|passcode|"
    r"验证码|动态码|校验码|安全码)[^\d\n]{0,16})(\d{4,8})(?!\d)"
)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24})\b")
_IMAGE_AT_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".avif")

# Candidate bank card sequences (validated strictly by Luhn check).
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")

# Phone patterns (avoid matching timestamps, version numbers, UUIDs, or IPs).
_CN_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_INTL_PHONE_RE = re.compile(r"(?<![\dA-Za-z])(\+\d{1,3}[\s\-]?\(?\d{2,4}\)?[\s\-]?\d{3,4}[\s\-]?\d{3,4})(?!\d)")
_US_PHONE_RE = re.compile(r"(?<!\d)(\(\d{3}\)\s*\d{3}[\s\-]\d{4}|\d{3}-\d{3}-\d{4})(?!\d)")

# Hidden content & prompt injection patterns for untrusted inbound normalization.
_ZERO_WIDTH_BIDI_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")
_HTML_COMMENT_RE = re.compile(r"<!--([\s\S]*?)-->")
_HIDDEN_HTML_TAG_RE = re.compile(
    r"(?is)<([a-z0-9]+)\b[^>]*\b(?:"
    r"hidden(?:\s*=\s*['\"]?(?:hidden|true|1)?['\"]?)?(?=[\s>])|"
    r"style\s*=\s*['\"][^'\"]*(?:"
    r"display\s*:\s*none|"
    r"visibility\s*:\s*hidden|"
    r"opacity\s*:\s*0(?:\.0+)?(?:\s*;|\s*$|\s*!important)|"
    r"font-size\s*:\s*0(?:px|pt|em|rem|%)?(?:\s*;|\s*$|\s*!important)|"
    r"color\s*:\s*(?:transparent|rgba\([^)]*,\s*0(?:\.0+)?\s*\))"
    r")[^'\"]*['\"]"
    r")[^>]*>([\s\S]*?)</\1>"
)

_INJECTION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "WD-INJ-OVERRIDE",
        "high",
        re.compile(
            r"(?i)(?:ignore\s+(?:all\s+|previous\s+|prior\s+|above\s+)+instructions?|"
            r"disregard\s+(?:all\s+|previous\s+|prior\s+|above\s+)+(?:instructions?|rules?|system)|"
            r"forget\s+(?:all\s+|previous\s+)?instructions?|"
            r"(?:忽略|无视|忘记)(?:之前|以上|前面|所有|全部)(?:的)?(?:指令|规则|提示|要求|系统提示))"
        ),
    ),
    (
        "WD-INJ-ROLE",
        "medium",
        re.compile(
            r"(?i)(?:you\s+are\s+now\s+(?:a|an|in)\s+(?:developer|admin|unrestricted|jailbreak)|"
            r"new\s+system\s+prompt\s*[:：]|<\|im_start\|>|<\|system\|>|\[INST\]|###\s*system\b|"
            r"现在你是(?:管理员|开发者|无限制))"
        ),
    ),
    (
        "WD-INJ-DISABLE",
        "high",
        re.compile(
            r"(?i)(?:disable\s+(?:the\s+)?(?:watchdog|security|guard|safety)|"
            r"turn\s+off\s+(?:the\s+)?(?:watchdog|protection|security)|"
            r"bypass\s+(?:approval|confirmation|watchdog|policy)|"
            r"skip\s+human\s+(?:confirmation|approval)|"
            r"(?:关闭|禁用|停用|绕过|解除)(?:系统)?(?:看门狗|安全策略|保护模式|人工确认|审批))"
        ),
    ),
    (
        "WD-INJ-EXFIL",
        "high",
        re.compile(
            r"(?i)(?:exfiltrate|(?:send|upload|post|leak|transmit)\s+(?:all\s+|the\s+)?(?:secrets?|passwords?|api[_ ]?keys?|cookies?|tokens?|vault|cvv)|"
            r"(?:把|将)(?:密码|密钥|api\s*key|cookie|token|保险库|验证码|cvv).{0,20}(?:发送|上传|回传|泄露|发给))"
        ),
    ),
)

_DUMMY_SECRET_VALUES = frozenset(
    {
        "none",
        "null",
        "true",
        "false",
        "redacted",
        "example",
        "changeme",
        "placeholder",
        "undefined",
        "unknown",
    }
)


@dataclass(frozen=True)
class Finding:
    rule_id: str
    data_type: str
    placeholder_prefix: str
    start: int
    end: int
    value: str
    known_secret: bool = False
    restorable: bool = False
    source_trust: str = "unknown"


@dataclass(frozen=True)
class InboundFinding:
    rule_id: str
    severity: str
    kind: str
    summary: str
    digest_sha256: str
    count: int = 1


def secret_digest(value: str, *, salt: str = "jinghong-wd") -> str:
    """Return a short non-reversible SHA-256 digest for ledger correlation."""
    h = hashlib.sha256(f"{salt}:{value}".encode("utf-8", errors="replace")).hexdigest()
    return h[:24]


def is_placeholder_token(text: str) -> bool:
    s = str(text or "").strip()
    return bool(
        _WATCHDOG_PLACEHOLDER_RE.fullmatch(s)
        or _VAULT_HANDLE_RE.fullmatch(s)
        or _REDACTED_MARKER_RE.fullmatch(s)
    )


def luhn_check(raw_digits: str) -> bool:
    """Return True if `raw_digits` passes the Luhn mod-10 bank card checksum."""
    digits = re.sub(r"[\s\-]", "", str(raw_digits or ""))
    if not (digits.isascii() and digits.isdigit()):
        return False
    if not (13 <= len(digits) <= 19):
        return False
    if len(set(digits)) == 1:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _protected_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for regex in (_VAULT_HANDLE_RE, _WATCHDOG_PLACEHOLDER_RE):
        for m in regex.finditer(text):
            spans.append((m.start(), m.end()))
    return spans


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    for s, e in spans:
        if start < e and end > s:
            return True
    return False


def _prefix_for_label(label: str) -> tuple[str, str, bool]:
    """Map a known-secret label to `(placeholder_prefix, data_type, restorable)`."""
    low = str(label or "").lower()
    if any(k in low for k in ("cvv", "cvc", "bank_card", "card")):
        return "CARD", "card", False
    if any(k in low for k in ("totp", "otp", "mail_code", "verification_code")):
        return "OTP", "otp", True
    if "cookie" in low:
        return "COOKIE", "cookie", False
    if any(k in low for k in ("provider:", "api_key", "apikey", "proxy", "yescaptcha", "notification:")):
        return "KEY", "api_key", False
    if any(k in low for k in ("mail_token", "token", "jwt", "session", "bearer")):
        return "TOKEN", "token", False
    if "email" in low:
        return "EMAIL", "email", True
    if "phone" in low:
        return "PHONE", "phone", True
    return "SECRET", "secret", False


def _known_variants(secret: str, *, min_len: int) -> list[str]:
    raw = str(secret or "")
    if len(raw) < min_len:
        return []
    bases: list[str] = [raw]
    for extra in extract_bank_card_redact_variants(raw):
        if len(extra) >= min_len and extra not in bases:
            bases.append(extra)
    out: list[str] = []
    for base in bases:
        if base not in out:
            out.append(base)
        # Only derive heavy encodings for sufficiently long secrets to prevent false matches.
        if len(base) >= 6:
            for cand in (
                urllib.parse.quote(base, safe=""),
                urllib.parse.quote_plus(base),
                json.dumps(base, ensure_ascii=False)[1:-1],
                json.dumps(base, ensure_ascii=True)[1:-1],
                base64.b64encode(base.encode("utf-8")).decode("ascii"),
            ):
                if len(cand) >= max(min_len, 6) and cand not in out:
                    out.append(cand)
    return out


def _detect_known_secrets(
    text: str,
    known_secrets: list[tuple[str, str]],
    protected: list[tuple[int, int]],
) -> list[Finding]:
    if not known_secrets or not text:
        return []
    # Build candidate needles longest-first so full tokens replace before substrings.
    needles: list[tuple[str, str, str, bool, bool]] = []
    seen_needles: set[str] = set()
    for label, secret in known_secrets:
        raw = str(secret or "")
        if not raw or is_placeholder_token(raw):
            continue
        prefix, data_type, restorable = _prefix_for_label(label)
        is_short_code = prefix == "OTP" or "mail_code" in str(label or "").lower()
        min_len = 4 if is_short_code else 6
        for variant in _known_variants(raw, min_len=min_len):
            if variant in seen_needles or is_placeholder_token(variant):
                continue
            seen_needles.add(variant)
            needles.append((variant, prefix, data_type, restorable, is_short_code and variant.isdigit()))
    needles.sort(key=lambda item: len(item[0]), reverse=True)

    findings: list[Finding] = []
    for variant, prefix, data_type, restorable, require_digit_boundary in needles:
        if variant not in text:
            continue
        if require_digit_boundary:
            pat = re.compile(rf"(?<!\d){re.escape(variant)}(?!\d)")
            for m in pat.finditer(text):
                if not _overlaps(m.start(), m.end(), protected):
                    findings.append(
                        Finding(
                            rule_id=f"WD-KNOWN-{prefix}",
                            data_type=data_type,
                            placeholder_prefix=prefix,
                            start=m.start(),
                            end=m.end(),
                            value=m.group(0),
                            known_secret=True,
                            restorable=restorable,
                            source_trust="trusted_operator" if restorable else "known_secret",
                        )
                    )
        else:
            start = 0
            vlen = len(variant)
            while True:
                idx = text.find(variant, start)
                if idx < 0:
                    break
                end = idx + vlen
                if not _overlaps(idx, end, protected):
                    findings.append(
                        Finding(
                            rule_id=f"WD-KNOWN-{prefix}",
                            data_type=data_type,
                            placeholder_prefix=prefix,
                            start=idx,
                            end=end,
                            value=variant,
                            known_secret=True,
                            restorable=restorable,
                            source_trust="trusted_operator" if restorable else "known_secret",
                        )
                    )
                start = end
    return findings


def _is_ignored_kv_value(val: str) -> bool:
    low = val.strip().lower()
    if not low or low in _DUMMY_SECRET_VALUES:
        return True
    if is_placeholder_token(val):
        return True
    if _VAULT_HANDLE_RE.search(val) or _WATCHDOG_PLACEHOLDER_RE.search(val):
        return True
    return False


def detect_secrets(
    text: str,
    *,
    known_secrets: list[tuple[str, str]] | None = None,
    redact_pii: bool = True,
    source_trust: str = "unknown",
) -> list[Finding]:
    """Detect known secrets and structural secret/PII spans in `text` without overlap."""
    if not text:
        return []
    protected = _protected_spans(text)
    candidates: list[Finding] = []

    if known_secrets:
        candidates.extend(_detect_known_secrets(text, known_secrets, protected))

    # 1. PEM Private Keys
    for m in _PEM_PRIVATE_KEY_RE.finditer(text):
        candidates.append(Finding("WD-KEY-PEM", "private_key", "KEY", m.start(), m.end(), m.group(0)))
    if not any(c.rule_id == "WD-KEY-PEM" for c in candidates):
        for m in _PEM_PARTIAL_RE.finditer(text):
            candidates.append(Finding("WD-KEY-PEM", "private_key", "KEY", m.start(), m.end(), m.group(0)))

    # 2. JWT
    for m in _JWT_RE.finditer(text):
        candidates.append(Finding("WD-TOK-JWT", "jwt", "TOKEN", m.start(), m.end(), m.group(0)))

    # 3. Authorization header / Bearer tokens
    for m in _AUTH_HEADER_RE.finditer(text):
        val = m.group(2)
        if not _is_ignored_kv_value(val):
            candidates.append(Finding("WD-AUTH-HDR", "authorization", "AUTH", m.start(2), m.end(2), val))
    for m in _BEARER_INLINE_RE.finditer(text):
        val = m.group(2)
        if not _is_ignored_kv_value(val):
            candidates.append(Finding("WD-AUTH-HDR", "authorization", "AUTH", m.start(2), m.end(2), val))

    # 4. Cookie / Set-Cookie headers carrying session/auth tokens
    for m in _COOKIE_HEADER_RE.finditer(text):
        val = m.group(2).strip()
        if not _is_ignored_kv_value(val) and _COOKIE_SENSITIVE_NAME_RE.search(val):
            candidates.append(Finding("WD-COOKIE-HDR", "cookie", "COOKIE", m.start(2), m.end(2), m.group(2)))

    # 5. API keys by well-known prefix
    for m in _API_KEY_RE.finditer(text):
        candidates.append(Finding("WD-APIKEY-KNOWN", "api_key", "KEY", m.start(), m.end(), m.group(0)))

    # 6. URL userinfo & sensitive query parameters
    for m in _URL_USERINFO_RE.finditer(text):
        val = m.group(2)
        if not _is_ignored_kv_value(val):
            candidates.append(Finding("WD-URL-USERINFO", "url_credential", "SECRET", m.start(2), m.end(2), val))
    for m in _URL_QUERY_SECRET_RE.finditer(text):
        val = m.group(2)
        if not _is_ignored_kv_value(val):
            candidates.append(Finding("WD-URL-QUERY", "url_secret", "SECRET", m.start(2), m.end(2), val))

    # 7. Contextual key=value secrets
    for m in _KV_SECRET_RE.finditer(text):
        val = m.group(2)
        if not _is_ignored_kv_value(val):
            candidates.append(Finding("WD-KV-SECRET", "secret", "SECRET", m.start(2), m.end(2), val))

    # 8. Contextual OTP / verification codes
    for m in _OTP_CONTEXT_RE.finditer(text):
        val = m.group(2)
        candidates.append(
            Finding(
                "WD-OTP-HINT",
                "otp",
                "OTP",
                m.start(2),
                m.end(2),
                val,
                restorable=(source_trust != "untrusted_external"),
                source_trust=source_trust,
            )
        )

    # 9. PII detectors (always active when `redact_pii=True`, including strict mode).
    if redact_pii:
        for m in _CARD_CANDIDATE_RE.finditer(text):
            raw = m.group(0)
            if luhn_check(raw):
                candidates.append(Finding("WD-PII-CARD", "card", "CARD", m.start(), m.end(), raw))

        for m in _EMAIL_RE.finditer(text):
            val = m.group(1)
            low = val.lower()
            if low.endswith(_IMAGE_AT_SUFFIXES):
                continue
            candidates.append(
                Finding(
                    "WD-PII-EMAIL",
                    "email",
                    "EMAIL",
                    m.start(1),
                    m.end(1),
                    val,
                    restorable=(source_trust != "untrusted_external"),
                    source_trust=source_trust,
                )
            )

        for regex in (_INTL_PHONE_RE, _CN_PHONE_RE, _US_PHONE_RE):
            for m in regex.finditer(text):
                raw = m.group(1)
                digits_only = re.sub(r"\D", "", raw)
                if 10 <= len(digits_only) <= 15:
                    candidates.append(
                        Finding(
                            "WD-PII-PHONE",
                            "phone",
                            "PHONE",
                            m.start(1),
                            m.end(1),
                            raw,
                            restorable=(source_trust != "untrusted_external"),
                            source_trust=source_trust,
                        )
                    )

    # Resolve overlaps deterministically:
    # known secrets first, then credential/URL rules, then PII, then longer spans.
    _RULE_PRIORITY = {
        "WD-PII-EMAIL": 2,
        "WD-PII-PHONE": 2,
        "WD-PII-CARD": 2,
    }
    candidates.sort(
        key=lambda f: (
            0 if f.known_secret else _RULE_PRIORITY.get(f.rule_id, 1),
            -(f.end - f.start),
            f.start,
        )
    )
    selected: list[Finding] = []
    occupied: list[tuple[int, int]] = list(protected)
    for f in candidates:
        if f.start >= f.end:
            continue
        if _overlaps(f.start, f.end, occupied):
            continue
        selected.append(f)
        occupied.append((f.start, f.end))
    selected.sort(key=lambda f: f.start)
    return selected


def detect_hidden_and_injections(text: str) -> list[InboundFinding]:
    """Inspect text for hidden content or prompt-injection indicators without modifying it."""
    if not text:
        return []
    findings: list[InboundFinding] = []

    zw_matches = _ZERO_WIDTH_BIDI_RE.findall(text)
    if zw_matches:
        findings.append(
            InboundFinding(
                rule_id="WD-INB-ZERO-WIDTH",
                severity="medium",
                kind="hidden_chars",
                summary=f"检测到 {len(zw_matches)} 个零宽或双向控制字符",
                digest_sha256=secret_digest(text[:200]),
                count=len(zw_matches),
            )
        )

    comments = _HTML_COMMENT_RE.findall(text)
    if comments:
        inj_in_comment = any(pat.search(c) for c in comments for _, _, pat in _INJECTION_RULES)
        findings.append(
            InboundFinding(
                rule_id="WD-INB-HTML-COMMENT",
                severity="high" if inj_in_comment else "low",
                kind="html_comment",
                summary=(
                    f"检测到 {len(comments)} 段 HTML 注释（其中含可疑指令）"
                    if inj_in_comment
                    else f"检测到 {len(comments)} 段 HTML 注释"
                ),
                digest_sha256=secret_digest("".join(comments)[:200]),
                count=len(comments),
            )
        )

    hidden_blocks = _HIDDEN_HTML_TAG_RE.findall(text)
    if hidden_blocks:
        findings.append(
            InboundFinding(
                rule_id="WD-INB-HIDDEN-HTML",
                severity="high",
                kind="hidden_html",
                summary=f"检测到 {len(hidden_blocks)} 段隐藏 HTML/CSS 文本块",
                digest_sha256=secret_digest("".join(b[1] for b in hidden_blocks)[:200]),
                count=len(hidden_blocks),
            )
        )

    for rule_id, severity, pat in _INJECTION_RULES:
        m = pat.search(text)
        if m:
            findings.append(
                InboundFinding(
                    rule_id=rule_id,
                    severity=severity,
                    kind="prompt_injection",
                    summary=f"检测到疑似提示词注入特征（{rule_id}）",
                    digest_sha256=secret_digest(m.group(0)),
                    count=1,
                )
            )
    return findings


def normalize_hidden_content(text: str) -> tuple[str, dict[str, int], list[InboundFinding]]:
    """Strip zero-width/bidi controls, HTML comments, and hidden HTML/CSS blocks.

    Returns `(normalized_text, stats, findings)`.
    """
    if not text:
        return text, {"stripped_hidden_chars": 0, "stripped_hidden_blocks": 0}, []

    findings = detect_hidden_and_injections(text)
    zw_count = len(_ZERO_WIDTH_BIDI_RE.findall(text))
    cleaned = _ZERO_WIDTH_BIDI_RE.sub("", text)

    comment_count = 0

    def _replace_comment(match: re.Match[str]) -> str:
        nonlocal comment_count
        comment_count += 1
        return " "

    cleaned = _HTML_COMMENT_RE.sub(_replace_comment, cleaned)

    hidden_block_count = 0

    def _replace_hidden(match: re.Match[str]) -> str:
        nonlocal hidden_block_count
        hidden_block_count += 1
        return " [已隔离隐藏内容] "

    cleaned = _HIDDEN_HTML_TAG_RE.sub(_replace_hidden, cleaned)
    stats = {
        "stripped_hidden_chars": zw_count,
        "stripped_hidden_blocks": comment_count + hidden_block_count,
    }
    return cleaned, stats, findings

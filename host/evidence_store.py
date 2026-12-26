"""Retained tool results for oversized tool output.

Replacing a huge tool result with a bare truncation breaks the model's input: it gets half
a JSON document and no way to ask for the rest. This store keeps the full serialized result
on disk and hands the model a structural summary plus an evidence id it can page through.

Kept in the host data dir (never the sandbox) and pruned by age, so a long-running install
cannot grow without bound.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Iterable

_EVIDENCE_RE = re.compile(r"^ev_[A-Za-z0-9]{8,40}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_RECENT_PUT_CACHE_MAX = 32
_RECENT_PUT_TTL_SECONDS = 30.0
_RECENT_PUT_MAX_ENTRY_BYTES = 256 * 1024
_RECENT_PUT_MAX_TOTAL_BYTES = 4 * 1024 * 1024
_MAX_AGE_SECONDS = 7 * 24 * 3600
_MAX_FILES_PER_RUN = 200
DEFAULT_EVIDENCE_TTL_SECONDS = _MAX_AGE_SECONDS
_MAX_PATH_CHARS = 512
_MAX_TOOL_CHARS = 120
_MAX_KIND_CHARS = 64
_MAX_SOURCE_CALL_ID_CHARS = 160
_MAX_RETAIN_REASON_CHARS = 240
_MAX_TAG_COUNT = 16
_MAX_TAG_CHARS = 64
_RUN_LOCKS = tuple(threading.RLock() for _ in range(128))


def run_lock(run_id: str):
    return _RUN_LOCKS[hash(str(run_id).casefold()) % len(_RUN_LOCKS)]


def serialized_run(method):
    @wraps(method)
    def locked(self, run_id, *args, **kwargs):
        with run_lock(run_id):
            return method(self, run_id, *args, **kwargs)
    return locked

_RECORD_META_KEYS = frozenset(
    {
        "evidence_id",
        "tool",
        "created_at",
        "chars",
        "sha256",
        "kind",
        "tags",
        "source_call_id",
        "expires_at",
        "retained",
        "retain_reason",
        "payload",
    }
)

_SAFE_EXACT_PLACEHOLDERS = frozenset(
    {
        "",
        "redacted",
        "[redacted]",
        "[masked]",
        "<redacted>",
        "<masked>",
        "masked",
        "hidden",
        "omitted",
        "null",
        "none",
        "true",
        "false",
        "undefined",
    }
)

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "pass",
        "secret",
        "secret_key",
        "client_secret",
        "api_key",
        "apikey",
        "passphrase",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "token",
        "bearer",
        "authorization",
        "cookie",
        "cookies",
        "set_cookie",
        "cvv",
        "card_cvv",
        "private_key",
        "privatekey",
        "otp",
        "totp",
        "verification_code",
        "csrf",
        "csrf_token",
        "xsrf_token",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_pwd",
    "_secret",
    "_secret_key",
    "_client_secret",
    "_api_key",
    "_apikey",
    "_passphrase",
    "_access_token",
    "_refresh_token",
    "_id_token",
    "_auth_token",
    "_authorization",
    "_cookie",
    "_cookies",
    "_cvv",
    "_private_key",
    "_otp",
    "_totp",
    "_verification_code",
    "_csrf",
    "_csrf_token",
    "_xsrf_token",
)
_SENSITIVE_KEY_PREFIXES = ("password_", "passwd_", "secret_", "passphrase_")

_SECRET_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(\botpauth://)[^\s\"'<>]+"), r"\1[redacted]"),
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization\s*[:=]\s*)Basic\s+[A-Za-z0-9+/]{8,}={0,2}"
        ),
        r"\1[redacted]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[redacted]"),
    (re.compile(r"(?i)\b(?:sk|pk|rk|gh[pousr]|glpat|xox[baprs])[-_A-Za-z0-9]{8,}\b"), "[redacted]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted]"),
    # Bound scheme/userinfo lengths so a long non-URL string cannot trigger quadratic backtracking.
    (
        re.compile(r"(?i)([a-z][a-z0-9+.-]{0,15}://[^/\s:@]{1,128}:)[^@\s/]{1,256}@"),
        r"\1[redacted]@",
    ),
)

_SECRET_KEY_WORDS = (
    r"proxy[_-]?authorization|api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"auth[_-]?token|password|passwd|pwd|secret[_-]?key|client[_-]?secret|secret|"
    r"token|authorization|passphrase|cookie|set[_-]?cookie|cvv|private[_-]?key|otp|totp|"
    r"csrf[_-]?token|xsrf[_-]?token|csrf|xsrf"
)
_QUOTED_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?P<prefix>[\"']?(?:" + _SECRET_KEY_WORDS + r")[\"']?\s*[:=：]\s*)"
    r"(?P<quote>[\"'])(?P<value>.*?)(?P=quote)"
)
_UNQUOTED_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(?P<prefix>(?<![A-Za-z0-9_-])(?:" + _SECRET_KEY_WORDS + r")\s*[:=：]\s*)"
    r"(?P<value>[^\s,;，。&]+)"
)
_CN_SECRET_ASSIGN_RE = re.compile(
    r"(?P<prefix>(?:密码|口令|密钥|令牌|验证码)\s*[:=：]\s*)(?P<value>[^\s,;，。]+)"
)
_HEADER_LINE_RE = re.compile(
    r"(?im)(?P<prefix>\b(?:(?:set-)?cookie|(?:proxy-)?authorization)[ \t]*:[ \t]*)[^\r\n]+"
)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_text(value: Any, max_len: int) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return text[:max_len]


def _looks_safe_placeholder(raw: str) -> bool:
    text = str(raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        text = text[1:-1].strip()
    if text.lower() in _SAFE_EXACT_PLACEHOLDERS:
        return True
    if re.fullmatch(r"\{\{(?:vault|cred):[A-Za-z0-9_.:-]{1,160}\}\}", text, re.IGNORECASE):
        return True
    if re.fullmatch(
        r"[\[<](?:redacted|masked|hidden|omitted|secret|password|passwd|token|"
        r"api[_-]?key|credential|credentials)[\]>]",
        text,
        re.IGNORECASE,
    ):
        return True
    if re.fullmatch(r"(?:vault|cred)_[A-Za-z0-9_-]{4,}", text, re.IGNORECASE):
        return True
    if re.fullmatch(r"[*•…]{3,}", text):
        return True
    return False


def _is_sensitive_key(key: Any) -> bool:
    raw = str(key or "")
    norm = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", raw).lower().replace("-", "_").strip()
    if norm in _SENSITIVE_KEY_EXACT:
        return True
    if norm.startswith(_SENSITIVE_KEY_PREFIXES):
        return True
    return norm.endswith(_SENSITIVE_KEY_SUFFIXES)


def _build_secret_replacements(secret_pairs: Iterable[tuple[str, str]] | None) -> list[tuple[str, str]]:
    if not secret_pairs:
        return []
    replacements: list[tuple[str, str]] = []
    seen: set[str] = set()
    for pair in secret_pairs:
        try:
            entry_id, secret = pair
        except (TypeError, ValueError):
            continue
        secret_text = str(secret or "")
        if len(secret_text) < 4:
            continue
        token = f"{{{{vault:{entry_id}}}}}" if entry_id else "{{vault:redacted}}"
        variants = (
            secret_text,
            urllib.parse.quote(secret_text, safe=""),
            urllib.parse.quote_plus(secret_text),
            json.dumps(secret_text, ensure_ascii=False)[1:-1],
            json.dumps(secret_text, ensure_ascii=True)[1:-1],
            base64.b64encode(secret_text.encode("utf-8")).decode("ascii"),
        )
        for variant in variants:
            if len(variant) >= 4 and variant not in seen:
                seen.add(variant)
                replacements.append((variant, token))
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    return replacements


def _redact_quoted_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if _looks_safe_placeholder(value):
        return match.group(0)
    quote = match.group("quote")
    return f"{match.group('prefix')}{quote}[redacted]{quote}"


def _redact_unquoted_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if _looks_safe_placeholder(value):
        return match.group(0)
    return f"{match.group('prefix')}[redacted]"


def _redact_text(text: str, replacements: list[tuple[str, str]]) -> str:
    out = text
    for needle, token in replacements:
        if needle in out:
            out = out.replace(needle, token)
    lowered = out.lower()
    if "cookie" in lowered or "authorization" in lowered:
        out = _HEADER_LINE_RE.sub(r"\g<prefix>[redacted]", out)
    if "otpauth://" in lowered:
        out = _SECRET_TOKEN_PATTERNS[0][0].sub(_SECRET_TOKEN_PATTERNS[0][1], out)
    if "authorization" in lowered and "bearer" in lowered:
        out = _SECRET_TOKEN_PATTERNS[1][0].sub(_SECRET_TOKEN_PATTERNS[1][1], out)
    if "authorization" in lowered and "basic" in lowered:
        out = _SECRET_TOKEN_PATTERNS[2][0].sub(_SECRET_TOKEN_PATTERNS[2][1], out)
    if "bearer" in lowered:
        out = _SECRET_TOKEN_PATTERNS[3][0].sub(_SECRET_TOKEN_PATTERNS[3][1], out)
    if "eyj" in lowered:
        out = _SECRET_TOKEN_PATTERNS[4][0].sub(_SECRET_TOKEN_PATTERNS[4][1], out)
    if any(
        marker in lowered
        for marker in ("sk-", "pk-", "rk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "glpat", "xox")
    ):
        out = _SECRET_TOKEN_PATTERNS[5][0].sub(_SECRET_TOKEN_PATTERNS[5][1], out)
    if "AKIA" in out:
        out = _SECRET_TOKEN_PATTERNS[6][0].sub(_SECRET_TOKEN_PATTERNS[6][1], out)
    if "://" in out:
        out = _SECRET_TOKEN_PATTERNS[7][0].sub(_SECRET_TOKEN_PATTERNS[7][1], out)
    out = _QUOTED_SECRET_ASSIGN_RE.sub(_redact_quoted_assignment, out)
    out = _UNQUOTED_SECRET_ASSIGN_RE.sub(_redact_unquoted_assignment, out)
    out = _CN_SECRET_ASSIGN_RE.sub(_redact_unquoted_assignment, out)
    return out


def _redact_sensitive_subtree(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value if _looks_safe_placeholder(value) else "[redacted]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            redacted_key = _redact_text(str(key), replacements)
            out[redacted_key] = _redact_sensitive_subtree(item, replacements)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_sensitive_subtree(v, replacements) for v in value]
    return "[redacted]"


def redact_evidence_value(
    value: Any,
    *,
    secret_pairs: Iterable[tuple[str, str]] | None = None,
) -> Any:
    """Return a JSON-safe copy with credential-shaped values removed.

    The redactor is deliberately conservative for normal payloads: it only rewrites
    sensitive object keys, well-known token shapes, and known vault/provider secrets.
    Structured references and structural summaries never depend on secret values.
    """
    replacements = _build_secret_replacements(secret_pairs)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _redact_text(node, replacements)
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            sensitive_pair = any(
                str(key).casefold() == "name" and isinstance(item, str) and _is_sensitive_key(item)
                for key, item in node.items()
            )
            for key, item in node.items():
                key_text = str(key)
                redacted_key = _redact_text(key_text, replacements)
                if _is_sensitive_key(key_text) or (sensitive_pair and key_text.casefold() == "value"):
                    out[redacted_key] = _redact_sensitive_subtree(item, replacements)
                else:
                    out[redacted_key] = _walk(item)
            return out
        if isinstance(node, (list, tuple)):
            return [_walk(item) for item in node]
        return node

    return _walk(value)


def _clean_tags(tags: Iterable[Any] | str | None, *, secret_pairs: Iterable[tuple[str, str]] | None = None) -> list[str]:
    if tags is None:
        raw_items: list[Any] = []
    elif isinstance(tags, str):
        raw_items = re.split(r"[,，\n]+", tags)
    elif isinstance(tags, (list, tuple, set)):
        raw_items = list(tags)
    elif hasattr(tags, "__iter__"):
        raw_items = list(tags)
    else:
        raw_items = [tags]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        clean = _clean_text(redact_evidence_value(str(item or ""), secret_pairs=secret_pairs), _MAX_TAG_CHARS)
        if not clean or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
        if len(out) >= _MAX_TAG_COUNT:
            break
    return out


def build_evidence_ref(
    run_id: str,
    evidence_id: str,
    *,
    tool: str = "",
    created_at: float = 0.0,
    chars: int = 0,
    sha256: str = "",
    kind: str = "tool",
    tags: Iterable[str] | None = None,
    source_call_id: str = "",
    expires_at: float | None = None,
    retained: bool = False,
) -> dict[str, Any]:
    """Build the stable, payload-free reference shared across APIs and citations."""
    expires = _coerce_float(expires_at)
    if expires is None:
        expires = float(created_at) + _MAX_AGE_SECONDS
    return {
        "run_id": str(run_id),
        "evidence_id": str(evidence_id),
        "tool": _clean_text(tool, _MAX_TOOL_CHARS),
        "created_at": float(created_at),
        "chars": int(chars),
        "sha256": str(sha256 or ""),
        "kind": _clean_text(kind, _MAX_KIND_CHARS) or "tool",
        "tags": list(tags or []),
        "source_call_id": _clean_text(source_call_id, _MAX_SOURCE_CALL_ID_CHARS),
        "expires_at": expires,
        "retained": bool(retained),
    }


def _extract_payload(record: Any) -> Any:
    if isinstance(record, dict):
        if "payload" in record:
            return record["payload"]
        if any(key in record for key in ("evidence_id", "sha256", "created_at", "chars")):
            return None
        return record
    return record


def _serialize_payload(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _payload_sha256(serialized: str) -> str:
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _validate_path(path: Any) -> str:
    text = "" if path is None else str(path)
    if len(text) > _MAX_PATH_CHARS or "\x00" in text:
        raise ValueError("非法的路径")
    if "\\" in text:
        raise ValueError("非法的路径")
    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError("非法的路径")
    if any(part in (".", "..") for part in normalized.split("/")):
        raise ValueError("非法的路径")
    if any(part in (".", "..") for part in text.split(".")):
        raise ValueError("非法的路径")
    return text


def _safe_run_dir(root: Path, run_id: str) -> Path:
    """Resolve the per-run directory, refusing anything that could escape `root`."""
    raw = "" if run_id is None else str(run_id)
    if not _RUN_ID_RE.fullmatch(raw):
        raise ValueError("非法的 run_id")
    root_resolved = Path(root).resolve()
    candidate = root_resolved / raw
    if candidate.is_symlink():
        raise ValueError("非法的 run_id")
    target = candidate.resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError:
        raise ValueError("非法的 run_id") from None
    if target == root_resolved or target.parent != root_resolved:
        raise ValueError("非法的 run_id")
    return target


def summarize(value: Any, *, depth: int = 0, max_keys: int = 24) -> Any:
    """Describe the shape of a value without reproducing it.

    For a HAR-like structure the model needs to know "network.entries has 120 items, each
    about 400 chars" far more than it needs the bytes themselves.
    """
    if depth >= 3:
        return _describe_scalar(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= max_keys:
                out["…"] = f"还有 {len(value) - max_keys} 个键未列出"
                break
            out[str(k)] = summarize(v, depth=depth + 1, max_keys=max_keys)
        return out
    if isinstance(value, list):
        if not value:
            return {"type": "array", "length": 0}
        sizes = [len(json.dumps(item, ensure_ascii=False)) for item in value[:50]]
        return {
            "type": "array",
            "length": len(value),
            "item_chars_avg": round(sum(sizes) / len(sizes)) if sizes else 0,
            "first_item": summarize(value[0], depth=depth + 1, max_keys=max_keys),
        }
    return _describe_scalar(value)


def _describe_scalar(value: Any) -> Any:
    if isinstance(value, str):
        return {"type": "string", "chars": len(value)}
    if isinstance(value, bool):
        return {"type": "bool"}
    if isinstance(value, (int, float)):
        return {"type": "number"}
    if value is None:
        return {"type": "null"}
    return {"type": type(value).__name__}


def _dig(value: Any, path: str) -> Any:
    """Walk a dotted path with numeric list indexes, e.g. `network.entries.3`."""
    node, _ = _dig_with_sensitivity(value, path)
    return node


def _dig_with_sensitivity(
    value: Any,
    path: str,
    *,
    replacements: list[tuple[str, str]] | None = None,
) -> tuple[Any, bool]:
    """Walk a dotted path and also report whether any traversed ancestor key is sensitive.

    Refuses to traverse dict keys whose raw name would be rewritten by `_redact_text`,
    preventing callers from probing raw secret dict keys as an existence oracle.
    """
    cur = value
    sensitive = False
    if not path:
        return cur, False
    reps = replacements or []
    for part in path.split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(f"路径不存在：{part}")
            if _redact_text(part, reps) != part:
                raise KeyError(f"路径不存在：{part}")
            if not sensitive:
                if _is_sensitive_key(part):
                    sensitive = True
                elif part.casefold() == "value" and any(
                    str(k).casefold() == "name" and isinstance(v, str) and _is_sensitive_key(v)
                    for k, v in cur.items()
                ):
                    sensitive = True
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                idx = int(part)
            except ValueError as exc:
                raise KeyError(f"列表索引必须是数字：{part}") from exc
            if idx < 0 or idx >= len(cur):
                raise KeyError(f"索引越界：{part}（长度 {len(cur)}）")
            cur = cur[idx]
        else:
            raise KeyError(f"路径无法继续深入：{part}（当前是 {type(cur).__name__}）")
    return cur, sensitive


def _normalize_secret_pairs_set(
    pairs: Iterable[tuple[str, str]] | None,
) -> frozenset[tuple[str, str]]:
    if not pairs:
        return frozenset()
    out: set[tuple[str, str]] = set()
    for pair in pairs:
        try:
            a, b = pair
        except (TypeError, ValueError):
            continue
        sb = str(b or "")
        if sb:
            out.add((str(a or ""), sb))
    return frozenset(out)


class EvidenceStore:
    """Stores oversized tool results and serves pages of them back to the agent."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._retention_cache: dict[str, tuple[float, int, bool, float]] = {}
        self._recent_put_lock = threading.Lock()
        self._recent_put_cache: dict[
            tuple[str, str],
            tuple[
                Path,
                tuple[int, int, int, int],
                float,
                dict[str, Any],
                Any,
                frozenset[tuple[str, str]],
                float,
                int,
            ],
        ] = {}
        self._recent_put_bytes = 0

    def _evict_expired_recent_puts_locked(self, now_mono: float) -> None:
        expired = [
            k
            for k, v in self._recent_put_cache.items()
            if (now_mono - v[6]) > _RECENT_PUT_TTL_SECONDS
        ]
        for k in expired:
            removed = self._recent_put_cache.pop(k, None)
            if removed is not None:
                self._recent_put_bytes = max(0, self._recent_put_bytes - removed[7])

    def pop_recent_put(
        self, run_id: str, evidence_id: str
    ) -> tuple[Path, tuple[int, int, int, int], float, dict[str, Any], Any, frozenset[tuple[str, str]]] | None:
        now_mono = time.monotonic()
        with self._recent_put_lock:
            self._evict_expired_recent_puts_locked(now_mono)
            entry = self._recent_put_cache.pop((str(run_id), str(evidence_id)), None)
            if entry is None:
                return None
            self._recent_put_bytes = max(0, self._recent_put_bytes - entry[7])
            return entry[:6]

    def get_recent_put(
        self, run_id: str, evidence_id: str
    ) -> tuple[Path, tuple[int, int, int, int], float, dict[str, Any], Any, frozenset[tuple[str, str]]] | None:
        now_mono = time.monotonic()
        with self._recent_put_lock:
            self._evict_expired_recent_puts_locked(now_mono)
            entry = self._recent_put_cache.get((str(run_id), str(evidence_id)))
            return entry[:6] if entry is not None else None

    def _drop_recent_put(self, run_id: str, evidence_id: str | None = None) -> None:
        rid = str(run_id)
        with self._recent_put_lock:
            if evidence_id is not None:
                removed = self._recent_put_cache.pop((rid, str(evidence_id)), None)
                if removed is not None:
                    self._recent_put_bytes = max(0, self._recent_put_bytes - removed[7])
            else:
                for key in [k for k in self._recent_put_cache if k[0] == rid]:
                    removed = self._recent_put_cache.pop(key, None)
                    if removed is not None:
                        self._recent_put_bytes = max(0, self._recent_put_bytes - removed[7])

    def _run_dir(self, run_id: str) -> Path:
        return _safe_run_dir(self.root, run_id)

    def _evidence_path(self, run_id: str, evidence_id: str) -> Path:
        if not isinstance(evidence_id, str) or not _EVIDENCE_RE.fullmatch(evidence_id):
            raise ValueError("非法的 evidence_id")
        run_dir = self._run_dir(run_id)
        candidate = run_dir / f"{evidence_id}.json"
        if candidate.is_symlink():
            raise ValueError("非法的证据路径")
        resolved = candidate.resolve()
        run_dir_resolved = run_dir.resolve()
        try:
            resolved.relative_to(run_dir_resolved)
        except ValueError:
            raise ValueError("非法的证据路径") from None
        if resolved.parent != run_dir_resolved:
            raise ValueError("非法的证据路径")
        return candidate

    @staticmethod
    def _write_json_atomic(fp: Path, record: dict[str, Any]) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{fp.stem}.", suffix=".tmp", dir=str(fp.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, fp)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @serialized_run
    def put_with_record(
        self,
        run_id: str,
        payload: Any,
        *,
        tool: str,
        kind: str = "tool",
        tags: Iterable[str] | None = None,
        source_call_id: str = "",
        expires_at: float | None = None,
        retained: bool = False,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], Any]:
        """Persist one oversized result and return `(model_ref, redacted_record, summary)`."""
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        ev_id = f"ev_{uuid.uuid4().hex[:16]}"
        pairs = list(secret_pairs) if secret_pairs is not None else None
        clean_payload = redact_evidence_value(payload, secret_pairs=pairs)
        serialized = _serialize_payload(clean_payload)
        created_at = time.time()
        expires = _coerce_float(expires_at)
        if expires is None:
            expires = created_at + _MAX_AGE_SECONDS
        clean_tool = _clean_text(
            redact_evidence_value(str(tool or ""), secret_pairs=pairs), _MAX_TOOL_CHARS
        ) or "tool"
        clean_kind = _clean_text(
            redact_evidence_value(str(kind or ""), secret_pairs=pairs), _MAX_KIND_CHARS
        ) or "tool"
        clean_tags = _clean_tags(tags, secret_pairs=pairs)
        clean_source_call = _clean_text(
            redact_evidence_value(str(source_call_id or ""), secret_pairs=pairs),
            _MAX_SOURCE_CALL_ID_CHARS,
        )
        record = {
            "evidence_id": ev_id,
            "tool": clean_tool,
            "created_at": created_at,
            "chars": len(serialized),
            "sha256": _payload_sha256(serialized),
            "payload": clean_payload,
            "kind": clean_kind,
            "tags": clean_tags,
            "source_call_id": clean_source_call,
            "expires_at": expires,
            "retained": bool(retained),
            "retain_reason": "",
        }
        fp = run_dir / f"{ev_id}.json"
        self._write_json_atomic(fp, record)
        self._retention_cache.pop(str(fp), None)
        summary = summarize(clean_payload)
        try:
            st = fp.stat()
            mtime = float(st.st_mtime)
            file_size = int(st.st_size)
            stat_key = (st.st_dev, st.st_ino, st.st_mtime_ns, file_size)
            self._retention_cache[str(fp)] = (mtime, file_size, bool(retained), float(expires))
            pairs_set = _normalize_secret_pairs_set(pairs)
            # Store ONLY lightweight metadata (never raw `payload`) + precomputed `summary`
            # so multi-MB tool outputs are never pinned in RAM.
            light_meta = {k: v for k, v in record.items() if k != "payload"}
            summary_bytes = len(json.dumps(summary, ensure_ascii=False)) + 512
            if summary_bytes <= _RECENT_PUT_MAX_ENTRY_BYTES:
                now_mono = time.monotonic()
                cache_key = (str(run_id), ev_id)
                with self._recent_put_lock:
                    self._evict_expired_recent_puts_locked(now_mono)
                    prev = self._recent_put_cache.pop(cache_key, None)
                    if prev is not None:
                        self._recent_put_bytes = max(0, self._recent_put_bytes - prev[7])
                    while self._recent_put_cache and (
                        len(self._recent_put_cache) >= _RECENT_PUT_CACHE_MAX
                        or (self._recent_put_bytes + summary_bytes) > _RECENT_PUT_MAX_TOTAL_BYTES
                    ):
                        oldest_key = next(iter(self._recent_put_cache))
                        removed = self._recent_put_cache.pop(oldest_key, None)
                        if removed is not None:
                            self._recent_put_bytes = max(0, self._recent_put_bytes - removed[7])
                    self._recent_put_cache[cache_key] = (
                        fp,
                        stat_key,
                        mtime,
                        light_meta,
                        summary,
                        pairs_set,
                        now_mono,
                        summary_bytes,
                    )
                    self._recent_put_bytes += summary_bytes
        except OSError:
            pass
        self._prune(run_dir)
        evidence_ref = build_evidence_ref(
            run_id,
            ev_id,
            tool=clean_tool,
            created_at=created_at,
            chars=len(serialized),
            sha256=record["sha256"],
            kind=clean_kind,
            tags=clean_tags,
            source_call_id=clean_source_call,
            expires_at=expires,
            retained=bool(retained),
        )
        ref = {
            "truncated": True,
            "evidence_id": ev_id,
            "tool": clean_tool,
            "total_chars": len(serialized),
            "summary": summary,
            "evidence_ref": evidence_ref,
            "hint": (
                "完整结果已保存在服务端。用 result_read(evidence_id, path) 按路径取具体字段，"
                "例如 path='network.entries.3'；先用 summary 判断该取哪一块，不要整份读取。"
            ),
        }
        return ref, record, summary

    @serialized_run
    def put(
        self,
        run_id: str,
        payload: Any,
        *,
        tool: str,
        kind: str = "tool",
        tags: Iterable[str] | None = None,
        source_call_id: str = "",
        expires_at: float | None = None,
        retained: bool = False,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Persist one oversized result and return the reference the model receives."""
        ref, _record, _summary = self.put_with_record(
            run_id,
            payload,
            tool=tool,
            kind=kind,
            tags=tags,
            source_call_id=source_call_id,
            expires_at=expires_at,
            retained=retained,
            secret_pairs=secret_pairs,
        )
        return ref

    def _ref_from_record(
        self,
        run_id: str,
        evidence_id: str,
        record: Any,
        clean_payload: Any,
        fallback_mtime: float,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
        *,
        reuse_stored_digest: bool = False,
    ) -> dict[str, Any]:
        meta = record if isinstance(record, dict) and "payload" in record else {}
        created_at = _coerce_float(meta.get("created_at"))
        if created_at is None or created_at <= 0:
            created_at = fallback_mtime
        stored_chars = meta.get("chars")
        stored_sha = meta.get("sha256")
        if (
            reuse_stored_digest
            and isinstance(stored_chars, int)
            and not isinstance(stored_chars, bool)
            and stored_chars >= 0
            and isinstance(stored_sha, str)
            and _SHA256_HEX_RE.fullmatch(stored_sha)
        ):
            chars = stored_chars
            sha256 = stored_sha
        else:
            effective_payload = (
                clean_payload
                if clean_payload is not None
                else redact_evidence_value(_extract_payload(record), secret_pairs=secret_pairs)
            )
            serialized = _serialize_payload(effective_payload)
            chars = len(serialized)
            sha256 = _payload_sha256(serialized)
        expires_at = _coerce_float(meta.get("expires_at"))
        if expires_at is None:
            expires_at = created_at + _MAX_AGE_SECONDS
        return build_evidence_ref(
            run_id,
            evidence_id,
            tool=_clean_text(
                redact_evidence_value(str(meta.get("tool") or ""), secret_pairs=secret_pairs),
                _MAX_TOOL_CHARS,
            ),
            created_at=created_at,
            chars=chars,
            sha256=sha256,
            kind=_clean_text(
                redact_evidence_value(str(meta.get("kind") or "tool"), secret_pairs=secret_pairs),
                _MAX_KIND_CHARS,
            ) or "tool",
            tags=_clean_tags(meta.get("tags"), secret_pairs=secret_pairs),
            source_call_id=_clean_text(
                redact_evidence_value(
                    str(meta.get("source_call_id") or ""), secret_pairs=secret_pairs
                ),
                _MAX_SOURCE_CALL_ID_CHARS,
            ),
            expires_at=expires_at,
            retained=bool(meta.get("retained", False)),
        )

    @serialized_run
    def read(
        self,
        run_id: str,
        evidence_id: str,
        *,
        path: str = "",
        offset: int = 0,
        limit: int = 8000,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        path = _validate_path(path)
        fp = self._evidence_path(run_id, evidence_id)
        if not fp.is_file():
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        record = json.loads(fp.read_text(encoding="utf-8"))
        mtime = float(fp.stat().st_mtime)
        retained, expires_at = self._retention_state(record, mtime)
        if not retained and expires_at <= time.time():
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        pairs = list(secret_pairs) if secret_pairs is not None else None
        replacements = _build_secret_replacements(pairs)
        raw_payload = _extract_payload(record)
        full_redacted_payload: Any = None
        reuse_stored_digest = True
        if path:
            try:
                raw_node, is_sensitive = _dig_with_sensitivity(
                    raw_payload, path, replacements=replacements
                )
            except KeyError:
                if "{{vault:" in path or "[redacted]" in path:
                    full_redacted_payload = redact_evidence_value(raw_payload, secret_pairs=pairs)
                    node = _dig(full_redacted_payload, path)
                    if full_redacted_payload != raw_payload:
                        reuse_stored_digest = False
                else:
                    raise
            else:
                if is_sensitive:
                    node = _redact_sensitive_subtree(raw_node, replacements)
                else:
                    node = redact_evidence_value(raw_node, secret_pairs=pairs)
                if node != raw_node:
                    reuse_stored_digest = False
        else:
            full_redacted_payload = redact_evidence_value(raw_payload, secret_pairs=pairs)
            node = full_redacted_payload
            if full_redacted_payload != raw_payload:
                reuse_stored_digest = False
        if isinstance(node, str):
            text = node
        else:
            text = json.dumps(node, ensure_ascii=False, indent=2)
        total = len(text)
        start = max(0, int(offset or 0))
        span = max(1, min(int(limit or 8000), 40000))
        chunk = text[start : start + span]
        result: dict[str, Any] = {
            "evidence_id": evidence_id,
            "path": path,
            "offset": start,
            "returned_chars": len(chunk),
            "total_chars": total,
            "content": chunk,
            "evidence_ref": self._ref_from_record(
                run_id,
                evidence_id,
                record,
                full_redacted_payload,
                mtime,
                secret_pairs=pairs,
                reuse_stored_digest=reuse_stored_digest,
            ),
        }
        if start + len(chunk) < total:
            result["next_offset"] = start + len(chunk)
            result["note"] = f"还有 {total - start - len(chunk)} 字符，继续读取请用 offset={start + len(chunk)}。"
        return result

    def load_record(self, run_id: str, evidence_id: str) -> tuple[Path, Any, float] | None:
        fp = self._evidence_path(run_id, evidence_id)
        if not fp.is_file():
            return None
        try:
            record = json.loads(fp.read_text(encoding="utf-8"))
            mtime = fp.stat().st_mtime
        except (OSError, ValueError):
            return None
        return fp, record, mtime

    def iter_records(self, run_id: str) -> list[tuple[Path, Any, float]]:
        run_dir = self._run_dir(run_id)
        if not run_dir.is_dir():
            return []
        records: list[tuple[Path, Any, float]] = []
        for fp in sorted(run_dir.glob("ev_*.json")):
            evidence_id = fp.stem
            if not _EVIDENCE_RE.fullmatch(evidence_id):
                continue
            try:
                if fp.is_symlink():
                    continue
                resolved = fp.resolve()
                resolved.relative_to(run_dir.resolve())
                if resolved.parent != run_dir.resolve():
                    continue
                mtime = fp.stat().st_mtime
                raw = json.loads(fp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            records.append((fp, raw, mtime))
        return records

    @serialized_run
    def update_metadata(
        self,
        run_id: str,
        evidence_id: str,
        *,
        tool: str | None = None,
        kind: str | None = None,
        tags: Iterable[str] | None = None,
        source_call_id: str | None = None,
        expires_at: float | None = None,
        retained: bool | None = None,
        retain_reason: str | None = None,
    ) -> dict[str, Any]:
        fp = self._evidence_path(run_id, evidence_id)
        if not fp.is_file():
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        raw = json.loads(fp.read_text(encoding="utf-8"))
        mtime = fp.stat().st_mtime
        clean_payload = redact_evidence_value(_extract_payload(raw))
        ref = self._ref_from_record(run_id, evidence_id, raw, clean_payload, mtime)
        record: dict[str, Any] = dict(raw) if isinstance(raw, dict) and "payload" in raw else {}
        record.update(
            {
                "evidence_id": evidence_id,
                "tool": ref["tool"],
                "created_at": ref["created_at"],
                "chars": ref["chars"],
                "sha256": ref["sha256"],
                "payload": clean_payload,
                "kind": ref["kind"],
                "tags": ref["tags"],
                "source_call_id": ref["source_call_id"],
                "expires_at": ref["expires_at"],
                "retained": ref["retained"],
                "retain_reason": _clean_text(
                    redact_evidence_value(str(
                        (raw.get("retain_reason") if isinstance(raw, dict) else "") or ""
                    )),
                    _MAX_RETAIN_REASON_CHARS,
                ),
            }
        )
        if tool is not None:
            record["tool"] = _clean_text(redact_evidence_value(str(tool)), _MAX_TOOL_CHARS) or "tool"
        if kind is not None:
            record["kind"] = _clean_text(redact_evidence_value(str(kind)), _MAX_KIND_CHARS) or "tool"
        if tags is not None:
            record["tags"] = _clean_tags(tags)
        if source_call_id is not None:
            record["source_call_id"] = _clean_text(
                redact_evidence_value(str(source_call_id)), _MAX_SOURCE_CALL_ID_CHARS
            )
        if expires_at is not None:
            expires = _coerce_float(expires_at)
            if expires is not None:
                record["expires_at"] = expires
        if retained is not None:
            record["retained"] = bool(retained)
        if retain_reason is not None:
            record["retain_reason"] = _clean_text(
                redact_evidence_value(str(retain_reason)), _MAX_RETAIN_REASON_CHARS
            )
        self._write_json_atomic(fp, record)
        self._retention_cache.pop(str(fp), None)
        self._drop_recent_put(run_id, evidence_id)
        return record

    @serialized_run
    def save_record(self, run_id: str, evidence_id: str, record: dict[str, Any]) -> tuple[dict[str, Any], float]:
        """Validate, normalize and atomically persist a full evidence record."""
        fp = self._evidence_path(run_id, evidence_id)
        if not fp.is_file():
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        clean_payload = redact_evidence_value(_extract_payload(record))
        serialized = _serialize_payload(clean_payload)
        created_at = _coerce_float(record.get("created_at"))
        if created_at is None or created_at <= 0:
            created_at = time.time()
        expires_at = _coerce_float(record.get("expires_at"))
        if expires_at is None:
            expires_at = created_at + _MAX_AGE_SECONDS
        normalized = dict(record) if isinstance(record, dict) else {}
        normalized.update(
            {
                "evidence_id": evidence_id,
                "tool": _clean_text(redact_evidence_value(str(record.get("tool") or "")), _MAX_TOOL_CHARS) or "unknown",
                "created_at": created_at,
                "chars": len(serialized),
                "sha256": _payload_sha256(serialized),
                "payload": clean_payload,
                "kind": _clean_text(redact_evidence_value(str(record.get("kind") or "")), _MAX_KIND_CHARS) or "tool",
                "tags": _clean_tags(record.get("tags")),
                "source_call_id": _clean_text(
                    redact_evidence_value(str(record.get("source_call_id") or "")),
                    _MAX_SOURCE_CALL_ID_CHARS,
                ),
                "expires_at": expires_at,
                "retained": bool(record.get("retained", False)),
                "retain_reason": _clean_text(
                    redact_evidence_value(str(record.get("retain_reason") or "")),
                    _MAX_RETAIN_REASON_CHARS,
                ),
            }
        )
        self._write_json_atomic(fp, normalized)
        self._retention_cache.pop(str(fp), None)
        self._drop_recent_put(run_id, evidence_id)
        return normalized, fp.stat().st_mtime

    @serialized_run
    def delete_evidence(self, run_id: str, evidence_id: str) -> bool:
        fp = self._evidence_path(run_id, evidence_id)
        self._retention_cache.pop(str(fp), None)
        self._drop_recent_put(run_id, evidence_id)
        try:
            fp.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @staticmethod
    def _retention_state(record: Any, mtime: float) -> tuple[bool, float]:
        if isinstance(record, dict) and "payload" in record:
            retained = bool(record.get("retained", False))
            expires_at = _coerce_float(record.get("expires_at"))
            created_at = _coerce_float(record.get("created_at"))
            if expires_at is None:
                expires_at = (created_at if created_at is not None else mtime) + _MAX_AGE_SECONDS
            return retained, expires_at
        return False, mtime + _MAX_AGE_SECONDS

    def _cached_retention(self, fp: Path, mtime: float, size: int) -> tuple[bool, float]:
        key = str(fp)
        cached = self._retention_cache.get(key)
        if cached is not None and cached[0] == mtime and cached[1] == size:
            return cached[2], cached[3]
        record = json.loads(fp.read_text(encoding="utf-8"))
        retained, expires_at = self._retention_state(record, mtime)
        if len(self._retention_cache) >= 512:
            self._retention_cache.clear()
        self._retention_cache[key] = (mtime, size, retained, expires_at)
        return retained, expires_at

    def _prune(self, run_dir: Path) -> None:
        now = time.time()
        cutoff = now - _MAX_AGE_SECONDS
        files: list[tuple[Path, float, int]] = []
        try:
            for fp in run_dir.glob("ev_*.json"):
                if fp.is_symlink():
                    continue
                try:
                    stat = fp.stat()
                except OSError:
                    continue
                files.append((fp, float(stat.st_mtime), int(stat.st_size)))
        except OSError:
            return
        if not files:
            return
        survivors: list[tuple[Path, float, int]] = []
        for fp, mtime, size in files:
            if mtime < cutoff:
                try:
                    retained, expires_at = self._cached_retention(fp, mtime, size)
                except (OSError, ValueError):
                    retained, expires_at = False, mtime + _MAX_AGE_SECONDS
                if not retained and expires_at <= now:
                    try:
                        fp.unlink(missing_ok=True)
                        self._retention_cache.pop(str(fp), None)
                        self._drop_recent_put(run_dir.name, fp.stem)
                    except OSError:
                        pass
                    continue
            survivors.append((fp, mtime, size))
        if len(survivors) <= _MAX_FILES_PER_RUN:
            return
        nonretained: list[tuple[Path, float]] = []
        for fp, mtime, size in survivors:
            try:
                retained, _expires_at = self._cached_retention(fp, mtime, size)
            except (OSError, ValueError):
                retained = False
            if not retained:
                nonretained.append((fp, mtime))
        if len(nonretained) <= _MAX_FILES_PER_RUN:
            return
        nonretained.sort(key=lambda item: item[1])
        for fp, _mtime in nonretained[: len(nonretained) - _MAX_FILES_PER_RUN]:
            try:
                fp.unlink(missing_ok=True)
                self._retention_cache.pop(str(fp), None)
                self._drop_recent_put(run_dir.name, fp.stem)
            except OSError:
                pass

    @serialized_run
    def purge_run(self, run_id: str) -> None:
        """Drop everything retained for a run that was deleted."""
        self._drop_recent_put(run_id)
        run_dir = self._run_dir(run_id)
        if not run_dir.is_dir():
            return
        for fp in run_dir.glob("ev_*.json"):
            try:
                if fp.is_symlink():
                    fp.unlink(missing_ok=True)
                    continue
                fp.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            run_dir.rmdir()
        except OSError:
            pass


def __getattr__(name: str) -> Any:
    if name == "EvidenceCenter":
        from .evidence_index import EvidenceCenter

        return EvidenceCenter
    if name == "EvidenceMemory":
        from .evidence_memory import EvidenceMemory

        return EvidenceMemory
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

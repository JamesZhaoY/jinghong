"""Provider API-key rotation pool and error classification helpers."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from typing import Any

import httpx

_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
_RETRYABLE_EXC = (httpx.TimeoutException, httpx.TransportError)

_KEY_ROTATABLE_STATUS = frozenset({401, 402, 403, 408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")
_QUERY_KEY_REDACT_RE = re.compile(r"(?i)((?:api[_-]?key|token|\bkey)=)[^&\s\"']+")
_MAX_ROTATE_KEYS_PER_CALL = 8


class LLMHTTPError(RuntimeError):
    """Structured HTTP error carrying upstream status code for deterministic key-rotation classification."""

    def __init__(self, status_code: int, message: str, error_body: str = "") -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_body = error_body


def _scrub_keys_from_text(text: str, keys: list[str] | tuple[str, ...]) -> str:
    cleaned = _QUERY_KEY_REDACT_RE.sub(r"\1[redacted]", str(text or ""))
    for k in sorted({str(x or "").strip() for x in keys if len(str(x or "").strip()) >= 6}, key=len, reverse=True):
        if k in cleaned:
            cleaned = cleaned.replace(k, "[redacted]")
    return cleaned


def _scrub_exception_keys(exc: Exception, keys: list[str]) -> Exception:
    raw = str(exc)
    cleaned = _scrub_keys_from_text(raw, keys)
    if cleaned == raw:
        return exc
    if isinstance(exc, LLMHTTPError):
        return LLMHTTPError(exc.status_code, cleaned, _scrub_keys_from_text(exc.error_body, keys))
    return RuntimeError(cleaned)


def parse_provider_keys(provider: dict[str, Any]) -> list[str]:
    """Extract deduplicated ordered API keys from `provider['api_keys']` and/or `provider['api_key']`."""
    raw_items: list[str] = []
    api_keys = provider.get("api_keys")
    if isinstance(api_keys, (list, tuple)):
        for item in api_keys:
            for tok in re.split(r"[\r\n,;]+", str(item or "").strip()):
                if tok.strip():
                    raw_items.append(tok.strip())
    single = str(provider.get("api_key") or "").strip()
    if single:
        for tok in re.split(r"[\r\n,;]+", single):
            if tok.strip():
                raw_items.append(tok.strip())
    deduped: list[str] = []
    seen: set[str] = set()
    for k in raw_items:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return deduped


def _extract_rotatable_error(exc: BaseException) -> tuple[bool, int | None]:
    """Return `(should_rotate_key, http_status)` for provider/network failures."""
    if isinstance(exc, LLMHTTPError):
        return exc.status_code in _KEY_ROTATABLE_STATUS, exc.status_code
    if isinstance(exc, _RETRYABLE_EXC):
        return True, None
    m = _HTTP_STATUS_RE.search(str(exc))
    if m:
        code = int(m.group(1))
        return code in _KEY_ROTATABLE_STATUS, code
    return False, None


_QUOTA_EXHAUSTED_MARKERS = (
    "insufficient_quota",
    "credit balance",
    "exceeded your current quota",
    "billing_hard_limit",
    "billing_not_active",
    "余额不足",
    "额度不足",
    "欠费",
)
_RATE_LIMIT_WINDOW_MARKERS = (
    "per minute",
    "per second",
    "requests per",
    "tokens per",
    "rpm",
    "tpm",
)


def _is_quota_exhausted_429(error_text: str) -> bool:
    low = (error_text or "").lower()
    if any(m in low for m in _QUOTA_EXHAUSTED_MARKERS):
        return True
    if "quota exceeded" in low and not any(w in low for w in _RATE_LIMIT_WINDOW_MARKERS):
        return True
    return False


class _KeyRotationPool:
    """Thread-safe round-robin API key rotator with per-key hard/soft error cooldowns."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursors: dict[str, int] = {}
        # (provider_id, key_fp) -> (cooldown_until_monotonic, is_hard_failure)
        self._cooldowns: dict[tuple[str, str], tuple[float, bool]] = {}

    @staticmethod
    def _pool_id(provider: dict[str, Any]) -> str:
        pid = str(provider.get("id") or "").strip()
        if pid:
            return pid
        return f"{provider.get('protocol', '')}|{provider.get('base_url', '')}|{provider.get('model', '')}"

    @staticmethod
    def _key_fp(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    def pick_candidates(
        self,
        provider: dict[str, Any],
        *,
        max_keys: int = _MAX_ROTATE_KEYS_PER_CALL,
        mutate_pool: bool = True,
    ) -> list[str]:
        keys = parse_provider_keys(provider)
        if not keys:
            return [""]
        if len(keys) == 1:
            return [keys[0]]
        if not mutate_pool:
            return keys[: max(1, min(len(keys), max_keys))]
        pid = self._pool_id(provider)
        now = time.monotonic()
        with self._lock:
            start = self._cursors.get(pid, 0) % len(keys)
            self._cursors[pid] = (start + 1) % len(keys)
            ordered = keys[start:] + keys[:start]
            healthy: list[str] = []
            soft_cooling: list[tuple[float, str]] = []
            all_cooling: list[tuple[float, str]] = []
            for k in ordered:
                ck = (pid, self._key_fp(k))
                entry = self._cooldowns.get(ck)
                if entry is not None and entry[0] > now:
                    until, is_hard = entry
                    all_cooling.append((until, k))
                    if not is_hard:
                        soft_cooling.append((until, k))
                else:
                    if ck in self._cooldowns:
                        self._cooldowns.pop(ck, None)
                    healthy.append(k)
            soft_cooling.sort(key=lambda item: item[0])
            all_cooling.sort(key=lambda item: item[0])
            if healthy:
                # Never burn through known-dead hard-failed (401/402/403/quota) keys while healthy keys exist.
                combined = healthy + [k for _, k in soft_cooling]
            else:
                # All keys are cooling: probe only the single earliest-expiring key instead of hammering every dead key.
                combined = [all_cooling[0][1]] if all_cooling else [ordered[0]]
        return combined[: max(1, min(len(combined), max_keys))]

    def mark_failed(
        self,
        provider: dict[str, Any],
        key: str,
        status_code: int | None = None,
        error_text: str = "",
        *,
        mutate_pool: bool = True,
    ) -> float:
        if not key or not mutate_pool:
            return 0.0
        is_quota_exhausted = status_code == 429 and _is_quota_exhausted_429(error_text)
        is_hard = status_code in (401, 402, 403) or is_quota_exhausted
        if is_hard:
            ttl = 300.0
        elif status_code == 429:
            ttl = 60.0
        elif status_code is None or status_code in _RETRYABLE_STATUS:
            ttl = 20.0
        else:
            return 0.0
        pid = self._pool_id(provider)
        with self._lock:
            self._cooldowns[(pid, self._key_fp(key))] = (time.monotonic() + ttl, is_hard)
        return ttl

    def mark_success(self, provider: dict[str, Any], key: str, *, mutate_pool: bool = True) -> None:
        if not key or not mutate_pool:
            return
        pid = self._pool_id(provider)
        with self._lock:
            self._cooldowns.pop((pid, self._key_fp(key)), None)

    def clear_provider(self, provider_id: str) -> None:
        pid = (provider_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._cursors.pop(pid, None)
            for ck in [k for k in self._cooldowns if k[0] == pid]:
                self._cooldowns.pop(ck, None)

    def clear_all(self) -> None:
        with self._lock:
            self._cursors.clear()
            self._cooldowns.clear()

    def pool_health(self, provider_id: str, total_or_keys: int | list[str] | tuple[str, ...]) -> dict[str, int]:
        active_fps: set[str] | None = None
        if isinstance(total_or_keys, (list, tuple)):
            active_fps = {self._key_fp(str(k)) for k in total_or_keys if str(k or "").strip()}
            total = len(active_fps)
        else:
            total = max(0, int(total_or_keys or 0))
        pid = (provider_id or "").strip()
        if not pid or total <= 0:
            return {"total": total, "healthy": total, "cooling": 0}
        now = time.monotonic()
        cooling = 0
        with self._lock:
            expired: list[tuple[str, str]] = []
            for ck, entry in self._cooldowns.items():
                if ck[0] != pid:
                    continue
                if entry[0] <= now:
                    expired.append(ck)
                elif active_fps is None or ck[1] in active_fps:
                    cooling += 1
            for ck in expired:
                self._cooldowns.pop(ck, None)
        cooling = min(total, cooling)
        return {"total": total, "healthy": max(0, total - cooling), "cooling": cooling}

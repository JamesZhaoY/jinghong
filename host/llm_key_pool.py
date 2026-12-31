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


def provider_key_id(key: str) -> str:
    """Return a deterministic non-reversible key identifier (`key_<12-hex>`)."""
    clean = str(key or "").strip()
    if not clean:
        return ""
    return "key_" + hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]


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


def filter_provider_keys_for_model(
    provider: dict[str, Any],
    *,
    model: str = "",
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return `(primary_keys, secondary_keys, concurrency_limits)` filtered by `key_meta`.

    - Excludes disabled keys (`enabled is False`).
    - When `model` is specified, excludes keys whose non-empty `allowed_models` does not contain `model`.
    - Separates `is_primary=True` keys so callers try healthy primary keys first while still failing over cleanly.
    """
    keys = parse_provider_keys(provider)
    if not keys:
        return [], [], {}
    raw_meta = provider.get("key_meta")
    meta_map = raw_meta if isinstance(raw_meta, dict) else {}
    target_model = str(model or provider.get("model") or "").strip()

    primary: list[str] = []
    secondary: list[str] = []
    conc_limits: dict[str, int] = {}
    for k in keys:
        kid = provider_key_id(k)
        m = meta_map.get(kid) if isinstance(meta_map.get(kid), dict) else {}
        if m.get("enabled") is False:
            continue
        allowed = m.get("allowed_models")
        if target_model and isinstance(allowed, list) and len(allowed) > 0:
            allowed_clean = {str(x).strip() for x in allowed if str(x).strip()}
            if allowed_clean and target_model not in allowed_clean:
                continue
        mc = int(m.get("max_concurrency") or 0)
        if mc > 0:
            conc_limits[kid] = mc
        if m.get("is_primary"):
            primary.append(k)
        else:
            secondary.append(k)
    return primary, secondary, conc_limits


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
    """Thread-safe round-robin API key rotator with primary priority, model scoping, and cooldown tracking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursors: dict[str, int] = {}
        # (provider_id, key_id) -> (cooldown_until_monotonic, is_hard_failure, last_error)
        self._cooldowns: dict[tuple[str, str], tuple[float, bool, str]] = {}
        # (provider_id, key_id) -> {"success": int, "fail": int, "last_error": str, "in_flight": int}
        self._stats: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _pool_id(provider: dict[str, Any]) -> str:
        pid = str(provider.get("id") or "").strip()
        if pid:
            return pid
        return f"{provider.get('protocol', '')}|{provider.get('base_url', '')}|{provider.get('model', '')}"

    @staticmethod
    def _key_fp(key: str) -> str:
        return provider_key_id(key)

    def pick_candidates(
        self,
        provider: dict[str, Any],
        *,
        max_keys: int = _MAX_ROTATE_KEYS_PER_CALL,
        mutate_pool: bool = True,
    ) -> list[str]:
        all_raw = parse_provider_keys(provider)
        if not all_raw:
            return [""]
        primary, secondary, conc_limits = filter_provider_keys_for_model(provider)
        eligible = [*primary, *secondary]
        if not eligible:
            raise ValueError("当前模型没有可用的启用密钥，请在供应商密钥管理中启用密钥或放开模型范围限制。")
        if len(eligible) == 1:
            return [eligible[0]]
        if not mutate_pool:
            return eligible[: max(1, min(len(eligible), max_keys))]
        pid = self._pool_id(provider)
        now = time.monotonic()
        with self._lock:
            if secondary:
                start = self._cursors.get(pid, 0) % len(secondary)
                self._cursors[pid] = (start + 1) % len(secondary)
                rotated_secondary = secondary[start:] + secondary[:start]
            else:
                rotated_secondary = []
            ordered = [*primary, *rotated_secondary]
            healthy_free: list[str] = []
            healthy_busy: list[str] = []
            soft_cooling: list[tuple[float, str]] = []
            all_cooling: list[tuple[float, str]] = []
            for k in ordered:
                kid = self._key_fp(k)
                ck = (pid, kid)
                entry = self._cooldowns.get(ck)
                if entry is not None and entry[0] > now:
                    until, is_hard, _err = entry
                    all_cooling.append((until, k))
                    if not is_hard:
                        soft_cooling.append((until, k))
                else:
                    if ck in self._cooldowns:
                        self._cooldowns.pop(ck, None)
                    cap = conc_limits.get(kid, 0)
                    cur_in_flight = int((self._stats.get(ck) or {}).get("in_flight") or 0)
                    if cap > 0 and cur_in_flight >= cap:
                        healthy_busy.append(k)
                    else:
                        healthy_free.append(k)
            soft_cooling.sort(key=lambda item: item[0])
            all_cooling.sort(key=lambda item: item[0])
            healthy = [*healthy_free, *healthy_busy]
            if healthy:
                # Never burn through known-dead hard-failed (401/402/403/quota) keys while healthy keys exist.
                combined = healthy + [k for _, k in soft_cooling]
            else:
                # All keys are cooling: probe only the single earliest-expiring key instead of hammering every dead key.
                combined = [all_cooling[0][1]] if all_cooling else [ordered[0]]
        return combined[: max(1, min(len(combined), max_keys))]

    def acquire_slot(self, provider: dict[str, Any], key: str, *, mutate_pool: bool = True) -> None:
        if not key or not mutate_pool:
            return
        ck = (self._pool_id(provider), self._key_fp(key))
        with self._lock:
            st = self._stats.setdefault(ck, {"success": 0, "fail": 0, "last_error": "", "in_flight": 0})
            st["in_flight"] = int(st.get("in_flight") or 0) + 1

    def release_slot(self, provider: dict[str, Any], key: str, *, mutate_pool: bool = True) -> None:
        if not key or not mutate_pool:
            return
        ck = (self._pool_id(provider), self._key_fp(key))
        with self._lock:
            st = self._stats.get(ck)
            if st is not None:
                st["in_flight"] = max(0, int(st.get("in_flight") or 0) - 1)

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
        ck = (pid, self._key_fp(key))
        short_err = _scrub_keys_from_text(str(error_text or ""), [key])[:180]
        with self._lock:
            self._cooldowns[ck] = (time.monotonic() + ttl, is_hard, short_err)
            st = self._stats.setdefault(ck, {"success": 0, "fail": 0, "last_error": "", "in_flight": 0})
            st["fail"] = int(st.get("fail") or 0) + 1
            if short_err:
                st["last_error"] = short_err
        return ttl

    def mark_success(self, provider: dict[str, Any], key: str, *, mutate_pool: bool = True) -> None:
        if not key or not mutate_pool:
            return
        pid = self._pool_id(provider)
        ck = (pid, self._key_fp(key))
        with self._lock:
            self._cooldowns.pop(ck, None)
            st = self._stats.setdefault(ck, {"success": 0, "fail": 0, "last_error": "", "in_flight": 0})
            st["success"] = int(st.get("success") or 0) + 1
            st["last_error"] = ""

    def reset_key_cooldown(self, provider_id: str, key_id: str) -> bool:
        pid = (provider_id or "").strip()
        kid = (key_id or "").strip()
        if not pid or not kid:
            return False
        with self._lock:
            removed = self._cooldowns.pop((pid, kid), None) is not None
            st = self._stats.get((pid, kid))
            if st is not None:
                st["last_error"] = ""
        return removed

    def clear_provider(self, provider_id: str) -> None:
        pid = (provider_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._cursors.pop(pid, None)
            for ck in [k for k in self._cooldowns if k[0] == pid]:
                self._cooldowns.pop(ck, None)
            for ck in [k for k in self._stats if k[0] == pid]:
                self._stats.pop(ck, None)

    def clear_all(self) -> None:
        with self._lock:
            self._cursors.clear()
            self._cooldowns.clear()
            self._stats.clear()

    def key_statuses(
        self,
        provider_id: str,
        keys: list[str] | tuple[str, ...],
    ) -> dict[str, dict[str, Any]]:
        """Return live per-key runtime status keyed by `key_id`."""
        pid = (provider_id or "").strip()
        out: dict[str, dict[str, Any]] = {}
        if not pid or not keys:
            return out
        now = time.monotonic()
        with self._lock:
            for raw_k in keys:
                kid = self._key_fp(str(raw_k or ""))
                if not kid:
                    continue
                ck = (pid, kid)
                cd = self._cooldowns.get(ck)
                cooling_sec = 0
                is_hard = False
                cd_err = ""
                if cd is not None:
                    rem = cd[0] - now
                    if rem <= 0:
                        self._cooldowns.pop(ck, None)
                    else:
                        cooling_sec = max(1, int(rem))
                        is_hard = bool(cd[1])
                        cd_err = str(cd[2] or "")
                st = self._stats.get(ck) or {}
                out[kid] = {
                    "cooling_sec": cooling_sec,
                    "is_hard_failed": is_hard,
                    "last_error": cd_err or str(st.get("last_error") or ""),
                    "success_count": int(st.get("success") or 0),
                    "fail_count": int(st.get("fail") or 0),
                    "in_flight": int(st.get("in_flight") or 0),
                }
        return out

    def pool_health(
        self,
        provider_id: str,
        total_or_keys: int | list[str] | tuple[str, ...],
        *,
        key_meta: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        meta_map = key_meta if isinstance(key_meta, dict) else {}
        active_fps: set[str] | None = None
        disabled = 0
        if isinstance(total_or_keys, (list, tuple)):
            active_fps = set()
            for raw_k in total_or_keys:
                s = str(raw_k or "").strip()
                if not s:
                    continue
                kid = self._key_fp(s)
                m = meta_map.get(kid) if isinstance(meta_map.get(kid), dict) else {}
                if m.get("enabled") is False:
                    disabled += 1
                else:
                    active_fps.add(kid)
            total = len(active_fps) + disabled
            enabled_total = len(active_fps)
        else:
            total = max(0, int(total_or_keys or 0))
            enabled_total = total
        pid = (provider_id or "").strip()
        if not pid or enabled_total <= 0:
            return {"total": total, "healthy": 0 if total > 0 else 0, "cooling": 0}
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
        cooling = min(enabled_total, cooling)
        return {
            "total": total,
            "healthy": max(0, enabled_total - cooling),
            "cooling": cooling,
        }

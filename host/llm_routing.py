"""LLM fallback routing, role-based routing, pricing, and usage/cost analytics.

Self-contained persistence and execution helpers backed by HostStateStore's SQLite DB.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import math
import re
import sqlite3
import time
from typing import Any, Awaitable, Callable, Iterator
import uuid

import httpx

from .llm_key_pool import LLMHTTPError

logger = logging.getLogger(__name__)

VALID_ROLES: tuple[str, ...] = ("primary", "compact", "subagent", "summary")
AUX_ROLES: tuple[str, ...] = ("compact", "subagent", "summary")

MAX_FALLBACK_CHAIN_LEN = 8
MIN_MAX_FALLBACKS = 1
MAX_MAX_FALLBACKS = 5
MAX_PRICE_PER_1M = 100_000.0
MAX_PATTERN_LEN = 128
MAX_LABEL_LEN = 120
PROVIDER_MODEL_SEP = "::"

_JUDGE_ONLY_PROTOCOLS = frozenset({"typesafe_systemone"})

# Built-in default pricing (USD per 1M tokens: input, output, cached_input).
DEFAULT_MODEL_PRICING: dict[str, dict[str, float]] = {
    "gpt-4o": {"input_per_1m": 2.50, "output_per_1m": 10.00, "cached_input_per_1m": 1.25},
    "gpt-4o-mini": {"input_per_1m": 0.15, "output_per_1m": 0.60, "cached_input_per_1m": 0.075},
    "gpt-4.1": {"input_per_1m": 2.00, "output_per_1m": 8.00, "cached_input_per_1m": 0.50},
    "gpt-4.1-mini": {"input_per_1m": 0.40, "output_per_1m": 1.60, "cached_input_per_1m": 0.10},
    "gpt-4.1-nano": {"input_per_1m": 0.10, "output_per_1m": 0.40, "cached_input_per_1m": 0.025},
    "gpt-5": {"input_per_1m": 1.25, "output_per_1m": 10.00, "cached_input_per_1m": 0.125},
    "gpt-5-mini": {"input_per_1m": 0.25, "output_per_1m": 2.00, "cached_input_per_1m": 0.025},
    "o3": {"input_per_1m": 2.00, "output_per_1m": 8.00, "cached_input_per_1m": 0.50},
    "o3-mini": {"input_per_1m": 1.10, "output_per_1m": 4.40, "cached_input_per_1m": 0.55},
    "o4-mini": {"input_per_1m": 1.10, "output_per_1m": 4.40, "cached_input_per_1m": 0.275},
    "claude-3-5-sonnet": {"input_per_1m": 3.00, "output_per_1m": 15.00, "cached_input_per_1m": 0.30},
    "claude-3-7-sonnet": {"input_per_1m": 3.00, "output_per_1m": 15.00, "cached_input_per_1m": 0.30},
    "claude-sonnet-4": {"input_per_1m": 3.00, "output_per_1m": 15.00, "cached_input_per_1m": 0.30},
    "claude-opus-4": {"input_per_1m": 15.00, "output_per_1m": 75.00, "cached_input_per_1m": 1.50},
    "claude-3-5-haiku": {"input_per_1m": 0.80, "output_per_1m": 4.00, "cached_input_per_1m": 0.08},
    "claude-haiku": {"input_per_1m": 0.80, "output_per_1m": 4.00, "cached_input_per_1m": 0.08},
    "gemini-2.5-pro": {"input_per_1m": 1.25, "output_per_1m": 10.00, "cached_input_per_1m": 0.3125},
    "gemini-2.5-flash": {"input_per_1m": 0.15, "output_per_1m": 0.60, "cached_input_per_1m": 0.0375},
    "deepseek-chat": {"input_per_1m": 0.27, "output_per_1m": 1.10, "cached_input_per_1m": 0.07},
    "deepseek-reasoner": {"input_per_1m": 0.55, "output_per_1m": 2.19, "cached_input_per_1m": 0.14},
    "kimi": {"input_per_1m": 0.60, "output_per_1m": 2.50, "cached_input_per_1m": 0.15},
    "qwen": {"input_per_1m": 0.40, "output_per_1m": 1.20, "cached_input_per_1m": 0.10},
    "glm": {"input_per_1m": 0.50, "output_per_1m": 2.00, "cached_input_per_1m": 0.10},
}

_FAILOVER_ELIGIBLE_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529})
_FAILOVER_NON_ELIGIBLE_HTTP_STATUS = frozenset({400, 401, 403, 404, 405, 409, 410, 413, 415, 422})

_HTTP_STATUS_MSG_RE = re.compile(r"\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(\d{3})\b", re.IGNORECASE)

_NON_RETRYABLE_MSG_MARKERS = (
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "api key not valid",
    "api_key_invalid",
    "authentication_error",
    "authentication failed",
    "unauthorized",
    "forbidden",
    "permission_error",
    "permission denied",
    "model not found",
    "model_not_found",
    "context_length_exceeded",
    "context length exceeded",
    "cancelled",
    "canceled",
)

_RETRYABLE_MSG_MARKERS = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "overloaded",
    "overloaded_error",
    "service unavailable",
    "temporarily unavailable",
    "upstream unavailable",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "server error",
    "at capacity",
    "capacity exceeded",
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "connection closed",
    "remote protocol",
    "broken pipe",
)


class NonRetryableStreamError(RuntimeError):
    """Wrapper indicating a failure occurred after streaming output began (never fail over)."""

    non_retryable: bool = True
    stream_started: bool = True

    def __init__(self, message: str, cause: Exception | None = None) -> None:
        super().__init__(message)
        if cause is not None:
            self.__cause__ = cause


def _default_routing_config() -> dict[str, Any]:
    return {
        "fallback_enabled": False,
        "max_fallbacks": 2,
        "fallback_chain": [],
        "role_routes": {role: None for role in AUX_ROLES},
    }


def ensure_llm_analytics_schema(conn: sqlite3.Connection) -> None:
    """Idempotently create LLM routing, pricing, and usage analytics tables and indexes."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_usage_events (
            id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            run_id TEXT NOT NULL DEFAULT '',
            site TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT 'primary',
            provider_id TEXT NOT NULL DEFAULT '',
            provider_name TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cached_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            latency_ms REAL NOT NULL DEFAULT 0.0,
            fallback_from TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ok'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_events_ts ON llm_usage_events(ts DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_events_model_ts ON llm_usage_events(model, ts DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_events_site_ts ON llm_usage_events(site, ts DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_events_run_ts ON llm_usage_events(run_id, ts DESC)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_model_pricing (
            model_pattern TEXT PRIMARY KEY,
            input_per_1m REAL NOT NULL,
            output_per_1m REAL NOT NULL,
            cached_input_per_1m REAL NOT NULL DEFAULT 0.0,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_routing_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            config_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )


def _ensure_tables_ready(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
        "('llm_usage_events', 'llm_model_pricing', 'llm_routing_config')"
    ).fetchall()
    if len(rows) < 3:
        ensure_llm_analytics_schema(conn)


@contextmanager
def _store_conn(store: Any) -> Iterator[sqlite3.Connection]:
    """Acquire a SQLite connection from a HostStateStore (or raw sqlite3.Connection)."""
    if isinstance(store, sqlite3.Connection):
        store.row_factory = sqlite3.Row
        _ensure_tables_ready(store)
        yield store
        return
    lock = getattr(store, "_lock", None)
    connect = getattr(store, "_connect", None)
    if connect is None:
        raise TypeError("store must be a HostStateStore or sqlite3.Connection")
    if lock is not None:
        with lock, connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_tables_ready(conn)
            yield conn
    else:
        with connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_tables_ready(conn)
            yield conn


def _split_provider_model_ref(ref: str) -> tuple[str, str]:
    raw = str(ref or "").strip()
    if not raw:
        return "", ""
    if PROVIDER_MODEL_SEP in raw:
        pid, model = raw.split(PROVIDER_MODEL_SEP, 1)
        return pid.strip(), model.strip()
    return raw, ""


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num <= 0:
        return 0
    return int(num)


def _safe_nonneg_float(value: Any, *, field_name: str, cap: float = MAX_PRICE_PER_1M) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a non-negative number")
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be a non-negative number") from exc
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{field_name} must be a non-negative finite number")
    if num > cap:
        raise ValueError(f"{field_name} exceeds maximum allowed value ({cap})")
    return round(num, 6)


def _validate_routing_config(cfg: Any) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        raise ValueError("routing config must be a JSON object")

    fallback_enabled = bool(cfg.get("fallback_enabled", False))

    raw_max = cfg.get("max_fallbacks", 2)
    if isinstance(raw_max, bool):
        raise ValueError("max_fallbacks must be an integer between 1 and 5")
    try:
        max_fallbacks = int(raw_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_fallbacks must be an integer between 1 and 5") from exc
    if max_fallbacks < MIN_MAX_FALLBACKS or max_fallbacks > MAX_MAX_FALLBACKS:
        raise ValueError(f"max_fallbacks must be between {MIN_MAX_FALLBACKS} and {MAX_MAX_FALLBACKS}")

    raw_chain = cfg.get("fallback_chain", [])
    if raw_chain is None:
        raw_chain = []
    if not isinstance(raw_chain, list):
        raise ValueError("fallback_chain must be a list")
    if len(raw_chain) > MAX_FALLBACK_CHAIN_LEN:
        raise ValueError(f"fallback_chain may contain at most {MAX_FALLBACK_CHAIN_LEN} entries")

    clean_chain: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw_chain):
        if not isinstance(item, dict):
            raise ValueError(f"fallback_chain[{idx}] must be an object")
        pid = str(item.get("provider_id") or "").strip()
        model = str(item.get("model") or "").strip()
        if not pid or not model:
            raise ValueError(f"fallback_chain[{idx}] requires non-empty provider_id and model")
        pair = (pid, model)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        entry: dict[str, str] = {"provider_id": pid, "model": model}
        label = str(item.get("label") or "").strip()[:MAX_LABEL_LEN]
        if label:
            entry["label"] = label
        clean_chain.append(entry)

    raw_roles = cfg.get("role_routes", {})
    if raw_roles is None:
        raw_roles = {}
    if not isinstance(raw_roles, dict):
        raise ValueError("role_routes must be an object")

    clean_roles: dict[str, dict[str, str] | None] = {role: None for role in AUX_ROLES}
    for raw_role, raw_target in raw_roles.items():
        role_key = str(raw_role or "").strip().lower()
        if role_key not in VALID_ROLES:
            raise ValueError(f"unsupported routing role: {raw_role!r}")
        if raw_target is None:
            if role_key in AUX_ROLES:
                clean_roles[role_key] = None
            continue
        if not isinstance(raw_target, dict):
            raise ValueError(f"role_routes[{role_key!r}] must be an object or null")
        pid = str(raw_target.get("provider_id") or "").strip()
        model = str(raw_target.get("model") or "").strip()
        if not pid or not model:
            raise ValueError(f"role_routes[{role_key!r}] requires non-empty provider_id and model")
        clean_roles[role_key] = {"provider_id": pid, "model": model}

    return {
        "fallback_enabled": fallback_enabled,
        "max_fallbacks": max_fallbacks,
        "fallback_chain": clean_chain,
        "role_routes": clean_roles,
    }


def _normalize_stored_routing_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _default_routing_config()
    try:
        return _validate_routing_config(raw)
    except ValueError:
        # Gracefully sanitize partial/legacy persisted payloads instead of crashing reads.
        out = _default_routing_config()
        out["fallback_enabled"] = bool(raw.get("fallback_enabled", False))
        try:
            mf = int(raw.get("max_fallbacks", 2))
            if not isinstance(raw.get("max_fallbacks"), bool):
                out["max_fallbacks"] = max(MIN_MAX_FALLBACKS, min(mf, MAX_MAX_FALLBACKS))
        except (TypeError, ValueError):
            pass
        if isinstance(raw.get("fallback_chain"), list):
            seen: set[tuple[str, str]] = set()
            for item in raw["fallback_chain"][:MAX_FALLBACK_CHAIN_LEN]:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("provider_id") or "").strip()
                model = str(item.get("model") or "").strip()
                if pid and model and (pid, model) not in seen:
                    seen.add((pid, model))
                    entry: dict[str, str] = {"provider_id": pid, "model": model}
                    lbl = str(item.get("label") or "").strip()[:MAX_LABEL_LEN]
                    if lbl:
                        entry["label"] = lbl
                    out["fallback_chain"].append(entry)
        if isinstance(raw.get("role_routes"), dict):
            for role in AUX_ROLES:
                target = raw["role_routes"].get(role)
                if isinstance(target, dict):
                    pid = str(target.get("provider_id") or "").strip()
                    model = str(target.get("model") or "").strip()
                    if pid and model:
                        out["role_routes"][role] = {"provider_id": pid, "model": model}
        return out


def get_routing_config(store: Any) -> dict[str, Any]:
    """Load persisted LLM routing & fallback configuration (with safe defaults)."""
    with _store_conn(store) as conn:
        row = conn.execute("SELECT config_json FROM llm_routing_config WHERE id = 1").fetchone()
    if not row:
        return _default_routing_config()
    try:
        parsed = json.loads(row["config_json"] or "{}")
    except (TypeError, ValueError):
        return _default_routing_config()
    return _normalize_stored_routing_config(parsed)


def save_routing_config(store: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate, persist, and audit-log the LLM routing & fallback configuration."""
    clean = _validate_routing_config(cfg)
    now = time.time()
    payload_json = json.dumps(clean, ensure_ascii=False)
    with _store_conn(store) as conn:
        conn.execute(
            """
            INSERT INTO llm_routing_config (id, config_json, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            (payload_json, now),
        )
    log_audit = getattr(store, "log_audit", None)
    if callable(log_audit):
        configured_roles = sorted(
            role for role, target in clean["role_routes"].items() if isinstance(target, dict)
        )
        try:
            log_audit(
                "llm_routing",
                "update",
                {
                    "fallback_enabled": clean["fallback_enabled"],
                    "max_fallbacks": clean["max_fallbacks"],
                    "fallback_count": len(clean["fallback_chain"]),
                    "configured_roles": configured_roles,
                },
            )
        except Exception:
            logger.debug("llm_routing audit log skipped", exc_info=True)
    return clean


def _load_chat_providers_map(store: Any) -> dict[str, dict[str, Any]] | None:
    list_fn = getattr(store, "list_providers", None)
    if not callable(list_fn):
        return None
    try:
        rows = list_fn()
    except Exception:
        return None
    out: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        proto = str(row.get("protocol") or "").strip().lower()
        if proto in _JUDGE_ONLY_PROTOCOLS:
            continue
        pid = str(row.get("id") or "").strip()
        if pid:
            out[pid] = row
    return out


def resolve_route_candidates(
    store: Any,
    *,
    requested_provider_id: str,
    requested_model: str,
    role: str = "primary",
    force_model: bool = False,
) -> list[dict[str, str]]:
    """Build ordered, deduplicated `(provider_id, model)` execution candidates for a call.

    Ordering:
    1. If `role != "primary"`, not `force_model`, and `role_routes[role]` points to an
       existing chat provider, prepend that role route first.
    2. Requested `(requested_provider_id, requested_model)` target.
    3. Deduplicated `fallback_chain` entries pointing to existing providers (only when
       `fallback_enabled=True`, bounded by `max_fallbacks`).
    """
    norm_role = str(role or "primary").strip().lower()
    if norm_role not in VALID_ROLES:
        norm_role = "primary"

    req_pid, ref_model = _split_provider_model_ref(requested_provider_id)
    req_model = str(requested_model or "").strip() or ref_model

    cfg = get_routing_config(store)
    providers_map = _load_chat_providers_map(store)

    if req_pid and not req_model and providers_map and req_pid in providers_map:
        req_model = str(providers_map[req_pid].get("default_model") or providers_map[req_pid].get("model") or "").strip()

    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _append_candidate(pid: str, model: str, *, source: str, label: str = "") -> bool:
        clean_pid = str(pid or "").strip()
        clean_model = str(model or "").strip()
        if not clean_pid or not clean_model:
            return False
        key = (clean_pid, clean_model)
        if key in seen:
            return False
        seen.add(key)
        pname = ""
        if providers_map and clean_pid in providers_map:
            pname = str(providers_map[clean_pid].get("name") or "")
        item: dict[str, str] = {
            "provider_id": clean_pid,
            "model": clean_model,
            "provider_name": pname,
            "role": norm_role,
            "source": source,
        }
        if label:
            item["label"] = label
        candidates.append(item)
        return True

    def _provider_exists(pid: str) -> bool:
        if providers_map is None:
            return bool(pid)
        return pid in providers_map

    # 1. Role override (only for non-primary roles when caller did not force a model).
    if norm_role != "primary" and not force_model:
        role_target = cfg.get("role_routes", {}).get(norm_role)
        if isinstance(role_target, dict):
            r_pid = str(role_target.get("provider_id") or "").strip()
            r_model = str(role_target.get("model") or "").strip()
            if r_pid and r_model and _provider_exists(r_pid):
                _append_candidate(r_pid, r_model, source="role")

    # 2. Requested target.
    if req_pid and req_model:
        _append_candidate(req_pid, req_model, source="requested")

    # 3. Fallback chain (only if enabled, bounded by max_fallbacks).
    if cfg.get("fallback_enabled"):
        max_fb = max(MIN_MAX_FALLBACKS, min(int(cfg.get("max_fallbacks") or 2), MAX_MAX_FALLBACKS))
        added_fallbacks = 0
        for hop in cfg.get("fallback_chain") or []:
            if added_fallbacks >= max_fb:
                break
            if not isinstance(hop, dict):
                continue
            f_pid = str(hop.get("provider_id") or "").strip()
            f_model = str(hop.get("model") or "").strip()
            f_label = str(hop.get("label") or "").strip()
            if not f_pid or not f_model or not _provider_exists(f_pid):
                continue
            if _append_candidate(f_pid, f_model, source="fallback", label=f_label):
                added_fallbacks += 1

    return candidates


def _extract_http_status(exc: BaseException) -> int | None:
    if isinstance(exc, LLMHTTPError):
        return int(exc.status_code)
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return int(exc.response.status_code)
    for attr in ("status_code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        val = getattr(resp, "status_code", None)
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    m = _HTTP_STATUS_MSG_RE.search(str(exc))
    if m:
        code = int(m.group(1))
        if 100 <= code <= 599:
            return code
    return None


def is_failover_eligible_error(exc: BaseException) -> bool:
    """Return True iff `exc` represents a transient upstream/network error safe for failover."""
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
        return False
    if getattr(exc, "non_retryable", False) or getattr(exc, "stream_started", False):
        return False

    status = _extract_http_status(exc)
    if status is not None:
        if status in _FAILOVER_NON_ELIGIBLE_HTTP_STATUS:
            return False
        if status in _FAILOVER_ELIGIBLE_HTTP_STATUS:
            return True

    if isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.RemoteProtocolError,
            httpx.NetworkError,
            httpx.ReadError,
            httpx.WriteError,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return True

    msg_low = str(exc).lower()
    if any(marker in msg_low for marker in _NON_RETRYABLE_MSG_MARKERS):
        return False
    if any(marker in msg_low for marker in _RETRYABLE_MSG_MARKERS):
        return True

    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, BaseException) and cause is not exc:
        return is_failover_eligible_error(cause)
    return False


async def execute_with_fallback(
    candidates: list[dict[str, Any]],
    call_fn: Callable[[dict[str, Any]], Awaitable[Any]],
    *,
    on_fallback: Callable[[dict[str, Any], dict[str, Any], Exception], Any] | None = None,
    max_fallbacks: int | None = None,
    has_streamed: Callable[[], bool] | None = None,
) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    """Execute `call_fn` sequentially across `candidates`, failing over only on eligible errors.

    Never fails over on non-retryable errors (400/401/403/404, invalid key, cancellation)
    or once streaming output has already started (`has_streamed()` or `exc.non_retryable`).
    Returns `(result, used_candidate, attempts_log)`.
    """
    if not candidates:
        raise ValueError("execute_with_fallback requires at least one candidate")

    if max_fallbacks is not None:
        limit = 1 + max(0, int(max_fallbacks))
        effective_candidates = list(candidates[:limit])
    else:
        effective_candidates = list(candidates)

    attempts_log: list[dict[str, Any]] = []

    for idx, candidate in enumerate(effective_candidates):
        started = time.perf_counter()
        try:
            result = await call_fn(candidate)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            attempts_log.append(
                {
                    "attempt": idx + 1,
                    "provider_id": str(candidate.get("provider_id") or ""),
                    "model": str(candidate.get("model") or ""),
                    "status": "ok",
                    "latency_ms": elapsed_ms,
                    "error": "",
                    "failover_eligible": False,
                }
            )
            return result, candidate, attempts_log
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            streamed = bool(
                getattr(exc, "stream_started", False)
                or getattr(exc, "non_retryable", False)
                or (has_streamed() if has_streamed is not None else False)
            )
            eligible = (not streamed) and is_failover_eligible_error(exc)
            attempts_log.append(
                {
                    "attempt": idx + 1,
                    "provider_id": str(candidate.get("provider_id") or ""),
                    "model": str(candidate.get("model") or ""),
                    "status": "error",
                    "latency_ms": elapsed_ms,
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                    "failover_eligible": eligible,
                }
            )
            if not eligible or idx + 1 >= len(effective_candidates):
                try:
                    setattr(exc, "llm_attempts_log", attempts_log)
                except Exception:
                    pass
                raise
            next_candidate = effective_candidates[idx + 1]
            if on_fallback is not None:
                try:
                    cb_out = on_fallback(candidate, next_candidate, exc)
                    if inspect.isawaitable(cb_out):
                        await cb_out
                except Exception:
                    logger.warning("on_fallback hook failed", exc_info=True)

    raise RuntimeError("execute_with_fallback exhausted candidates unexpectedly")


# --- Pricing & Cost Estimation ---


def list_default_pricing() -> list[dict[str, Any]]:
    """Return built-in default pricing entries sorted by model_pattern."""
    return [
        {
            "model_pattern": pattern,
            "input_per_1m": float(rates["input_per_1m"]),
            "output_per_1m": float(rates["output_per_1m"]),
            "cached_input_per_1m": float(rates["cached_input_per_1m"]),
        }
        for pattern, rates in DEFAULT_MODEL_PRICING.items()
    ]


def list_custom_pricing(store: Any) -> list[dict[str, Any]]:
    """Return operator-configured model pricing overrides from SQLite."""
    if store is None:
        return []
    with _store_conn(store) as conn:
        rows = conn.execute(
            """
            SELECT model_pattern, input_per_1m, output_per_1m, cached_input_per_1m, updated_at
            FROM llm_model_pricing
            ORDER BY model_pattern ASC
            """
        ).fetchall()
    return [
        {
            "model_pattern": str(r["model_pattern"]),
            "input_per_1m": float(r["input_per_1m"]),
            "output_per_1m": float(r["output_per_1m"]),
            "cached_input_per_1m": float(r["cached_input_per_1m"]),
            "updated_at": float(r["updated_at"]),
        }
        for r in rows
    ]


def upsert_custom_pricing(
    store: Any,
    entries: list[dict[str, Any]] | None = None,
    *,
    delete_patterns: list[str] | None = None,
    replace_all: bool = False,
) -> list[dict[str, Any]]:
    """Upsert and/or delete custom model pricing overrides in SQLite."""
    raw_entries = list(entries or [])
    to_upsert: list[tuple[str, float, float, float]] = []
    to_delete: set[str] = set()

    for raw_pat in delete_patterns or []:
        pat = str(raw_pat or "").strip().lower()
        if pat:
            to_delete.add(pat)

    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise ValueError(f"pricing entry[{idx}] must be an object")
        pat = str(item.get("model_pattern") or "").strip().lower()
        if not pat:
            raise ValueError(f"pricing entry[{idx}] requires a non-empty model_pattern")
        if len(pat) > MAX_PATTERN_LEN:
            raise ValueError(f"model_pattern exceeds {MAX_PATTERN_LEN} characters")
        if item.get("delete") is True:
            to_delete.add(pat)
            continue
        in_p = _safe_nonneg_float(item.get("input_per_1m"), field_name="input_per_1m")
        out_p = _safe_nonneg_float(item.get("output_per_1m"), field_name="output_per_1m")
        cached_raw = item.get("cached_input_per_1m", 0.0)
        cached_p = 0.0 if cached_raw is None else _safe_nonneg_float(cached_raw, field_name="cached_input_per_1m")
        to_delete.discard(pat)
        to_upsert.append((pat, in_p, out_p, cached_p))

    now = time.time()
    with _store_conn(store) as conn:
        if replace_all:
            conn.execute("DELETE FROM llm_model_pricing")
        elif to_delete:
            conn.executemany(
                "DELETE FROM llm_model_pricing WHERE model_pattern = ?",
                [(pat,) for pat in sorted(to_delete)],
            )
        if to_upsert:
            conn.executemany(
                """
                INSERT INTO llm_model_pricing (model_pattern, input_per_1m, output_per_1m, cached_input_per_1m, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(model_pattern) DO UPDATE SET
                    input_per_1m = excluded.input_per_1m,
                    output_per_1m = excluded.output_per_1m,
                    cached_input_per_1m = excluded.cached_input_per_1m,
                    updated_at = excluded.updated_at
                """,
                [(pat, in_p, out_p, cached_p, now) for pat, in_p, out_p, cached_p in to_upsert],
            )

    log_audit = getattr(store, "log_audit", None)
    if callable(log_audit):
        try:
            log_audit(
                "llm_pricing",
                "update",
                {
                    "upserted": len(to_upsert),
                    "deleted": len(to_delete),
                    "replace_all": bool(replace_all),
                },
            )
        except Exception:
            logger.debug("llm_pricing audit log skipped", exc_info=True)

    return list_custom_pricing(store)


def _match_short_token(pattern: str, text: str) -> bool:
    return bool(re.search(rf"(?:^|[/:\-_.\s]){re.escape(pattern)}(?:$|[/:\-_.\s])", text))


def _match_pricing_table(
    model_candidates: list[str],
    table: dict[str, dict[str, float]],
) -> tuple[str, dict[str, float]] | None:
    if not table or not model_candidates:
        return None

    # 1. Exact match.
    for cand in model_candidates:
        if cand in table:
            return cand, table[cand]

    # 2. Longest prefix match.
    best_prefix: tuple[int, str, dict[str, float]] | None = None
    for pat, rates in table.items():
        pat_len = len(pat)
        for cand in model_candidates:
            if not cand.startswith(pat):
                continue
            # Guard short patterns like "o3" against matching "o3x..."
            if pat_len <= 3 and len(cand) > pat_len and cand[pat_len].isalnum():
                continue
            if best_prefix is None or pat_len > best_prefix[0]:
                best_prefix = (pat_len, pat, rates)
    if best_prefix is not None:
        return best_prefix[1], best_prefix[2]

    # 3. Longest substring match.
    best_sub: tuple[int, str, dict[str, float]] | None = None
    for pat, rates in table.items():
        pat_len = len(pat)
        for cand in model_candidates:
            matched = _match_short_token(pat, cand) if pat_len <= 3 else (pat in cand)
            if matched and (best_sub is None or pat_len > best_sub[0]):
                best_sub = (pat_len, pat, rates)
    if best_sub is not None:
        return best_sub[1], best_sub[2]

    return None


def resolve_model_pricing(store: Any, model: str) -> dict[str, Any] | None:
    """Resolve effective per-1M pricing for `model`; custom overrides take precedence."""
    raw = str(model or "").strip().lower()
    if not raw:
        return None

    bare = raw.rsplit("/", 1)[-1] if "/" in raw else raw
    candidates: list[str] = [raw]
    if bare and bare != raw:
        candidates.append(bare)
    # Handle dot-style Claude versions (e.g. claude-3.5-sonnet -> claude-3-5-sonnet)
    dash_variant = bare.replace("claude-3.5-", "claude-3-5-").replace("claude-3.7-", "claude-3-7-")
    if dash_variant not in candidates:
        candidates.append(dash_variant)

    custom_rows = list_custom_pricing(store)
    if custom_rows:
        custom_map = {
            row["model_pattern"].strip().lower(): {
                "input_per_1m": row["input_per_1m"],
                "output_per_1m": row["output_per_1m"],
                "cached_input_per_1m": row["cached_input_per_1m"],
            }
            for row in custom_rows
            if row.get("model_pattern")
        }
        hit = _match_pricing_table(candidates, custom_map)
        if hit is not None:
            pat, rates = hit
            return {"model_pattern": pat, "source": "custom", **rates}

    hit = _match_pricing_table(candidates, DEFAULT_MODEL_PRICING)
    if hit is not None:
        pat, rates = hit
        return {"model_pattern": pat, "source": "default", **rates}
    return None


def estimate_cost_usd(
    store: Any,
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> float:
    """Estimate USD cost for a single call using custom or built-in per-1M token pricing."""
    pricing = resolve_model_pricing(store, model)
    if pricing is None:
        return 0.0

    prompt = _safe_nonneg_int(prompt_tokens)
    completion = _safe_nonneg_int(completion_tokens)
    cached = min(_safe_nonneg_int(cached_tokens), prompt)
    uncached_prompt = max(prompt - cached, 0)

    cost = (
        uncached_prompt * float(pricing["input_per_1m"])
        + cached * float(pricing["cached_input_per_1m"])
        + completion * float(pricing["output_per_1m"])
    ) / 1_000_000.0
    return round(cost, 8)


# --- Usage Recording & Aggregation ---


def record_llm_usage(
    store: Any,
    *,
    run_id: str = "",
    site: str = "",
    role: str = "primary",
    provider_id: str = "",
    provider_name: str = "",
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cached_tokens: int = 0,
    latency_ms: float = 0.0,
    fallback_from: str = "",
    status: str = "ok",
    ts: float | None = None,
    cost_usd: float | None = None,
) -> dict[str, Any]:
    """Persist a single LLM call usage & cost record to `llm_usage_events`."""
    event_id = f"llm_{uuid.uuid4().hex[:16]}"
    event_ts = float(ts) if ts is not None else time.time()
    norm_role = str(role or "primary").strip().lower() or "primary"
    norm_status = str(status or "ok").strip().lower() or "ok"
    clean_model = str(model or "").strip()
    clean_site = str(site or "").strip().lower()
    clean_run_id = str(run_id or "").strip()
    clean_pid = str(provider_id or "").strip()
    clean_pname = str(provider_name or "").strip()
    clean_fb_from = str(fallback_from or "").strip()

    p_tok = _safe_nonneg_int(prompt_tokens)
    c_tok = _safe_nonneg_int(completion_tokens)
    cached_tok = min(_safe_nonneg_int(cached_tokens), p_tok)
    try:
        lat_val = float(latency_ms or 0.0)
        lat_val = round(lat_val, 2) if math.isfinite(lat_val) and lat_val >= 0.0 else 0.0
    except (TypeError, ValueError):
        lat_val = 0.0

    if cost_usd is not None:
        try:
            eff_cost = float(cost_usd)
            eff_cost = round(eff_cost, 8) if math.isfinite(eff_cost) and eff_cost >= 0.0 else 0.0
        except (TypeError, ValueError):
            eff_cost = 0.0
    else:
        eff_cost = estimate_cost_usd(
            store,
            clean_model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=cached_tok,
        )

    with _store_conn(store) as conn:
        conn.execute(
            """
            INSERT INTO llm_usage_events (
                id, ts, run_id, site, role, provider_id, provider_name, model,
                prompt_tokens, completion_tokens, cached_tokens, cost_usd,
                latency_ms, fallback_from, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                event_ts,
                clean_run_id,
                clean_site,
                norm_role,
                clean_pid,
                clean_pname,
                clean_model,
                p_tok,
                c_tok,
                cached_tok,
                eff_cost,
                lat_val,
                clean_fb_from,
                norm_status,
            ),
        )

    return {
        "id": event_id,
        "ts": event_ts,
        "run_id": clean_run_id,
        "site": clean_site,
        "role": norm_role,
        "provider_id": clean_pid,
        "provider_name": clean_pname,
        "model": clean_model,
        "prompt_tokens": p_tok,
        "completion_tokens": c_tok,
        "cached_tokens": cached_tok,
        "cost_usd": eff_cost,
        "latency_ms": lat_val,
        "fallback_from": clean_fb_from,
        "status": norm_status,
    }


def _calc_cache_hit_rate(cached: int, prompt: int) -> float:
    if prompt <= 0 or cached <= 0:
        return 0.0
    return round(min(1.0, cached / prompt), 6)


def _clamp_days(days: int) -> int:
    try:
        d = int(days)
    except (TypeError, ValueError):
        return 30
    return max(1, min(d, 365))


def get_usage_summary(store: Any, *, days: int = 30) -> dict[str, Any]:
    """Aggregate usage totals, cache hit rate, fallbacks, and breakdowns by model/site/role."""
    win_days = _clamp_days(days)
    cutoff = time.time() - win_days * 86400.0

    with _store_conn(store) as conn:
        tot = conn.execute(
            """
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS total_cached_tokens,
                COALESCE(SUM(CASE WHEN fallback_from <> '' THEN 1 ELSE 0 END), 0) AS fallback_count
            FROM llm_usage_events
            WHERE ts >= ?
            """,
            (cutoff,),
        ).fetchone()

        model_rows = conn.execute(
            """
            SELECT
                model,
                COUNT(*) AS calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                COALESCE(SUM(CASE WHEN fallback_from <> '' THEN 1 ELSE 0 END), 0) AS fallback_count
            FROM llm_usage_events
            WHERE ts >= ?
            GROUP BY model
            ORDER BY cost_usd DESC, (prompt_tokens + completion_tokens) DESC, calls DESC
            LIMIT 20
            """,
            (cutoff,),
        ).fetchall()

        site_rows = conn.execute(
            """
            SELECT
                site,
                COUNT(*) AS calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                COALESCE(SUM(CASE WHEN fallback_from <> '' THEN 1 ELSE 0 END), 0) AS fallback_count
            FROM llm_usage_events
            WHERE ts >= ?
            GROUP BY site
            ORDER BY cost_usd DESC, calls DESC
            LIMIT 20
            """,
            (cutoff,),
        ).fetchall()

        role_rows = conn.execute(
            """
            SELECT
                role,
                COUNT(*) AS calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd
            FROM llm_usage_events
            WHERE ts >= ?
            GROUP BY role
            ORDER BY cost_usd DESC, calls DESC
            """,
            (cutoff,),
        ).fetchall()

    total_calls = int(tot["total_calls"] or 0) if tot else 0
    total_cost = round(float(tot["total_cost_usd"] or 0.0), 6) if tot else 0.0
    total_prompt = int(tot["total_prompt_tokens"] or 0) if tot else 0
    total_comp = int(tot["total_completion_tokens"] or 0) if tot else 0
    total_cached = int(tot["total_cached_tokens"] or 0) if tot else 0
    fallback_count = int(tot["fallback_count"] or 0) if tot else 0

    by_model = [
        {
            "model": str(r["model"] or ""),
            "calls": int(r["calls"] or 0),
            "prompt_tokens": int(r["prompt_tokens"] or 0),
            "completion_tokens": int(r["completion_tokens"] or 0),
            "cached_tokens": int(r["cached_tokens"] or 0),
            "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            "cache_hit_rate": _calc_cache_hit_rate(int(r["cached_tokens"] or 0), int(r["prompt_tokens"] or 0)),
            "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 2),
            "fallback_count": int(r["fallback_count"] or 0),
        }
        for r in model_rows
    ]

    by_site = [
        {
            "site": str(r["site"] or ""),
            "calls": int(r["calls"] or 0),
            "prompt_tokens": int(r["prompt_tokens"] or 0),
            "completion_tokens": int(r["completion_tokens"] or 0),
            "cached_tokens": int(r["cached_tokens"] or 0),
            "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            "cache_hit_rate": _calc_cache_hit_rate(int(r["cached_tokens"] or 0), int(r["prompt_tokens"] or 0)),
            "fallback_count": int(r["fallback_count"] or 0),
        }
        for r in site_rows
    ]

    by_role = [
        {
            "role": str(r["role"] or "primary"),
            "calls": int(r["calls"] or 0),
            "prompt_tokens": int(r["prompt_tokens"] or 0),
            "completion_tokens": int(r["completion_tokens"] or 0),
            "cached_tokens": int(r["cached_tokens"] or 0),
            "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            "cache_hit_rate": _calc_cache_hit_rate(int(r["cached_tokens"] or 0), int(r["prompt_tokens"] or 0)),
        }
        for r in role_rows
    ]

    return {
        "days": win_days,
        "total_calls": total_calls,
        "total_cost_usd": total_cost,
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_comp,
        "total_cached_tokens": total_cached,
        "cache_hit_rate": _calc_cache_hit_rate(total_cached, total_prompt),
        "fallback_count": fallback_count,
        "by_model": by_model,
        "by_site": by_site,
        "by_role": by_role,
    }


def get_usage_timeseries(store: Any, *, days: int = 30) -> list[dict[str, Any]]:
    """Return gap-free UTC daily usage & cost buckets covering the last `days` calendar days."""
    win_days = _clamp_days(days)
    today_utc = datetime.now(timezone.utc).date()
    start_date = today_utc - timedelta(days=win_days - 1)
    start_ts = datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc).timestamp()
    end_ts = datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=timezone.utc).timestamp() + 86400.0

    with _store_conn(store) as conn:
        rows = conn.execute(
            """
            SELECT
                strftime('%Y-%m-%d', ts, 'unixepoch') AS bucket_date,
                COUNT(*) AS calls,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd
            FROM llm_usage_events
            WHERE ts >= ? AND ts < ?
            GROUP BY bucket_date
            ORDER BY bucket_date ASC
            """,
            (start_ts, end_ts),
        ).fetchall()

    by_date: dict[str, dict[str, Any]] = {}
    for r in rows:
        bdate = str(r["bucket_date"] or "")
        if not bdate:
            continue
        p_tok = int(r["prompt_tokens"] or 0)
        cached_tok = int(r["cached_tokens"] or 0)
        by_date[bdate] = {
            "date": bdate,
            "calls": int(r["calls"] or 0),
            "prompt_tokens": p_tok,
            "completion_tokens": int(r["completion_tokens"] or 0),
            "cached_tokens": cached_tok,
            "cost_usd": round(float(r["cost_usd"] or 0.0), 6),
            "cache_hit_rate": _calc_cache_hit_rate(cached_tok, p_tok),
        }

    series: list[dict[str, Any]] = []
    for offset in range(win_days):
        day_str = (start_date + timedelta(days=offset)).isoformat()
        series.append(
            by_date.get(
                day_str,
                {
                    "date": day_str,
                    "calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cost_usd": 0.0,
                    "cache_hit_rate": 0.0,
                },
            )
        )
    return series

"""AI model call diagnostics, stable error classification, and token calibration.

Pure Python / stdlib module so the host can hot-reload it without extra dependencies.
Only whitelisted metadata is persisted (no prompt/response text, API keys, base URLs, or
raw exception messages). Concurrency is isolated with ContextVars and one short-lived
SQLite connection per operation via ``HostStateStore._connect``.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterator

from .budget import estimate_cost_usd
from .context_compactor import is_context_overflow_error
from .log_utils import log_exception
from .usage import normalize_usage

PHASE_MODEL = "model"
PHASE_PLAN = "plan"
PHASE_EXECUTE = "execute"
PHASE_OBSERVE = "observe"
PHASE_COMPACT = "compact"
PHASE_SUMMARY = "summary"
PHASE_VISION = "vision"
PHASE_UTILITY = "utility"
PHASE_PROBE = "probe"
PHASE_TITLE = "title"
PHASE_ACT = "act"
PHASE_TOOL = "tool"
PHASE_DEFAULT = PHASE_MODEL

RECOMMENDED_PHASES = (
    PHASE_MODEL,
    PHASE_PLAN,
    PHASE_EXECUTE,
    PHASE_OBSERVE,
    PHASE_COMPACT,
    PHASE_SUMMARY,
    PHASE_VISION,
    PHASE_UTILITY,
    PHASE_PROBE,
    PHASE_TITLE,
    PHASE_ACT,
    PHASE_TOOL,
)

VALID_STATUSES = frozenset({"ok", "error", "cancelled", "running"})
VALID_ERROR_KINDS = frozenset(
    {
        "auth",
        "rate_limit",
        "timeout",
        "context_limit",
        "network",
        "upstream",
        "parse",
        "cancelled",
        "unknown",
    }
)

SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS ai_diagnostics_traces (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL DEFAULT '',
        phase TEXT NOT NULL DEFAULT 'model',
        step INTEGER NOT NULL DEFAULT 0,
        provider TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        protocol TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'running',
        started_at REAL NOT NULL,
        duration_ms INTEGER NOT NULL DEFAULT 0,
        first_token_ms INTEGER,
        retries INTEGER NOT NULL DEFAULT 0,
        http_status INTEGER,
        error_kind TEXT NOT NULL DEFAULT '',
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        estimated_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ai_diag_traces_run
        ON ai_diagnostics_traces(run_id, started_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ai_diag_traces_started
        ON ai_diagnostics_traces(started_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_token_calibrations (
        provider TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        protocol TEXT NOT NULL DEFAULT '',
        actual_tokens INTEGER NOT NULL DEFAULT 0,
        estimated_tokens INTEGER NOT NULL DEFAULT 0,
        samples INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (provider, model, protocol)
    )
    """,
)

_TRACE_COLUMNS = (
    "id",
    "run_id",
    "phase",
    "step",
    "provider",
    "model",
    "protocol",
    "status",
    "started_at",
    "duration_ms",
    "first_token_ms",
    "retries",
    "http_status",
    "error_kind",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "estimated_tokens",
    "cost_usd",
)

_CURRENT_SCOPE: contextvars.ContextVar[TraceScope | None] = contextvars.ContextVar(
    "ai_diagnostics_scope", default=None
)
_CURRENT_ACTIVE_TRACE: contextvars.ContextVar[Trace | None] = contextvars.ContextVar(
    "ai_diagnostics_active_trace", default=None
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_PHASE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
_STATUS_CODE_RE = re.compile(r"\b(?:http|status(?:\s+code)?)\s*[:=]?\s*([1-5]\d{2})\b", re.I)

_CALIBRATION_MIN_RATIO = 0.1
_CALIBRATION_MAX_RATIO = 10.0
_CALIBRATION_MIN_ESTIMATED_TOKENS = 32
_CALIBRATION_MIN_SAMPLES_FOR_OUTLIER = 5
_CALIBRATION_OUTLIER_FACTOR = 2.5
_CALIBRATION_RATIO_FLOOR = 0.25
_CALIBRATION_RATIO_CEIL = 4.0
_WRITE_BUSY_TIMEOUT_MS = 250
_READ_BUSY_TIMEOUT_MS = 500
_SCHEMA_BUSY_TIMEOUT_MS = 1000

_AUTH_MARKERS = (
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "api key not valid",
    "api_key_invalid",
    "unauthorized",
    "authentication",
    "permission denied",
    "access denied",
    "invalid bearer",
    "invalid token",
    "token expired",
    "insufficient_quota",
    "insufficient quota",
    "credit balance",
    "billing",
    "余额不足",
    "额度不足",
    "欠费",
    "鉴权失败",
    "认证失败",
)
_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate_limit",
    "too many requests",
    "ratelimitexceeded",
    "resource_exhausted",
    "quota exceeded",
    "requests per minute",
    "tokens per minute",
    "requests per second",
    "tokens per second",
    "throttl",
)
_CONTEXT_MARKERS = (
    "context_length_exceeded",
    "context length",
    "maximum context length",
    "context window",
    "prompt is too long",
    "input is too long",
    "exceeds the maximum number of tokens",
    "token count exceeds",
    "too many tokens",
    "request too large",
    "request_too_large",
    "reduce the length of the messages",
    "max_prompt_tokens",
    "exceeds max input",
    "上下文过长",
    "超出上下文",
    "超过上下文",
    "上下文长度",
    "提示词过长",
)
_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "deadline exceeded",
    "read timeout",
    "connect timeout",
    "gateway timeout",
)
_NETWORK_MARKERS = (
    "connection reset",
    "connection refused",
    "connection aborted",
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "network is unreachable",
    "getaddrinfo",
    "server disconnected",
    "remote end closed",
    "remote protocol error",
    "proxy error",
    "certificate verify failed",
    "broken pipe",
    "connecterror",
    "readerror",
    "writeerror",
    "networkerror",
    "ssl:",
)
_PARSE_MARKERS = (
    "jsondecodeerror",
    "expecting value",
    "unterminated string",
    "invalid control character",
    "could not parse",
    "failed to parse",
    "malformed json",
    "invalid json",
    "no json object",
    "unexpected token",
    "invalid response body",
    "response parse",
)
_UPSTREAM_MARKERS = (
    "bad gateway",
    "service unavailable",
    "internal server error",
    "provider error",
    "server error",
    "overloaded",
    "upstream",
    "origin error",
    "origin is unreachable",
    "cloudflare",
)
_NETWORK_CLASS_NAMES = frozenset(
    {
        "TransportError",
        "ConnectError",
        "ReadError",
        "WriteError",
        "CloseError",
        "NetworkError",
        "ProxyError",
        "ProtocolError",
        "RemoteProtocolError",
        "LocalProtocolError",
        "UnsupportedProtocol",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "ClientConnectorError",
        "ServerDisconnectedError",
        "ClientOSError",
        "ClientConnectorCertificateError",
    }
)


def _to_nonneg_int(value: Any) -> int:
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


def _to_nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num <= 0:
        return 0.0
    return num


def _to_nonneg_ms(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num) or num <= 0:
        return 0
    return int(round(num))


def _clean_label(value: Any, max_len: int = 128) -> str:
    if value is None:
        return ""
    text = _CONTROL_CHARS_RE.sub(" ", str(value)).strip()
    return text[:max_len]


def _normalize_phase(raw: Any) -> str:
    text = _clean_label(raw, 40).lower()
    if not text:
        return PHASE_DEFAULT
    text = re.sub(r"\s+", "_", text)
    if not _PHASE_RE.fullmatch(text):
        return PHASE_DEFAULT
    return text


def _normalize_protocol(raw: Any) -> str:
    return _clean_label(raw, 32).lower()


def _provider_fields(
    provider: Any,
    *,
    model: str = "",
    protocol: str = "",
) -> tuple[str, str, str, float, float]:
    """Extract only whitelisted provider metadata and pricing numbers."""
    pid = ""
    mdl = model
    proto = protocol
    in_price = 0.0
    out_price = 0.0
    if isinstance(provider, dict):
        pid = provider.get("id") or provider.get("provider_id") or ""
        mdl = mdl or provider.get("model") or ""
        proto = proto or provider.get("protocol") or ""
        in_price = _to_nonneg_float(provider.get("input_price_per_1m"))
        out_price = _to_nonneg_float(provider.get("output_price_per_1m"))
    elif provider is not None:
        pid = provider
    normalized_proto = _normalize_protocol(proto) or "openai_chat"
    return (
        _clean_label(pid, 128),
        _clean_label(mdl, 128),
        normalized_proto,
        in_price,
        out_price,
    )


def _calibration_key(provider: Any, *, model: str = "", protocol: str = "") -> tuple[str, str, str] | None:
    """Exact (provider_id, model, protocol) key; missing id/model means no calibration."""
    pid, mdl, proto, _, _ = _provider_fields(provider, model=model, protocol=protocol)
    if not pid or not mdl:
        return None
    return pid, mdl, proto


def _extract_usage(usage: Any) -> tuple[int, int, int]:
    try:
        norm = normalize_usage(usage if isinstance(usage, dict) else None)
        prompt = _to_nonneg_int(norm.get("prompt_tokens"))
        completion = _to_nonneg_int(norm.get("completion_tokens"))
        cached = _to_nonneg_int(norm.get("cached_tokens"))
    except Exception:
        prompt = completion = cached = 0
    if isinstance(usage, dict) and cached == 0:
        candidates: list[Any] = []
        for key in ("prompt_tokens_details", "input_tokens_details", "cache_details"):
            details = usage.get(key)
            if isinstance(details, dict):
                candidates.extend(
                    (
                        details.get("cached_tokens"),
                        details.get("cache_read_tokens"),
                        details.get("cache_read"),
                    )
                )
        candidates.extend(
            (
                usage.get("prompt_cache_hit_tokens"),
                usage.get("cacheReadInputTokens"),
                usage.get("cache_read_tokens"),
            )
        )
        for candidate in candidates:
            val = _to_nonneg_int(candidate)
            if val > 0:
                cached = val
                break
    if prompt > 0:
        cached = min(cached, prompt)
    return prompt, completion, cached


def _error_text(exc: BaseException) -> str:
    try:
        return str(exc)[:2000].lower()
    except Exception:
        return ""


def _extract_status_code(exc: BaseException) -> int | None:
    for owner in (exc, getattr(exc, "response", None)):
        if owner is None:
            continue
        val = getattr(owner, "status_code", None)
        if isinstance(val, bool) or val is None:
            continue
        try:
            code = int(val)
        except (TypeError, ValueError):
            continue
        if 100 <= code <= 599:
            return code
    match = _STATUS_CODE_RE.search(_error_text(exc))
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def classify_error(exc: BaseException | None) -> str:
    """Map an exception to one stable error-kind string, never raising."""
    try:
        if exc is None:
            return "unknown"
        names = {cls.__name__ for cls in type(exc).__mro__}
        if (
            isinstance(exc, asyncio.CancelledError)
            or "CancelledError" in names
            or "Cancelled" in names
        ):
            return "cancelled"

        status = _extract_status_code(exc)
        if status in (401, 402, 403):
            return "auth"
        if status == 429:
            return "rate_limit"
        if status in (408, 504, 524):
            return "timeout"
        if status in (400, 413, 422):
            try:
                if is_context_overflow_error(exc):
                    return "context_limit"
            except Exception:
                pass

        if isinstance(exc, TimeoutError) or any("Timeout" in name for name in names):
            return "timeout"
        if (
            isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError))
            or "JSONDecodeError" in names
            or "DecodingError" in names
        ):
            return "parse"

        text = _error_text(exc)
        if status in (400, 413, 422) and _has_marker(text, _CONTEXT_MARKERS):
            return "context_limit"
        module = type(exc).__module__ or ""
        if any(name in _NETWORK_CLASS_NAMES for name in names) or module.startswith(
            ("socket", "ssl", "httpcore")
        ):
            return "network"

        if _has_marker(text, _AUTH_MARKERS):
            return "auth"
        if _has_marker(text, _RATE_LIMIT_MARKERS):
            return "rate_limit"
        if _has_marker(text, _CONTEXT_MARKERS):
            return "context_limit"
        if _has_marker(text, _TIMEOUT_MARKERS):
            return "timeout"
        if _has_marker(text, _NETWORK_MARKERS):
            return "network"
        if status is not None:
            return "upstream"
        if _has_marker(text, _PARSE_MARKERS):
            return "parse"
        if _has_marker(text, _UPSTREAM_MARKERS):
            return "upstream"
        return "unknown"
    except Exception:
        return "unknown"


class TraceScope:
    """Active run/phase/step context set by ``Diagnostics.scope``."""

    __slots__ = ("diagnostics", "run_id", "phase", "step")
    provider = ""
    model = ""
    protocol = ""

    def __init__(self, diagnostics: Diagnostics, run_id: str, phase: str, step: int) -> None:
        self.diagnostics = diagnostics
        self.run_id = run_id
        self.phase = phase
        self.step = step

    def __repr__(self) -> str:
        return f"TraceScope(run_id={self.run_id!r}, phase={self.phase!r}, step={self.step!r})"


class Trace:
    """In-flight model call trace returned by ``Diagnostics.mark_started``."""

    __slots__ = (
        "diagnostics",
        "id",
        "run_id",
        "phase",
        "step",
        "provider",
        "model",
        "protocol",
        "status",
        "started_at",
        "started_perf",
        "duration_ms",
        "first_token_ms",
        "retries",
        "http_status",
        "error_kind",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "estimated_tokens",
        "cost_usd",
        "finished",
        "_input_price",
        "_output_price",
        "_lock",
    )

    def __init__(
        self,
        diagnostics: Diagnostics,
        *,
        trace_id: str,
        run_id: str,
        phase: str,
        step: int,
        provider: str,
        model: str,
        protocol: str,
        started_at: float,
        estimated_tokens: int,
        input_price: float,
        output_price: float,
    ) -> None:
        self.diagnostics = diagnostics
        self.id = trace_id
        self.run_id = run_id
        self.phase = phase
        self.step = step
        self.provider = provider
        self.model = model
        self.protocol = protocol
        self.status = "running"
        self.started_at = started_at
        self.started_perf = time.perf_counter()
        self.duration_ms = 0
        self.first_token_ms: int | None = None
        self.retries = 0
        self.http_status: int | None = None
        self.error_kind = ""
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cached_tokens = 0
        self.estimated_tokens = estimated_tokens
        self.cost_usd: float | None = None
        self.finished = False
        self._input_price = input_price
        self._output_price = output_price
        self._lock = threading.Lock()

    def mark_first_token(self, elapsed_ms: float | int | None = None) -> int:
        elapsed = self.diagnostics.mark_first_token(self, elapsed_ms)
        return elapsed

    def finish(self, status: str | None = None, **kwargs: Any) -> Trace:
        return self.diagnostics.finish(self, status, **kwargs)

    def observe_response(self, response: Any) -> None:
        usage = getattr(response, "usage", None)
        if isinstance(usage, dict):
            prompt, completion, cached = _extract_usage(usage)
            self.prompt_tokens = prompt
            self.completion_tokens = completion
            self.cached_tokens = cached


class Diagnostics:
    """SQLite-backed AI call diagnostics with per-(provider, model, protocol) calibration."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._pending: dict[str, Trace] = {}
        self._pending_lock = threading.Lock()
        self._retry_scheduled = False
        self._cal_cache_lock = threading.Lock()
        self._cal_cache: dict[tuple[str, str, str], tuple[float, float]] = {}
        self._on_change: Any = None

    def set_on_change(self, callback: Any) -> None:
        self._on_change = callback

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            with self._store._connect(busy_timeout_ms=_SCHEMA_BUSY_TIMEOUT_MS) as conn:
                for statement in SCHEMA_SQL:
                    conn.execute(statement)
            self._schema_ready = True

    @contextlib.contextmanager
    def scope(
        self, run_id: str = "", phase: str = PHASE_DEFAULT, step: int = 0
    ) -> Iterator[TraceScope]:
        """Synchronous, nestable ContextVar scope supplying run_id/phase/step to the gateway."""
        ctx = TraceScope(
            self,
            _clean_label(run_id, 128),
            _normalize_phase(phase),
            _to_nonneg_int(step),
        )
        token = _CURRENT_SCOPE.set(ctx)
        try:
            yield ctx
        finally:
            _CURRENT_SCOPE.reset(token)

    def mark_started(
        self,
        run_id: str | None = None,
        phase: str | None = None,
        step: int | None = None,
        provider: Any = "",
        model: str = "",
        protocol: str = "",
        estimated_tokens: int = 0,
        *,
        started_at: float | None = None,
    ) -> Trace:
        scope = _CURRENT_SCOPE.get()
        if run_id is None:
            run_id = scope.run_id if scope is not None else ""
        if phase is None:
            phase = scope.phase if scope is not None else PHASE_DEFAULT
        if step is None:
            step = scope.step if scope is not None else 0

        pid, mdl, proto, in_price, out_price = _provider_fields(
            provider, model=model, protocol=protocol
        )
        now = float(started_at) if started_at is not None else time.time()
        trace = Trace(
            self,
            trace_id=uuid.uuid4().hex,
            run_id=_clean_label(run_id, 128),
            phase=_normalize_phase(phase),
            step=_to_nonneg_int(step),
            provider=pid,
            model=mdl,
            protocol=proto,
            started_at=now,
            estimated_tokens=_to_nonneg_int(estimated_tokens),
            input_price=in_price,
            output_price=out_price,
        )
        try:
            self.ensure_schema()
            with self._store._connect(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
                conn.execute(
                    """
                    INSERT INTO ai_diagnostics_traces (
                        id, run_id, phase, step, provider, model, protocol, status,
                        started_at, duration_ms, first_token_ms, retries, http_status,
                        error_kind, prompt_tokens, completion_tokens, cached_tokens,
                        estimated_tokens, cost_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, 0, NULL, 0, NULL, '', 0, 0, 0, ?, NULL)
                    """,
                    (
                        trace.id,
                        trace.run_id,
                        trace.phase,
                        trace.step,
                        trace.provider,
                        trace.model,
                        trace.protocol,
                        trace.started_at,
                        trace.estimated_tokens,
                    ),
                )
        except Exception:
            log_exception("diagnostics.start")
        return trace

    def mark_first_token(
        self,
        trace_or_id: Trace | str,
        elapsed_ms: float | int | None = None,
    ) -> int:
        trace = trace_or_id if isinstance(trace_or_id, Trace) else None
        if trace is not None:
            with trace._lock:
                if trace.first_token_ms is None:
                    if elapsed_ms is None:
                        elapsed = int(round(max(0.0, (time.perf_counter() - trace.started_perf) * 1000.0)))
                    else:
                        try:
                            elapsed = int(round(max(0.0, float(elapsed_ms))))
                        except (TypeError, ValueError, OverflowError):
                            elapsed = 0
                    trace.first_token_ms = elapsed
                value = int(trace.first_token_ms)
            trace_id = trace.id
        else:
            value = _to_nonneg_int(elapsed_ms)
            trace_id = str(trace_or_id)
        try:
            self.ensure_schema()
            with self._store._connect(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
                conn.execute(
                    """
                    UPDATE ai_diagnostics_traces
                    SET first_token_ms = COALESCE(first_token_ms, ?)
                    WHERE id = ?
                    """,
                    (value, trace_id),
                )
        except Exception:
            pass
        return value

    def finish(
        self,
        trace_or_id: Trace | str,
        status: str | None = None,
        *,
        duration_ms: int | float | None = None,
        first_token_ms: int | float | None = None,
        retries: int | None = None,
        http_status: int | None = None,
        error_kind: str | BaseException | None = None,
        usage: dict[str, Any] | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        cached_tokens: int | None = None,
        estimated_tokens: int | None = None,
        cost_usd: float | None = None,
    ) -> Trace:
        trace = trace_or_id if isinstance(trace_or_id, Trace) else self._load_trace(str(trace_or_id))
        if trace is None:
            return None  # type: ignore[return-value]
        with trace._lock:
            if trace.finished:
                return trace

            if isinstance(error_kind, BaseException):
                kind = classify_error(error_kind)
            elif isinstance(error_kind, str):
                kind = error_kind.strip().lower()
                if kind and kind not in VALID_ERROR_KINDS:
                    kind = "unknown"
            else:
                kind = trace.error_kind

            final_status = (status if status is not None else trace.status or "").strip().lower()
            if not final_status or final_status == "running":
                final_status = "error" if kind else "ok"
            elif final_status not in VALID_STATUSES:
                final_status = "error"
            if final_status == "error" and not kind:
                kind = "unknown"
            elif final_status == "cancelled":
                kind = "cancelled"
            elif final_status == "ok":
                kind = ""

            if duration_ms is None:
                elapsed = (time.perf_counter() - trace.started_perf) * 1000.0
                final_duration = int(round(max(0.0, elapsed)))
            else:
                final_duration = _to_nonneg_ms(duration_ms)

            if first_token_ms is not None:
                final_first_token: int | None = _to_nonneg_ms(first_token_ms)
            else:
                final_first_token = trace.first_token_ms

            final_retries = trace.retries if retries is None else _to_nonneg_int(retries)
            if http_status is None:
                final_http = trace.http_status
            else:
                try:
                    candidate_http = int(http_status)
                except (TypeError, ValueError):
                    candidate_http = 0
                final_http = candidate_http if 100 <= candidate_http <= 599 else None

            if usage is not None:
                u_prompt, u_completion, u_cached = _extract_usage(usage)
                final_prompt = u_prompt if prompt_tokens is None else _to_nonneg_int(prompt_tokens)
                final_completion = (
                    u_completion if completion_tokens is None else _to_nonneg_int(completion_tokens)
                )
                final_cached = u_cached if cached_tokens is None else _to_nonneg_int(cached_tokens)
            else:
                final_prompt = (
                    trace.prompt_tokens if prompt_tokens is None else _to_nonneg_int(prompt_tokens)
                )
                final_completion = (
                    trace.completion_tokens
                    if completion_tokens is None
                    else _to_nonneg_int(completion_tokens)
                )
                final_cached = (
                    trace.cached_tokens if cached_tokens is None else _to_nonneg_int(cached_tokens)
                )
            if final_prompt > 0:
                final_cached = min(final_cached, final_prompt)

            final_estimated = (
                trace.estimated_tokens
                if estimated_tokens is None
                else _to_nonneg_int(estimated_tokens)
            )

            if cost_usd is None:
                try:
                    final_cost = estimate_cost_usd(
                        final_prompt,
                        final_completion,
                        cached_tokens=final_cached,
                        input_price_per_1m=trace._input_price,
                        output_price_per_1m=trace._output_price,
                    )
                except Exception:
                    final_cost = None
            else:
                try:
                    candidate_cost = float(cost_usd)
                    final_cost = candidate_cost if math.isfinite(candidate_cost) and candidate_cost >= 0 else None
                except (TypeError, ValueError):
                    final_cost = None

            trace.status = final_status
            trace.duration_ms = final_duration
            trace.first_token_ms = final_first_token
            trace.retries = final_retries
            trace.http_status = final_http
            trace.error_kind = kind
            trace.prompt_tokens = final_prompt
            trace.completion_tokens = final_completion
            trace.cached_tokens = final_cached
            trace.estimated_tokens = final_estimated
            trace.cost_usd = final_cost
            self._commit_trace(trace, attempts=3)
        return trace

    def _commit_trace(self, trace: Trace, attempts: int) -> None:
        for attempt in range(attempts):
            try:
                self.ensure_schema()
                with self._store._connect(busy_timeout_ms=60) as conn:
                    updated = conn.execute(
                        """
                        UPDATE ai_diagnostics_traces
                        SET status = ?, duration_ms = ?, first_token_ms = ?, retries = ?,
                            http_status = ?, error_kind = ?, prompt_tokens = ?,
                            completion_tokens = ?, cached_tokens = ?, estimated_tokens = ?, cost_usd = ?
                        WHERE id = ? AND status = 'running'
                        """,
                        (trace.status, trace.duration_ms, trace.first_token_ms, trace.retries,
                         trace.http_status, trace.error_kind, trace.prompt_tokens, trace.completion_tokens,
                         trace.cached_tokens, trace.estimated_tokens, trace.cost_usd, trace.id),
                    ).rowcount
                break
            except Exception as exc:
                if isinstance(exc, sqlite3.OperationalError) and attempt + 1 < attempts:
                    time.sleep(0.03 * (2**attempt))
                    continue
                if attempts > 1:
                    log_exception("diagnostics.finish", exc)
                with self._pending_lock:
                    if len(self._pending) >= 256 and trace.id not in self._pending:
                        self._pending.pop(next(iter(self._pending)))
                    self._pending[trace.id] = trace
                    if attempts > 1 and not self._retry_scheduled:
                        timer = threading.Timer(0.5, self._retry_pending)
                        timer.daemon = True
                        timer.start()
                        self._retry_scheduled = True
                return
        with self._pending_lock:
            self._pending.pop(trace.id, None)
        if not updated:
            return
        trace.finished = True
        if callable(self._on_change):
            try:
                self._on_change(trace.run_id)
            except Exception:
                pass

        if trace.status == "ok" and trace.prompt_tokens > 0 and trace.estimated_tokens > 0:
            try:
                self.record_calibration(
                    trace.provider,
                    trace.model,
                    trace.protocol,
                    trace.estimated_tokens,
                    trace.prompt_tokens,
                )
            except Exception:
                pass

    def _retry_pending(self) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._retry_scheduled = False
        for trace in pending:
            with trace._lock:
                if not trace.finished:
                    self._commit_trace(trace, attempts=1)

    def _load_trace(self, trace_id: str) -> Trace | None:
        try:
            self.ensure_schema()
            with self._store._connect() as conn:
                row = conn.execute(
                    f"SELECT {', '.join(_TRACE_COLUMNS)} FROM ai_diagnostics_traces WHERE id = ?",
                    (trace_id,),
                ).fetchone()
        except Exception:
            return None
        if row is None:
            return None
        trace = Trace(
            self,
            trace_id=row["id"],
            run_id=row["run_id"],
            phase=row["phase"],
            step=_to_nonneg_int(row["step"]),
            provider=row["provider"],
            model=row["model"],
            protocol=row["protocol"],
            started_at=float(row["started_at"] or time.time()),
            estimated_tokens=_to_nonneg_int(row["estimated_tokens"]),
            input_price=0.0,
            output_price=0.0,
        )
        trace.status = str(row["status"] or "running")
        trace.duration_ms = _to_nonneg_int(row["duration_ms"])
        trace.first_token_ms = (
            _to_nonneg_int(row["first_token_ms"]) if row["first_token_ms"] is not None else None
        )
        trace.retries = _to_nonneg_int(row["retries"])
        trace.http_status = row["http_status"]
        trace.error_kind = str(row["error_kind"] or "")
        trace.prompt_tokens = _to_nonneg_int(row["prompt_tokens"])
        trace.completion_tokens = _to_nonneg_int(row["completion_tokens"])
        trace.cached_tokens = _to_nonneg_int(row["cached_tokens"])
        trace.cost_usd = row["cost_usd"]
        trace.finished = trace.status != "running"
        trace.started_perf = time.perf_counter() - (trace.duration_ms / 1000.0)
        return trace

    @contextlib.contextmanager
    def trace(
        self,
        provider: Any = "",
        run_id: str | None = None,
        phase: str | None = None,
        step: int | None = None,
        estimated_tokens: int = 0,
        *,
        model: str = "",
        protocol: str = "",
    ) -> Iterator[Trace]:
        trace = self.mark_started(
            run_id,
            phase,
            step,
            provider,
            model=model,
            protocol=protocol,
            estimated_tokens=estimated_tokens,
        )
        token = _CURRENT_ACTIVE_TRACE.set(trace)
        try:
            yield trace
        except asyncio.CancelledError:
            self.finish(trace, "cancelled", error_kind="cancelled")
            raise
        except Exception as exc:
            self.finish(trace, "error", error_kind=classify_error(exc))
            raise
        else:
            self.finish(trace, "ok" if not trace.finished else trace.status)
        finally:
            _CURRENT_ACTIVE_TRACE.reset(token)

    def list_traces(
        self,
        run_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
        *,
        for_archive: bool = False,
    ) -> dict[str, Any]:
        self.ensure_schema()
        with self._pending_lock:
            pending = [trace for trace in self._pending.values() if run_id is None or trace.run_id == run_id]
        for trace in pending[:4]:
            with trace._lock:
                if not trace.finished:
                    self._commit_trace(trace, attempts=1)
        try:
            limit_n = int(limit)
        except (TypeError, ValueError):
            limit_n = 100
        limit_n = max(0, min(limit_n, 10000 if for_archive else 500))
        try:
            offset_n = max(0, int(offset))
        except (TypeError, ValueError):
            offset_n = 0

        where = ""
        params: list[Any] = []
        if run_id is not None:
            where = " WHERE run_id = ?"
            params.append(str(run_id))
        with self._store._connect() as conn:
            if for_archive:
                conn.execute("BEGIN")
            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM ai_diagnostics_traces{where}", params
            ).fetchone()
            total = int(total_row["c"] if total_row is not None else 0)
            if limit_n <= 0:
                rows = []
            else:
                rows = conn.execute(
                    f"SELECT {', '.join(_TRACE_COLUMNS)} FROM ai_diagnostics_traces{where} "
                    "ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (*params, limit_n, offset_n),
                ).fetchall()
            latest = conn.execute(
                f"SELECT {', '.join(_TRACE_COLUMNS)} FROM ai_diagnostics_traces WHERE rowid IN ("
                "SELECT seq FROM (SELECT rowid AS seq, ROW_NUMBER() OVER ("
                "PARTITION BY phase ORDER BY started_at DESC, rowid DESC) AS rank "
                f"FROM ai_diagnostics_traces{where}) WHERE rank = 1) "
                "ORDER BY started_at DESC, rowid DESC", params,
            ).fetchall()
        with self._pending_lock:
            unsaved = {key: value for key, value in self._pending.items() if run_id is None or value.run_id == run_id}

        def display(row: Any) -> dict[str, Any]:
            trace = unsaved.get(row["id"])
            if trace and row["status"] == "running":
                return self._row_to_item({key: getattr(trace, key) for key in _TRACE_COLUMNS})
            return self._row_to_item(row)

        return {"items": [display(row) for row in rows], "total": total,
                "latest_by_phase": [display(row) for row in latest], "persist_pending": bool(unsaved)}

    @staticmethod
    def _row_to_item(row: Any) -> dict[str, Any]:
        first_token = row["first_token_ms"]
        http_status = row["http_status"]
        cost_usd = row["cost_usd"]
        return {
            "id": str(row["id"]),
            "run_id": str(row["run_id"] or ""),
            "phase": str(row["phase"] or PHASE_DEFAULT),
            "step": _to_nonneg_int(row["step"]),
            "provider": str(row["provider"] or ""),
            "model": str(row["model"] or ""),
            "protocol": str(row["protocol"] or ""),
            "status": str(row["status"] or "running"),
            "started_at": float(row["started_at"] or 0.0),
            "duration_ms": _to_nonneg_int(row["duration_ms"]),
            "first_token_ms": _to_nonneg_int(first_token) if first_token is not None else None,
            "retries": _to_nonneg_int(row["retries"]),
            "http_status": int(http_status) if http_status is not None else None,
            "error_kind": str(row["error_kind"] or ""),
            "prompt_tokens": _to_nonneg_int(row["prompt_tokens"]),
            "completion_tokens": _to_nonneg_int(row["completion_tokens"]),
            "cached_tokens": _to_nonneg_int(row["cached_tokens"]),
            "estimated_tokens": _to_nonneg_int(row["estimated_tokens"]),
            "cost_usd": float(cost_usd) if cost_usd is not None else None,
        }

    def record_calibration(
        self,
        provider: Any,
        model: Any = "",
        protocol: Any = "",
        estimated_tokens: Any = 0,
        actual_tokens: Any = 0,
    ) -> bool:
        """Record one accepted real-usage sample; returns False when rejected/skipped."""
        try:
            est = _to_nonneg_int(estimated_tokens)
            actual = _to_nonneg_int(actual_tokens)
            if est < _CALIBRATION_MIN_ESTIMATED_TOKENS or actual <= 0:
                return False
            key = _calibration_key(
                provider, model=str(model or ""), protocol=str(protocol or "")
            )
            if key is None:
                return False
            pid, mdl, proto = key
            ratio = actual / est
            if not math.isfinite(ratio):
                return False
            if ratio < _CALIBRATION_MIN_RATIO or ratio > _CALIBRATION_MAX_RATIO:
                return False
            self.ensure_schema()
            with self._store._connect(immediate=True, busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
                row = conn.execute(
                    """
                    SELECT actual_tokens, estimated_tokens, samples
                    FROM ai_token_calibrations
                    WHERE provider = ? AND model = ? AND protocol = ?
                    """,
                    (pid, mdl, proto),
                ).fetchone()
                if row is not None:
                    samples = _to_nonneg_int(row["samples"])
                    prev_actual = _to_nonneg_int(row["actual_tokens"])
                    prev_est = _to_nonneg_int(row["estimated_tokens"])
                    if samples >= _CALIBRATION_MIN_SAMPLES_FOR_OUTLIER and prev_est > 0:
                        prev_ratio = prev_actual / prev_est
                        if prev_ratio > 0 and (
                            ratio < prev_ratio / _CALIBRATION_OUTLIER_FACTOR
                            or ratio > prev_ratio * _CALIBRATION_OUTLIER_FACTOR
                        ):
                            return False
                conn.execute(
                    """
                    INSERT INTO ai_token_calibrations (
                        provider, model, protocol, actual_tokens, estimated_tokens, samples, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(provider, model, protocol) DO UPDATE SET
                        actual_tokens = actual_tokens + excluded.actual_tokens,
                        estimated_tokens = estimated_tokens + excluded.estimated_tokens,
                        samples = samples + 1,
                        updated_at = excluded.updated_at
                    """,
                    (pid, mdl, proto, actual, est, time.time()),
                )
            with self._cal_cache_lock:
                self._cal_cache.pop((pid, mdl, proto), None)
            return True
        except Exception:
            return False

    def calibrate(
        self,
        provider: Any,
        estimated_tokens: Any,
        *,
        model: str = "",
        protocol: str = "",
    ) -> int:
        """Scale an estimated token count by observed actual/estimated ratio for this provider."""
        try:
            est = _to_nonneg_int(estimated_tokens)
        except Exception:
            est = 0
        if est <= 0:
            return 0
        try:
            key = _calibration_key(provider, model=model, protocol=protocol)
            if key is None:
                return est
            pid, mdl, proto = key
            now_mono = time.monotonic()
            with self._cal_cache_lock:
                cached = self._cal_cache.get(key)
                if cached is not None and now_mono < cached[0]:
                    ratio = cached[1]
                    return max(0, int(math.ceil(est * ratio))) if ratio > 0 else est
            self.ensure_schema()
            with self._store._connect(busy_timeout_ms=_READ_BUSY_TIMEOUT_MS) as conn:
                row = conn.execute(
                    "SELECT SUM(actual_tokens) AS actual, SUM(estimated_tokens) AS estimated "
                    "FROM ai_token_calibrations "
                    "WHERE provider = ? AND model = ? AND protocol = ?",
                    (pid, mdl, proto),
                ).fetchone()
            ratio = 0.0
            if row is not None:
                actual_sum = _to_nonneg_int(row["actual"])
                est_sum = _to_nonneg_int(row["estimated"])
                if actual_sum > 0 and est_sum > 0:
                    raw_ratio = actual_sum / est_sum
                    if math.isfinite(raw_ratio) and raw_ratio > 0:
                        ratio = max(_CALIBRATION_RATIO_FLOOR, min(_CALIBRATION_RATIO_CEIL, raw_ratio))
            with self._cal_cache_lock:
                if len(self._cal_cache) >= 256:
                    self._cal_cache.clear()
                self._cal_cache[key] = (now_mono + 30.0, ratio)
            if ratio <= 0:
                return est
            return max(0, int(math.ceil(est * ratio)))
        except Exception:
            return est

    def global_summary(self, *, days: int = 7) -> dict[str, Any]:
        """Aggregate cross-run LLM cost, latency, cache hit rate, and reliability over the last `days`."""
        window_days = max(1, min(int(days or 7), 90))
        since_ts = time.time() - window_days * 86400.0
        self.ensure_schema()
        with self._store._connect(busy_timeout_ms=_READ_BUSY_TIMEOUT_MS) as conn:
            rows = conn.execute(
                """
                SELECT provider, model, protocol, status, started_at, duration_ms,
                       first_token_ms, retries, error_kind,
                       prompt_tokens, completion_tokens, cached_tokens, cost_usd
                FROM ai_diagnostics_traces
                WHERE started_at >= ?
                ORDER BY started_at DESC
                LIMIT 20000
                """,
                (since_ts,),
            ).fetchall()

        total_calls = 0
        ok_calls = 0
        error_calls = 0
        cancelled_calls = 0
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        total_cost = 0.0
        dur_sum = 0
        dur_cnt = 0
        ttft_sum = 0
        ttft_cnt = 0
        by_day: dict[str, dict[str, Any]] = {}
        by_model: dict[tuple[str, str, str], dict[str, Any]] = {}

        for r in rows:
            total_calls += 1
            st = str(r["status"] or "")
            if st == "ok":
                ok_calls += 1
            elif st == "error":
                error_calls += 1
            elif st == "cancelled":
                cancelled_calls += 1
            pt = _to_nonneg_int(r["prompt_tokens"])
            ct = _to_nonneg_int(r["completion_tokens"])
            cached = _to_nonneg_int(r["cached_tokens"])
            cost = float(r["cost_usd"] or 0.0) if r["cost_usd"] is not None else 0.0
            if not math.isfinite(cost) or cost < 0:
                cost = 0.0
            dur = _to_nonneg_int(r["duration_ms"])
            ttft = r["first_token_ms"]

            prompt_tokens += pt
            completion_tokens += ct
            cached_tokens += cached
            total_cost += cost
            if dur > 0:
                dur_sum += dur
                dur_cnt += 1
            if ttft is not None and _to_nonneg_int(ttft) > 0:
                ttft_sum += _to_nonneg_int(ttft)
                ttft_cnt += 1

            day_key = time.strftime("%Y-%m-%d", time.localtime(float(r["started_at"] or 0.0)))
            dbucket = by_day.setdefault(
                day_key,
                {"date": day_key, "calls": 0, "errors": 0, "tokens": 0, "cached_tokens": 0, "cost_usd": 0.0},
            )
            dbucket["calls"] += 1
            if st == "error":
                dbucket["errors"] += 1
            dbucket["tokens"] += pt + ct
            dbucket["cached_tokens"] += cached
            dbucket["cost_usd"] += cost

            mkey = (str(r["provider"] or ""), str(r["model"] or ""), str(r["protocol"] or ""))
            mbucket = by_model.setdefault(
                mkey,
                {
                    "provider": mkey[0],
                    "model": mkey[1],
                    "protocol": mkey[2],
                    "calls": 0,
                    "ok_calls": 0,
                    "error_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cached_tokens": 0,
                    "cost_usd": 0.0,
                    "_dur_sum": 0,
                    "_dur_cnt": 0,
                    "_ttft_sum": 0,
                    "_ttft_cnt": 0,
                },
            )
            mbucket["calls"] += 1
            if st == "ok":
                mbucket["ok_calls"] += 1
            elif st == "error":
                mbucket["error_calls"] += 1
            mbucket["prompt_tokens"] += pt
            mbucket["completion_tokens"] += ct
            mbucket["cached_tokens"] += cached
            mbucket["cost_usd"] += cost
            if dur > 0:
                mbucket["_dur_sum"] += dur
                mbucket["_dur_cnt"] += 1
            if ttft is not None and _to_nonneg_int(ttft) > 0:
                mbucket["_ttft_sum"] += _to_nonneg_int(ttft)
                mbucket["_ttft_cnt"] += 1

        daily_list = [
            {**d, "cost_usd": round(d["cost_usd"], 6)}
            for d in sorted(by_day.values(), key=lambda x: x["date"])
        ]
        model_list: list[dict[str, Any]] = []
        for m in sorted(by_model.values(), key=lambda x: (x["cost_usd"], x["calls"]), reverse=True)[:20]:
            m_pt = m["prompt_tokens"]
            model_list.append(
                {
                    "provider": m["provider"],
                    "model": m["model"],
                    "protocol": m["protocol"],
                    "calls": m["calls"],
                    "ok_calls": m["ok_calls"],
                    "error_calls": m["error_calls"],
                    "error_rate": round(m["error_calls"] / m["calls"], 4) if m["calls"] else 0.0,
                    "prompt_tokens": m_pt,
                    "completion_tokens": m["completion_tokens"],
                    "cached_tokens": m["cached_tokens"],
                    "cache_hit_rate": round(m["cached_tokens"] / m_pt, 4) if m_pt > 0 else 0.0,
                    "cost_usd": round(m["cost_usd"], 6),
                    "avg_duration_ms": int(round(m["_dur_sum"] / m["_dur_cnt"])) if m["_dur_cnt"] else 0,
                    "avg_first_token_ms": int(round(m["_ttft_sum"] / m["_ttft_cnt"])) if m["_ttft_cnt"] else 0,
                }
            )

        return {
            "days": window_days,
            "total_calls": total_calls,
            "ok_calls": ok_calls,
            "error_calls": error_calls,
            "cancelled_calls": cancelled_calls,
            "error_rate": round(error_calls / total_calls, 4) if total_calls else 0.0,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cached_tokens": cached_tokens,
            "cache_hit_rate": round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0,
            "total_cost_usd": round(total_cost, 6),
            "avg_duration_ms": int(round(dur_sum / dur_cnt)) if dur_cnt else 0,
            "avg_first_token_ms": int(round(ttft_sum / ttft_cnt)) if ttft_cnt else 0,
            "daily": daily_list,
            "by_model": model_list,
        }

    def purge_run(self, run_id: str) -> int:
        with self._pending_lock:
            self._pending = {key: trace for key, trace in self._pending.items() if trace.run_id != run_id}
        try:
            self.ensure_schema()
            with self._store._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM ai_diagnostics_traces WHERE run_id = ?", (str(run_id),)
                )
                return int(cur.rowcount or 0)
        except Exception:
            return 0

    def recover_stale_running(self, older_than_seconds: float = 0.0) -> int:
        """Mark leftover ``running`` traces (from a crash/restart) as cancelled."""
        try:
            self.ensure_schema()
            cutoff = time.time() - max(0.0, _to_nonneg_float(older_than_seconds))
            with self._store._connect(busy_timeout_ms=_WRITE_BUSY_TIMEOUT_MS) as conn:
                cur = conn.execute(
                    """
                    UPDATE ai_diagnostics_traces
                    SET status = 'cancelled', error_kind = 'restart_recovery'
                    WHERE status = 'running' AND started_at <= ?
                    """,
                    (cutoff,),
                )
                return int(cur.rowcount or 0)
        except Exception:
            return 0


def current_trace() -> TraceScope | Trace | None:
    """Return the active trace (inside ``Diagnostics.trace``) or active scope."""
    trace = _CURRENT_ACTIVE_TRACE.get()
    if trace is not None:
        return trace
    return _CURRENT_SCOPE.get()


__all__ = [
    "Diagnostics",
    "Trace",
    "TraceScope",
    "classify_error",
    "current_trace",
    "SCHEMA_SQL",
    "RECOMMENDED_PHASES",
    "VALID_STATUSES",
    "VALID_ERROR_KINDS",
    "PHASE_MODEL",
    "PHASE_PLAN",
    "PHASE_EXECUTE",
    "PHASE_OBSERVE",
    "PHASE_COMPACT",
    "PHASE_SUMMARY",
    "PHASE_VISION",
    "PHASE_UTILITY",
    "PHASE_PROBE",
    "PHASE_TITLE",
    "PHASE_ACT",
    "PHASE_TOOL",
    "PHASE_DEFAULT",
]

"""Multi-Protocol Custom AI Provider Gateway (Streaming + Dynamic Model Discovery).

Normalizes real-time streaming chat turns, structured Tool Calling, and remote model discovery across 4 protocols:
1. `openai_chat`        -> OpenAI Chat Completions (`POST .../chat/completions`, `GET .../models`)
2. `openai_responses`   -> OpenAI Responses API (`POST .../responses`, `GET .../models`)
3. `anthropic_messages` -> Anthropic Messages API (`POST .../v1/messages`, `GET .../v1/models`)
4. `gemini_native`      -> Google Gemini API (`POST .../v1beta/models/{model}:streamGenerateContent?alt=sse`, `GET .../v1beta/models`)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import hashlib
import html
import inspect
import json
import logging
import math
import os
import random
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, NotRequired, TypedDict

import httpx

from .ai_diagnostics import Diagnostics, classify_error, current_trace
from .context_compactor import estimate_wire_tokens
from .watchdog import SystemWatchdog, WatchdogScope, current_watchdog_scope

DeltaCallback = Callable[[str], Any | Awaitable[Any]] | None

logger = logging.getLogger(__name__)


@dataclass
class _CallStats:
    started_perf: float = field(default_factory=time.perf_counter)
    retries: int = 0
    http_status: int | None = None
    first_token_at: float | None = None


_CALL_STATS: contextvars.ContextVar[_CallStats | None] = contextvars.ContextVar(
    "llm_gateway_call_stats", default=None
)


def _note_http_status(status: Any) -> None:
    stats = _CALL_STATS.get()
    if stats is None:
        return
    try:
        code = int(status)
    except (TypeError, ValueError):
        return
    if 100 <= code <= 599:
        stats.http_status = code


def _note_retry(status: Any = None) -> None:
    stats = _CALL_STATS.get()
    if stats is None:
        return
    stats.retries += 1
    if status is not None:
        _note_http_status(status)


def _note_first_token() -> None:
    stats = _CALL_STATS.get()
    if stats is not None and stats.first_token_at is None:
        stats.first_token_at = time.perf_counter()


def _provider_protocol(provider: dict[str, Any]) -> str:
    return str((provider or {}).get("protocol") or "openai_chat").strip().lower()


def _estimate_call_tokens(
    *,
    system_prompt: str,
    messages: list[dict[str, Any]] | None,
    tools: list[dict[str, Any]] | None,
    image_count: int = 0,
) -> int:
    try:
        total = estimate_wire_tokens(
            list(messages or []),
            system_prompt=str(system_prompt or ""),
            tools=tools,
        )
        extra_images = 0
        for msg in messages or []:
            if not isinstance(msg, dict):
                continue
            imgs = msg.get("images")
            if isinstance(imgs, list) and imgs:
                atts = msg.get("attachments")
                att_images = (
                    sum(1 for a in atts if isinstance(a, dict) and a.get("kind") == "image")
                    if isinstance(atts, list)
                    else 0
                )
                extra_images += max(0, len(imgs) - att_images)
        total += max(0, int(image_count or 0)) * 1200 + extra_images * 1200
        return max(0, int(total))
    except Exception:
        return 0


class _DiagCall:
    __slots__ = ("diagnostics", "trace", "stats", "response", "finished")

    def __init__(self, diagnostics: Diagnostics, trace: Any, stats: _CallStats) -> None:
        self.diagnostics = diagnostics
        self.trace = trace
        self.stats = stats
        self.response: Any = None
        self.finished = False

    def observe_response(self, response: Any) -> None:
        self.response = response


# Transient status codes worth retrying (including Cloudflare 520-524 origin/timeout errors
# and 408 Request Timeout). Everything else in the 4xx/5xx space is either a bug in the
# request (400/422), a credential problem (401/403), or a condition a retry cannot fix.
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
_RETRYABLE_EXC = (httpx.TimeoutException, httpx.TransportError)
_HTML_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_CF_RAY_RE = re.compile(r"(?is)Ray ID\s*:\s*(?:<[^>]+>\s*)*([0-9a-f]{8,24})")


def _summarize_http_error_body(raw_body: str, content_type: str = "") -> str:
    """Keep JSON/plain error payloads intact while condensing HTML gateway pages (e.g. Cloudflare 524)."""
    text = (raw_body or "").strip()
    if not text:
        return ""
    low_ct = (content_type or "").lower()
    low_head = text[:200].lower()
    looks_html = (
        "text/html" in low_ct
        or low_head.startswith("<!doctype html")
        or low_head.startswith("<html")
        or ("<html" in low_head and "<head" in low_head)
    )
    if not looks_html:
        return text[:500]

    title_match = _HTML_TITLE_RE.search(text)
    title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip() if title_match else ""
    ray_match = _CF_RAY_RE.search(text)
    ray_id = ray_match.group(1).strip() if ray_match else ""
    if title:
        return f"{title} (CF Ray ID: {ray_id})"[:300] if ray_id else title[:300]

    stripped = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", text)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    stripped = re.sub(r"\s+", " ", html.unescape(stripped)).strip()
    return stripped[:300] or text[:300]

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY = 0.5
MAX_DELAY = 8.0

# Output budget used when a provider row predates the max_tokens column or holds 0/garbage.
# 4096 was too small for "write the finished document in one turn" tasks: the model hits the
# ceiling mid-sentence, and the half-written reply poisons the next turn. All four protocol
# paths share this floor so behaviour does not silently differ by protocol.
DEFAULT_MAX_TOKENS = 8192
MIN_MAX_TOKENS = 1
MAX_MAX_TOKENS = 65536
MAX_CONTEXT_WINDOW_TOKENS = 10_000_000


class ModelCatalogItem(TypedDict):
    id: str
    label: str
    max_output_tokens: NotRequired[int]
    context_window: NotRequired[int]
    reasoning_efforts: NotRequired[list[str]]


_REASONING_EFFORT_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_MAX_REASONING_EFFORTS = 16


def normalize_reasoning_effort_token(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    if not _REASONING_EFFORT_TOKEN_RE.fullmatch(val):
        raise ValueError(f"无效的思考强度标识：{raw}")
    return val


def normalize_reasoning_efforts(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw_list:
        if isinstance(item, dict):
            item = item.get("value") or item.get("id") or item.get("effort") or item.get("level")
        if not isinstance(item, str):
            continue
        tok = item.strip().lower()
        if tok and _REASONING_EFFORT_TOKEN_RE.fullmatch(tok) and tok not in out:
            out.append(tok)
        if len(out) >= _MAX_REASONING_EFFORTS:
            break
    return out


def _model_reasoning_efforts(item: dict[str, Any]) -> list[str] | None:
    """Extract provider-advertised thinking/reasoning effort options without inventing hardcoded fallbacks."""
    caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
    reasoning = item.get("reasoning") if isinstance(item.get("reasoning"), dict) else {}
    thinking = item.get("thinking") if isinstance(item.get("thinking"), dict) else {}
    limits = item.get("limits") if isinstance(item.get("limits"), dict) else {}

    cap_re = caps.get("reasoning_effort")
    cap_re_vals = (
        cap_re.get("values") or cap_re.get("options") or cap_re.get("enum") or cap_re.get("supported")
        if isinstance(cap_re, dict)
        else cap_re
    )
    re_eff = reasoning.get("effort")
    re_eff_vals = (
        re_eff.get("values") or re_eff.get("options") or re_eff.get("enum") or re_eff.get("supported")
        if isinstance(re_eff, dict)
        else re_eff
    )
    candidates = (
        item.get("reasoning_efforts"),
        item.get("supported_reasoning_efforts"),
        item.get("reasoning_effort_options"),
        item.get("reasoning_effort_levels"),
        item.get("thinking_levels"),
        item.get("thinkingLevels"),
        item.get("supported_thinking_levels"),
        item.get("thinking_efforts"),
        item.get("effort_levels"),
        item.get("supported_efforts"),
        reasoning.get("efforts"),
        reasoning.get("supported_efforts"),
        reasoning.get("levels"),
        re_eff_vals,
        thinking.get("levels"),
        thinking.get("supported_levels"),
        thinking.get("efforts"),
        caps.get("reasoning_efforts"),
        caps.get("supported_reasoning_efforts"),
        caps.get("thinking_levels"),
        caps.get("effort_levels"),
        cap_re_vals,
        limits.get("reasoning_efforts"),
    )
    for raw in candidates:
        norm = normalize_reasoning_efforts(raw)
        if norm:
            return norm
    return None


def _coerce_pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            value = int(float(s)) if "." in s else int(s)
        except ValueError:
            return None
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = int(value)
    if type(value) is int and value > 0:
        return value
    return None


def _model_output_limit(item: dict[str, Any]) -> int | None:
    top_provider = item.get("top_provider")
    limits = item.get("limits")
    upstream_limit = top_provider.get("max_completion_tokens") if isinstance(top_provider, dict) else None
    limits_out = (
        (limits.get("max_output_tokens") or limits.get("output_tokens"))
        if isinstance(limits, dict)
        else None
    )
    for raw in (
        item.get("outputTokenLimit"),
        item.get("output_token_limit"),
        item.get("max_output_tokens"),
        item.get("maxOutputTokens"),
        item.get("max_completion_tokens"),
        upstream_limit,
        limits_out,
        item.get("max_tokens"),
    ):
        val = _coerce_pos_int(raw)
        if val is not None:
            return min(MAX_MAX_TOKENS, val)
    return None


def _model_context_window(item: dict[str, Any]) -> int | None:
    """Extract total/input context window tokens from OpenAI-compat, OpenRouter, LiteLLM, vLLM, Anthropic, or Gemini model metadata."""
    top_provider = item.get("top_provider")
    limits = item.get("limits")
    arch = item.get("architecture")
    tp_ctx = (
        (top_provider.get("context_length") or top_provider.get("context_window"))
        if isinstance(top_provider, dict)
        else None
    )
    lim_ctx = (
        (limits.get("context_window") or limits.get("context_length") or limits.get("max_input_tokens") or limits.get("input_tokens"))
        if isinstance(limits, dict)
        else None
    )
    arch_ctx = (
        (arch.get("context_length") or arch.get("context_window"))
        if isinstance(arch, dict)
        else None
    )
    for raw in (
        item.get("context_window"),
        item.get("context_length"),
        item.get("contextLength"),
        item.get("contextWindow"),
        item.get("max_context_length"),
        item.get("max_input_tokens"),
        item.get("maxInputTokens"),
        item.get("inputTokenLimit"),
        item.get("input_token_limit"),
        item.get("max_model_len"),
        item.get("num_ctx"),
        item.get("n_ctx"),
        tp_ctx,
        lim_ctx,
        arch_ctx,
    ):
        val = _coerce_pos_int(raw)
        if val is not None and val >= 1024:
            return min(MAX_CONTEXT_WINDOW_TOKENS, val)
    return None


def resolve_max_tokens(provider: dict[str, Any], *, fallback: int = DEFAULT_MAX_TOKENS) -> int:
    """Read the provider's output cap, clamping junk and out-of-range values into a sane band."""
    try:
        value = int(provider.get("max_tokens") or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        value = fallback
    return max(MIN_MAX_TOKENS, min(MAX_MAX_TOKENS, value))


def _retry_delay(attempt: int, base_delay: float, resp: httpx.Response | None = None) -> float:
    """Backoff for the given (1-based) attempt, honoring Retry-After when present."""
    if resp is not None:
        raw = (resp.headers.get("retry-after") or "").strip()
        if raw:
            wait: float | None = None
            try:
                wait = float(raw)
            except ValueError:
                try:
                    from email.utils import parsedate_to_datetime

                    wait = parsedate_to_datetime(raw).timestamp() - time.time()
                except Exception:
                    wait = None
            if wait is not None:
                return max(0.0, min(wait, MAX_DELAY))
    # Exponential with jitter, capped. attempt=1 -> ~base_delay, attempt=2 -> ~2x, ...
    return min(base_delay * (2 ** (attempt - 1)) * (0.5 + random.random() / 2), MAX_DELAY)


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    body: Any,
    label: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
) -> httpx.Response:
    """POST with retry on transient failures; raises RuntimeError on a non-retryable status.

    Returns the (successful) response with its body already read, so the caller can
    parse JSON without worrying about the connection being retried underneath it.
    """
    attempts = max(1, int(max_attempts))
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        resp: httpx.Response | None = None
        try:
            resp = await client.post(url, headers=headers, json=body)
        except _RETRYABLE_EXC as exc:
            last_exc = exc
            if attempt >= attempts:
                raise
            _note_retry()
            logger.warning("%s: attempt %d/%d failed (%s), retrying", label, attempt, attempts, type(exc).__name__)
            await asyncio_sleep(_retry_delay(attempt, base_delay))
            continue

        _note_http_status(resp.status_code)
        if resp.status_code < 400:
            return resp

        if resp.status_code in _RETRYABLE_STATUS and attempt < attempts:
            _note_retry(resp.status_code)
            logger.warning(
                "%s: attempt %d/%d got HTTP %d, retrying", label, attempt, attempts, resp.status_code
            )
            await asyncio_sleep(_retry_delay(attempt, base_delay, resp))
            continue

        summary = _summarize_http_error_body(resp.text, resp.headers.get("content-type", ""))
        raise LLMHTTPError(resp.status_code, f"{label} HTTP {resp.status_code}: {summary}", summary)

    # Unreachable in practice: every loop branch either returns, raises, or sleeps.
    raise RuntimeError(f"{label} failed after {attempts} attempts: {last_exc}")


async def asyncio_sleep(delay: float) -> None:
    """Indirection so tests can patch the sleeper without monkeypatching asyncio."""
    import asyncio

    await asyncio.sleep(delay)


@contextlib.asynccontextmanager
async def _stream_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    body: Any,
    label: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY,
):
    """Open a streaming response, retrying only before the caller starts consuming it.

    Yields an open `httpx.Response`. Retries cover connection failures and transient
    statuses on the initial response. Once this context manager yields, the caller
    owns the response: an error mid-stream propagates and is never retried (a retry
    would replay already-emitted deltas).
    """
    attempts = max(1, int(max_attempts))
    last_exc: BaseException | None = None
    stack = contextlib.AsyncExitStack()
    try:
        for attempt in range(1, attempts + 1):
            # Bind the stream context manager to a local for the whole attempt. Letting
            # `client.stream(...)` be a temporary would drop the only reference to it as
            # soon as `__aenter__` returns; the garbage collector then finalizes it
            # mid-stream and the connection dies with `httpx.ReadError('')` a few frames
            # in. That looks like a provider failure but is purely a lifetime bug.
            stream_cm = client.stream("POST", url, headers=headers, json=body)
            try:
                resp = await stream_cm.__aenter__()
            except _RETRYABLE_EXC as exc:
                last_exc = exc
                if attempt >= attempts:
                    raise
                _note_retry()
                logger.warning(
                    "%s: stream attempt %d/%d failed (%s), retrying", label, attempt, attempts, type(exc).__name__
                )
                await asyncio_sleep(_retry_delay(attempt, base_delay))
                continue

            _note_http_status(resp.status_code)
            if resp.status_code < 400:
                # Close the response *and* exit the stream context, in that order.
                stack.push_async_callback(stream_cm.__aexit__, None, None, None)
                break

            if resp.status_code in _RETRYABLE_STATUS and attempt < attempts:
                _note_retry(resp.status_code)
                logger.warning(
                    "%s: stream attempt %d/%d got HTTP %d, retrying", label, attempt, attempts, resp.status_code
                )
                delay = _retry_delay(attempt, base_delay, resp)
                await stream_cm.__aexit__(None, None, None)
                await asyncio_sleep(delay)
                continue

            err_txt = (await resp.aread()).decode("utf-8", errors="replace")
            summary = _summarize_http_error_body(err_txt, resp.headers.get("content-type", ""))
            await stream_cm.__aexit__(None, None, None)
            raise LLMHTTPError(resp.status_code, f"{label} HTTP {resp.status_code}: {summary}", summary)
        else:
            raise RuntimeError(f"{label} stream failed after {attempts} attempts: {last_exc}")

        # The response stays open for the caller; the finally below closes it. Nothing
        # here catches errors raised while the caller consumes the stream.
        yield resp
    finally:
        await stack.aclose()


async def _emit_delta(cb: DeltaCallback, chunk: str) -> None:
    if not chunk:
        return
    _note_first_token()
    if not cb:
        return
    res = cb(chunk)
    if inspect.isawaitable(res):
        await res


@dataclass
class NormalizedToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"id": self.id, "name": self.name, "arguments": self.arguments}
        if self.thought_signature:
            d["thought_signature"] = self.thought_signature
        return d


@dataclass
class NormalizedLLMResponse:
    content: str = ""
    reasoning: str = ""
    # Signed Anthropic `thinking` / `redacted_thinking` blocks required for multi-turn replay.
    thinking_blocks: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[NormalizedToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    raw_model: str = ""
    # Why the model stopped: "stop", "length", "tool_calls", "content_filter", ...
    # A turn that ends on "length" looks identical to a finished answer unless this is
    # surfaced, so it is kept even when the content is empty.
    finish_reason: str = ""
    # Set when the model produced no tool calls and no usable text — a silent dead end.
    empty_turn: bool = False


def _safe_parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except Exception:
            return {"_raw": s}
    return {}


def _strip_additional_properties_for_gemini(schema: Any) -> Any:
    """Recursively clean JSON Schema fields unsupported by strict Gemini REST declarations."""
    if isinstance(schema, dict):
        cleaned = {}
        for k, v in schema.items():
            if k in ("additionalProperties", "$schema", "default"):
                continue
            cleaned[k] = _strip_additional_properties_for_gemini(v)
        return cleaned
    if isinstance(schema, list):
        return [_strip_additional_properties_for_gemini(x) for x in schema]
    return schema


def _resolve_docker_host_url(url: str) -> str:
    s = (url or "").strip()
    if not s or os.environ.get("WORKBENCH_IN_DOCKER") != "1":
        return s
    return (
        s.replace("://127.0.0.1:", "://host.docker.internal:")
        .replace("://localhost:", "://host.docker.internal:")
        .replace("@127.0.0.1:", "@host.docker.internal:")
        .replace("@localhost:", "@host.docker.internal:")
    )


def _strip_endpoint_suffix(base_url: str) -> str:
    b = _resolve_docker_host_url(base_url).rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/v1/messages", "/messages"):
        if b.endswith(suffix):
            b = b[: -len(suffix)].rstrip("/")
            break
    return b


def _wants_stream_usage(provider: dict[str, Any]) -> bool:
    """Whether the provider should be asked to report token usage on streamed responses.

    Defaults to on; a provider can turn it off when its endpoint rejects `stream_options`.
    """
    raw = provider.get("stream_usage")
    if raw is None or raw == "":
        return True
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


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


class UnifiedLLMGateway:
    """Executes streaming tool-enabled LLM turns and model discovery on the Control Plane."""

    def __init__(
        self,
        *,
        watchdog: SystemWatchdog | None = None,
        diagnostics: Diagnostics | None = None,
    ) -> None:
        self.key_pool = _KeyRotationPool()
        self.watchdog: SystemWatchdog = watchdog if watchdog is not None else SystemWatchdog()
        self.diagnostics = diagnostics

    @contextlib.asynccontextmanager
    async def _diagnostics_call(
        self,
        *,
        provider: dict[str, Any],
        protocol: str,
        system_prompt: str,
        messages: list[dict[str, Any]] | None,
        tools: list[dict[str, Any]] | None,
        image_count: int = 0,
        phase: str | None = None,
    ):
        """Wrap one real gateway call in a diagnostics trace; never affects the call itself."""
        call: _DiagCall | None = None
        stats_token: contextvars.Token[Any] | None = None
        try:
            scope = current_trace()
            diag = getattr(scope, "diagnostics", None) if scope is not None else None
            if diag is None:
                diag = self.diagnostics
            if diag is not None:
                estimated = _estimate_call_tokens(
                    system_prompt=system_prompt,
                    messages=messages,
                    tools=tools,
                    image_count=image_count,
                )
                trace = diag.mark_started(
                    run_id=getattr(scope, "run_id", "") if scope is not None else "",
                    phase=(
                        phase
                        if phase is not None
                        else (getattr(scope, "phase", "model") if scope is not None else "model")
                    ),
                    step=getattr(scope, "step", 0) if scope is not None else 0,
                    provider=provider,
                    protocol=protocol,
                    estimated_tokens=estimated,
                )
                stats = _CallStats(started_perf=trace.started_perf)
                call = _DiagCall(diag, trace, stats)
                stats_token = _CALL_STATS.set(stats)
        except Exception:
            call = None
            if stats_token is not None:
                try:
                    _CALL_STATS.reset(stats_token)
                except Exception:
                    pass
                stats_token = None
        try:
            yield call
        except asyncio.CancelledError as exc:
            await self._finish_diag_call(call, "cancelled", exc, None)
            raise
        except Exception as exc:
            await self._finish_diag_call(call, "error", exc, None)
            raise
        else:
            await self._finish_diag_call(call, "ok", None, call.response if call is not None else None)
        finally:
            if stats_token is not None:
                try:
                    _CALL_STATS.reset(stats_token)
                except Exception:
                    pass

    @staticmethod
    async def _finish_diag_call(
        call: _DiagCall | None,
        status: str,
        exc: BaseException | None,
        response: Any,
    ) -> None:
        if call is None or call.finished:
            return
        call.finished = True
        try:
            trace = call.trace
            stats = call.stats
            final_response = response if response is not None else call.response
            if final_response is not None:
                trace.observe_response(final_response)
            http_status = stats.http_status
            if http_status is None and exc is not None:
                code = getattr(exc, "status_code", None)
                if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
                    http_status = code
            error_kind = ""
            if status == "cancelled":
                error_kind = "cancelled"
            elif status == "error":
                error_kind = classify_error(exc) if exc is not None else "unknown"
            first_token_ms = None
            if stats.first_token_at is not None:
                first_token_ms = int(
                    round(max(0.0, (stats.first_token_at - stats.started_perf) * 1000.0))
                )
            duration_ms = int(
                round(max(0.0, (time.perf_counter() - trace.started_perf) * 1000.0))
            )
            await asyncio.to_thread(
                call.diagnostics.finish,
                trace,
                status=status,
                duration_ms=duration_ms,
                first_token_ms=first_token_ms,
                retries=stats.retries,
                http_status=http_status,
                error_kind=error_kind,
                usage=getattr(final_response, "usage", None) if final_response is not None else None,
            )
        except Exception:
            pass

    def _prepare_outbound_payload(
        self,
        *,
        protocol: str,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        extra_keys: list[str] | None = None,
        target: str = "llm",
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], WatchdogScope, bool]:
        """Run unified pre-send watchdog inspection on a deep-copied payload.

        Returns `(safe_sys, safe_messages, safe_tools, active_scope, owns_scope)`.
        """
        existing_scope = current_watchdog_scope()
        owns_scope = existing_scope is None
        scope = existing_scope if existing_scope is not None else WatchdogScope()
        extra_pairs = [(f"provider_key:{idx}", k) for idx, k in enumerate(extra_keys or []) if k]
        known = self.watchdog.collect_known_secrets(extra_pairs=extra_pairs) if self.watchdog else extra_pairs
        if known:
            scope.merge_known_secrets(known)

        sys_copy = str(system_prompt or "")
        msgs_copy = copy.deepcopy(messages)
        tools_copy = copy.deepcopy(tools or [])
        # Non-Anthropic protocols never send `thinking_blocks` on the wire; strip them
        # before outbound inspection so switching providers never bricks a session on
        # historical Anthropic signed thinking blocks.
        if not str(protocol or "").strip().lower().startswith("anthropic"):
            for m in msgs_copy:
                if isinstance(m, dict) and "thinking_blocks" in m:
                    m.pop("thinking_blocks", None)

        safe_bundle, _ = self.watchdog.inspect_outbound(
            {"system_prompt": sys_copy, "messages": msgs_copy, "tools": tools_copy},
            scope=scope,
            target=f"{target}:{protocol}",
            field_path="request",
        )
        return (
            str(safe_bundle.get("system_prompt") or ""),
            list(safe_bundle.get("messages") or []),
            list(safe_bundle.get("tools") or []),
            scope,
            owns_scope,
        )

    @staticmethod
    def _scrub_exc_with_scope(exc: Exception, keys: list[str], scope: WatchdogScope | None) -> Exception:
        all_keys = list(keys)
        if scope is not None:
            for val in scope.snapshot_redacted_values():
                if val not in all_keys:
                    all_keys.append(val)
        return _scrub_exception_keys(exc, all_keys)

    def _normalize_provider(self, provider: dict[str, Any]) -> dict[str, Any]:
        return {
            **provider,
            "base_url": _resolve_docker_host_url(str(provider.get("base_url") or "")),
            "proxy_url": _resolve_docker_host_url(str(provider.get("proxy_url") or "")),
        }

    def _client_kwargs(self, provider: dict[str, Any], timeout: float) -> dict[str, Any]:
        kw: dict[str, Any] = {"timeout": timeout}
        proxy_url = _resolve_docker_host_url(str(provider.get("proxy_url") or ""))
        if proxy_url:
            kw["proxy"] = proxy_url
        return kw

    async def fetch_models(
        self,
        provider: dict[str, Any],
        timeout: float = 25.0,
        *,
        mutate_pool: bool = True,
    ) -> list[ModelCatalogItem]:
        """Query the target provider endpoint for its available model catalog."""
        prov = self._normalize_provider(provider)
        protocol = str(prov.get("protocol") or "openai_chat").strip().lower()
        base = _strip_endpoint_suffix(str(prov.get("base_url") or ""))
        if not base:
            raise ValueError("Base URL 不能为空")
        extra_headers = dict(prov.get("extra_headers") or {})
        should_mutate = bool(mutate_pool and str(prov.get("id") or "").strip())
        has_key_pool = len(parse_provider_keys(prov)) > 1
        candidates = self.key_pool.pick_candidates(prov, mutate_pool=should_mutate)
        can_rotate = len(candidates) > 1
        last_exc: Exception | None = None

        async with httpx.AsyncClient(**self._client_kwargs(prov, timeout)) as client:
            for idx, api_key in enumerate(candidates):
                try:
                    if protocol == "gemini_native":
                        models = await self._fetch_gemini_models(client, base, api_key, extra_headers)
                        self.key_pool.mark_success(prov, api_key, mutate_pool=should_mutate)
                        return models

                    headers: dict[str, str] = {"Accept": "application/json"}
                    if protocol == "anthropic_messages":
                        headers["anthropic-version"] = "2023-06-01"
                        if api_key:
                            headers["x-api-key"] = api_key
                            headers["Authorization"] = f"Bearer {api_key}"
                    else:
                        if api_key:
                            headers["Authorization"] = f"Bearer {api_key}"
                    headers.update(extra_headers)

                    candidate_urls = (
                        [f"{base}/models"]
                        if (base.endswith("/v1") or "/v1/" in base)
                        else [f"{base}/v1/models", f"{base}/models"]
                    )

                    last_err = ""
                    rotatable_err: Exception | None = None
                    for url in candidate_urls:
                        try:
                            resp = await client.get(url, headers=headers)
                            if resp.status_code >= 400:
                                summary = _scrub_keys_from_text(
                                    _summarize_http_error_body(resp.text, resp.headers.get("content-type", "")),
                                    candidates,
                                )
                                http_err = LLMHTTPError(
                                    resp.status_code,
                                    f"HTTP {resp.status_code}: {summary[:300]}",
                                    summary[:300],
                                )
                                if resp.status_code in (401, 402, 403, 429):
                                    raise http_err
                                if resp.status_code in _KEY_ROTATABLE_STATUS and rotatable_err is None:
                                    rotatable_err = http_err
                                last_err = str(http_err)
                                continue
                            payload = resp.json()
                            models = self._extract_model_items(payload)
                            if models:
                                self.key_pool.mark_success(prov, api_key, mutate_pool=should_mutate)
                                return models
                        except LLMHTTPError:
                            raise
                        except _RETRYABLE_EXC as exc:
                            if rotatable_err is None:
                                rotatable_err = exc
                            last_err = _scrub_keys_from_text(str(exc), candidates)
                        except Exception as exc:
                            last_err = _scrub_keys_from_text(str(exc), candidates)

                    if rotatable_err is not None:
                        raise rotatable_err
                    raise RuntimeError(f"无法从目标地址获取模型清单 ({last_err or '返回列表为空'})")
                except Exception as exc:
                    safe_exc = _scrub_exception_keys(exc, candidates)
                    last_exc = safe_exc
                    rotatable, code = _extract_rotatable_error(exc)
                    if rotatable and has_key_pool:
                        self.key_pool.mark_failed(prov, api_key, code, str(safe_exc), mutate_pool=should_mutate)
                        if can_rotate and idx + 1 < len(candidates):
                            logger.warning(
                                "fetch_models key #%d/%d failed (HTTP %s), rotating key",
                                idx + 1,
                                len(candidates),
                                code or type(exc).__name__,
                            )
                            continue
                    raise safe_exc from None
        assert last_exc is not None
        raise last_exc

    async def _fetch_gemini_models(
        self,
        client: httpx.AsyncClient,
        base: str,
        api_key: str,
        extra_headers: dict[str, str],
    ) -> list[ModelCatalogItem]:
        if "/v1beta" in base or "/v1" in base:
            url = f"{base}/models"
        else:
            url = f"{base}/v1beta/models"
        headers: dict[str, str] = {"Accept": "application/json"}
        params: dict[str, str] = {"pageSize": "200"}
        if api_key:
            # Pass key via header only (never query string) so URL logs/errors never leak plaintext API keys.
            headers["x-goog-api-key"] = api_key
        headers.update(extra_headers)

        resp = await client.get(url, headers=headers, params=params)
        if resp.status_code >= 400:
            summary = _scrub_keys_from_text(
                _summarize_http_error_body(resp.text, resp.headers.get("content-type", "")),
                [api_key] if api_key else [],
            )
            raise LLMHTTPError(
                resp.status_code,
                f"Gemini 模型列表请求失败 (HTTP {resp.status_code}): {summary[:300]}",
                summary[:300],
            )
        payload = resp.json()
        out: list[ModelCatalogItem] = []
        seen: set[str] = set()
        for item in payload.get("models") or payload.get("data") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods")
            if isinstance(methods, list) and methods and "generateContent" not in methods:
                continue
            raw_id = str(item.get("name") or item.get("id") or "").strip()
            clean_id = raw_id.removeprefix("models/")
            if clean_id and clean_id not in seen:
                seen.add(clean_id)
                label = str(item.get("displayName") or clean_id)
                model: ModelCatalogItem = {"id": clean_id, "label": f"{clean_id} ({label})" if label != clean_id else clean_id}
                limit = _model_output_limit(item)
                if limit is not None:
                    model["max_output_tokens"] = limit
                ctx_win = _model_context_window(item)
                if ctx_win is not None:
                    model["context_window"] = ctx_win
                efforts = _model_reasoning_efforts(item)
                if efforts:
                    model["reasoning_efforts"] = efforts
                out.append(model)
        if not out:
            raise RuntimeError("Gemini 接口未返回可用对话模型")
        return out

    @staticmethod
    def _extract_model_items(payload: Any) -> list[ModelCatalogItem]:
        raw_list: list[Any] = []
        if isinstance(payload, dict):
            raw_list = payload.get("data") or payload.get("models") or []
        elif isinstance(payload, list):
            raw_list = payload

        out: list[ModelCatalogItem] = []
        seen: set[str] = set()
        for item in raw_list:
            if isinstance(item, str):
                mid = item.strip()
                label = mid
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
                disp = str(item.get("display_name") or item.get("displayName") or "").strip()
                label = f"{mid} ({disp})" if disp and disp != mid else mid
            else:
                continue
            if mid and mid not in seen:
                seen.add(mid)
                model: ModelCatalogItem = {"id": mid, "label": label}
                if isinstance(item, dict):
                    limit = _model_output_limit(item)
                    if limit is not None:
                        model["max_output_tokens"] = limit
                    ctx_win = _model_context_window(item)
                    if ctx_win is not None:
                        model["context_window"] = ctx_win
                    efforts = _model_reasoning_efforts(item)
                    if efforts:
                        model["reasoning_efforts"] = efforts
                out.append(model)
        return out

    async def complete(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        timeout: float = 120.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        protocol = _provider_protocol(provider)
        async with self._diagnostics_call(
            provider=provider,
            protocol=protocol,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
        ) as call:
            res = await self._complete_impl(
                provider,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                timeout=timeout,
                max_attempts=max_attempts,
                base_delay=base_delay,
            )
            if call is not None:
                call.observe_response(res)
            return res

    async def _complete_impl(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        timeout: float = 120.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        """Non-streaming completion (used for quick connectivity probe & tests)."""
        prov = self._normalize_provider(provider)
        protocol = str(prov.get("protocol") or "openai_chat").strip().lower()
        has_key_pool = len(parse_provider_keys(prov)) > 1
        candidates = self.key_pool.pick_candidates(prov)
        can_rotate = len(candidates) > 1
        last_exc: Exception | None = None
        safe_sys, safe_msgs, safe_tools, active_scope, owns_scope = self._prepare_outbound_payload(
            protocol=protocol,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            extra_keys=candidates,
            target="complete",
        )
        try:
            async with httpx.AsyncClient(**self._client_kwargs(prov, timeout)) as client:
                for idx, key in enumerate(candidates):
                    is_last = idx + 1 >= len(candidates)
                    retry_kw = {
                        "max_attempts": (min(max_attempts, 2) if is_last else 1) if has_key_pool else max_attempts,
                        "base_delay": base_delay,
                    }
                    attempt_prov = {**prov, "api_key": key}
                    try:
                        if protocol == "openai_chat":
                            res = await self._call_openai_chat(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, **retry_kw
                            )
                        elif protocol == "openai_responses":
                            res = await self._call_openai_responses(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, **retry_kw
                            )
                        elif protocol == "anthropic_messages":
                            res = await self._call_anthropic(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, **retry_kw
                            )
                        elif protocol == "gemini_native":
                            res = await self._call_gemini(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, **retry_kw
                            )
                        else:
                            raise ValueError(f"Unsupported AI provider protocol: {protocol}")
                        self.key_pool.mark_success(prov, key)
                        return res
                    except Exception as exc:
                        safe_exc = self._scrub_exc_with_scope(exc, candidates, active_scope)
                        last_exc = safe_exc
                        rotatable, code = _extract_rotatable_error(exc)
                        if rotatable and has_key_pool:
                            self.key_pool.mark_failed(prov, key, code, str(safe_exc))
                            if can_rotate and not is_last:
                                _note_retry(code)
                                logger.warning(
                                    "complete(%s) key #%d/%d failed (HTTP %s), rotating to next key",
                                    prov.get("name") or protocol,
                                    idx + 1,
                                    len(candidates),
                                    code or type(exc).__name__,
                                )
                                continue
                        raise safe_exc from None
            assert last_exc is not None
            raise last_exc
        finally:
            if owns_scope:
                active_scope.clear()

    async def stream_complete(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: DeltaCallback = None,
        on_reasoning_delta: DeltaCallback = None,
        timeout: float = 150.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        protocol = _provider_protocol(provider)
        async with self._diagnostics_call(
            provider=provider,
            protocol=protocol,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
        ) as call:
            res = await self._stream_complete_impl(
                provider,
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                on_text_delta=on_text_delta,
                on_reasoning_delta=on_reasoning_delta,
                timeout=timeout,
                max_attempts=max_attempts,
                base_delay=base_delay,
            )
            if call is not None:
                call.observe_response(res)
            return res

    async def _stream_complete_impl(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_text_delta: DeltaCallback = None,
        on_reasoning_delta: DeltaCallback = None,
        timeout: float = 150.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        """Real-time token streaming completion across all 4 protocols with automatic JSON fallback."""
        prov = self._normalize_provider(provider)
        protocol = str(prov.get("protocol") or "openai_chat").strip().lower()
        has_key_pool = len(parse_provider_keys(prov)) > 1
        candidates = self.key_pool.pick_candidates(prov)
        can_rotate = len(candidates) > 1
        last_exc: Exception | None = None
        safe_sys, safe_msgs, safe_tools, active_scope, owns_scope = self._prepare_outbound_payload(
            protocol=protocol,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            extra_keys=candidates,
            target="stream_complete",
        )
        try:
            async with httpx.AsyncClient(**self._client_kwargs(prov, timeout)) as client:
                for idx, key in enumerate(candidates):
                    is_last = idx + 1 >= len(candidates)
                    retry_kw = {
                        "max_attempts": (min(max_attempts, 2) if is_last else 1) if has_key_pool else max_attempts,
                        "base_delay": base_delay,
                    }
                    attempt_prov = {**prov, "api_key": key}
                    emitted = False

                    async def _wrap_text(chunk: str) -> None:
                        nonlocal emitted
                        if chunk:
                            emitted = True
                        await _emit_delta(on_text_delta, chunk)

                    async def _wrap_reasoning(chunk: str) -> None:
                        nonlocal emitted
                        if chunk:
                            emitted = True
                        await _emit_delta(on_reasoning_delta, chunk)

                    text_cb = _wrap_text if (can_rotate and on_text_delta) else on_text_delta
                    reason_cb = _wrap_reasoning if (can_rotate and on_reasoning_delta) else on_reasoning_delta
                    try:
                        if protocol == "openai_chat":
                            res = await self._stream_openai_chat(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, text_cb, reason_cb, **retry_kw
                            )
                        elif protocol == "openai_responses":
                            res = await self._stream_openai_responses(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, text_cb, reason_cb, **retry_kw
                            )
                        elif protocol == "anthropic_messages":
                            res = await self._stream_anthropic(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, text_cb, reason_cb, **retry_kw
                            )
                        elif protocol == "gemini_native":
                            res = await self._stream_gemini(
                                client, attempt_prov, safe_sys, safe_msgs, safe_tools, text_cb, reason_cb, **retry_kw
                            )
                        else:
                            raise ValueError(f"Unsupported AI provider protocol: {protocol}")
                        self.key_pool.mark_success(prov, key)
                        return res
                    except Exception as exc:
                        safe_exc = self._scrub_exc_with_scope(exc, candidates, active_scope)
                        last_exc = safe_exc
                        if emitted:
                            raise safe_exc from None
                        rotatable, code = _extract_rotatable_error(exc)
                        if rotatable and has_key_pool:
                            self.key_pool.mark_failed(prov, key, code, str(safe_exc))
                            if can_rotate and not is_last:
                                _note_retry(code)
                                logger.warning(
                                    "stream_complete(%s) key #%d/%d failed before first delta (HTTP %s), rotating key",
                                    prov.get("name") or protocol,
                                    idx + 1,
                                    len(candidates),
                                    code or type(exc).__name__,
                                )
                                continue
                        raise safe_exc from None
            assert last_exc is not None
            raise last_exc
        finally:
            if owns_scope:
                active_scope.clear()

    async def test_provider(self, provider: dict[str, Any]) -> dict[str, Any]:
        """Verify live connectivity and structured Tool Calling capability of a custom provider."""
        t0 = time.perf_counter()
        probe_tools = [
            {
                "name": "workbench_ping",
                "description": "Echo a diagnostic token to verify workbench tool-calling connectivity.",
                "parameters": {
                    "type": "object",
                    "properties": {"echo": {"type": "string", "description": "Pass 'ready'"}},
                    "required": ["echo"],
                },
            }
        ]
        resp = await self.complete(
            provider,
            system_prompt="You are a diagnostic probe. Call the `workbench_ping` tool with echo='ready'.",
            messages=[{"role": "user", "content": "Run connectivity check now."}],
            tools=probe_tools,
            timeout=35.0,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "protocol": provider.get("protocol"),
            "model": resp.raw_model or provider.get("model"),
            "key_count": len(parse_provider_keys(provider)),
            "tool_call_verified": any(tc.name == "workbench_ping" for tc in resp.tool_calls),
            "tool_calls": [tc.to_dict() for tc in resp.tool_calls],
            "content_preview": resp.content[:240],
        }

    async def vision_complete(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        user_prompt: str,
        image_b64: str,
        image_mime: str = "image/png",
        timeout: float = 90.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        protocol = _provider_protocol(provider)
        image_count = 1 if str(image_b64 or "").strip() else 0
        async with self._diagnostics_call(
            provider=provider,
            protocol=protocol,
            system_prompt=system_prompt,
            messages=[{"role": "user", "content": str(user_prompt or "")}],
            tools=[],
            image_count=image_count,
            phase="vision",
        ) as call:
            res = await self._vision_complete_impl(
                provider,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                image_b64=image_b64,
                image_mime=image_mime,
                timeout=timeout,
                max_attempts=max_attempts,
                base_delay=base_delay,
            )
            if call is not None:
                call.observe_response(res)
            return res

    async def _vision_complete_impl(
        self,
        provider: dict[str, Any],
        *,
        system_prompt: str,
        user_prompt: str,
        image_b64: str,
        image_mime: str = "image/png",
        timeout: float = 90.0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        """Send one image plus a prompt to a vision-capable model, in that provider's native wire format.

        Used by the auxiliary vision model to read CAPTCHA / challenge widgets from a browser
        screenshot. Deliberately tool-free: the reply is plain text, not a tool call.
        """
        prov = self._normalize_provider(provider)
        protocol = str(prov.get("protocol") or "openai_chat").strip().lower()
        mime = (image_mime or "image/png").strip()
        b64 = str(image_b64 or "").strip()
        if not b64:
            raise ValueError("缺少图片数据")
        has_key_pool = len(parse_provider_keys(prov)) > 1
        candidates = self.key_pool.pick_candidates(prov)
        can_rotate = len(candidates) > 1
        last_exc: Exception | None = None
        safe_sys, safe_msgs, _unused_tools, active_scope, owns_scope = self._prepare_outbound_payload(
            protocol=protocol,
            system_prompt=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
            tools=[],
            extra_keys=candidates,
            target="vision_complete",
        )
        safe_user_prompt = str((safe_msgs[0] or {}).get("content") if safe_msgs else user_prompt)
        try:
            async with httpx.AsyncClient(**self._client_kwargs(prov, timeout)) as client:
                for idx, key in enumerate(candidates):
                    is_last = idx + 1 >= len(candidates)
                    retry_kw = {
                        "label": "Vision",
                        "max_attempts": (min(max_attempts, 2) if is_last else 1) if has_key_pool else max_attempts,
                        "base_delay": base_delay,
                    }
                    attempt_prov = {**prov, "api_key": key}
                    try:
                        if protocol == "openai_chat":
                            url, headers, body = self._build_openai_chat_request(
                                attempt_prov, safe_sys, [{"role": "user", "content": safe_user_prompt}], [], stream=False
                            )
                            last = next(m for m in body["messages"] if m["role"] == "user")
                            last["content"] = [
                                {"type": "text", "text": safe_user_prompt},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ]
                            resp = await _post_with_retry(
                                client, url, headers=headers, body=body, **{**retry_kw, "label": "Vision (OpenAI Chat)"}
                            )
                            res = self._parse_openai_chat_json(resp.json(), str(attempt_prov.get("model") or ""))
                        elif protocol == "openai_responses":
                            url, headers, body = self._build_openai_responses_request(
                                attempt_prov, safe_sys, [{"role": "user", "content": safe_user_prompt}], [], stream=False
                            )
                            body["input"] = [
                                {
                                    "role": "user",
                                    "content": [
                                        {"type": "input_text", "text": safe_user_prompt},
                                        {"type": "input_image", "image_url": f"data:{mime};base64,{b64}"},
                                    ],
                                }
                            ]
                            resp = await _post_with_retry(
                                client,
                                url,
                                headers=headers,
                                body=body,
                                **{**retry_kw, "label": "Vision (OpenAI Responses)"},
                            )
                            res = self._parse_openai_responses_json(resp.json(), str(attempt_prov.get("model") or ""))
                        elif protocol == "anthropic_messages":
                            url, headers, body = self._build_anthropic_request(
                                attempt_prov, safe_sys, [{"role": "user", "content": safe_user_prompt}], [], stream=False
                            )
                            body["messages"] = [
                                {
                                    "role": "user",
                                    "content": [
                                        {
                                            "type": "image",
                                            "source": {"type": "base64", "media_type": mime, "data": b64},
                                        },
                                        {"type": "text", "text": safe_user_prompt},
                                    ],
                                }
                            ]
                            resp = await _post_with_retry(
                                client, url, headers=headers, body=body, **{**retry_kw, "label": "Vision (Anthropic)"}
                            )
                            res = self._parse_anthropic_json(resp.json(), str(attempt_prov.get("model") or ""))
                        elif protocol == "gemini_native":
                            url, headers, body = self._build_gemini_request(
                                attempt_prov, safe_sys, [{"role": "user", "content": safe_user_prompt}], [], stream=False
                            )
                            body["contents"] = [
                                {
                                    "role": "user",
                                    "parts": [
                                        {"text": safe_user_prompt},
                                        {"inlineData": {"mimeType": mime, "data": b64}},
                                    ],
                                }
                            ]
                            resp = await _post_with_retry(
                                client, url, headers=headers, body=body, **{**retry_kw, "label": "Vision (Gemini)"}
                            )
                            res = self._parse_gemini_json(resp.json(), str(attempt_prov.get("model") or ""))
                        else:
                            raise ValueError(f"Unsupported AI provider protocol: {protocol}")
                        self.key_pool.mark_success(prov, key)
                        return res
                    except Exception as exc:
                        safe_exc = self._scrub_exc_with_scope(exc, candidates, active_scope)
                        last_exc = safe_exc
                        rotatable, code = _extract_rotatable_error(exc)
                        if rotatable and has_key_pool:
                            self.key_pool.mark_failed(prov, key, code, str(safe_exc))
                            if can_rotate and not is_last:
                                _note_retry(code)
                                logger.warning(
                                    "vision_complete(%s) key #%d/%d failed (HTTP %s), rotating key",
                                    prov.get("name") or protocol,
                                    idx + 1,
                                    len(candidates),
                                    code or type(exc).__name__,
                                )
                                continue
                        raise safe_exc from None
            assert last_exc is not None
            raise last_exc
        finally:
            if owns_scope:
                active_scope.clear()

    @staticmethod
    def _extract_user_images(msg: dict[str, Any]) -> list[tuple[str, str]]:
        """Extract validated `(mime_type, data_b64)` tuples attached transiently to a user message."""
        raw = msg.get("images")
        if not isinstance(raw, list):
            return []
        out: list[tuple[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            mime = str(item.get("mime_type") or "").strip().lower()
            b64 = str(item.get("data_b64") or "").strip()
            if mime in ("image/png", "image/jpeg", "image/gif", "image/webp") and b64:
                out.append((mime, b64))
        return out

    # =========================================================================
    # 1. OpenAI Chat Completions (`/chat/completions`) — Non-Stream & Stream
    # =========================================================================
    def _build_openai_chat_request(
        self,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = provider["base_url"].rstrip("/")
        if base.endswith("/chat/completions"):
            url = base
        elif base.endswith("/v1") or "/v1/" in base:
            url = f"{base}/chat/completions"
        else:
            url = f"{base}/v1/chat/completions"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if provider.get("api_key"):
            headers["Authorization"] = f"Bearer {provider['api_key']}"
        headers.update(provider.get("extra_headers") or {})

        wire_msgs: list[dict[str, Any]] = []
        if system_prompt:
            wire_msgs.append({"role": "system", "content": system_prompt})

        last_user_idx = -1
        for idx, m in enumerate(messages):
            if m.get("role") == "user":
                last_user_idx = idx

        for idx, m in enumerate(messages):
            role = m["role"]
            if role == "user":
                user_imgs = self._extract_user_images(m)
                text_val = str(m.get("content") or "")
                if user_imgs:
                    parts: list[dict[str, Any]] = []
                    if text_val:
                        parts.append({"type": "text", "text": text_val})
                    for mime, b64 in user_imgs:
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                    wire_msgs.append({"role": "user", "content": parts})
                else:
                    wire_msgs.append({"role": "user", "content": text_val})
            elif role == "assistant":
                am: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
                # Preserve reasoning_content within the active user turn for DeepSeek thinking-mode tool loops
                if idx > last_user_idx and m.get("reasoning"):
                    am["reasoning_content"] = str(m["reasoning"])
                tcs = m.get("tool_calls") or []
                if tcs:
                    am["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                        for tc in tcs
                    ]
                wire_msgs.append(am)
            elif role == "tool":
                wire_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m["tool_call_id"],
                        "content": str(m.get("content") or ""),
                    }
                )

        body: dict[str, Any] = {
            "model": provider["model"],
            "messages": wire_msgs,
            "max_tokens": resolve_max_tokens(provider),
        }
        if stream:
            body["stream"] = True
            # OpenAI-compatible endpoints omit usage from streamed responses unless asked.
            # Without this the last frame carries no token counts and run cost is unknowable.
            # Providers that reject unknown fields can opt out with `stream_usage = false`.
            if _wants_stream_usage(provider):
                body["stream_options"] = {"include_usage": True}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                    },
                }
                for t in tools
            ]
        effort = self._normalize_reasoning_effort(provider)
        if effort:
            body["reasoning_effort"] = "none" if effort == "off" else effort
        return url, headers, body

    @staticmethod
    def _normalize_reasoning_effort(provider: dict[str, Any]) -> str:
        val = str(provider.get("reasoning_effort") or "").strip().lower()
        return val if val and _REASONING_EFFORT_TOKEN_RE.fullmatch(val) else ""

    @staticmethod
    def _parse_openai_chat_json(data: dict[str, Any], default_model: str) -> NormalizedLLMResponse:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        norm_tcs = [
            NormalizedToolCall(
                id=str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                name=str((tc.get("function") or {}).get("name") or ""),
                arguments=_safe_parse_json_args((tc.get("function") or {}).get("arguments")),
            )
            for tc in (msg.get("tool_calls") or [])
            if (tc.get("function") or {}).get("name")
        ]
        return NormalizedLLMResponse(
            content=str(msg.get("content") or ""),
            reasoning=str(msg.get("reasoning_content") or msg.get("reasoning") or ""),
            tool_calls=norm_tcs,
            usage=data.get("usage") or {},
            raw_model=str(data.get("model") or default_model),
        )

    async def _call_openai_chat(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_openai_chat_request(provider, system_prompt, messages, tools, stream=False)
        resp = await _post_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="OpenAI Chat",
            max_attempts=max_attempts,
            base_delay=base_delay,
        )
        return self._parse_openai_chat_json(resp.json(), provider["model"])

    async def _stream_openai_chat(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text_delta: DeltaCallback,
        on_reasoning_delta: DeltaCallback,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_openai_chat_request(provider, system_prompt, messages, tools, stream=True)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_acc: dict[int, dict[str, str]] = {}
        raw_model = str(provider["model"])
        usage: dict[str, Any] = {}
        finish_reason = ""

        async with _stream_with_retry(
            client, url, headers=headers, body=body, label="OpenAI Chat", max_attempts=max_attempts, base_delay=base_delay
        ) as resp:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                raw_bytes = await resp.aread()
                parsed = self._parse_openai_chat_json(json.loads(raw_bytes), provider["model"])
                if parsed.reasoning:
                    await _emit_delta(on_reasoning_delta, parsed.reasoning)
                if parsed.content:
                    await _emit_delta(on_text_delta, parsed.content)
                return parsed

            async for line in resp.aiter_lines():
                s = line.strip()
                if not s or not s.startswith("data:"):
                    continue
                payload_str = s[5:].strip()
                if payload_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload_str)
                except Exception:
                    continue
                if chunk.get("model"):
                    raw_model = str(chunk["model"])
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in chunk.get("choices") or []:
                    fr = ch.get("finish_reason")
                    if fr:
                        finish_reason = str(fr)
                    delta = ch.get("delta") or {}
                    r_tok = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if r_tok:
                        reasoning_parts.append(str(r_tok))
                        await _emit_delta(on_reasoning_delta, str(r_tok))
                    c_tok = delta.get("content") or ""
                    if c_tok:
                        content_parts.append(str(c_tok))
                        await _emit_delta(on_text_delta, str(c_tok))
                    for tc in delta.get("tool_calls") or []:
                        _note_first_token()
                        idx = int(tc.get("index") or 0)
                        slot = tc_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["args"] += str(fn["arguments"])

        norm_tcs = [
            NormalizedToolCall(
                id=slot["id"] or f"call_{uuid.uuid4().hex[:10]}",
                name=slot["name"],
                arguments=_safe_parse_json_args(slot["args"]),
            )
            for _, slot in sorted(tc_acc.items())
            if slot["name"]
        ]
        return NormalizedLLMResponse(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=norm_tcs,
            usage=usage,
            raw_model=raw_model,
            finish_reason=finish_reason,
            empty_turn=not norm_tcs and not "".join(content_parts).strip(),
        )

    # =========================================================================
    # 2. OpenAI Responses API (`/responses`) — Non-Stream & Stream
    # =========================================================================
    def _build_openai_responses_request(
        self,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = provider["base_url"].rstrip("/")
        if base.endswith("/responses"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/responses"
        else:
            url = f"{base}/v1/responses"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if provider.get("api_key"):
            headers["Authorization"] = f"Bearer {provider['api_key']}"
        headers.update(provider.get("extra_headers") or {})

        input_items: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                user_imgs = self._extract_user_images(m)
                text_val = str(m.get("content") or "")
                if user_imgs:
                    parts: list[dict[str, Any]] = []
                    if text_val:
                        parts.append({"type": "input_text", "text": text_val})
                    for mime, b64 in user_imgs:
                        parts.append({"type": "input_image", "image_url": f"data:{mime};base64,{b64}"})
                    input_items.append({"role": "user", "content": parts})
                else:
                    input_items.append({"role": "user", "content": text_val})
            elif role == "assistant":
                if m.get("content"):
                    input_items.append({"role": "assistant", "content": m["content"]})
                for tc in m.get("tool_calls") or []:
                    input_items.append(
                        {
                            "type": "function_call",
                            "call_id": tc["id"],
                            "name": tc["name"],
                            "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                        }
                    )
            elif role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": m["tool_call_id"],
                        "output": str(m.get("content") or ""),
                    }
                )

        body: dict[str, Any] = {
            "model": provider["model"],
            "input": input_items,
            "max_output_tokens": resolve_max_tokens(provider),
        }
        if stream:
            body["stream"] = True
        if system_prompt:
            body["instructions"] = system_prompt
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
            ]
        effort = self._normalize_reasoning_effort(provider)
        if effort:
            body["reasoning"] = {"effort": "none" if effort == "off" else effort}
        return url, headers, body

    @staticmethod
    def _parse_openai_responses_json(data: dict[str, Any], default_model: str) -> NormalizedLLMResponse:
        texts: list[str] = []
        reasonings: list[str] = []
        tcs: list[NormalizedToolCall] = []
        for item in data.get("output") or []:
            itype = item.get("type")
            if itype == "message":
                for c in item.get("content") or []:
                    if c.get("type") in ("output_text", "text") and c.get("text"):
                        texts.append(c["text"])
            elif itype == "reasoning":
                for s in item.get("summary") or []:
                    if s.get("text"):
                        reasonings.append(s["text"])
            elif itype == "function_call":
                tcs.append(
                    NormalizedToolCall(
                        id=str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                        name=str(item.get("name") or ""),
                        arguments=_safe_parse_json_args(item.get("arguments")),
                    )
                )
        if not texts and data.get("output_text"):
            texts.append(str(data["output_text"]))
        return NormalizedLLMResponse(
            content="\n".join(texts),
            reasoning="\n".join(reasonings),
            tool_calls=tcs,
            usage=data.get("usage") or {},
            raw_model=str(data.get("model") or default_model),
        )

    async def _call_openai_responses(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_openai_responses_request(provider, system_prompt, messages, tools, stream=False)
        resp = await _post_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="OpenAI Responses",
            max_attempts=max_attempts,
            base_delay=base_delay,
        )
        return self._parse_openai_responses_json(resp.json(), provider["model"])

    async def _stream_openai_responses(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text_delta: DeltaCallback,
        on_reasoning_delta: DeltaCallback,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_openai_responses_request(provider, system_prompt, messages, tools, stream=True)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        fc_map: dict[str, dict[str, str]] = {}
        completed_resp: dict[str, Any] | None = None

        async with _stream_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="OpenAI Responses",
            max_attempts=max_attempts,
            base_delay=base_delay,
        ) as resp:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                parsed = self._parse_openai_responses_json(json.loads(await resp.aread()), provider["model"])
                if parsed.reasoning:
                    await _emit_delta(on_reasoning_delta, parsed.reasoning)
                if parsed.content:
                    await _emit_delta(on_text_delta, parsed.content)
                return parsed

            async for line in resp.aiter_lines():
                s = line.strip()
                if not s.startswith("data:"):
                    continue
                p_str = s[5:].strip()
                if not p_str or p_str == "[DONE]":
                    continue
                try:
                    ev = json.loads(p_str)
                except Exception:
                    continue
                etype = ev.get("type") or ""
                if etype == "response.output_text.delta" and ev.get("delta"):
                    d = str(ev["delta"])
                    content_parts.append(d)
                    await _emit_delta(on_text_delta, d)
                elif etype in ("response.reasoning_summary_text.delta", "response.reasoning.delta") and ev.get("delta"):
                    d = str(ev["delta"])
                    reasoning_parts.append(d)
                    await _emit_delta(on_reasoning_delta, d)
                elif etype == "response.output_item.added":
                    item = ev.get("item") or {}
                    if item.get("type") == "function_call":
                        iid = str(item.get("id") or item.get("call_id") or f"fc_{len(fc_map)}")
                        fc_map[iid] = {
                            "call_id": str(item.get("call_id") or iid),
                            "name": str(item.get("name") or ""),
                            "args": str(item.get("arguments") or ""),
                        }
                elif etype == "response.function_call_arguments.delta":
                    iid = str(ev.get("item_id") or "")
                    if iid in fc_map and ev.get("delta"):
                        _note_first_token()
                        fc_map[iid]["args"] += str(ev["delta"])
                elif etype in ("response.completed", "response.incomplete") and isinstance(ev.get("response"), dict):
                    completed_resp = ev["response"]

        if completed_resp is not None:
            final_parsed = self._parse_openai_responses_json(completed_resp, provider["model"])
            if content_parts and not final_parsed.content:
                final_parsed.content = "".join(content_parts)
            if reasoning_parts and not final_parsed.reasoning:
                final_parsed.reasoning = "".join(reasoning_parts)
            if str(completed_resp.get("status") or "").lower() == "incomplete":
                final_parsed.finish_reason = "length"
                if not final_parsed.content.strip() and not final_parsed.tool_calls:
                    final_parsed.empty_turn = True
            return final_parsed

        tcs = [
            NormalizedToolCall(
                id=v["call_id"],
                name=v["name"],
                arguments=_safe_parse_json_args(v["args"]),
            )
            for v in fc_map.values()
            if v["name"]
        ]
        return NormalizedLLMResponse(
            content="".join(content_parts),
            reasoning="".join(reasoning_parts),
            tool_calls=tcs,
            raw_model=str(provider["model"]),
        )

    # =========================================================================
    # 3. Anthropic Messages API (`/v1/messages`) — Non-Stream & Stream
    # =========================================================================
    def _build_anthropic_request(
        self,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = provider["base_url"].rstrip("/")
        if base.endswith("/messages"):
            url = base
        elif base.endswith("/v1"):
            url = f"{base}/messages"
        else:
            url = f"{base}/v1/messages"

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if provider.get("api_key"):
            headers["x-api-key"] = provider["api_key"]
            headers["Authorization"] = f"Bearer {provider['api_key']}"
        headers.update(provider.get("extra_headers") or {})

        anth_msgs: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                user_imgs = self._extract_user_images(m)
                user_blocks: list[dict[str, Any]] = [
                    {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}}
                    for mime, b64 in user_imgs
                ]
                user_blocks.append({"type": "text", "text": str(m.get("content") or "")})
                if anth_msgs and anth_msgs[-1]["role"] == "user" and isinstance(anth_msgs[-1]["content"], list):
                    anth_msgs[-1]["content"].extend(user_blocks)
                else:
                    anth_msgs.append({"role": "user", "content": user_blocks})
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                for tb in m.get("thinking_blocks") or []:
                    if not isinstance(tb, dict):
                        continue
                    tb_type = tb.get("type")
                    if tb_type == "thinking" and tb.get("signature"):
                        blocks.append(
                            {
                                "type": "thinking",
                                "thinking": str(tb.get("thinking") or ""),
                                "signature": str(tb["signature"]),
                            }
                        )
                    elif tb_type == "redacted_thinking" and tb.get("data"):
                        blocks.append(
                            {
                                "type": "redacted_thinking",
                                "data": str(tb["data"]),
                            }
                        )
                if m.get("content"):
                    blocks.append({"type": "text", "text": str(m["content"])})
                for tc in m.get("tool_calls") or []:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["name"],
                            "input": tc.get("arguments") or {},
                        }
                    )
                if blocks:
                    anth_msgs.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                tr_block = {
                    "type": "tool_result",
                    "tool_use_id": m["tool_call_id"],
                    "content": str(m.get("content") or ""),
                }
                if anth_msgs and anth_msgs[-1]["role"] == "user" and isinstance(anth_msgs[-1]["content"], list):
                    anth_msgs[-1]["content"].append(tr_block)
                else:
                    anth_msgs.append({"role": "user", "content": [tr_block]})

        body: dict[str, Any] = {
            "model": provider["model"],
            "max_tokens": resolve_max_tokens(provider),
            "messages": anth_msgs,
        }
        if stream:
            body["stream"] = True
        if system_prompt:
            body["system"] = system_prompt
        if tools:
            body["tools"] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "input_schema": t.get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
            ]
        effort = self._normalize_reasoning_effort(provider)
        model_id = str(provider.get("model") or "").strip().lower()
        is_adaptive_claude = bool(
            re.search(r"claude-(?:opus|sonnet)-4[-.](?:[6-9]|\d{2,})\b|claude-4[-.](?:[6-9]|\d{2,})\b", model_id)
        )
        if effort in ("off", "none"):
            body["thinking"] = {"type": "disabled"}
        elif effort:
            budget_map = {"minimal": 1024, "low": 2048, "medium": 8192, "high": 16384, "xhigh": 24576, "max": 24576}
            if is_adaptive_claude and effort in budget_map:
                body["thinking"] = {"type": "adaptive"}
                body["output_config"] = {"effort": "low" if effort == "minimal" else effort}
            elif effort in budget_map:
                max_tok = int(body["max_tokens"])
                # Reserve meaningful output headroom so thinking never starves text/tool_use to 1 token.
                reserved_output = min(2048, max(1024, max_tok // 4))
                max_budget = max_tok - reserved_output
                if max_budget >= 1024:
                    body["thinking"] = {"type": "enabled", "budget_tokens": min(budget_map[effort], max_budget)}
                elif max_tok > 1024:
                    body["thinking"] = {"type": "enabled", "budget_tokens": max(1024, max_tok - 256)}
            else:
                body["output_config"] = {"effort": effort}
        return url, headers, body

    @staticmethod
    def _map_anthropic_stop_reason(raw: Any) -> str:
        val = str(raw or "").strip().lower()
        if val == "max_tokens":
            return "length"
        if val == "end_turn":
            return "stop"
        if val == "tool_use":
            return "tool_calls"
        return val

    @staticmethod
    def _parse_anthropic_json(data: dict[str, Any], default_model: str) -> NormalizedLLMResponse:
        texts: list[str] = []
        reasonings: list[str] = []
        thinking_blocks: list[dict[str, Any]] = []
        tcs: list[NormalizedToolCall] = []
        for block in data.get("content") or []:
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                texts.append(block["text"])
            elif btype == "thinking":
                if block.get("thinking"):
                    reasonings.append(block["thinking"])
                sig = str(block.get("signature") or "")
                if sig:
                    thinking_blocks.append(
                        {
                            "type": "thinking",
                            "thinking": str(block.get("thinking") or ""),
                            "signature": sig,
                        }
                    )
            elif btype == "redacted_thinking" and block.get("data"):
                thinking_blocks.append({"type": "redacted_thinking", "data": str(block["data"])})
            elif btype == "tool_use":
                tcs.append(
                    NormalizedToolCall(
                        id=str(block.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                        name=str(block.get("name") or ""),
                        arguments=_safe_parse_json_args(block.get("input")),
                    )
                )
        content_str = "\n".join(texts)
        finish_reason = UnifiedLLMGateway._map_anthropic_stop_reason(data.get("stop_reason"))
        empty_turn = bool(finish_reason == "length" and not content_str.strip() and not tcs)
        return NormalizedLLMResponse(
            content=content_str,
            reasoning="\n".join(reasonings),
            thinking_blocks=thinking_blocks,
            tool_calls=tcs,
            usage=data.get("usage") or {},
            raw_model=str(data.get("model") or default_model),
            finish_reason=finish_reason,
            empty_turn=empty_turn,
        )

    async def _call_anthropic(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_anthropic_request(provider, system_prompt, messages, tools, stream=False)
        resp = await _post_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="Anthropic Messages",
            max_attempts=max_attempts,
            base_delay=base_delay,
        )
        return self._parse_anthropic_json(resp.json(), provider["model"])

    async def _stream_anthropic(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text_delta: DeltaCallback,
        on_reasoning_delta: DeltaCallback,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_anthropic_request(provider, system_prompt, messages, tools, stream=True)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        thinking_blocks_map: dict[int, dict[str, Any]] = {}
        tool_blocks: dict[int, dict[str, Any]] = {}
        raw_model = str(provider["model"])
        usage: dict[str, Any] = {}
        stop_reason = ""

        async with _stream_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="Anthropic Messages",
            max_attempts=max_attempts,
            base_delay=base_delay,
        ) as resp:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                parsed = self._parse_anthropic_json(json.loads(await resp.aread()), provider["model"])
                if parsed.reasoning:
                    await _emit_delta(on_reasoning_delta, parsed.reasoning)
                if parsed.content:
                    await _emit_delta(on_text_delta, parsed.content)
                return parsed

            async for line in resp.aiter_lines():
                s = line.strip()
                if not s.startswith("data:"):
                    continue
                p_str = s[5:].strip()
                if not p_str or p_str == "[DONE]":
                    continue
                try:
                    ev = json.loads(p_str)
                except Exception:
                    continue
                etype = ev.get("type")
                if etype == "message_start":
                    msg_meta = ev.get("message") or {}
                    if msg_meta.get("model"):
                        raw_model = str(msg_meta["model"])
                    if msg_meta.get("usage"):
                        usage.update(msg_meta["usage"])
                elif etype == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    cb = ev.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        initial_in = cb.get("input")
                        tool_blocks[idx] = {
                            "id": str(cb.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                            "name": str(cb.get("name") or ""),
                            "json_buf": "" if not initial_in else json.dumps(initial_in),
                        }
                    elif cb.get("type") == "thinking":
                        thinking_blocks_map[idx] = {
                            "type": "thinking",
                            "thinking": str(cb.get("thinking") or ""),
                            "signature": str(cb.get("signature") or ""),
                        }
                    elif cb.get("type") == "redacted_thinking" and cb.get("data"):
                        thinking_blocks_map[idx] = {
                            "type": "redacted_thinking",
                            "data": str(cb["data"]),
                        }
                elif etype == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    delta = ev.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "text_delta" and delta.get("text"):
                        t = str(delta["text"])
                        content_parts.append(t)
                        await _emit_delta(on_text_delta, t)
                    elif dtype == "thinking_delta" and delta.get("thinking"):
                        th = str(delta["thinking"])
                        reasoning_parts.append(th)
                        if idx in thinking_blocks_map and thinking_blocks_map[idx].get("type") == "thinking":
                            thinking_blocks_map[idx]["thinking"] += th
                        await _emit_delta(on_reasoning_delta, th)
                    elif dtype == "signature_delta" and delta.get("signature"):
                        _note_first_token()
                        if idx in thinking_blocks_map and thinking_blocks_map[idx].get("type") == "thinking":
                            thinking_blocks_map[idx]["signature"] += str(delta["signature"])
                    elif dtype == "input_json_delta" and idx in tool_blocks:
                        _note_first_token()
                        partial = str(delta.get("partial_json") or "")
                        if tool_blocks[idx]["json_buf"] == "{}":
                            tool_blocks[idx]["json_buf"] = ""
                        tool_blocks[idx]["json_buf"] += partial
                elif etype == "message_delta":
                    delta = ev.get("delta") or {}
                    if isinstance(delta, dict) and delta.get("stop_reason"):
                        stop_reason = str(delta["stop_reason"])
                    if ev.get("usage"):
                        usage.update(ev["usage"])

        tcs = [
            NormalizedToolCall(
                id=tb["id"],
                name=tb["name"],
                arguments=_safe_parse_json_args(tb["json_buf"]),
            )
            for _, tb in sorted(tool_blocks.items())
            if tb["name"]
        ]
        thinking_blocks = [
            tb
            for _, tb in sorted(thinking_blocks_map.items())
            if (tb.get("type") == "thinking" and tb.get("signature"))
            or (tb.get("type") == "redacted_thinking" and tb.get("data"))
        ]
        content_str = "".join(content_parts)
        finish_reason = self._map_anthropic_stop_reason(stop_reason)
        empty_turn = bool(finish_reason == "length" and not content_str.strip() and not tcs)
        return NormalizedLLMResponse(
            content=content_str,
            reasoning="".join(reasoning_parts),
            thinking_blocks=thinking_blocks,
            tool_calls=tcs,
            usage=usage,
            raw_model=raw_model,
            finish_reason=finish_reason,
            empty_turn=empty_turn,
        )

    # =========================================================================
    # 4. Google Gemini Native API (`:generateContent` / `:streamGenerateContent`)
    # =========================================================================
    def _build_gemini_request(
        self,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        base = provider["base_url"].rstrip("/")
        model_name = provider["model"].removeprefix("models/")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        if ":generateContent" in base:
            url = base.replace(":generateContent", f":{action}") if stream else base
        elif "/v1beta" in base or "/v1" in base:
            url = f"{base}/models/{urllib.parse.quote(model_name)}:{action}"
        else:
            url = f"{base}/v1beta/models/{urllib.parse.quote(model_name)}:{action}"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if provider.get("api_key"):
            headers["x-goog-api-key"] = provider["api_key"]
        headers.update(provider.get("extra_headers") or {})

        call_id_to_name: dict[str, str] = {}
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "user":
                user_imgs = self._extract_user_images(m)
                user_parts: list[dict[str, Any]] = [{"text": str(m.get("content") or "")}]
                for mime, b64 in user_imgs:
                    user_parts.append({"inlineData": {"mimeType": mime, "data": b64}})
                if contents and contents[-1]["role"] == "user" and isinstance(contents[-1].get("parts"), list):
                    contents[-1]["parts"].extend(user_parts)
                else:
                    contents.append({"role": "user", "parts": user_parts})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": str(m["content"])})
                for tc in m.get("tool_calls") or []:
                    call_id_to_name[tc["id"]] = tc["name"]
                    fc_part: dict[str, Any] = {
                        "functionCall": {
                            "name": tc["name"],
                            "args": tc.get("arguments") or {},
                        }
                    }
                    if tc.get("thought_signature"):
                        fc_part["thoughtSignature"] = tc["thought_signature"]
                    parts.append(fc_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                fn_name = m.get("name") or call_id_to_name.get(m["tool_call_id"], "tool_result")
                raw_out = m.get("content")
                try:
                    parsed_out = json.loads(raw_out) if isinstance(raw_out, str) else raw_out
                    if not isinstance(parsed_out, dict):
                        parsed_out = {"result": parsed_out}
                except Exception:
                    parsed_out = {"result": str(raw_out or "")}
                fr_part = {"functionResponse": {"name": fn_name, "response": parsed_out}}
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and all("functionResponse" in p for p in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": resolve_max_tokens(provider),
            },
        }
        effort = self._normalize_reasoning_effort(provider)
        low_model = model_name.strip().lower()
        is_gemini_3plus = bool(re.search(r"\bgemini-(?:[3-9]|\d{2,})(?:\.\d+)?(?:-|$)", low_model))
        is_gemini_25_pro = "gemini-2.5-pro" in low_model
        is_gemini_25_flash = "gemini-2.5-flash" in low_model
        if effort in ("off", "none"):
            if is_gemini_3plus:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            elif is_gemini_25_pro:
                body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 128}
            else:
                body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
        elif effort:
            level_map = {
                "minimal": "MINIMAL",
                "low": "LOW",
                "medium": "MEDIUM",
                "high": "HIGH",
                "xhigh": "HIGH",
                "max": "HIGH",
            }
            budget_map = {"minimal": 512, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 32768, "max": 32768}
            if is_gemini_3plus:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": level_map.get(effort, effort)}
            elif effort in budget_map:
                bval = budget_map[effort]
                if is_gemini_25_flash:
                    bval = min(bval, 24576)
                body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": bval}
            else:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": effort}
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t.get("description", ""),
                            "parameters": _strip_additional_properties_for_gemini(
                                t.get("parameters", {"type": "object", "properties": {}})
                            ),
                        }
                        for t in tools
                    ]
                }
            ]
        return url, headers, body

    @staticmethod
    def _parse_gemini_json(data: dict[str, Any], default_model: str) -> NormalizedLLMResponse:
        cand = (data.get("candidates") or [{}])[0]
        parts_out = (cand.get("content") or {}).get("parts") or []
        texts: list[str] = []
        reasonings: list[str] = []
        tcs: list[NormalizedToolCall] = []

        for p in parts_out:
            if p.get("thought") and p.get("text"):
                reasonings.append(p["text"])
            elif p.get("text"):
                texts.append(p["text"])
            if "functionCall" in p:
                fc = p["functionCall"]
                tcs.append(
                    NormalizedToolCall(
                        id=f"gcall_{uuid.uuid4().hex[:10]}",
                        name=str(fc.get("name") or ""),
                        arguments=_safe_parse_json_args(fc.get("args")),
                        thought_signature=str(p.get("thoughtSignature") or ""),
                    )
                )
        content_str = "".join(texts)
        raw_fr = str(cand.get("finishReason") or "").strip().upper()
        finish_reason = "length" if raw_fr == "MAX_TOKENS" else ("stop" if raw_fr == "STOP" else raw_fr.lower())
        empty_turn = bool(finish_reason == "length" and not content_str.strip() and not tcs)
        return NormalizedLLMResponse(
            content=content_str,
            reasoning="".join(reasonings),
            tool_calls=tcs,
            usage=data.get("usageMetadata") or {},
            raw_model=str(data.get("modelVersion") or default_model),
            finish_reason=finish_reason,
            empty_turn=empty_turn,
        )

    async def _call_gemini(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_gemini_request(provider, system_prompt, messages, tools, stream=False)
        resp = await _post_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="Gemini API",
            max_attempts=max_attempts,
            base_delay=base_delay,
        )
        return self._parse_gemini_json(resp.json(), provider["model"])

    async def _stream_gemini(
        self,
        client: httpx.AsyncClient,
        provider: dict[str, Any],
        system_prompt: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text_delta: DeltaCallback,
        on_reasoning_delta: DeltaCallback,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_delay: float = DEFAULT_BASE_DELAY,
    ) -> NormalizedLLMResponse:
        url, headers, body = self._build_gemini_request(provider, system_prompt, messages, tools, stream=True)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tcs: list[NormalizedToolCall] = []
        usage: dict[str, Any] = {}
        raw_model = str(provider["model"])
        raw_finish_reason = ""

        async with _stream_with_retry(
            client,
            url,
            headers=headers,
            body=body,
            label="Gemini API",
            max_attempts=max_attempts,
            base_delay=base_delay,
        ) as resp:
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype:
                parsed = self._parse_gemini_json(json.loads(await resp.aread()), provider["model"])
                if parsed.reasoning:
                    await _emit_delta(on_reasoning_delta, parsed.reasoning)
                if parsed.content:
                    await _emit_delta(on_text_delta, parsed.content)
                return parsed

            async for line in resp.aiter_lines():
                s = line.strip()
                if not s.startswith("data:"):
                    continue
                p_str = s[5:].strip()
                if not p_str or p_str == "[DONE]":
                    continue
                try:
                    ev = json.loads(p_str)
                except Exception:
                    continue
                if ev.get("modelVersion"):
                    raw_model = str(ev["modelVersion"])
                if ev.get("usageMetadata"):
                    usage = ev["usageMetadata"]
                cand = (ev.get("candidates") or [{}])[0]
                if cand.get("finishReason"):
                    raw_finish_reason = str(cand["finishReason"]).strip().upper()
                for p in (cand.get("content") or {}).get("parts") or []:
                    if p.get("thought") and p.get("text"):
                        th = str(p["text"])
                        reasoning_parts.append(th)
                        await _emit_delta(on_reasoning_delta, th)
                    elif p.get("text"):
                        tx = str(p["text"])
                        content_parts.append(tx)
                        await _emit_delta(on_text_delta, tx)
                    if "functionCall" in p:
                        _note_first_token()
                        fc = p["functionCall"]
                        tcs.append(
                            NormalizedToolCall(
                                id=f"gcall_{uuid.uuid4().hex[:10]}",
                                name=str(fc.get("name") or ""),
                                arguments=_safe_parse_json_args(fc.get("args")),
                                thought_signature=str(p.get("thoughtSignature") or ""),
                            )
                        )

        content_str = "".join(content_parts)
        finish_reason = "length" if raw_finish_reason == "MAX_TOKENS" else ("stop" if raw_finish_reason == "STOP" else raw_finish_reason.lower())
        empty_turn = bool(finish_reason == "length" and not content_str.strip() and not tcs)
        return NormalizedLLMResponse(
            content=content_str,
            reasoning="".join(reasoning_parts),
            tool_calls=tcs,
            usage=usage,
            raw_model=raw_model,
            finish_reason=finish_reason,
            empty_turn=empty_turn,
        )

"""Judge-model client for CAPTCHA decisions.

The "judge" role is a structured decision model (e.g. TypeSafe System One / Jev) that answers
typed questions — yes/no probabilities, single-choice with confidence, per-tile matches —
instead of free-form OCR text. It is used by the CAPTCHA workflow to decide how to proceed
and which grid tiles satisfy the instruction, with the vision model kept as a fallback.

Native wire protocol (TypeSafe System One):

    POST {base}/v1/systemone
    Authorization: Bearer <key>
    Content-Type: application/json
    {"model": "jev-latest", "state": "...", "questions": {"name": {...}}}

With an image the body becomes ``multipart/form-data``: the JSON above is sent as the
``request`` part (with an ``assets`` entry naming ``asset-0``) and the raw image bytes as the
``asset-0`` part. The state text references the image with ``<image:32-hex>``.

Other provider protocols fall back to the workbench LLM gateway with a strict JSON answer
contract (handled by the orchestrator's ``_judge_ask``), so any text model can serve as a
judge for route decisions.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

import httpx

from .llm_gateway import _resolve_docker_host_url
from .llm_key_pool import (
    _KEY_ROTATABLE_STATUS,
    _RETRYABLE_EXC,
    _KeyRotationPool,
    _scrub_keys_from_text,
    parse_provider_keys,
)

SYSTEM_ONE_PATH = "/v1/systemone"
DEFAULT_JUDGE_BASE = "https://api.typesafe.ai"
DEFAULT_JUDGE_MODEL = "jev-latest"
IMAGE_REF_PREFIX = "<image:"
JUDGE_ONLY_PROTOCOLS = frozenset({"typesafe_systemone"})

_BASE_SUFFIXES = (
    "/v1/systemone",
    "/v1/models",
    "/v1",
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^@\s/]+)(@)")
_DATA_URI_RE = re.compile(r"^data:([a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+);base64,(.*)$", re.IGNORECASE | re.DOTALL)


def is_judge_only_protocol(protocol: Any) -> bool:
    """Return True for structured judge-only protocols that do not serve chat/vision completions."""
    return str(protocol or "").strip().lower() in JUDGE_ONLY_PROTOCOLS


def scrub_judge_text(
    text: str,
    keys: list[str] | tuple[str, ...] = (),
    *,
    proxy_url: str = "",
) -> str:
    """Redact API keys, URL-embedded credentials, and proxy passwords from judge error text."""
    secrets: list[str] = [str(k) for k in keys if str(k or "").strip()]
    if proxy_url:
        try:
            parsed = urlsplit(str(proxy_url).strip())
            if parsed.password:
                secrets.append(parsed.password)
        except ValueError:
            pass
    cleaned = _URL_CRED_RE.sub(r"\1[redacted]\3", str(text or ""))
    return _scrub_keys_from_text(cleaned, secrets)


class JudgeError(RuntimeError):
    """Raised for judge-model transport errors, bad configuration or invalid responses."""

    def __init__(self, message: str, *, code: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def normalize_judge_base(raw: str) -> str:
    """Return the origin root (no trailing slash) for a judge provider Base URL."""
    base = _resolve_docker_host_url(str(raw or "")).strip().rstrip("/")
    if not base:
        raise JudgeError("判断模型 Base URL 不能为空", code="bad_base_url")
    lowered = base.lower()
    for suffix in _BASE_SUFFIXES:
        if lowered.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    try:
        parsed = urlsplit(base)
    except ValueError as exc:
        raise JudgeError("判断模型 Base URL 格式无效", code="bad_base_url") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise JudgeError("判断模型 Base URL 必须是 http(s):// 地址", code="bad_base_url")
    if parsed.username or parsed.password:
        raise JudgeError("判断模型 Base URL 不能包含用户名或密码", code="bad_base_url")
    if parsed.query or parsed.fragment:
        raise JudgeError("判断模型 Base URL 不能包含查询参数或锚点", code="bad_base_url")
    return base


def _clamp01(value: Any, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(0.0, min(1.0, num))


def normalize_answer(raw: Any) -> dict[str, Any]:
    """Normalize a System One answer object into a stable shape."""
    if not isinstance(raw, dict):
        return {"type": "unknown", "raw": raw}
    qtype = str(raw.get("type") or "").strip().lower()
    if qtype == "noul" or "noul" in raw:
        prob = _clamp01(raw.get("noul", raw.get("probability", 0.5)), 0.5)
        return {
            "type": "noul",
            "probability": prob,
            "value": prob >= 0.5,
            "confidence": abs(prob - 0.5) * 2.0,
        }
    if qtype == "choice":
        probs_raw = raw.get("probabilities")
        probabilities: dict[str, float] = {}
        if isinstance(probs_raw, dict):
            for key, val in probs_raw.items():
                probabilities[str(key)] = _clamp01(val)
        return {
            "type": "choice",
            "choice": str(raw.get("choice") or ""),
            "confidence": _clamp01(raw.get("confidence"), 0.0),
            "probabilities": probabilities,
        }
    if qtype == "score":
        probs_raw = raw.get("probabilities")
        probabilities = {}
        if isinstance(probs_raw, dict):
            for key, val in probs_raw.items():
                probabilities[str(key)] = _clamp01(val)
        try:
            score = float(raw.get("score"))
        except (TypeError, ValueError):
            score = 0.0
        return {
            "type": "score",
            "score": score,
            "confidence": _clamp01(raw.get("confidence"), 0.0),
            "probabilities": probabilities,
        }
    if qtype == "box":
        box = raw.get("box")
        coords: dict[str, float] = {}
        if isinstance(box, dict):
            for key in ("top", "bottom", "left", "right"):
                try:
                    coords[key] = float(box.get(key, 0.0))
                except (TypeError, ValueError):
                    coords[key] = 0.0
        return {
            "type": "box",
            "box": coords,
            "confidence": _clamp01(raw.get("confidence"), 0.0) if raw.get("confidence") is not None else None,
        }
    return {"type": qtype or "unknown", "raw": raw}


def build_systemone_request(
    *,
    model: str,
    state: str,
    questions: dict[str, Any],
    image_b64: str = "",
    image_mime: str = "image/jpeg",
) -> tuple[dict[str, Any], dict[str, tuple[str, bytes, str]] | None]:
    """Build the JSON body and optional multipart files for `POST /v1/systemone`."""
    if not isinstance(questions, dict) or not questions:
        raise JudgeError("judge 请求至少需要一个问题", code="bad_request")
    body: dict[str, Any] = {
        "model": str(model or "").strip() or DEFAULT_JUDGE_MODEL,
        "state": str(state or ""),
        "questions": questions,
    }
    raw_b64 = str(image_b64 or "").strip()
    if not raw_b64:
        return body, None
    mime = str(image_mime or "image/jpeg").strip() or "image/jpeg"
    data_uri = _DATA_URI_RE.match(raw_b64)
    if data_uri:
        if not image_mime or mime == "image/jpeg":
            mime = data_uri.group(1).strip().lower() or mime
        raw_b64 = data_uri.group(2).strip()
    cleaned_b64 = re.sub(r"\s+", "", raw_b64)
    if not cleaned_b64:
        return body, None
    try:
        raw_bytes = base64.b64decode(cleaned_b64, validate=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is a bad image
        raise JudgeError("判断模型截图不是有效的 base64 数据", code="bad_image") from exc
    if not raw_bytes:
        return body, None
    ref = f"{IMAGE_REF_PREFIX}{uuid.uuid4().hex}>"
    body["state"] = f"{ref}\n{body['state']}".strip()
    body["assets"] = {ref: {"type": "image", "part": "asset-0"}}
    files = {"asset-0": ("asset-0", raw_bytes, mime)}
    return body, files


def parse_systemone_response(payload: Any, *, fallback_model: str = "") -> dict[str, Any]:
    """Parse a System One response body into `{model, answers, usage}`."""
    if not isinstance(payload, dict):
        raise JudgeError("判断模型返回了非 JSON 对象", code="bad_response")
    raw_answers = payload.get("answers")
    if not isinstance(raw_answers, dict):
        raise JudgeError("判断模型响应缺少 answers 字段", code="bad_response")
    answers = {str(name): normalize_answer(ans) for name, ans in raw_answers.items()}
    usage = payload.get("usage")
    return {
        "model": str(payload.get("model") or fallback_model or ""),
        "answers": answers,
        "usage": usage if isinstance(usage, dict) else {},
    }


async def systemone_complete(
    provider: dict[str, Any],
    *,
    state: str,
    questions: dict[str, Any],
    image_b64: str = "",
    image_mime: str = "image/jpeg",
    timeout: float = 45.0,
    client: httpx.AsyncClient | None = None,
    key_pool: _KeyRotationPool | None = None,
    mutate_pool: bool = True,
) -> dict[str, Any]:
    """Call a TypeSafe System One provider (Jev) with multi-key failover and secret scrubbing."""
    all_keys = parse_provider_keys(provider)
    should_mutate = bool(mutate_pool and key_pool is not None and str(provider.get("id") or "").strip())
    if key_pool is not None:
        candidates = key_pool.pick_candidates(provider, mutate_pool=should_mutate)
    else:
        candidates = all_keys if all_keys else [""]
    has_key_pool = len(all_keys) > 1
    can_rotate = len(candidates) > 1

    base = normalize_judge_base(str(provider.get("base_url") or ""))
    url = f"{base}{SYSTEM_ONE_PATH}"
    body, files = build_systemone_request(
        model=str(provider.get("model") or ""),
        state=state,
        questions=questions,
        image_b64=image_b64,
        image_mime=image_mime,
    )
    extra_headers = provider.get("extra_headers")
    base_headers: dict[str, str] = {"Accept": "application/json"}
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            if str(key).strip():
                base_headers[str(key)] = str(value)

    raw_proxy = str(provider.get("proxy_url") or "").strip()
    proxy = _resolve_docker_host_url(raw_proxy)
    own_client = client is None
    if own_client:
        kwargs: dict[str, Any] = {"timeout": timeout}
        if proxy:
            kwargs["proxy"] = proxy
        client = httpx.AsyncClient(**kwargs)

    last_err: JudgeError | None = None
    try:
        for idx, api_key in enumerate(candidates):
            is_last = idx + 1 >= len(candidates)
            headers = dict(base_headers)
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            try:
                if files:
                    resp = await client.post(
                        url,
                        data={"request": json.dumps(body, ensure_ascii=False)},
                        files=files,
                        headers=headers,
                    )
                else:
                    resp = await client.post(url, json=body, headers=headers)
            except Exception as exc:  # noqa: BLE001 - surface as a clean JudgeError
                safe_msg = scrub_judge_text(str(exc), all_keys or candidates, proxy_url=raw_proxy or proxy)
                err = JudgeError(
                    f"判断模型请求失败: {type(exc).__name__}: {safe_msg[:200]}",
                    code="transport_error",
                )
                last_err = err
                if has_key_pool and isinstance(exc, _RETRYABLE_EXC):
                    if key_pool is not None:
                        key_pool.mark_failed(provider, api_key, None, safe_msg, mutate_pool=should_mutate)
                    if can_rotate and not is_last:
                        continue
                raise err from None

            if resp.status_code >= 400:
                summary = scrub_judge_text(resp.text[:400], all_keys or candidates, proxy_url=raw_proxy or proxy)
                err = JudgeError(
                    f"判断模型返回 HTTP {resp.status_code}: {summary[:200]}",
                    code="http_error",
                    status_code=resp.status_code,
                )
                last_err = err
                if has_key_pool and resp.status_code in _KEY_ROTATABLE_STATUS:
                    if key_pool is not None:
                        key_pool.mark_failed(
                            provider, api_key, resp.status_code, summary, mutate_pool=should_mutate
                        )
                    if can_rotate and not is_last:
                        continue
                raise err

            try:
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise JudgeError("判断模型响应不是合法 JSON", code="bad_response") from exc
            parsed = parse_systemone_response(payload, fallback_model=str(provider.get("model") or ""))
            if key_pool is not None and api_key:
                key_pool.mark_success(provider, api_key, mutate_pool=should_mutate)
            parsed["ok"] = True
            parsed["source"] = "systemone"
            return parsed
        assert last_err is not None
        raise last_err
    finally:
        if own_client:
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                pass

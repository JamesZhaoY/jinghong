"""YesCaptcha (https://yescaptcha.com) captcha-solving client.

Two API shapes are handled here:

- Token tasks (reCAPTCHA v2/v3, hCaptcha, Cloudflare Turnstile): createTask returns a
  taskId, then getTaskResult is polled until the widget's response token is ready. The
  token is injected into the page by the sandbox captcha driver.
- Image tasks: the challenge image is sent as base64 and YesCaptcha answers synchronously
  (text captchas) or asynchronously (tile classification).

The client only talks to the configured YesCaptcha endpoint; it never touches the target
site. Calls are made with httpx, which the host image already ships.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import ipaddress
import math
import re
import time
import uuid
import weakref
from typing import Any
from urllib.parse import urlsplit

import httpx


class _NoOpCookieJar(http.cookiejar.CookieJar):
    def extract_cookies(self, response: Any, request: Any) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: Any) -> None:  # type: ignore[override]
        return None

DEFAULT_API_BASE = "https://api.yescaptcha.com"
CREATE_TASK_PATH = "/createTask"
GET_TASK_RESULT_PATH = "/getTaskResult"
GET_BALANCE_PATH = "/getBalance"
DEFAULT_POLL_SCHEDULE: tuple[float, ...] = (1.5, 2.0, 2.5, 3.0, 3.5, 4.0)

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_LOOP_HTTP_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)
_LOOP_HTTP_LAST_USED: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, float] = (
    weakref.WeakKeyDictionary()
)


def _pool_entry_id(client: Any) -> str:
    eid = getattr(client, "_jh_pool_entry_id", "")
    if not eid:
        eid = f"yescaptcha:{uuid.uuid4().hex[:12]}"
        try:
            setattr(client, "_jh_pool_entry_id", eid)
        except Exception:
            eid = f"yescaptcha:id{id(client)}"
    return eid


def http_pool_stats(*, idle_sec: float = 600.0) -> dict[str, Any]:
    """Inspect loop-scoped pooled YesCaptcha HTTP clients."""
    now_mono = time.monotonic()
    threshold = max(30.0, float(idle_sec))
    total = 0
    open_count = 0
    idle_stale = 0
    closed_loop_leaks = 0
    reclaimable_entries: list[dict[str, Any]] = []
    for loop, client in list(_LOOP_HTTP_CLIENTS.items()):
        total += 1
        is_open = not client.is_closed
        if is_open:
            open_count += 1
        last_used = float(_LOOP_HTTP_LAST_USED.get(loop, now_mono))
        reason = ""
        if loop.is_closed() and is_open:
            closed_loop_leaks += 1
            reason = "closed_loop_leak"
        elif is_open and (now_mono - last_used) >= threshold:
            idle_stale += 1
            reason = "idle_stale"
        if reason:
            reclaimable_entries.append(
                {
                    "entry_id": _pool_entry_id(client),
                    "last_used": last_used,
                    "reason": reason,
                }
            )
    return {
        "pool": "yescaptcha",
        "total": total,
        "open": open_count,
        "in_use": 0,
        "idle_stale": idle_stale,
        "pending_close": 0,
        "closed_loop_leaks": closed_loop_leaks,
        "reclaimable_entries": reclaimable_entries,
    }


async def reclaim_idle_clients(
    *,
    max_idle_sec: float = 600.0,
    target_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Close idle YesCaptcha pooled HTTP clients."""
    now_mono = time.monotonic()
    threshold = max(30.0, float(max_idle_sec))
    target_map: dict[str, dict[str, Any]] | None = (
        {str(e["entry_id"]): e for e in target_entries if isinstance(e, dict) and e.get("entry_id")}
        if target_entries is not None
        else None
    )
    seen_targets: set[str] = set()
    skipped_state_changed: list[str] = []
    to_close: list[httpx.AsyncClient] = []
    pruned = 0
    for loop, client in list(_LOOP_HTTP_CLIENTS.items()):
        eid = _pool_entry_id(client)
        last_used = float(_LOOP_HTTP_LAST_USED.get(loop, 0.0))
        if target_map is not None:
            spec = target_map.get(eid)
            if spec is None:
                continue
            seen_targets.add(eid)
            exp_last = float(spec.get("last_used") or 0.0)
            still_idle = (
                loop.is_closed()
                or client.is_closed
                or ((exp_last <= 0.0 or last_used <= exp_last + 1e-6) and (now_mono - last_used) >= threshold)
            )
            if not still_idle:
                skipped_state_changed.append(eid)
                continue
        elif not (loop.is_closed() or client.is_closed or (now_mono - last_used) >= threshold):
            continue
        _LOOP_HTTP_CLIENTS.pop(loop, None)
        _LOOP_HTTP_LAST_USED.pop(loop, None)
        if not client.is_closed:
            to_close.append(client)
        else:
            pruned += 1
    if target_map is not None:
        for eid in target_map:
            if eid not in seen_targets:
                skipped_state_changed.append(eid)
    closed = 0
    for client in to_close:
        try:
            if not client.is_closed:
                await client.aclose()
                closed += 1
        except Exception:
            pass
    return {
        "closed": closed,
        "pruned": pruned,
        "skipped_state_changed": skipped_state_changed,
    }


async def aclose_pooled_clients() -> None:
    """Close any loop-scoped pooled YesCaptcha HTTP clients (e.g. during shutdown)."""
    clients = list(_LOOP_HTTP_CLIENTS.values())
    _LOOP_HTTP_CLIENTS.clear()
    _LOOP_HTTP_LAST_USED.clear()
    for client in clients:
        try:
            if not client.is_closed:
                await client.aclose()
        except Exception:
            pass

_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")

_KNOWN_ERROR_HINTS: dict[str, str] = {
    "ERROR_KEY_DENIED": "clientKey 无效或无权限",
    "ERROR_KEY_DOES_NOT_EXIST": "clientKey 不存在",
    "ERROR_ZERO_BALANCE": "账户余额不足",
    "ERROR_CAPTCHA_UNSOLVABLE": "当前验证码无法求解",
    "ERROR_NO_SLOT_AVAILABLE": "服务队列繁忙，请稍后重试",
    "ERROR_IP_NOT_ALLOWED": "当前出口 IP 未被允许",
    "ERROR_IP_BANNED": "当前出口 IP 已被限制",
    "ERROR_BAD_PARAMETERS": "请求参数无效",
}

# Widget kind (as reported by the sandbox captcha driver) -> YesCaptcha token task type.
TOKEN_TASK_TYPES: dict[str, str] = {
    "recaptcha": "NoCaptchaTaskProxyless",
    "recaptcha_v2": "NoCaptchaTaskProxyless",
    "recaptcha_v3": "RecaptchaV3TaskProxyless",
    "hcaptcha": "HCaptchaTaskProxyless",
    "turnstile": "TurnstileTaskProxyless",
}

# YesCaptcha token field per task family; read in order until one is non-empty.
_SOLUTION_TOKEN_FIELDS: dict[str, tuple[str, ...]] = {
    "NoCaptchaTaskProxyless": ("gRecaptchaResponse",),
    "RecaptchaV3TaskProxyless": ("gRecaptchaResponse",),
    "HCaptchaTaskProxyless": ("gRecaptchaResponse", "token"),
    "TurnstileTaskProxyless": ("token",),
}


class YesCaptchaError(RuntimeError):
    """Raised for API errors, missing configuration, or an unsolvable challenge."""

    def __init__(self, message: str, *, error_code: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code


def normalize_api_base(raw: str) -> str:
    """Validate and return a safe `https://` origin (no trailing slash, method path, or private/internal host)."""
    base = (raw or "").strip().rstrip("/")
    if not base:
        return DEFAULT_API_BASE
    for suffix in (GET_TASK_RESULT_PATH, CREATE_TASK_PATH, GET_BALANCE_PATH):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break

    try:
        parsed = urlsplit(base)
    except ValueError as exc:
        raise YesCaptchaError("YesCaptcha API Base 格式无效") from exc
    if parsed.scheme.lower() != "https":
        raise YesCaptchaError("YesCaptcha API Base 必须使用 https:// 协议")
    if parsed.username or parsed.password:
        raise YesCaptchaError("YesCaptcha API Base 不能包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise YesCaptchaError("YesCaptcha API Base 不能包含查询参数或锚点")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise YesCaptchaError("YesCaptcha API Base 缺少有效主机名")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
        raise YesCaptchaError("YesCaptcha API Base 禁止指向本机或内网服务地址")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Reject single-label hostnames (e.g. Docker internal services like `gateway` / `sandbox`).
        if "." not in host:
            raise YesCaptchaError("YesCaptcha API Base 必须是公网 HTTPS 域名") from None
    else:
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise YesCaptchaError("YesCaptcha API Base 禁止指向私有、回环或保留 IP 地址")

    try:
        port = parsed.port
    except ValueError as exc:
        raise YesCaptchaError("YesCaptcha API Base 端口非法") from exc
    netloc = f"{host}:{port}" if port else host
    clean_path = parsed.path.rstrip("/")
    return f"https://{netloc}{clean_path}"


def task_type_for(kind: str) -> str:
    key = (kind or "").strip().lower()
    return TOKEN_TASK_TYPES.get(key, "")


def extract_token(task_type: str, solution: Any) -> str:
    """Pull the widget response token out of a YesCaptcha `solution` object."""
    if not isinstance(solution, dict):
        return ""
    for field in _SOLUTION_TOKEN_FIELDS.get(task_type, ("gRecaptchaResponse", "token")):
        value = solution.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for field in ("gRecaptchaResponse", "token"):
        value = solution.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


class YesCaptchaClient:
    """Minimal async client with injectable transport for tests."""

    def __init__(
        self,
        *,
        client_key: str,
        api_base: str = DEFAULT_API_BASE,
        timeout_sec: float = 180.0,
        poll_interval_sec: float | None = None,
    ) -> None:
        self.client_key = (client_key or "").strip()
        self.api_base = normalize_api_base(api_base)
        self.timeout_sec = max(10.0, float(timeout_sec or 180.0))
        if poll_interval_sec is None:
            self._custom_poll_interval: float | None = None
            self.poll_interval_sec = DEFAULT_POLL_SCHEDULE[0]
        else:
            val = max(0.5, float(poll_interval_sec or DEFAULT_POLL_SCHEDULE[0]))
            self._custom_poll_interval = val
            self.poll_interval_sec = val

    def _poll_delay(self, attempt_idx: int) -> float:
        if self._custom_poll_interval is not None:
            return self._custom_poll_interval
        idx = max(0, min(attempt_idx, len(DEFAULT_POLL_SCHEDULE) - 1))
        return DEFAULT_POLL_SCHEDULE[idx]

    @staticmethod
    def _acquire_client(explicit_client: httpx.AsyncClient | None) -> tuple[httpx.AsyncClient, bool]:
        """Return `(http_client, should_close)` reusing a loop-scoped keep-alive pool when possible."""
        if explicit_client is not None:
            return explicit_client, False
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            return httpx.AsyncClient(), True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return httpx.AsyncClient(), True
        pooled = _LOOP_HTTP_CLIENTS.get(loop)
        if pooled is not None and not pooled.is_closed:
            _LOOP_HTTP_LAST_USED[loop] = time.monotonic()
            return pooled, False
        pooled = httpx.AsyncClient(
            cookies=_NoOpCookieJar(),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            timeout=30.0,
        )
        _LOOP_HTTP_CLIENTS[loop] = pooled
        _LOOP_HTTP_LAST_USED[loop] = time.monotonic()
        return pooled, False

    @property
    def configured(self) -> bool:
        return bool(self.client_key)

    def _safe_error_code(self, raw_code: Any) -> str:
        code = str(raw_code or "").strip()
        if not code or not _SAFE_ERROR_CODE_RE.fullmatch(code):
            return ""
        # Never reflect any code that contains the caller's clientKey (case-insensitive).
        if self.client_key and self.client_key.lower() in code.lower():
            return ""
        return code

    @staticmethod
    def _parse_error_id(raw_error_id: Any) -> int:
        """Accept ONLY genuine integers (reject booleans, floats like 0.5/-0.5, None, and non-integer strings)."""
        if isinstance(raw_error_id, bool):
            raise YesCaptchaError("YesCaptcha 返回的 errorId 格式无效")
        if isinstance(raw_error_id, int):
            return raw_error_id
        if isinstance(raw_error_id, str) and _INT_STR_RE.fullmatch(raw_error_id.strip()):
            return int(raw_error_id.strip())
        raise YesCaptchaError("YesCaptcha 返回的 errorId 格式无效")

    async def _post(self, client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await client.post(f"{self.api_base}{path}", json=body, timeout=30.0)
        except httpx.HTTPError as exc:
            # Never reflect raw exception messages or response bodies back to callers/UI.
            raise YesCaptchaError(f"YesCaptcha 请求失败（{type(exc).__name__}）") from exc
        if not (200 <= resp.status_code < 300):
            raise YesCaptchaError(f"YesCaptcha 请求失败（HTTP {resp.status_code}）")
        try:
            data = resp.json()
        except ValueError as exc:
            raise YesCaptchaError("YesCaptcha 返回了非 JSON 内容") from exc
        if not isinstance(data, dict):
            raise YesCaptchaError("YesCaptcha 返回格式无效")
        if "errorId" not in data:
            raise YesCaptchaError("YesCaptcha 返回缺少 errorId 字段")
        error_id = self._parse_error_id(data["errorId"])
        if error_id != 0:
            code = self._safe_error_code(data.get("errorCode"))
            hint = _KNOWN_ERROR_HINTS.get(code, "")
            if code and hint:
                msg = f"YesCaptcha 错误（{code}）：{hint}"
            elif code:
                msg = f"YesCaptcha 错误（{code}）"
            else:
                msg = f"YesCaptcha 返回错误（errorId={error_id}）"
            raise YesCaptchaError(msg, error_code=code)
        return data

    async def create_task(self, client: httpx.AsyncClient, task: dict[str, Any]) -> dict[str, Any]:
        return await self._post(client, CREATE_TASK_PATH, {"clientKey": self.client_key, "task": task})

    async def get_task_result(self, client: httpx.AsyncClient, task_id: str) -> dict[str, Any]:
        return await self._post(
            client, GET_TASK_RESULT_PATH, {"clientKey": self.client_key, "taskId": task_id}
        )

    async def get_balance(self, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        """Fetch the account balance; doubles as a cheap connectivity/credential check."""
        if not self.configured:
            raise YesCaptchaError("尚未配置 YesCaptcha clientKey")
        http, should_close = self._acquire_client(client)
        try:
            data = await self._post(http, GET_BALANCE_PATH, {"clientKey": self.client_key})
            if "balance" not in data:
                raise YesCaptchaError("YesCaptcha 余额响应缺少 balance 字段")
            raw_balance = data["balance"]
            if isinstance(raw_balance, bool) or raw_balance is None:
                raise YesCaptchaError("YesCaptcha 余额响应格式无效")
            if isinstance(raw_balance, (int, float)):
                balance: int | float = raw_balance
            elif isinstance(raw_balance, str) and raw_balance.strip():
                try:
                    num = float(raw_balance.strip())
                    balance = int(num) if num.is_integer() else num
                except ValueError as exc:
                    raise YesCaptchaError("YesCaptcha 余额响应格式无效") from exc
            else:
                raise YesCaptchaError("YesCaptcha 余额响应格式无效")
            if not math.isfinite(balance):
                raise YesCaptchaError("YesCaptcha 余额响应格式无效")
            return {"ok": True, "balance": balance}
        finally:
            if should_close:
                await http.aclose()

    async def solve_token(
        self,
        *,
        kind: str,
        website_url: str,
        website_key: str,
        action: str = "",
        min_score: float | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Create a token task and poll until ready; returns `{ok, token, task_type, elapsed_ms}`."""
        if not self.configured:
            raise YesCaptchaError("尚未配置 YesCaptcha clientKey")
        task_type = task_type_for(kind)
        if not task_type:
            raise YesCaptchaError(f"YesCaptcha 不支持该验证类型：{kind or 'unknown'}")
        if not (website_url or "").strip() or not (website_key or "").strip():
            raise YesCaptchaError("缺少 websiteURL 或 websiteKey，无法提交 YesCaptcha 任务")

        task: dict[str, Any] = {
            "type": task_type,
            "websiteURL": website_url.strip(),
            "websiteKey": website_key.strip(),
        }
        if task_type == "RecaptchaV3TaskProxyless":
            task["pageAction"] = (action or "verify").strip() or "verify"
            if min_score is not None:
                task["minScore"] = float(min_score)

        http, should_close = self._acquire_client(client)
        started = time.monotonic()
        try:
            created = await self.create_task(http, task)
            task_id = str(created.get("taskId") or "")
            if str(created.get("status") or "") == "ready" or not task_id:
                token = extract_token(task_type, created.get("solution"))
                if token:
                    out: dict[str, Any] = {
                        "ok": True,
                        "token": token,
                        "task_type": task_type,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    }
                    if task_id:
                        out["task_id"] = task_id
                    return out
                if not task_id:
                    raise YesCaptchaError("YesCaptcha 未返回 taskId")
                raise YesCaptchaError("YesCaptcha 已完成，但结果中没有 token")
            deadline = time.monotonic() + self.timeout_sec
            attempt = 0
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                await asyncio.sleep(min(self._poll_delay(attempt), remaining))
                attempt += 1
                result = await self.get_task_result(http, task_id)
                status = str(result.get("status") or "")
                if status == "ready":
                    token = extract_token(task_type, result.get("solution"))
                    if not token:
                        raise YesCaptchaError("YesCaptcha 已完成，但结果中没有 token")
                    return {
                        "ok": True,
                        "token": token,
                        "task_id": task_id,
                        "task_type": task_type,
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    }
                if status and status != "processing":
                    raise YesCaptchaError("YesCaptcha 返回未知任务状态")
            raise YesCaptchaError("YesCaptcha 求解超时", error_code="TIMEOUT")
        finally:
            if should_close:
                await http.aclose()

    async def solve_image(
        self,
        image_b64: str,
        *,
        task_type: str = "ImageToTextTaskM1",
        client: httpx.AsyncClient | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Solve an image captcha; returns `{ok, text, task_type, elapsed_ms}`."""
        if not self.configured:
            raise YesCaptchaError("尚未配置 YesCaptcha clientKey")
        if not (image_b64 or "").strip():
            raise YesCaptchaError("缺少验证码图片")
        task: dict[str, Any] = {"type": task_type or "ImageToTextTaskM1", "body": image_b64.strip()}
        if extra:
            task.update(extra)
        http, should_close = self._acquire_client(client)
        started = time.monotonic()
        try:
            created = await self.create_task(http, task)
            if str(created.get("status") or "") == "ready":
                solution = created.get("solution") if isinstance(created.get("solution"), dict) else {}
                text = str(solution.get("text") or "").strip()
                if not text:
                    raise YesCaptchaError("YesCaptcha 已完成，但结果中没有识别文本")
                return {
                    "ok": True,
                    "text": text,
                    "task_type": task["type"],
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                }
            task_id = str(created.get("taskId") or "")
            if not task_id:
                raise YesCaptchaError("YesCaptcha 未返回 taskId")
            deadline = time.monotonic() + self.timeout_sec
            attempt = 0
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                await asyncio.sleep(min(self._poll_delay(attempt), remaining))
                attempt += 1
                result = await self.get_task_result(http, task_id)
                status = str(result.get("status") or "")
                if status == "ready":
                    solution = result.get("solution") if isinstance(result.get("solution"), dict) else {}
                    text = str(solution.get("text") or "").strip()
                    if not text:
                        raise YesCaptchaError("YesCaptcha 已完成，但结果中没有识别文本")
                    return {
                        "ok": True,
                        "text": text,
                        "task_id": task_id,
                        "task_type": task["type"],
                        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    }
                if status and status != "processing":
                    raise YesCaptchaError("YesCaptcha 返回未知任务状态")
            raise YesCaptchaError("YesCaptcha 求解超时", error_code="TIMEOUT")
        finally:
            if should_close:
                await http.aclose()

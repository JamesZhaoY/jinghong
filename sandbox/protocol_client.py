"""Air-gapped sandbox protocol-layer HTTP client with per-session cookie jars and passive fallback detection."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
import re
import time
import uuid
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_POOL_IDLE_TTL_SEC = 300.0
_POOL_MAX_CLIENTS = 64


@dataclass
class _PooledClientEntry:
    client: httpx.AsyncClient
    last_used: float
    in_use: int = 0
    pending_close: bool = False

from .path_guard import (
    make_session_key,
    normalize_session_id,
    normalize_session_key,
    parse_session_key,
    resolve_artifact_target,
    resolve_sandbox_path,
    safe_write_sandbox_bytes,
    session_matches_scope,
)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:136.0) "
    "Gecko/20100101 Firefox/136.0"
)

_CHALLENGE_BODY_MARKERS = (
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "challenges.cloudflare.com/turnstile",
    "cf-turnstile",
    "hcaptcha.com/1/api.js",
    "google.com/recaptcha",
    "enable javascript and cookies to continue",
    "checking if the site connection is secure",
)

_JS_LINK_RE = re.compile(
    r"""(?:src|href)=["']([^"'?#]+\.(?:js|mjs|wasm)(?:\?[^"']*)?)["']""",
    re.IGNORECASE,
)


def _detect_protocol_blocker(status_code: int, headers: dict[str, str], body_preview: str) -> str:
    """Passively detect whether the target requires a real browser JS/TLS environment or human challenge."""
    h_low = {k.lower(): v for k, v in headers.items()}
    if "challenge" in (h_low.get("cf-mitigated") or "").lower():
        return f"HTTP {status_code} with cf-mitigated=challenge (browser environment or human verification required)"
    if status_code in (403, 429, 503):
        b_low = (body_preview or "").lower()
        for marker in _CHALLENGE_BODY_MARKERS:
            if marker in b_low:
                return f"HTTP {status_code} matched interstitial marker '{marker}' (browser fallback recommended)"
    return ""


class ProtocolHttpSessionPool:
    """Maintains isolated cookie jars and pooled HTTP clients per `(session_id, proxy_url)`."""

    def __init__(self, *, idle_ttl_sec: float = _POOL_IDLE_TTL_SEC, max_clients: int = _POOL_MAX_CLIENTS) -> None:
        self._jars: dict[str, httpx.Cookies] = {}
        self._jar_owners: dict[str, str] = {}
        self._idle_ttl_sec = max(10.0, float(idle_ttl_sec))
        self._max_clients = max(4, int(max_clients))
        # Per-event-loop pool: (session_id, proxy_url) -> _PooledClientEntry
        self._clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[str, str], _PooledClientEntry]
        ] = weakref.WeakKeyDictionary()
        self._pool_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()

    @staticmethod
    def _copy_cookie_jar(src: httpx.Cookies, dst: httpx.Cookies) -> None:
        """Copy cookies via underlying CookieJar preserving domain/path and avoiding CookieConflict."""
        if src is dst:
            return
        for c in list(src.jar):
            dst.jar.set_cookie(copy.copy(c))

    @staticmethod
    def _schedule_close_clients(clients: list[httpx.AsyncClient]) -> None:
        if not clients:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for client in clients:
            if not client.is_closed:
                loop.create_task(client.aclose())

    def clear_session(self, session_id: str, *, run_id: str = "", include_children: bool = False) -> list[str]:
        sid = normalize_session_key(session_id)
        target_run = normalize_session_id(run_id) if (run_id or "").strip() else parse_session_key(sid)[0]
        if include_children:
            keys = [
                k
                for k in list(self._jars.keys())
                if self._jar_owners.get(k) == target_run or session_matches_scope(k, target_run)
            ]
        else:
            keys = [sid] if sid in self._jars else []
        key_set = set(keys) | ({sid} if not include_children else set())
        for k in keys:
            self._jars.pop(k, None)
            self._jar_owners.pop(k, None)
        to_close: list[httpx.AsyncClient] = []
        for loop_pool in list(self._clients.values()):
            for ck in list(loop_pool.keys()):
                if ck[0] in key_set or (include_children and session_matches_scope(ck[0], target_run)):
                    entry = loop_pool.pop(ck)
                    if entry.in_use > 0:
                        entry.pending_close = True
                    else:
                        to_close.append(entry.client)
        self._schedule_close_clients(to_close)
        return keys

    async def aclose_all(self) -> None:
        to_close: list[httpx.AsyncClient] = []
        for loop_pool in list(self._clients.values()):
            for entry in loop_pool.values():
                if entry.in_use > 0:
                    entry.pending_close = True
                else:
                    to_close.append(entry.client)
            loop_pool.clear()
        self._clients.clear()
        self._pool_locks.clear()
        for client in to_close:
            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                pass

    @staticmethod
    def _pool_entry_id(client: Any) -> str:
        eid = getattr(client, "_jh_pool_entry_id", "")
        if not eid:
            eid = f"sandbox_protocol_pool:{uuid.uuid4().hex[:12]}"
            try:
                setattr(client, "_jh_pool_entry_id", eid)
            except Exception:
                eid = f"sandbox_protocol_pool:id{id(client)}"
        return eid

    def pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        """Return non-secret HTTP client pool counts for leak monitoring."""
        now = time.monotonic()
        total = 0
        open_count = 0
        in_use = 0
        idle_stale = 0
        pending_close = 0
        max_idle = 0.0
        reclaimable_entries: list[dict[str, Any]] = []
        for loop_pool in list(self._clients.values()):
            for entry in list(loop_pool.values()):
                total += 1
                if not entry.client.is_closed:
                    open_count += 1
                if entry.in_use > 0:
                    in_use += 1
                if entry.pending_close:
                    pending_close += 1
                last_used = float(entry.last_used or 0.0)
                age = max(0.0, now - last_used)
                if age > max_idle:
                    max_idle = age
                reason = ""
                if entry.in_use <= 0 and entry.pending_close:
                    reason = "pending_close"
                elif entry.in_use <= 0 and not entry.client.is_closed and age >= idle_sec:
                    idle_stale += 1
                    reason = "idle_stale"
                if reason:
                    reclaimable_entries.append(
                        {
                            "entry_id": self._pool_entry_id(entry.client),
                            "last_used": last_used,
                            "reason": reason,
                        }
                    )
        return {
            "total": total,
            "open": open_count,
            "in_use": in_use,
            "idle_stale": idle_stale,
            "pending_close": pending_close,
            "cookie_jars": len(self._jars),
            "max_idle_sec": round(max_idle, 1),
            "reclaimable_entries": reclaimable_entries,
        }

    async def reclaim_idle_clients(
        self,
        *,
        max_idle_sec: float = 600.0,
        target_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Close idle or already-closed HTTP clients without interrupting active requests."""
        now = time.monotonic()
        target_map: dict[str, dict[str, Any]] | None = (
            {str(e["entry_id"]): e for e in target_entries if isinstance(e, dict) and e.get("entry_id")}
            if target_entries is not None
            else None
        )
        seen_targets: set[str] = set()
        skipped_state_changed: list[str] = []
        to_close: list[httpx.AsyncClient] = []
        pruned_closed = 0
        for loop_pool in list(self._clients.values()):
            for ck, entry in list(loop_pool.items()):
                eid = self._pool_entry_id(entry.client)
                cur_last = float(entry.last_used or 0.0)
                if target_map is not None:
                    spec = target_map.get(eid)
                    if spec is None:
                        continue
                    seen_targets.add(eid)
                    if entry.client.is_closed:
                        loop_pool.pop(ck, None)
                        pruned_closed += 1
                        continue
                    exp_last = float(spec.get("last_used") or 0.0)
                    still_idle = (
                        entry.in_use <= 0
                        and (
                            entry.pending_close
                            or (
                                (exp_last <= 0.0 or cur_last <= exp_last + 1e-6)
                                and (now - cur_last) >= max_idle_sec
                            )
                        )
                    )
                    if still_idle:
                        loop_pool.pop(ck, None)
                        to_close.append(entry.client)
                    else:
                        skipped_state_changed.append(eid)
                    continue
                if entry.client.is_closed:
                    loop_pool.pop(ck, None)
                    pruned_closed += 1
                    continue
                if entry.in_use <= 0 and (
                    entry.pending_close or (now - cur_last) >= max_idle_sec
                ):
                    loop_pool.pop(ck, None)
                    to_close.append(entry.client)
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
            "pruned": pruned_closed,
            "closed_clients": closed,
            "pruned_closed_entries": pruned_closed,
            "skipped_state_changed": skipped_state_changed,
        }

    def _get_jar(self, sid: str, *, reset: bool = False, owner_run_id: str = "") -> httpx.Cookies:
        if reset or sid not in self._jars:
            self._jars[sid] = httpx.Cookies()
        if owner_run_id:
            self._jar_owners[sid] = owner_run_id
        elif sid not in self._jar_owners:
            self._jar_owners[sid] = parse_session_key(sid)[0]
        return self._jars[sid]

    async def _acquire_pooled_client(
        self,
        sid: str,
        proxy_key: str,
        jar: httpx.Cookies,
        *,
        reset_cookies: bool = False,
    ) -> tuple[_PooledClientEntry, asyncio.AbstractEventLoop]:
        loop = asyncio.get_running_loop()
        pool_lock = self._pool_locks.get(loop)
        if pool_lock is None:
            pool_lock = asyncio.Lock()
            self._pool_locks[loop] = pool_lock
        evicted: list[httpx.AsyncClient] = []
        now = time.monotonic()
        pool_key = (sid, proxy_key)
        async with pool_lock:
            loop_pool = self._clients.get(loop)
            if loop_pool is None:
                loop_pool = {}
                self._clients[loop] = loop_pool
            # Evict idle/closed entries and any sibling `(sid, other_proxy)` entry when switching proxy or resetting.
            for ck, e in list(loop_pool.items()):
                if ck == pool_key:
                    continue
                is_sibling = ck[0] == sid
                is_expired = e.client.is_closed or ((now - e.last_used) > self._idle_ttl_sec and e.in_use == 0)
                if is_sibling or is_expired:
                    loop_pool.pop(ck, None)
                    if reset_cookies and is_sibling:
                        e.client.cookies.clear()
                    if e.in_use > 0:
                        e.pending_close = True
                    elif not e.client.is_closed:
                        evicted.append(e.client)

            entry = loop_pool.get(pool_key)
            if entry is not None and not entry.client.is_closed:
                if reset_cookies:
                    entry.client.cookies.clear()
                    self._copy_cookie_jar(jar, entry.client.cookies)
                else:
                    self._copy_cookie_jar(jar, entry.client.cookies)
                entry.last_used = now
                entry.in_use += 1
            else:
                if len(loop_pool) >= self._max_clients:
                    idle_keys = [k for k, e in loop_pool.items() if e.in_use == 0]
                    victim_key = (
                        min(idle_keys, key=lambda k: loop_pool[k].last_used)
                        if idle_keys
                        else min(loop_pool.keys(), key=lambda k: loop_pool[k].last_used)
                    )
                    victim = loop_pool.pop(victim_key)
                    if victim.in_use > 0:
                        victim.pending_close = True
                    elif not victim.client.is_closed:
                        evicted.append(victim.client)
                client_cookies = httpx.Cookies()
                self._copy_cookie_jar(jar, client_cookies)
                client_kwargs: dict[str, Any] = {
                    "timeout": 25.0,
                    "follow_redirects": True,
                    "verify": True,
                    "trust_env": False,
                    "cookies": client_cookies,
                    "limits": httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=60.0),
                }
                if proxy_key:
                    client_kwargs["proxy"] = proxy_key
                client = httpx.AsyncClient(**client_kwargs)
                entry = _PooledClientEntry(client=client, last_used=now, in_use=1, pending_close=False)
                loop_pool[pool_key] = entry
        for old in evicted:
            try:
                await old.aclose()
            except Exception:
                pass
        return entry, loop

    async def _release_pooled_client(self, entry: _PooledClientEntry, loop: asyncio.AbstractEventLoop) -> None:
        pool_lock = self._pool_locks.get(loop)
        should_close = False
        if pool_lock is not None:
            async with pool_lock:
                entry.in_use = max(0, entry.in_use - 1)
                entry.last_used = time.monotonic()
                if entry.pending_close and entry.in_use == 0:
                    should_close = True
        else:
            entry.in_use = max(0, entry.in_use - 1)
            if entry.pending_close and entry.in_use == 0:
                should_close = True
        if should_close and not entry.client.is_closed:
            try:
                await entry.client.aclose()
            except Exception:
                pass

    async def request(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        browser_id: str = "",
        method: str = "GET",
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        body: str | None = None,
        cookies: dict[str, str] | None = None,
        reset_cookies: bool = False,
        proxy_url: str = "",
        follow_redirects: bool = True,
        save_to_path: str = "",
        timeout_sec: float = 25.0,
    ) -> dict[str, Any]:
        sid = normalize_session_key(session_id) if (session_id or "").strip() else make_session_key(task_id, browser_id)
        parsed_run, parsed_bid = parse_session_key(sid)
        owner_run = normalize_session_id(task_id) if (task_id or "").strip() else parsed_run
        eff_browser = (browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
        clean_url = (url or "").strip()
        sp = urlsplit(clean_url)
        if sp.scheme not in ("http", "https") or not sp.hostname:
            raise ValueError(f"Unsupported protocol URL (must be http/https): {url}")

        verb = (method or "GET").strip().upper()
        if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            raise ValueError(f"Unsupported HTTP method: {method}")

        jar = self._get_jar(sid, reset=reset_cookies, owner_run_id=owner_run)
        if cookies:
            for k, v in cookies.items():
                if str(k).strip():
                    jar.set(str(k).strip(), str(v))

        req_headers = {"User-Agent": _DEFAULT_UA, "Accept": "*/*"}
        if headers:
            for k, v in headers.items():
                if str(k).strip():
                    req_headers[str(k).strip()] = str(v)

        safe_save_target: Path | None = None
        if save_to_path and save_to_path.strip():
            # Keep protocol pulls inside this task's artifact folder, mirroring the browser HAR layout.
            safe_save_target = resolve_artifact_target(
                save_to_path.strip(), owner_run, browser_id=eff_browser
            )
            safe_save_target = resolve_sandbox_path(safe_save_target, allow_root=False)

        req_timeout = min(max(float(timeout_sec or 25.0), 2.0), 120.0)
        proxy_key = (proxy_url or "").strip()
        req_kwargs: dict[str, Any] = {
            "headers": req_headers,
            "timeout": req_timeout,
            "follow_redirects": bool(follow_redirects),
        }
        if params:
            req_kwargs["params"] = params
        if json_body is not None:
            req_kwargs["json"] = json_body
        elif body is not None:
            req_kwargs["content"] = body.encode("utf-8")

        t0 = time.perf_counter()
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            client_kwargs: dict[str, Any] = {
                "timeout": req_timeout,
                "follow_redirects": bool(follow_redirects),
                "verify": True,
                "trust_env": False,
                "cookies": jar,
            }
            if proxy_key:
                client_kwargs["proxy"] = proxy_key
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.request(verb, clean_url, **req_kwargs)
                raw_bytes = resp.content
                resp_cookies = client.cookies
                self._jars[sid] = resp_cookies
        else:
            entry, loop = await self._acquire_pooled_client(sid, proxy_key, jar, reset_cookies=reset_cookies)
            try:
                resp = await entry.client.request(verb, clean_url, **req_kwargs)
                raw_bytes = resp.content
                resp_cookies = httpx.Cookies()
                self._copy_cookie_jar(entry.client.cookies, resp_cookies)
                if not entry.pending_close:
                    self._jars[sid] = resp_cookies
            finally:
                await self._release_pooled_client(entry, loop)

        dur_ms = round((time.perf_counter() - t0) * 1000, 1)
        resp_headers = dict(resp.headers)
        ctype = resp_headers.get("content-type", "")
        saved_path = ""
        if safe_save_target is not None:
            await asyncio.to_thread(safe_write_sandbox_bytes, safe_save_target, raw_bytes)
            saved_path = str(safe_save_target)

        text_preview = raw_bytes[:12000].decode("utf-8", errors="replace")
        parsed_json: Any = None
        if "json" in ctype.lower() or text_preview.lstrip().startswith(("{", "[")):
            try:
                parsed_json = resp.json()
            except Exception:
                parsed_json = None

        discovered_assets: list[str] = []
        if "html" in ctype.lower() and text_preview:
            seen: set[str] = set()
            for match in _JS_LINK_RE.findall(text_preview):
                if match not in seen:
                    seen.add(match)
                    discovered_assets.append(match)
                if len(discovered_assets) >= 30:
                    break

        blocker = _detect_protocol_blocker(resp.status_code, resp_headers, text_preview)
        jar_cookies = {c.name: (c.value or "") for c in resp_cookies.jar}

        out: dict[str, Any] = {
            "session_id": sid,
            "method": verb,
            "url": clean_url,
            "final_url": str(resp.url),
            "status_code": resp.status_code,
            "http_version": resp.http_version,
            "duration_ms": dur_ms,
            "content_type": ctype,
            "body_size": len(raw_bytes),
            "headers": resp_headers,
            "cookies": jar_cookies,
            "protocol_supported": not bool(blocker),
            "fallback_recommended": "browser" if blocker else "",
            "protocol_blocked_reason": blocker,
        }
        if saved_path:
            out["saved_path"] = saved_path
        if parsed_json is not None:
            out["json"] = parsed_json
        else:
            out["body_preview"] = text_preview[:8000]
            out["body_truncated"] = len(raw_bytes) > 8000
        if discovered_assets:
            out["discovered_assets"] = discovered_assets
        return out

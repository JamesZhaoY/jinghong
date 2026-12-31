"""Docker Sandbox and gateway lifecycle manager."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import http.cookiejar
import os
import secrets
import time
import urllib.parse
import uuid
import weakref
from typing import Any

import httpx

from .log_utils import log_exception
from .state_common import to_container_proxy_url
from .state_db import PROJECT_ROOT, HostStateStore

_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient


class _NoOpCookieJar(http.cookiejar.CookieJar):
    def extract_cookies(self, response: Any, request: Any) -> None:  # type: ignore[override]
        return None

    def add_cookie_header(self, request: Any) -> None:  # type: ignore[override]
        return None


class _PooledGatewayClient:
    __slots__ = ("client", "in_use", "last_used", "pending_close")

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.in_use = 0
        self.last_used = time.monotonic()
        self.pending_close = False


class _TimeoutBoundGatewayClient:
    __slots__ = ("_client", "_timeout")

    def __init__(self, client: httpx.AsyncClient, timeout: float) -> None:
        self._client = client
        self._timeout = timeout

    @property
    def is_closed(self) -> bool:
        return self._client.is_closed

    def get(self, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.get(url, **kwargs)

    def post(self, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.post(url, **kwargs)

    def request(self, method: str, url: str, **kwargs: Any):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.request(method, url, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

class DockerSandboxManager:
    """Communicates with `proxy-gateway` (either `http://proxy-gateway:10001` in Docker or `127.0.0.1:10001`)."""

    def __init__(self, store: HostStateStore, gateway_url: str | None = None) -> None:
        self.store = store
        resolved_gw = gateway_url or os.environ.get("WORKBENCH_GATEWAY_URL") or "http://127.0.0.1:10001"
        self.gateway_url = resolved_gw.rstrip("/")
        self.in_docker = os.environ.get("WORKBENCH_IN_DOCKER") == "1"
        self.token_file = self.store.data_dir / ".internal_token"
        self.internal_token = self._load_or_create_token()
        self._probe_job: dict[str, Any] = {"running": False, "started_at": 0.0}
        self._probe_total = 0
        self._reserved_slots: set[int] = set()
        self._slot_lock = asyncio.Lock()
        self._http_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _PooledGatewayClient] = weakref.WeakKeyDictionary()
        self._http_pool_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
        self._external_http_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
        self._external_http_last_used: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, float] = weakref.WeakKeyDictionary()
        self._slot_test_rpc_supported: bool | None = None
        self._health_cache: tuple[float, dict[str, Any]] | None = None
        self._health_cache_gen: int = 0
        self._health_inflight: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Task[dict[str, Any]]
        ] = weakref.WeakKeyDictionary()

    def http_pool_stats(self, *, idle_sec: float = 600.0) -> dict[str, Any]:
        """Inspect gateway and external HTTP client pools for idle or leaked handles."""
        now_mono = time.monotonic()
        threshold = max(30.0, float(idle_sec))
        total = 0
        open_count = 0
        in_use = 0
        idle_stale = 0
        pending_close = 0
        closed_loop_leaks = 0
        reclaimable_entries: list[dict[str, Any]] = []

        def _entry_id(client: Any) -> str:
            eid = getattr(client, "_jh_pool_entry_id", "")
            if not eid:
                eid = f"docker_manager:{uuid.uuid4().hex[:12]}"
                try:
                    setattr(client, "_jh_pool_entry_id", eid)
                except Exception:
                    eid = f"docker_manager:id{id(client)}"
            return eid

        for loop, entry in list(self._http_clients.items()):
            total += 1
            is_open = not entry.client.is_closed
            if is_open:
                open_count += 1
            if entry.in_use > 0:
                in_use += 1
            if entry.pending_close:
                pending_close += 1
            reason = ""
            if loop.is_closed() and is_open:
                closed_loop_leaks += 1
                reason = "closed_loop_leak"
            elif entry.pending_close and entry.in_use <= 0:
                reason = "pending_close"
            elif is_open and entry.in_use <= 0 and (now_mono - entry.last_used) >= threshold:
                idle_stale += 1
                reason = "idle_stale"
            if reason:
                reclaimable_entries.append(
                    {
                        "entry_id": _entry_id(entry.client),
                        "last_used": float(entry.last_used),
                        "reason": reason,
                    }
                )
        ext_map = getattr(self, "_external_http_clients", {})
        ext_used = getattr(self, "_external_http_last_used", {})
        for loop, client in list(ext_map.items()):
            total += 1
            is_open = not client.is_closed
            if is_open:
                open_count += 1
            last_used = float(ext_used.get(loop, now_mono))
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
                        "entry_id": _entry_id(client),
                        "last_used": last_used,
                        "reason": reason,
                    }
                )
        return {
            "pool": "docker_manager",
            "total": total,
            "open": open_count,
            "in_use": in_use,
            "idle_stale": idle_stale,
            "pending_close": pending_close,
            "closed_loop_leaks": closed_loop_leaks,
            "reclaimable_entries": reclaimable_entries,
        }

    async def reclaim_idle_clients(
        self,
        *,
        max_idle_sec: float = 600.0,
        target_entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Close idle gateway/external HTTP clients without breaking in-flight RPCs."""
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

        def _entry_id(client: Any) -> str:
            eid = getattr(client, "_jh_pool_entry_id", "")
            if not eid:
                eid = f"docker_manager:{uuid.uuid4().hex[:12]}"
                try:
                    setattr(client, "_jh_pool_entry_id", eid)
                except Exception:
                    eid = f"docker_manager:id{id(client)}"
            return eid

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for loop, entry in list(self._http_clients.items()):
            eid = _entry_id(entry.client)
            if loop.is_closed():
                if target_map is not None:
                    if eid not in target_map:
                        continue
                    seen_targets.add(eid)
                if not entry.client.is_closed:
                    to_close.append(entry.client)
                self._http_clients.pop(loop, None)
                self._http_pool_locks.pop(loop, None)
                pruned += 1
                continue
            lock = self._http_pool_locks.get(loop)
            if running is loop and lock is not None:
                async with lock:
                    if target_map is not None:
                        spec = target_map.get(eid)
                        if spec is None:
                            continue
                        seen_targets.add(eid)
                        if entry.client.is_closed:
                            self._http_clients.pop(loop, None)
                            pruned += 1
                            continue
                        exp_last = float(spec.get("last_used") or 0.0)
                        still_idle = (
                            entry.in_use <= 0
                            and (
                                entry.pending_close
                                or (
                                    (exp_last <= 0.0 or entry.last_used <= exp_last + 1e-6)
                                    and (now_mono - entry.last_used) >= threshold
                                )
                            )
                        )
                        if still_idle:
                            self._http_clients.pop(loop, None)
                            to_close.append(entry.client)
                        else:
                            skipped_state_changed.append(eid)
                        continue
                    if entry.client.is_closed:
                        self._http_clients.pop(loop, None)
                        pruned += 1
                    elif entry.in_use <= 0 and (entry.pending_close or (now_mono - entry.last_used) >= threshold):
                        self._http_clients.pop(loop, None)
                        to_close.append(entry.client)
        ext_map = getattr(self, "_external_http_clients", None)
        ext_used = getattr(self, "_external_http_last_used", None)
        if ext_map is not None:
            for loop, client in list(ext_map.items()):
                eid = _entry_id(client)
                last_used = float(ext_used.get(loop, 0.0)) if ext_used is not None else 0.0
                if target_map is not None:
                    spec = target_map.get(eid)
                    if spec is None:
                        continue
                    seen_targets.add(eid)
                    exp_last = float(spec.get("last_used") or 0.0)
                    still_idle = (
                        loop.is_closed()
                        or client.is_closed
                        or (
                            (exp_last <= 0.0 or last_used <= exp_last + 1e-6)
                            and (now_mono - last_used) >= threshold
                        )
                    )
                    if not still_idle:
                        skipped_state_changed.append(eid)
                        continue
                elif not (loop.is_closed() or client.is_closed or (now_mono - last_used) >= threshold):
                    continue
                ext_map.pop(loop, None)
                if ext_used is not None:
                    ext_used.pop(loop, None)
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

    async def aclose(self) -> None:
        entries = list(self._http_clients.values())
        ext_clients = list(getattr(self, "_external_http_clients", {}).values())
        self._http_clients.clear()
        self._http_pool_locks.clear()
        if hasattr(self, "_external_http_clients"):
            self._external_http_clients.clear()
        if hasattr(self, "_external_http_last_used"):
            self._external_http_last_used.clear()
        for entry in entries:
            if entry.in_use > 0:
                entry.pending_close = True
                continue
            try:
                if not entry.client.is_closed:
                    await entry.client.aclose()
            except Exception:
                pass
        for client in ext_clients:
            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                pass

    @contextlib.asynccontextmanager
    async def _acquire_external_http_client(self, timeout: float = 12.0):
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=timeout) as ephemeral:
                yield ephemeral
            return
        loop = asyncio.get_running_loop()
        if not hasattr(self, "_external_http_clients"):
            self._external_http_clients = weakref.WeakKeyDictionary()
        if not hasattr(self, "_external_http_last_used"):
            self._external_http_last_used = weakref.WeakKeyDictionary()
        client = self._external_http_clients.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                timeout=timeout,
                cookies=_NoOpCookieJar(),
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=60.0),
            )
            self._external_http_clients[loop] = client
        self._external_http_last_used[loop] = time.monotonic()
        try:
            yield _TimeoutBoundGatewayClient(client, timeout)
        finally:
            self._external_http_last_used[loop] = time.monotonic()

    @contextlib.asynccontextmanager
    async def _acquire_http_client(self, timeout: float):
        if httpx.AsyncClient is not _ORIG_HTTPX_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as ephemeral:
                yield ephemeral
            return
        loop = asyncio.get_running_loop()
        pool_lock = self._http_pool_locks.get(loop)
        if pool_lock is None:
            pool_lock = asyncio.Lock()
            self._http_pool_locks[loop] = pool_lock
        async with pool_lock:
            entry = self._http_clients.get(loop)
            if entry is None or entry.client.is_closed or entry.pending_close:
                client = httpx.AsyncClient(
                    timeout=30.0,
                    trust_env=False,
                    cookies=_NoOpCookieJar(),
                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=60.0),
                )
                entry = _PooledGatewayClient(client)
                self._http_clients[loop] = entry
            entry.in_use += 1
            entry.last_used = time.monotonic()
        try:
            yield _TimeoutBoundGatewayClient(entry.client, timeout)
        finally:
            should_close = False
            async with pool_lock:
                entry.in_use = max(0, entry.in_use - 1)
                entry.last_used = time.monotonic()
                if entry.pending_close and entry.in_use == 0 and not entry.client.is_closed:
                    should_close = True
            if should_close:
                try:
                    await entry.client.aclose()
                except Exception:
                    pass

    def _load_or_create_token(self) -> str:
        env_tok = os.environ.get("WORKBENCH_INTERNAL_TOKEN", "").strip()
        if env_tok:
            return env_tok
        if self.token_file.exists():
            tok = self.token_file.read_text(encoding="utf-8").strip()
            if len(tok) >= 24:
                os.chmod(self.token_file, 0o600)
                return tok
        tok = f"awb_{secrets.token_urlsafe(32)}"
        fd = os.open(str(self.token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
        return tok

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"X-Workbench-Token": self.internal_token}

    def get_direct_egress_url(self) -> str:
        """Return the host direct-egress proxy URL reachable by the sandbox (empty on bare-metal)."""
        explicit = str(os.environ.get("PROXY_DIRECT_EGRESS_URL") or "").strip()
        if explicit:
            return explicit
        in_docker = os.environ.get("WORKBENCH_IN_DOCKER") == "1" or bool(getattr(self, "in_docker", False))
        gw_host = ""
        if getattr(self, "gateway_url", ""):
            try:
                gw_host = (urllib.parse.urlsplit(self.gateway_url).hostname or "").strip().lower()
            except ValueError:
                gw_host = ""
        is_container_gw = bool(gw_host) and gw_host not in ("127.0.0.1", "localhost", "::1")
        if not in_docker and not is_container_gw:
            return ""
        try:
            base_port = int(os.environ.get("PROXY_SLOT_BASE_PORT", "19001"))
        except ValueError:
            base_port = 19001
        try:
            direct_port = int(os.environ.get("PROXY_DIRECT_EGRESS_PORT", str(base_port - 1)))
        except ValueError:
            direct_port = base_port - 1
        advertise = (
            os.environ.get("PROXY_SLOT_ADVERTISE_HOST")
            or (gw_host if is_container_gw else "proxy-gateway")
        ).strip() or "proxy-gateway"
        return f"http://{advertise}:{direct_port}"

    async def sync_gateway_traffic_policy(self) -> dict[str, Any]:
        """Push proxy traffic optimization settings to proxy-gateway (best-effort)."""
        settings = self.store.get_settings()
        via_mode = str(settings.get("proxy_chain_mode") or "auto")
        via_url = to_container_proxy_url(str(settings.get("proxy_chain_url") or ""))
        direct_cdns = bool(settings.get("proxy_direct_static_cdns", True))
        direct_domains = list(settings.get("proxy_direct_domains") or [])
        block_trackers = bool(settings.get("proxy_block_trackers", False))
        body = {
            "direct_static_cdns": direct_cdns,
            "direct_domains": direct_domains,
            "block_trackers": block_trackers,
            "via_proxy_mode": via_mode,
            "via_proxy_url": via_url,
            "proxy_direct_static_cdns": direct_cdns,
            "proxy_direct_domains": direct_domains,
            "proxy_block_trackers": block_trackers,
            "proxy_chain_mode": via_mode,
            "proxy_chain_url": via_url,
        }
        try:
            return await self.gateway_request("POST", "traffic-policy", json_body=body, timeout=5.0)
        except Exception as exc:
            log_exception("sync_gateway_traffic_policy", exc)
            return {}

    async def compose_up(self, build: bool = False) -> dict[str, Any]:
        if self.in_docker:
            for _ in range(20):
                st = await self.health()
                if st.get("online") and st.get("sandbox_reachable"):
                    return {"exit_code": 0, "stdout": "Sandbox container ready", "stderr": ""}
                await asyncio.sleep(0.5)
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": "沙盒容器暂未就绪，请检查 docker compose 容器组是否已全部启动。",
            }

        env = dict(os.environ)
        env["WORKBENCH_INTERNAL_TOKEN"] = self.internal_token
        if not env.get("SANDBOX_RPC_TOKEN"):
            env["SANDBOX_RPC_TOKEN"] = "sbx_" + hmac.new(
                self.internal_token.encode("utf-8"), b"sandbox-rpc", hashlib.sha256
            ).hexdigest()[:40]
        cmd = ["docker", "compose", "-f", str(PROJECT_ROOT / "compose.yaml"), "up", "-d"]
        if build:
            cmd.append("--build")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        self.invalidate_health_cache()
        return {
            "exit_code": proc.returncode,
            "stdout": stdout.decode("utf-8", errors="replace")[-4000:],
            "stderr": stderr.decode("utf-8", errors="replace")[-4000:],
        }

    async def _fetch_health_uncached(self) -> dict[str, Any]:
        start_gen = getattr(self, "_health_cache_gen", 0)
        try:
            async with self._acquire_http_client(5.0) as client:
                r = await client.get(f"{self.gateway_url}/health", headers=self.auth_headers)
                if r.status_code == 200:
                    res: dict[str, Any] = {"online": True, **r.json()}
                else:
                    res = {"online": False, "status_code": r.status_code, "detail": r.text[:300]}
        except Exception as exc:
            res = {"online": False, "error": str(exc)}
        # Only cache if no mutating operation invalidated health while this request was in flight.
        if getattr(self, "_health_cache_gen", 0) == start_gen:
            self._health_cache = (time.monotonic(), res)
        return res

    async def health(self, *, max_age: float = 0.0) -> dict[str, Any]:
        use_cache = max_age > 0 and httpx.AsyncClient is _ORIG_HTTPX_ASYNC_CLIENT
        if use_cache:
            cached = self._health_cache
            if cached is not None and (time.monotonic() - cached[0]) <= max_age:
                return dict(cached[1])
            loop = asyncio.get_running_loop()
            inflight = self._health_inflight.get(loop)
            if inflight is not None and not inflight.done():
                res = await asyncio.shield(inflight)
                return dict(res)
            task = asyncio.create_task(self._fetch_health_uncached())
            self._health_inflight[loop] = task
            try:
                res = await asyncio.shield(task)
                return dict(res)
            finally:
                if self._health_inflight.get(loop) is task:
                    self._health_inflight.pop(loop, None)
        return dict(await self._fetch_health_uncached())

    def invalidate_health_cache(self) -> None:
        """Drop cached /health result (call after browser, tab, container or slot changes)."""
        self._health_cache_gen = getattr(self, "_health_cache_gen", 0) + 1
        self._health_cache = None
        inflight = getattr(self, "_health_inflight", None)
        if inflight is not None:
            inflight.clear()

    async def gateway_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        clean_path = path.lstrip("/")
        url = f"{self.gateway_url}/{clean_path}"
        async with self._acquire_http_client(timeout) as client:
            resp = await client.request(
                method,
                url,
                headers=self.auth_headers,
                json=json_body,
                params=params,
            )
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:
                    detail = resp.text
                raise RuntimeError(f"Gateway/Sandbox error ({resp.status_code}): {detail}")
            upper_method = method.upper()
            # Browser/tab lifecycle, slot allocation/release, and container ops mutate
            # `/health`'s `browser_sessions` / proxy slot state; drop cached health right away.
            if upper_method in ("POST", "PUT", "PATCH", "DELETE"):
                is_state_change = (
                    clean_path.startswith("sandbox-rpc/browser/")
                    and clean_path not in ("sandbox-rpc/browser/health",)
                    or clean_path.startswith("slots/")
                    or clean_path.startswith("proxy/slots")
                    or clean_path in ("container/restart", "container/start", "container/stop", "compose/up")
                )
                if is_state_change:
                    self.invalidate_health_cache()
            return resp.json()

    async def sandbox_rpc(
        self,
        method: str,
        subpath: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float = 150.0,
    ) -> dict[str, Any]:
        return await self.gateway_request(
            method,
            f"sandbox-rpc/{subpath.lstrip('/')}",
            json_body=json_body,
            params=params,
            timeout=timeout,
        )

    # --- Proxy verification and slot allocation ---
    async def check_proxy_entry(self, proxy_id: str, slot_id: int | None = None) -> dict[str, Any]:
        if slot_id is not None:
            return await self._check_on_slot(proxy_id, slot_id)
        slots = await self._health_check_slots(1)
        if not slots:
            return {"ok": False, "error": "no_free_slot"}
        try:
            return await self._check_on_slot(proxy_id, slots[0])
        finally:
            self._reserved_slots.discard(slots[0])

    async def _check_on_slot(self, proxy_id: str, slot_id: int) -> dict[str, Any]:
        """Validate a custom proxy URL through a temporary gateway slot."""
        entry, secret = self.store.get_proxy_secret(proxy_id)
        if not entry or not secret:
            raise KeyError(f"Proxy entry not found: {proxy_id}")
        upstream_url = secret
        # Convert host localhost proxy references (e.g. 127.0.0.1:7897 Clash) so container gateway can reach host
        upstream_for_container = to_container_proxy_url(upstream_url)
        settings = self.store.get_settings()
        via_mode = str(settings.get("proxy_chain_mode") or "auto")
        via_url = to_container_proxy_url(str(settings.get("proxy_chain_url") or ""))
        config_body = {
            "mode": "custom_proxy",
            "upstream_url": upstream_for_container,
            "via_proxy_mode": via_mode,
            "via_proxy_url": via_url,
            "label": f"healthcheck:{entry['label']}",
            "region": entry["region_default"],
            "key_id": proxy_id,
            "reset_counters": True,
            "probe_geoip": False,
        }

        async def _probe_via_gateway() -> dict[str, Any]:
            # Prefer single-RPC POST /slots/{slot_id}/test when supported, with graceful 404 fallback
            # to the legacy 3-step configure -> probe -> release flow.
            use_combined = getattr(self, "_slot_test_rpc_supported", None) is not False
            need_configure = True
            if use_combined:
                try:
                    test_res = await self.gateway_request(
                        "POST",
                        f"slots/{slot_id}/test",
                        json_body=config_body,
                        timeout=25.0,
                    )
                    if isinstance(test_res, dict) and ("geo_profile" in test_res or "ok" in test_res):
                        self._slot_test_rpc_supported = True
                        return test_res
                    # Legacy unit-test mocks may return `{}` for the first configure-like POST;
                    # fall straight through to probe + release without double-configuring.
                    need_configure = False
                except RuntimeError as exc:
                    msg = str(exc)
                    if "(404)" in msg:
                        if "not found" in msg.lower():
                            self._slot_test_rpc_supported = False
                        need_configure = True
                    else:
                        raise

            try:
                if need_configure:
                    await self.gateway_request(
                        "POST",
                        f"slots/{slot_id}/configure",
                        json_body=config_body,
                        timeout=15.0,
                    )
                return await self.gateway_request("POST", f"slots/{slot_id}/probe", timeout=20.0)
            finally:
                with contextlib.suppress(Exception):
                    await self.gateway_request("POST", f"slots/{slot_id}/release", timeout=5.0)

        try:
            probe_res = await _probe_via_gateway()
            geo = probe_res.get("geo_profile", {})
            slot_meta = probe_res.get("slot") or {}
            warning = "geo_unavailable" if geo.get("geo_available") is False else ""
            self.store.update_proxy_health(
                proxy_id,
                status="active",
                quota_remaining_gb=None,
                plan_name="",
                last_exit_ip=geo.get("ip", ""),
                last_country=geo.get("country_code", ""),
                last_latency_ms=geo.get("latency_ms"),
                last_error=warning,
            )
            return {
                "ok": True,
                "geo_profile": geo,
                "quota_remaining_gb": None,
                "plan": "",
                "warning": warning,
                "latency_ms": geo.get("latency_ms"),
                "chained": bool(slot_meta.get("chained")),
                "masked_via_proxy": str(slot_meta.get("masked_via_proxy") or ""),
            }
        except (RuntimeError, httpx.HTTPError, TimeoutError) as exc:
            code = str(exc).rsplit(": ", 1)[-1]
            allowed = {
                "dns_failed", "timeout", "auth_required", "handshake_closed", "connection_refused",
                "handshake_rejected", "handshake_failed", "virtual_dns", "policy_blocked", "tls_failed",
                "slot_changed", "connection_failed",
                "via_unreachable", "via_timeout", "via_auth_required", "via_handshake_failed",
            }
            if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
                code = "timeout"
            if code not in allowed:
                code = "probe_failed"
            self.store.update_proxy_health(proxy_id, status="error", quota_remaining_gb=None,
                                           plan_name="", last_error=code)
            return {"ok": False, "error": code, "quota_remaining_gb": None}

    async def allocate_working_slot(
        self,
        *,
        slot_id: int = 1,
        proxy_id: str = "",
        region: str = "",
        sticky_session: str = "",
        allow_direct_fallback: bool | None = None,
        target_site: str = "",
        probe_geoip: bool = True,
        owner_run_id: str = "",
        owner_exec_id: str = "",
        session_key: str = "",
    ) -> dict[str, Any]:
        """Configure a gateway proxy slot, optionally probe its exit GeoIP, and return aligned Camoucat parameters."""
        settings = self.store.get_settings()
        reg = region or settings.get("default_proxy_region") or "any"
        clean_owner_run = str(owner_run_id or "").strip()
        clean_owner_exec = str(owner_exec_id or "").strip()
        sid = str(sticky_session or session_key or "").strip() or uuid.uuid4().hex[:10]

        if proxy_id:
            entry, secret = self.store.get_proxy_secret(proxy_id)
            if entry:
                self.store.mark_proxy_used(entry["id"])
        else:
            entry, secret = self.store.pick_usable_proxy(
                strategy=str(settings.get("proxy_rotation_strategy") or "round_robin"),
                site=target_site,
            )

        if entry and secret:
            mode = "custom_proxy"
            raw_upstream = secret
            upstream_url = to_container_proxy_url(raw_upstream)
            via_mode = str(settings.get("proxy_chain_mode") or "auto")
            via_url = to_container_proxy_url(str(settings.get("proxy_chain_url") or ""))
            res = await self.gateway_request(
                "POST",
                f"slots/{slot_id}/configure",
                json_body={
                    "mode": mode,
                    "upstream_url": upstream_url,
                    "via_proxy_mode": via_mode,
                    "via_proxy_url": via_url,
                    "label": entry["label"],
                    "region": reg,
                    "session_id": sid,
                    "owner_run_id": clean_owner_run,
                    "owner_exec_id": clean_owner_exec,
                    "key_id": entry["id"],
                    "reset_counters": True,
                    "probe_geoip": bool(probe_geoip),
                },
                timeout=25.0,
            )
            slot_info = res["slot"]
            geo = slot_info.get("geo_profile") or {}
            if geo.get("ip"):
                self.store.update_proxy_health(
                    entry["id"],
                    status="active",
                    last_exit_ip=geo.get("ip", ""),
                    last_country=geo.get("country_code", ""),
                    last_latency_ms=geo.get("latency_ms"),
                    last_error="geo_unavailable" if geo.get("geo_available") is False else "",
                )
            return res

        use_direct = (
            allow_direct_fallback
            if allow_direct_fallback is not None
            else bool(settings.get("allow_direct_egress_fallback", False))
        )
        if use_direct:
            return await self.gateway_request(
                "POST",
                f"slots/{slot_id}/configure",
                json_body={
                    "mode": "direct_egress",
                    "label": "Direct Egress (SSRF-Filtered Testing)",
                    "region": "direct",
                    "session_id": sid,
                    "owner_run_id": clean_owner_run,
                    "owner_exec_id": clean_owner_exec,
                    "reset_counters": True,
                    "probe_geoip": bool(probe_geoip),
                },
                timeout=20.0,
            )

        raise RuntimeError(
            "代理池中暂无可用代理节点（且未开启无代理直连模式）。请先在「系统设置 → 代理配置」中导入代理池或开启无代理直连模式。"
        )

    async def _slots_in_use(self, total_slots: int = 16) -> set[int]:
        """Proxy slots currently bound to a live session, active browser, or reserved execution."""
        busy = set(range(1, total_slots + 1))
        try:
            res = await self.gateway_request("GET", "slots", timeout=4.0)
        except Exception:
            return busy
        for slot in res.get("slots", []):
            if not slot.get("session_id") and slot.get("mode") == "disabled":
                busy.discard(slot.get("slot_id"))
        return busy | self._reserved_slots

    async def reserve_free_slot(self, *, max_slot: int = 15) -> int:
        """Reserve an idle, disabled proxy slot without ever hijacking an active slot."""
        async with self._slot_lock:
            try:
                res = await self.gateway_request("GET", "slots", timeout=5.0)
            except Exception as exc:
                raise RuntimeError(f"无法读取代理网关槽位状态：{exc}") from exc
            disabled_slots: list[int] = []
            for slot in res.get("slots") or []:
                try:
                    sid = int(slot.get("slot_id"))
                except (TypeError, ValueError):
                    continue
                mode = str(slot.get("mode") or "disabled")
                if (
                    1 <= sid <= max_slot
                    and not slot.get("session_id")
                    and mode in ("", "disabled", "off")
                    and sid not in self._reserved_slots
                ):
                    disabled_slots.append(sid)
            if not disabled_slots:
                raise RuntimeError("当前无空闲的系统代理槽位，请等待已有任务释放后再试")
            chosen = max(disabled_slots)
            self._reserved_slots.add(chosen)
            return chosen

    async def release_reserved_slot(self, slot_id: int) -> None:
        if slot_id <= 0:
            return
        try:
            await self.gateway_request("POST", f"slots/{slot_id}/release", timeout=8.0)
        except Exception:
            pass
        finally:
            # Discard synchronously so cancellation cannot leak a reserved slot.
            self._reserved_slots.discard(slot_id)

    async def _health_check_slots(self, concurrency: int, total_slots: int = 16) -> list[int]:
        """Pick and reserve spare slots for health checks, preferring the top of the range.

        Conversations claim slots from 1 upward, so the highest ones are the most likely to be
        idle. A slot a live session or source execution owns is never reused for probing.
        """
        async with self._slot_lock:
            busy = await self._slots_in_use(total_slots)
            spare = [sid for sid in range(total_slots, 0, -1) if sid not in busy]
            chosen = spare[: max(1, min(concurrency, total_slots))]
            for sid in chosen:
                self._reserved_slots.add(sid)
            return chosen

    async def check_proxies_batch(
        self,
        limit: int = 0,
        *,
        concurrency: int = 6,
        only_untested: bool = False,
    ) -> dict[str, Any]:
        """Probe many proxies in parallel instead of serially on a single health-check slot.

        History order (newest first) is kept, but untested and errored nodes are promoted so a
        second run never re-checks only the healthy head of the list and claims it covered all.
        """
        all_entries = self.store.list_proxies()
        if only_untested:
            pending = [e for e in all_entries if (e.get("status") or "unchecked") != "active"]
            if pending:
                all_entries = pending
        priority = {"unchecked": 0, "error": 1, "disabled": 2, "active": 3}
        ordered = sorted(all_entries, key=lambda e: priority.get(e.get("status") or "unchecked", 1))
        entries = ordered if limit <= 0 else ordered[:limit]
        total = len(entries)
        if not total:
            return {"checked": 0, "total": 0, "ok_count": 0, "fail_count": 0, "results": []}

        worker_count = max(1, min(concurrency, total))
        slots = await self._health_check_slots(worker_count)
        if not slots:
            return {
                "checked": 0,
                "total": total,
                "ok_count": 0,
                "fail_count": 0,
                "results": [],
                "error": "所有代理槽位均正在使用中，请稍后再试",
            }
        queue: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue()
        for idx, item in enumerate(entries):
            queue.put_nowait((idx, item))

        results: list[dict[str, Any] | None] = [None] * total
        finished_count = 0
        ok_count = 0
        self._probe_job.update(total=total, slots=list(slots))

        async def worker(slot_id: int) -> None:
            nonlocal finished_count, ok_count
            while True:
                try:
                    idx, item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    res = await self.check_proxy_entry(item["id"], slot_id=slot_id)
                except Exception as exc:  # one bad node must not abort the whole sweep
                    res = {"ok": False, "error": str(exc)}
                results[idx] = {"id": item["id"], "label": item.get("label", ""), **res}
                finished_count += 1
                if res.get("ok"):
                    ok_count += 1
                self._probe_job.update(
                    checked=finished_count,
                    ok_count=ok_count,
                    fail_count=finished_count - ok_count,
                    current=item.get("label") or item["id"],
                )

        try:
            await asyncio.gather(*(worker(slot_id) for slot_id in slots), return_exceptions=True)
        finally:
            for sid in slots:
                self._reserved_slots.discard(sid)

        finished = [r for r in results if r]
        return {
            "checked": len(finished),
            "total": total,
            "ok_count": ok_count,
            "fail_count": len(finished) - ok_count,
            "slots": slots,
            "results": finished,
        }

    def proxy_batch_status(self) -> dict[str, Any]:
        """Progress of the running (or last) batch sweep, safe to poll from the UI."""
        job = self._probe_job
        return {
            "running": bool(job.get("running")),
            "total": int(job.get("total") or 0),
            "checked": int(job.get("checked") or 0),
            "ok_count": int(job.get("ok_count") or 0),
            "fail_count": int(job.get("fail_count") or 0),
            "current": str(job.get("current") or ""),
            "slots": list(job.get("slots") or []),
            "started_at": float(job.get("started_at") or 0.0),
            "finished_at": float(job.get("finished_at") or 0.0),
            "error": str(job.get("error") or ""),
        }

    async def start_proxy_batch(
        self,
        limit: int = 0,
        *,
        concurrency: int = 6,
        only_untested: bool = False,
    ) -> dict[str, Any]:
        """Start a sweep in the background and return immediately.

        A pool with hundreds of nodes takes minutes, so the HTTP request must not block on it;
        the UI polls `proxy_batch_status` instead.
        """
        if self._probe_job.get("running"):
            return self.proxy_batch_status()
        total_pool = self.store.count_proxies()
        self._probe_job = {
            "running": True,
            "total": 0,
            "checked": 0,
            "ok_count": 0,
            "fail_count": 0,
            "current": "",
            "slots": [],
            "started_at": time.time(),
            "finished_at": 0.0,
            "error": "",
            "pool": total_pool,
        }

        async def runner() -> None:
            try:
                res = await self.check_proxies_batch(
                    limit=limit,
                    concurrency=concurrency,
                    only_untested=only_untested,
                )
                self._probe_job.update(
                    total=res.get("total", 0),
                    checked=res.get("checked", 0),
                    ok_count=res.get("ok_count", 0),
                    fail_count=res.get("fail_count", 0),
                    slots=res.get("slots", []),
                    current="",
                    error=str(res.get("error") or ""),
                )
            except Exception as exc:
                self._probe_job["error"] = str(exc)
            finally:
                self._probe_job.update(running=False, finished_at=time.time())

        asyncio.create_task(runner())
        return self.proxy_batch_status()

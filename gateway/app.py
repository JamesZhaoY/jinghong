"""Gateway FastAPI service: manages proxy slots and bridges Host Supervisor to air-gapped Sandbox."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import os
import signal
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
import websockets
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from .proxy_pool_server import LocalProxyPoolServer, SlotBusyError, SlotStateChangedError, validate_proxy_url
from .network_health import NetworkFailure, error_code, network_health, resolve_chain_via_url

INTERNAL_TOKEN = os.environ.get("WORKBENCH_INTERNAL_TOKEN", "autowb-local-dev-token")
SANDBOX_RPC_TOKEN = os.environ.get("SANDBOX_RPC_TOKEN") or INTERNAL_TOKEN
SANDBOX_RPC_URL = os.environ.get("SANDBOX_RPC_URL", "http://sandbox:9500").rstrip("/")
SANDBOX_NOVNC_HTTP = os.environ.get("SANDBOX_NOVNC_HTTP", "http://sandbox:6080").rstrip("/")
SANDBOX_NOVNC_WS = os.environ.get("SANDBOX_NOVNC_WS", "ws://sandbox:6080").rstrip("/")
WORKBENCH_INTERNAL_URL = os.environ.get("WORKBENCH_INTERNAL_URL", "http://workbench:10000").rstrip("/")

_EXEC_BRIDGE_ALLOWED_ACTIONS = frozenset(
    {
        "proxy/info",
        "proxy/rotate",
        "mail/lease",
        "mail/report-usage",
        "mail/wait-verification",
        "identity/generate",
        "vault/save",
        "vault/get",
        "output/emit",
    }
)

_base_port = int(os.environ.get("PROXY_SLOT_BASE_PORT", "19001"))
proxy_pool = LocalProxyPoolServer(
    bind_host=os.environ.get("PROXY_SLOT_HOST", "0.0.0.0"),
    advertise_host=os.environ.get("PROXY_SLOT_ADVERTISE_HOST", "proxy-gateway"),
    base_port=_base_port,
    slot_count=int(os.environ.get("PROXY_SLOT_COUNT", "16")),
    direct_port=int(os.environ.get("PROXY_DIRECT_EGRESS_PORT", str(_base_port - 1))),
)


_SANDBOX_PEER_CACHE: tuple[float, frozenset[str]] = (0.0, frozenset())
_PEER_DNS_TTL = 30.0


def _sandbox_peer_ips(*, force_refresh: bool = False) -> frozenset[str]:
    global _SANDBOX_PEER_CACHE
    now = time.monotonic()
    cached_at, cached_ips = _SANDBOX_PEER_CACHE
    if not force_refresh and cached_at > 0 and (now - cached_at) < _PEER_DNS_TTL:
        return cached_ips
    host = (urlsplit(SANDBOX_RPC_URL).hostname or "").strip().lower()
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        _SANDBOX_PEER_CACHE = (now, frozenset())
        return frozenset()
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(host, None):
            addr = info[4][0]
            if addr:
                ips.add(addr)
                if "." in addr:
                    ips.add(f"::ffff:{addr}")
    except Exception:
        pass
    frozen = frozenset(ips)
    if frozen:
        _SANDBOX_PEER_CACHE = (now, frozen)
    else:
        _SANDBOX_PEER_CACHE = (0.0, frozenset())
    return frozen


async def _sandbox_peer_ips_async(*, force_refresh: bool = False) -> frozenset[str]:
    cached_at, cached_ips = _SANDBOX_PEER_CACHE
    if not force_refresh and cached_at > 0 and (time.monotonic() - cached_at) < _PEER_DNS_TTL:
        return cached_ips
    return await asyncio.to_thread(_sandbox_peer_ips, force_refresh=force_refresh)


async def verify_internal_token(request: Request, x_workbench_token: str = Header(default="")) -> None:
    peer = (request.client.host if request.client else "").strip()
    if peer and peer in await _sandbox_peer_ips_async():
        raise HTTPException(status_code=403, detail="Sandbox cannot access gateway admin endpoints")
    if not x_workbench_token or not hmac.compare_digest(x_workbench_token, INTERNAL_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized gateway request")


def _set_ws_tcp_nodelay(ws_conn: Any) -> None:
    try:
        transport = getattr(ws_conn, "transport", None)
        sock = transport.get_extra_info("socket") if transport is not None else getattr(ws_conn, "socket", None)
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass


_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_novnc_http_client: httpx.AsyncClient | None = None
_rpc_http_client: httpx.AsyncClient | None = None
_bridge_http_client: httpx.AsyncClient | None = None


def _pool_ready(client: Any) -> bool:
    return (
        httpx.AsyncClient is _ORIG_HTTPX_ASYNC_CLIENT
        and client is not None
        and not bool(getattr(client, "is_closed", False))
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _novnc_http_client, _rpc_http_client, _bridge_http_client
    pool_limits = httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=60.0)
    _novnc_http_client = httpx.AsyncClient(timeout=15.0, trust_env=False, limits=pool_limits)
    _rpc_http_client = httpx.AsyncClient(timeout=180.0, trust_env=False, limits=pool_limits)
    _bridge_http_client = httpx.AsyncClient(timeout=210.0, trust_env=False, limits=pool_limits)
    try:
        await proxy_pool.start()
        yield
    finally:
        try:
            await proxy_pool.stop()
        except Exception:
            pass
        for c in (_novnc_http_client, _rpc_http_client, _bridge_http_client):
            if c is not None:
                await c.aclose()
        _novnc_http_client = None
        _rpc_http_client = None
        _bridge_http_client = None


app = FastAPI(title="jinghong Proxy Gateway", lifespan=lifespan)


class SlotConfigRequest(BaseModel):
    mode: Literal["disabled", "custom_proxy", "direct_egress"]
    upstream_url: str = ""
    via_proxy_mode: Literal["auto", "always", "off"] = "auto"
    via_proxy_url: str = ""
    label: str = ""
    region: str = "any"
    session_id: str = ""
    owner_run_id: str = ""
    owner_exec_id: str = ""
    key_id: str = ""
    quota_limit_bytes: int = 0
    reset_counters: bool = False
    probe_geoip: bool = False


class SlotReleaseRequest(BaseModel):
    expected_generation: int | None = None
    expected_session_id: str | None = None
    expected_owner_run_id: str | None = None
    expected_owner_exec_id: str | None = None
    expected_activity_seq: int | None = None
    require_idle: bool = False


class SlotTestRequest(BaseModel):
    mode: Literal["custom_proxy", "direct_egress"] = "custom_proxy"
    upstream_url: str = ""
    proxy_url: str = ""
    via_proxy_mode: Literal["auto", "always", "off"] = "auto"
    via_proxy_url: str = ""
    label: str = ""
    region: str = "any"
    session_id: str = ""
    key_id: str = ""
    quota_limit_bytes: int = 0
    reset_counters: bool = True
    probe_geoip: bool = True
    timeout: float | None = None


class TrafficPolicyRequest(BaseModel):
    direct_static_cdns: bool | None = None
    direct_domains: list[str] | None = None
    block_trackers: bool | None = None
    via_proxy_mode: Literal["auto", "always", "off"] | None = None
    via_proxy_url: str | None = None


_GATEWAY_RUNTIME_CACHE: tuple[tuple[str, str], dict[str, Any]] | None = None


def _gateway_runtime_info() -> dict[str, Any]:
    global _GATEWAY_RUNTIME_CACHE
    env_key = (
        os.environ.get("JINGHONG_CODE_ROOT", ""),
        os.environ.get("JINGHONG_RELOAD_FLAG", ""),
    )
    cached = _GATEWAY_RUNTIME_CACHE
    if cached is not None and cached[0] == env_key:
        return dict(cached[1])
    code_root = Path(env_key[0] or Path(__file__).resolve().parent.parent)
    ver_file = code_root / "VERSION"
    version = ver_file.read_text(encoding="utf-8").strip().lstrip("v") if ver_file.is_file() else ""
    release_id = ""
    meta_file = code_root / ".update-meta.json"
    if meta_file.is_file():
        try:
            meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(meta_obj, dict):
                release_id = str(meta_obj.get("release_id") or "").strip()
        except Exception:
            pass
    info = {
        "version": version,
        "release_id": release_id,
        "code_root": str(code_root),
        "reload_supported": bool(env_key[1].strip()),
    }
    _GATEWAY_RUNTIME_CACHE = (env_key, info)
    return dict(info)


@app.get("/health", dependencies=[Depends(verify_internal_token)])
async def health() -> dict[str, Any]:
    sandbox_ok = False
    sandbox_detail: Any = None
    try:
        if _pool_ready(_rpc_http_client):
            assert _rpc_http_client is not None
            r = await _rpc_http_client.get(
                f"{SANDBOX_RPC_URL}/health",
                headers={"X-Workbench-Token": SANDBOX_RPC_TOKEN},
                timeout=4.0,
            )
        else:
            async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                r = await client.get(
                    f"{SANDBOX_RPC_URL}/health",
                    headers={"X-Workbench-Token": SANDBOX_RPC_TOKEN},
                )
        sandbox_ok = r.status_code == 200
        sandbox_detail = r.json() if sandbox_ok else {"status_code": r.status_code}
    except Exception as exc:
        sandbox_detail = {"error": str(exc)}

    rt = _gateway_runtime_info()
    return {
        "gateway": "ok",
        "version": rt["version"],
        "release_id": rt["release_id"],
        "code_root": rt["code_root"],
        "reload_supported": rt["reload_supported"],
        "slot_count": proxy_pool.slot_count,
        "active_slots": sum(1 for s in proxy_pool.slots.values() if s.mode != "disabled"),
        "direct_egress_url": proxy_pool.direct_egress_public_dict()["proxy_url"],
        "http_clients": {
            "novnc_open": bool(_novnc_http_client is not None and not _novnc_http_client.is_closed),
            "rpc_open": bool(_rpc_http_client is not None and not _rpc_http_client.is_closed),
            "bridge_open": bool(_bridge_http_client is not None and not _bridge_http_client.is_closed),
        },
        "sandbox_reachable": sandbox_ok,
        "sandbox": sandbox_detail,
    }


@app.post("/internal/reload", dependencies=[Depends(verify_internal_token)])
async def internal_reload() -> dict[str, Any]:
    flag_raw = os.environ.get("JINGHONG_RELOAD_FLAG", "").strip()
    if not flag_raw:
        raise HTTPException(
            status_code=409,
            detail="Gateway reload supervisor not enabled; rebuild Docker base image once.",
        )
    Path(flag_raw).write_text(f"gateway:{time.time()}\n", encoding="utf-8")
    loop = asyncio.get_running_loop()
    loop.call_later(0.35, lambda: os.kill(os.getpid(), signal.SIGTERM))
    rt = _gateway_runtime_info()
    return {
        "ok": True,
        "service": "proxy-gateway",
        "reloading": True,
        "previous_version": rt["version"],
        "previous_code_root": rt["code_root"],
    }


@app.get("/network/health", dependencies=[Depends(verify_internal_token)])
async def diagnose_network(via_proxy_url: str = "") -> dict[str, Any]:
    return await network_health(use_cache=False, probe_url=via_proxy_url)


@app.get("/slots", dependencies=[Depends(verify_internal_token)])
async def list_slots() -> dict[str, Any]:
    return {
        "slots": [s.to_public_dict() for s in proxy_pool.slots.values()],
        "direct_egress": proxy_pool.direct_egress_public_dict(),
    }


@app.post("/traffic-policy", dependencies=[Depends(verify_internal_token)])
async def update_traffic_policy(req: TrafficPolicyRequest) -> dict[str, Any]:
    try:
        direct_egress = proxy_pool.configure_traffic_policy(
            direct_static_cdns=req.direct_static_cdns,
            direct_domains=req.direct_domains,
            block_trackers=req.block_trackers,
            via_proxy_mode=req.via_proxy_mode,
            via_proxy_url=req.via_proxy_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "direct_egress": direct_egress}


@app.post("/slots/{slot_id}/configure", dependencies=[Depends(verify_internal_token)])
async def configure_slot(slot_id: int, req: SlotConfigRequest) -> dict[str, Any]:
    try:
        if req.mode == "custom_proxy":
            validate_proxy_url(req.upstream_url, field_name="upstream_url", required=True)
            if req.via_proxy_url.strip():
                validate_proxy_url(req.via_proxy_url, field_name="via_proxy_url", required=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    effective_via = ""
    if req.mode == "custom_proxy":
        effective_via = await resolve_chain_via_url(
            mode=req.via_proxy_mode,
            custom_url=req.via_proxy_url,
            upstream_url=req.upstream_url,
        )
    try:
        slot = proxy_pool.configure_slot(
            slot_id,
            mode=req.mode,
            upstream_url=req.upstream_url,
            via_proxy_url=effective_via,
            label=req.label,
            region=req.region,
            session_id=req.session_id,
            owner_run_id=req.owner_run_id,
            owner_exec_id=req.owner_exec_id,
            key_id=req.key_id,
            quota_limit_bytes=req.quota_limit_bytes,
            reset_counters=req.reset_counters,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    geo_error = ""
    if req.probe_geoip and req.mode != "disabled":
        try:
            await proxy_pool.probe_slot_geoip(slot_id)
        except Exception as exc:
            geo_error = error_code(exc)

    return {"slot": slot.to_public_dict(), "geo_error": geo_error}


@app.post("/slots/{slot_id}/test", dependencies=[Depends(verify_internal_token)])
async def test_slot(slot_id: int, req: SlotTestRequest) -> dict[str, Any]:
    upstream = (req.upstream_url or req.proxy_url or "").strip()
    try:
        if req.mode == "custom_proxy":
            validate_proxy_url(upstream, field_name="upstream_url", required=True)
            if req.via_proxy_url.strip():
                validate_proxy_url(req.via_proxy_url, field_name="via_proxy_url", required=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    effective_via = ""
    if req.mode == "custom_proxy":
        effective_via = await resolve_chain_via_url(
            mode=req.via_proxy_mode,
            custom_url=req.via_proxy_url,
            upstream_url=upstream,
        )
    try:
        return await proxy_pool.test_slot(
            slot_id,
            mode=req.mode,
            upstream_url=upstream,
            via_proxy_url=effective_via,
            label=req.label,
            region=req.region,
            session_id=req.session_id,
            key_id=req.key_id,
            quota_limit_bytes=req.quota_limit_bytes,
            timeout=req.timeout,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SlotBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except NetworkFailure as exc:
        raise HTTPException(status_code=502, detail=error_code(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="probe_failed") from exc


@app.post("/slots/{slot_id}/probe", dependencies=[Depends(verify_internal_token)])
async def probe_slot(slot_id: int) -> dict[str, Any]:
    try:
        geo = await proxy_pool.probe_slot_geoip(slot_id)
        return {"slot": proxy_pool.slots[slot_id].to_public_dict(), "geo_profile": geo, "ok": True}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NetworkFailure as exc:
        raise HTTPException(status_code=502, detail=error_code(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="probe_failed") from exc


@app.post("/slots/{slot_id}/release", dependencies=[Depends(verify_internal_token)])
async def release_slot(slot_id: int, req: SlotReleaseRequest | None = None) -> dict[str, Any]:
    try:
        slot, closed_connections = proxy_pool.release_slot_with_stats(
            slot_id,
            expected_generation=req.expected_generation if req else None,
            expected_session_id=req.expected_session_id if req else None,
            expected_owner_run_id=req.expected_owner_run_id if req else None,
            expected_owner_exec_id=req.expected_owner_exec_id if req else None,
            expected_activity_seq=req.expected_activity_seq if req else None,
            require_idle=bool(req.require_idle) if req else False,
        )
        return {"slot": slot.to_public_dict(), "closed_connections": closed_connections}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SlotStateChangedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.api_route(
    "/sandbox-rpc/{subpath:path}",
    methods=["GET", "POST", "PUT", "DELETE"],
    dependencies=[Depends(verify_internal_token)],
)
async def forward_sandbox_rpc(subpath: str, request: Request) -> Response:
    url = f"{SANDBOX_RPC_URL}/{subpath}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    body = await request.body()
    headers = {
        "Content-Type": request.headers.get("Content-Type", "application/json"),
        "X-Workbench-Token": SANDBOX_RPC_TOKEN,
    }
    try:
        if _pool_ready(_rpc_http_client):
            assert _rpc_http_client is not None
            resp = await _rpc_http_client.request(request.method, url, content=body, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=180.0, trust_env=False) as client:
                resp = await client.request(request.method, url, content=body, headers=headers)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Sandbox RPC unreachable: {exc}") from exc


@app.get(
    "/sandbox-rpc-stream/{subpath:path}",
    dependencies=[Depends(verify_internal_token)],
)
async def forward_sandbox_rpc_stream(subpath: str, request: Request) -> StreamingResponse:
    """Zero-buffering streaming passthrough (NDJSON) from Sandbox to Host Supervisor."""
    url = f"{SANDBOX_RPC_URL}/{subpath.lstrip('/')}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    headers = {"X-Workbench-Token": SANDBOX_RPC_TOKEN}
    stream_timeout = httpx.Timeout(connect=10.0, read=None, write=15.0, pool=10.0)
    pooled = _pool_ready(_rpc_http_client)
    if pooled:
        assert _rpc_http_client is not None
        client = _rpc_http_client
    else:
        client = httpx.AsyncClient(timeout=stream_timeout, trust_env=False)
    upstream_cm = None
    closed = False

    async def _close_upstream() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            if upstream_cm is not None:
                await upstream_cm.__aexit__(None, None, None)
        finally:
            if not pooled:
                await client.aclose()

    try:
        upstream_cm = client.stream("GET", url, headers=headers, timeout=stream_timeout)
        upstream_resp = await upstream_cm.__aenter__()
    except BaseException as exc:
        await _close_upstream()
        if isinstance(exc, Exception):
            raise HTTPException(status_code=502, detail=f"Sandbox stream unreachable: {exc}") from exc
        raise

    if upstream_resp.status_code >= 400:
        try:
            body = await upstream_resp.aread()
        finally:
            await _close_upstream()
        raise HTTPException(
            status_code=upstream_resp.status_code,
            detail=body.decode("utf-8", errors="replace")[:500],
        )

    async def _iter_chunks():
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            await _close_upstream()

    return StreamingResponse(
        _iter_chunks(),
        media_type=upstream_resp.headers.get("content-type", "application/x-ndjson"),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        background=BackgroundTask(_close_upstream),
    )


@app.post("/internal/exec-bridge/{action:path}")
async def forward_exec_bridge(
    action: str,
    request: Request,
    x_exec_token: str = Header(default=""),
) -> Response:
    """Least-privilege bridge for Source Code Management scripts inside air-gapped Sandbox.

    Sandbox scripts authenticate ONLY with a short-lived per-execution ``X-Exec-Token``
    and can reach ONLY the whitelisted runtime actions; ``WORKBENCH_INTERNAL_TOKEN`` is
    attached here by the gateway and never exposed to Sandbox.
    """
    clean_action = (action or "").strip().strip("/")
    if clean_action not in _EXEC_BRIDGE_ALLOWED_ACTIONS:
        raise HTTPException(status_code=403, detail=f"Action not permitted via exec-bridge: {clean_action}")
    token = (x_exec_token or "").strip()
    if not token or len(token) > 256:
        raise HTTPException(status_code=401, detail="Missing or invalid X-Exec-Token")
    body = await request.body()
    if len(body) > 64 * 1024:
        raise HTTPException(status_code=413, detail="Exec-bridge payload too large")
    url = f"{WORKBENCH_INTERNAL_URL}/internal/exec-bridge/{clean_action}"
    headers = {
        "Content-Type": request.headers.get("Content-Type", "application/json"),
        "X-Workbench-Token": INTERNAL_TOKEN,
        "X-Exec-Token": token,
    }
    try:
        if _pool_ready(_bridge_http_client):
            assert _bridge_http_client is not None
            resp = await _bridge_http_client.post(url, content=body, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=210.0, trust_env=False) as client:
                resp = await client.post(url, content=body, headers=headers)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Workbench exec-bridge unreachable: {exc}") from exc


@app.get("/novnc/{subpath:path}", dependencies=[Depends(verify_internal_token)])
async def forward_novnc_http(subpath: str, request: Request) -> Response:
    target_path = subpath or "vnc.html"
    url = f"{SANDBOX_NOVNC_HTTP}/{target_path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    if _pool_ready(_novnc_http_client) and _novnc_http_client is not None and not _novnc_http_client.is_closed:
        resp = await _novnc_http_client.get(url)
    else:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.get(url)
    headers: dict[str, str] = {}
    if resp.status_code == 200 and not target_path.lower().endswith(".html"):
        headers["Cache-Control"] = "private, max-age=3600"
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type"),
        headers=headers,
    )


@app.websocket("/novnc-ws")
async def forward_novnc_ws(ws: WebSocket) -> None:
    peer = (ws.client.host if ws.client else "").strip()
    if peer and peer in await _sandbox_peer_ips_async():
        await ws.close(code=1008)
        return
    token = ws.query_params.get("token", "") or ws.headers.get("x-workbench-token", "")
    if not token or not hmac.compare_digest(token, INTERNAL_TOKEN):
        await ws.close(code=1008)
        return

    subprotocols = ws.headers.get("sec-websocket-protocol", "")
    offered = [p.strip() for p in subprotocols.split(",") if p.strip()]
    chosen = "binary" if "binary" in offered else (offered[0] if offered else None)
    await ws.accept(subprotocol=chosen)

    session_id = ws.query_params.get("session_id", "").strip()
    qs = f"?session_id={quote(session_id, safe='')}" if session_id else ""
    upstream_url = f"{SANDBOX_NOVNC_WS}/websockify{qs}"
    # VNC Tight/JPEG frames are already compressed; disabling permessage-deflate avoids double zlib overhead.
    ws_kwargs: dict[str, Any] = {"max_size": None, "compression": None, "max_queue": 64}
    connect_params = inspect.signature(websockets.connect).parameters
    if "proxy" in connect_params:
        ws_kwargs["proxy"] = None
    if "additional_headers" in connect_params:
        ws_kwargs["additional_headers"] = {"X-Workbench-Token": SANDBOX_RPC_TOKEN}
    elif "extra_headers" in connect_params:
        ws_kwargs["extra_headers"] = {"X-Workbench-Token": SANDBOX_RPC_TOKEN}
    if chosen:
        ws_kwargs["subprotocols"] = [chosen]

    try:
        async with websockets.connect(upstream_url, **ws_kwargs) as upstream:
            _set_ws_tcp_nodelay(upstream)
            async def client_to_upstream() -> None:
                try:
                    while True:
                        msg = await ws.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("bytes") is not None:
                            await upstream.send(msg["bytes"])
                        elif msg.get("text") is not None:
                            await upstream.send(msg["text"])
                except WebSocketDisconnect:
                    pass

            async def upstream_to_client() -> None:
                try:
                    async for data in upstream:
                        if isinstance(data, bytes):
                            await ws.send_bytes(data)
                        else:
                            await ws.send_text(data)
                except Exception:
                    pass

            done, pending = await asyncio.wait(
                [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                _ = task.exception() if not task.cancelled() else None
    except Exception:
        try:
            await ws.close()
        except Exception:
            pass

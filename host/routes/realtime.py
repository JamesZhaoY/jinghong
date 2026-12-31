"""Live WebSocket event bus and embedded noVNC HTTP/WS proxy routes."""

from __future__ import annotations

import asyncio
import inspect
import json
import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from ..auth import auth_disabled, is_allowed_ws_origin
from ..log_utils import log_exception


# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


def build_realtime_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    hub = ctx.hub
    docker_mgr = ctx.docker_mgr
    auth = ctx.auth

    def _ws_origin_ok(ws: WebSocket) -> bool:
        peer = (ws.client.host if ws.client else "") or "unknown"
        return is_allowed_ws_origin(
            ws.headers.get("origin", ""),
            ws.headers.get("host", ""),
            ws.headers.get("x-forwarded-host", ""),
            ws.headers.get("x-forwarded-proto", ""),
            scheme=ws.url.scheme,
            peer=peer,
        )

    def _ws_session_ok(ws: WebSocket) -> bool:
        if auth_disabled():
            return True
        sid = auth.sid_from_cookie(ws.headers.get("cookie", ""))
        return bool(sid and auth.validate_session(sid))

    # --- Live Event Bus WebSocket ---
    @router.websocket("/ws/events")
    async def ws_events(ws: WebSocket) -> None:
        if not _ws_origin_ok(ws):
            await ws.close(code=4403)
            return
        if not _ws_session_ok(ws):
            await ws.close(code=4401)
            return
        await ws.accept()
        hub.register(ws)
        since_raw = ws.query_params.get("since_seq", "").strip()
        if since_raw.isdigit():
            hub.replay_to_client(ws, int(since_raw))

        async def _heartbeat() -> None:
            while ws in hub.clients:
                await asyncio.sleep(25.0)
                if ws not in hub.clients:
                    break
                hub.send_direct(ws, "pong", {"ts": time.time()})

        hb_task = asyncio.create_task(_heartbeat())
        try:
            while True:
                raw_msg = await ws.receive_text()
                if raw_msg:
                    try:
                        parsed = json.loads(raw_msg)
                    except Exception:
                        parsed = None
                    if isinstance(parsed, dict) and parsed.get("type") == "ping":
                        hub.send_direct(ws, "pong", {"ts": time.time()})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            log_exception("ws_events: receive loop", exc)
        finally:
            hb_task.cancel()
            hub.unregister(ws)

    # --- Embedded noVNC HTTP + WebSocket Reverse Proxy on Single Port (:10000) ---
    pending_copies: dict[str, set[asyncio.Task[Any]]] = {}

    @router.websocket("/novnc/websockify")
    @router.websocket("/websockify")
    async def proxy_novnc_websocket(ws: WebSocket) -> None:
        if not _ws_origin_ok(ws):
            await ws.close(code=4403)
            return
        if not _ws_session_ok(ws):
            await ws.close(code=4401)
            return
        subprotocols = ws.headers.get("sec-websocket-protocol", "")
        offered = [p.strip() for p in subprotocols.split(",") if p.strip()]
        chosen = "binary" if "binary" in offered else (offered[0] if offered else None)
        await ws.accept(subprotocol=chosen)

        gw_ws_url = docker_mgr.gateway_url.replace("http://", "ws://").replace("https://", "wss://")
        session_id = ws.query_params.get("session_id", "").strip()
        sid_qs = f"&session_id={quote(session_id, safe='')}" if session_id else ""
        target_ws = f"{gw_ws_url}/novnc-ws?token={docker_mgr.internal_token}{sid_qs}"
        # VNC Tight/JPEG frames are already compressed; disabling permessage-deflate avoids redundant zlib CPU cost.
        ws_kwargs: dict[str, Any] = {"max_size": None, "compression": None, "max_queue": 64}
        if "proxy" in inspect.signature(websockets.connect).parameters:
            ws_kwargs["proxy"] = None
        if chosen:
            ws_kwargs["subprotocols"] = [chosen]

        try:
            async with websockets.connect(target_ws, **ws_kwargs) as upstream:
                try:
                    transport = getattr(upstream, "transport", None)
                    sock = (
                        transport.get_extra_info("socket")
                        if transport is not None
                        else getattr(upstream, "socket", None)
                    )
                    if sock is not None:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                async def c2u() -> None:
                    try:
                        while True:
                            msg = await ws.receive()
                            if msg.get("type") == "websocket.disconnect":
                                break
                            # A click or key on the faster VNC connection can clear
                            # the selection before the Ctrl+C RPC reaches this desktop.
                            if pending := pending_copies.get(session_id):
                                await asyncio.wait(pending)
                            if msg.get("bytes") is not None:
                                await upstream.send(msg["bytes"])
                            elif msg.get("text") is not None:
                                await upstream.send(msg["text"])
                    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                        pass
                    except Exception as exc:
                        log_exception("proxy_novnc_websocket: client->upstream relay", exc)

                async def u2c() -> None:
                    try:
                        async for data in upstream:
                            if isinstance(data, bytes):
                                await ws.send_bytes(data)
                            else:
                                await ws.send_text(data)
                    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                        pass
                    except Exception as exc:
                        log_exception("proxy_novnc_websocket: upstream->client relay", exc)

                done, pending = await asyncio.wait(
                    [asyncio.create_task(c2u()), asyncio.create_task(u2c())],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                for task in done:
                    _ = task.exception() if not task.cancelled() else None
        except Exception as exc:
            log_exception("proxy_novnc_websocket: upstream connect/relay", exc)
            try:
                await ws.close()
            except Exception as close_exc:
                log_exception("proxy_novnc_websocket: ws.close", close_exc)

    @router.post("/api/desktop/clipboard")
    async def desktop_clipboard(request: Request) -> Response:
        if request.headers.get("x-desktop-tool") != "clipboard":
            raise HTTPException(403)
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("session_id"), str):
                raise HTTPException(400)
            session_id = body["session_id"].strip()
            session_id.encode()  # JSON escapes may contain unpaired surrogates.
            text = body.get("text")
            copy_selection = body.get("copy_selection", False)
            if not isinstance(copy_selection, bool):
                raise HTTPException(400)
            if text is not None:
                if not isinstance(text, str) or not text or "\0" in text or copy_selection:
                    raise HTTPException(400)
                if len(text.encode()) > 1024 * 1024:
                    raise HTTPException(413)
        except ValueError:
            raise HTTPException(400) from None
        # Leave time for the RPC response before the host's 5 s timeout.
        payload = {
            "session_id": session_id,
            "text": text,
            "copy_selection": copy_selection,
            "expires_at": time.time() + 4.5,
        }
        rpc = asyncio.create_task(
            docker_mgr.sandbox_rpc("POST", "browser/clipboard", json_body=payload, timeout=5)
        )
        if copy_selection:
            pending_copies.setdefault(session_id, set()).add(rpc)
        try:
            result = await rpc
        except httpx.TimeoutException:
            raise HTTPException(504, "Clipboard timeout") from None
        except (RuntimeError, httpx.HTTPError):
            raise HTTPException(502, "Clipboard unavailable") from None
        finally:
            if copy_selection:
                tasks_set = pending_copies.get(session_id)
                if tasks_set is not None:
                    tasks_set.discard(rpc)
                    if not tasks_set:
                        pending_copies.pop(session_id, None)
        error = result.get("error")
        status = {"desktop_unavailable": 409, "too_large": 413, "timeout": 504}.get(error, 502 if error else 200)
        return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})

    _host_dir = Path(__file__).resolve().parent.parent

    @router.get("/novnc/desktop-clipboard.mjs")
    async def desktop_clipboard_module() -> Response:
        return FileResponse(
            _host_dir / "desktop-clipboard.mjs",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/novnc/desktop-tools.js")
    async def desktop_tools() -> Response:
        return FileResponse(
            _host_dir / "desktop-tools.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/novnc/viewer.html")
    async def serve_clean_novnc_viewer() -> Response:
        html_doc = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Camoucat Live Stage</title>
  <style>
    html, body {
      margin: 0; padding: 0; width: 100%; height: 100%;
      background: #0f0f12; overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    #screen {
      width: 100%; height: 100%;
      display: flex; align-items: center; justify-content: center;
      overflow: hidden; background: #0f0f12;
    }
    #screen:not(.native-mode) > div {
      overflow: hidden !important;
      touch-action: none;
    }
    #screen.native-mode {
      display: block;
      overflow: auto;
    }
    #screen.native-mode > div {
      overflow: auto !important;
      align-items: flex-start !important;
      justify-content: flex-start !important;
    }
    #screen.native-mode canvas {
      margin: 0 !important;
    }
    #screen canvas {
      outline: none;
      image-rendering: auto;
      will-change: transform;
      transform: translateZ(0);
    }
    #banner {
      position: fixed; top: 12px; left: 50%; transform: translateX(-50%);
      background: rgba(21, 21, 25, 0.94); border: 1px solid #2a2a35; color: #c4c4d0;
      padding: 6px 14px; border-radius: 99px; font-size: 12px;
      display: flex; align-items: center; gap: 10px;
      z-index: 20; backdrop-filter: blur(8px);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      transition: opacity 0.22s ease;
    }
    #banner.hidden { opacity: 0; pointer-events: none; }
    #retryBtn {
      background: #f4f4f6; color: #09090b; border: none; border-radius: 6px;
      padding: 3px 10px; font-size: 11.5px; font-weight: 500; cursor: pointer; display: none;
    }
    #retryBtn:hover { background: #dcdce2; }
  </style>
  <script type="module">
    import RFB from './core/rfb.js';
    import { mountTools } from './desktop-tools.js?v=2';
    const QUALITY_PRESETS = Object.assign(Object.create(null), {
      smooth: { qualityLevel: 5, compressionLevel: 0 },
      balanced: { qualityLevel: 6, compressionLevel: 0 },
      hd: { qualityLevel: 8, compressionLevel: 1 },
    });
    function resolveQuality(mode) {
      return (typeof mode === 'string' && Object.prototype.hasOwnProperty.call(QUALITY_PRESETS, mode))
        ? mode
        : 'balanced';
    }
    const initParams = new URLSearchParams(location.search);
    const embedded = initParams.get('embedded') === '1';
    let viewOnly = initParams.get('view_only') === '1';
    let rfb = null;
    let scaleMode = initParams.get('scale') === 'native' ? 'native' : 'fit';
    let qualityMode = resolveQuality(initParams.get('quality'));
    const tools = mountTools(() => rfb, {
      embedded,
      onClipboardChange: (open) => notifyParent({ type: 'clipboard_state', open: Boolean(open) }),
    });
    tools.setViewOnly(viewOnly);
    let autoRetryTimer = null;
    let retryAttempt = 0;
    let connState = 'disconnected';
    let lastDisconnectClean = false;
    const MAX_AUTO_RETRIES = 8;
    const RETRY_DELAYS_MS = [500, 1000, 1500, 2200, 3500, 5000];
    const screenEl = document.getElementById('screen');
    screenEl.classList.toggle('native-mode', scaleMode === 'native');
    const banner = document.getElementById('banner');
    const msgEl = document.getElementById('msg');
    const retryBtn = document.getElementById('retryBtn');
    let resizeRaf = 0;
    if (typeof ResizeObserver !== 'undefined') {
      new ResizeObserver(() => {
        if (!rfb || scaleMode !== 'fit') return;
        cancelAnimationFrame(resizeRaf);
        resizeRaf = requestAnimationFrame(() => {
          try { window.dispatchEvent(new Event('resize')); } catch (_) {}
        });
      }).observe(screenEl);
    }

    function applyScaleMode(mode) {
      scaleMode = mode === 'native' ? 'native' : 'fit';
      screenEl.classList.toggle('native-mode', scaleMode === 'native');
      if (rfb) {
        rfb.scaleViewport = scaleMode === 'fit';
        rfb.clipViewport = false;
        if (scaleMode === 'fit') {
          try { window.dispatchEvent(new Event('resize')); } catch (_) {}
        }
      }
    }

    function applyQuality(mode) {
      qualityMode = resolveQuality(mode);
      if (rfb) {
        const preset = QUALITY_PRESETS[qualityMode];
        try {
          rfb.qualityLevel = preset.qualityLevel;
          rfb.compressionLevel = preset.compressionLevel;
        } catch (_) {}
      }
    }

    function applyViewOnly(next) {
      viewOnly = Boolean(next);
      tools.setViewOnly(viewOnly);
      if (rfb) {
        try {
          rfb.viewOnly = viewOnly;
          rfb.focusOnClick = !viewOnly;
          if (viewOnly) rfb.blur?.();
        } catch (_) {}
      }
    }

    function notifyParent(payload) {
      try {
        if (window.parent && window.parent !== window && location.origin && location.origin !== 'null') {
          window.parent.postMessage({ source: 'autowb_novnc', ...payload }, location.origin);
        }
      } catch (_) {}
    }

    function connect(resetBackoff = false) {
      clearTimeout(autoRetryTimer);
      autoRetryTimer = null;
      if (resetBackoff) retryAttempt = 0;
      if (rfb) {
        try { rfb.disconnect(); } catch (_) {}
        rfb = null;
      }
      connState = 'connecting';
      tools.setConnected(false);
      tools.setViewOnly(viewOnly);
      lastDisconnectClean = false;
      banner.classList.remove('hidden');
      retryBtn.style.display = 'none';
      msgEl.textContent = '正在连接实时画面...';
      notifyParent({ type: 'novnc_state', state: 'connecting', scaleMode, qualityMode });
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const sid = new URLSearchParams(location.search).get('session_id') || '';
      const wsQs = sid ? `?session_id=${encodeURIComponent(sid)}` : '';
      const wsUrl = `${proto}://${location.host}/novnc/websockify${wsQs}`;
      const preset = QUALITY_PRESETS[resolveQuality(qualityMode)];
      const curRfb = new RFB(screenEl, wsUrl, { wsProtocols: ['binary'] });
      rfb = curRfb;
      try {
        curRfb.qualityLevel = preset.qualityLevel;
        curRfb.compressionLevel = preset.compressionLevel;
      } catch (_) {}
      curRfb.scaleViewport = scaleMode === 'fit';
      curRfb.clipViewport = false;
      curRfb.background = '#0f0f12';
      curRfb.viewOnly = viewOnly;
      curRfb.focusOnClick = !viewOnly;

      curRfb.addEventListener('connect', () => {
        if (rfb !== curRfb) return;
        retryAttempt = 0;
        connState = 'connected';
        curRfb.viewOnly = viewOnly;
        curRfb.focusOnClick = !viewOnly;
        tools.setViewOnly(viewOnly);
        tools.setConnected(true);
        banner.classList.add('hidden');
        notifyParent({ type: 'novnc_state', state: 'connected', scaleMode, qualityMode, viewOnly });
      });

      curRfb.addEventListener('disconnect', (e) => {
        if (rfb !== curRfb) return;
        connState = 'disconnected';
        tools.setConnected(false);
        lastDisconnectClean = Boolean(e.detail && e.detail.clean);
        banner.classList.remove('hidden');
        notifyParent({ type: 'novnc_state', state: 'disconnected', clean: lastDisconnectClean });
        if (lastDisconnectClean) {
          msgEl.textContent = '实时画面连接已关闭';
          retryBtn.style.display = 'inline-block';
        } else if (retryAttempt >= MAX_AUTO_RETRIES) {
          msgEl.textContent = '连接已断开，请确认浏览器仍在运行后点击重连';
          retryBtn.style.display = 'inline-block';
        } else {
          retryBtn.style.display = 'inline-block';
          if (!document.hidden) {
            const delay = RETRY_DELAYS_MS[Math.min(retryAttempt, RETRY_DELAYS_MS.length - 1)];
            retryAttempt += 1;
            msgEl.textContent = `连接中断，正在尝试自动重连（${retryAttempt}/${MAX_AUTO_RETRIES}）...`;
            autoRetryTimer = setTimeout(() => connect(false), delay);
          } else {
            msgEl.textContent = '连接中断，切回页面后将自动重连';
          }
        }
      });
    }

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && connState === 'disconnected' && !lastDisconnectClean) {
        connect(true);
      }
    });

    window.addEventListener('message', (ev) => {
      if (!location.origin || location.origin === 'null' || ev.origin !== location.origin || ev.source !== window.parent) return;
      const d = ev.data || {};
      if (d.type === 'setScaleMode') {
        applyScaleMode(d.mode);
        notifyParent({ type: 'novnc_scale', scaleMode });
      } else if (d.type === 'setQuality') {
        applyQuality(d.quality);
        notifyParent({ type: 'novnc_quality', qualityMode });
      } else if (d.type === 'setViewOnly') {
        applyViewOnly(Boolean(d.viewOnly));
        notifyParent({ type: 'novnc_view_only', viewOnly });
      } else if (d.type === 'toggleClipboard') {
        tools.toggleClipboard();
      } else if (d.type === 'reconnect') {
        connect(true);
      } else if (d.type === 'focus') {
        if (!viewOnly && rfb) rfb.focus();
      }
    });

    retryBtn.addEventListener('click', () => connect(true));
    connect(true);
  </script>
</head>
<body>
  <div id="banner"><span id="msg">正在连接实时画面...</span><button id="retryBtn">立即重连</button></div>
  <div id="screen"></div>
</body>
</html>"""
        return Response(
            content=html_doc,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/novnc/{subpath:path}")
    async def proxy_novnc_assets(subpath: str, request: Request) -> Response:
        target_path = subpath or "vnc.html"
        url = f"{docker_mgr.gateway_url}/novnc/{target_path}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        try:
            novnc_client = ctx.get_novnc_http_client()
            if novnc_client is not None and not novnc_client.is_closed:
                resp = await novnc_client.get(url, headers=docker_mgr.auth_headers)
            else:
                async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                    resp = await client.get(url, headers=docker_mgr.auth_headers)
            headers: dict[str, str] = {}
            if resp.status_code == 200 and not target_path.lower().endswith(".html"):
                headers["Cache-Control"] = "private, max-age=3600"
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"),
                headers=headers,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sandbox noVNC not running yet: {exc}") from exc

    return router

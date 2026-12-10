"""Auto-workbench Host Supervisor & Web Console Server (listens on 127.0.0.1:10000)."""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent_orchestrator import AgentOrchestrator
from .docker_manager import DockerSandboxManager
from .llm_gateway import UnifiedLLMGateway
from .maildesk_bridge import MaildeskScopedGateway
from .mount_broker import HostAccessDeniedError, HostMountBroker
from .state_db import PROJECT_ROOT, HostStateStore

WEB_DIR = PROJECT_ROOT / "web"


# --- Module-Level Request Models (required for FastAPI + postponed annotations) ---
class ProviderPayload(BaseModel):
    id: str = ""
    name: str
    protocol: str  # openai_chat | openai_responses | anthropic_messages | gemini_native
    base_url: str
    model: str
    api_key: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""
    max_tokens: int = 4096
    is_default: bool = False


class ProviderFetchModelsPayload(BaseModel):
    id: str = ""
    protocol: str = "openai_chat"
    base_url: str
    api_key: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""


class ProxyImportPayload(BaseModel):
    raw_text: str
    region_default: str = "any"


class ProxyAllocatePayload(BaseModel):
    slot_id: int = 1
    proxy_id: str = ""
    region: str = "any"
    sticky_session: str = ""
    allow_direct_fallback: bool | None = None


class MountRequestPayload(BaseModel):
    host_path: str
    mode: str = "ro"
    reason: str = "手动从 Web 控制台授权"
    ttl_seconds: int = 3600
    auto_approve: bool = True


class MailLeasePayload(BaseModel):
    target_scope: str = "manual"
    strategy: str = "cursor"
    specific_email: str = ""


class MailQueryPayload(BaseModel):
    email: str
    subject_keyword: str = ""
    sender_keyword: str = ""
    include_sanitized_body: bool = True


class ICloudAliasPayload(BaseModel):
    account_id: str


class AgentStartPayload(BaseModel):
    prompt: str
    provider_id: str = ""
    run_id: str = ""
    max_steps: int = 20


class AgentResumePayload(BaseModel):
    note: str = ""


class BrowserStartPayload(BaseModel):
    use_slot_id: int = 1
    use_proxy: bool = True
    capture_id: str = ""
    block_heavy_media: bool = False


class BrowserGotoPayload(BaseModel):
    url: str


class ReaCallPayload(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ReaBuildEnvPayload(BaseModel):
    har_path: str
    output_dir: str


class SandboxWritePayload(BaseModel):
    path: str
    content: str


class SandboxExecPayload(BaseModel):
    code: str = ""
    script_path: str = ""
    proxy_url: str = ""



class EventHub:
    """Broadcasts live agent, mount-approval, and system events to connected Web Console tabs."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        if not self.clients or self._loop is None:
            return
        msg = json.dumps({"event": event_type, "data": data}, ensure_ascii=False)
        for ws in list(self.clients):
            self._loop.create_task(self._safe_send(ws, msg))

    async def _safe_send(self, ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception:
            self.clients.discard(ws)


def create_workbench_app(data_dir: Path | None = None) -> FastAPI:
    store = HostStateStore(data_dir=data_dir)
    hub = EventHub()
    docker_mgr = DockerSandboxManager(store=store)
    mail_gw = MaildeskScopedGateway(store=store)
    mount_broker = HostMountBroker(store=store, event_callback=hub.emit)
    llm_gw = UnifiedLLMGateway()
    orchestrator = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        mount_broker=mount_broker,
        llm_gw=llm_gw,
        event_broadcaster=hub.emit,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.bind_loop(asyncio.get_running_loop())

        async def _expiry_cleaner() -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    mount_broker.cleanup_expired()
                except Exception:
                    pass

        cleaner_task = asyncio.create_task(_expiry_cleaner())
        yield
        cleaner_task.cancel()

    app = FastAPI(title="Auto-workbench Web Console (V1)", lifespan=lifespan)
    app.state.store = store
    app.state.docker_mgr = docker_mgr
    app.state.mail_gw = mail_gw
    app.state.mount_broker = mount_broker
    app.state.llm_gw = llm_gw
    app.state.orchestrator = orchestrator

    # --- System & Docker Lifecycle ---
    @app.get("/api/system/status")
    async def system_status() -> dict[str, Any]:
        docker_st = await docker_mgr.health()
        pending_mounts = [g for g in mount_broker.list_grants() if g["status"] == "pending"]
        return {
            "workbench": "Auto-workbench V1",
            "docker": docker_st,
            "maildesk_base_url": mail_gw.base_url,
            "maildesk_cached_accounts": mail_gw.count_cached_accounts(),
            "providers_count": len(store.list_providers()),
            "proxies_count": len(store.list_proxies()),
            "pending_mounts": pending_mounts,
            "settings": store.get_settings(),
        }

    @app.put("/api/system/settings")
    async def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
        return {"settings": store.update_settings(patch)}

    @app.post("/api/system/docker/up")
    async def docker_up(build: bool = False) -> dict[str, Any]:
        return await docker_mgr.compose_up(build=build)

    @app.post("/api/system/docker/down")
    async def docker_down() -> dict[str, Any]:
        return await docker_mgr.compose_down()

    @app.get("/api/system/audit-logs")
    async def get_audit_logs(limit: int = 80) -> dict[str, Any]:
        return {"logs": store.list_audit_logs(limit=limit)}

    # --- Custom AI Providers ---
    @app.get("/api/providers")
    async def list_providers() -> dict[str, Any]:
        return {"providers": store.list_providers()}

    @app.post("/api/providers")
    async def save_provider(payload: ProviderPayload) -> dict[str, Any]:
        item = store.upsert_provider(
            provider_id=payload.id,
            name=payload.name,
            protocol=payload.protocol,
            base_url=payload.base_url,
            model=payload.model,
            api_key=payload.api_key,
            extra_headers=payload.extra_headers,
            proxy_url=payload.proxy_url,
            max_tokens=payload.max_tokens,
            is_default=payload.is_default,
        )
        return {"provider": item}

    @app.post("/api/providers/fetch-models")
    async def fetch_provider_models(payload: ProviderFetchModelsPayload) -> dict[str, Any]:
        resolved_key = payload.api_key.strip()
        if not resolved_key and payload.id:
            saved = store.get_provider(payload.id, include_secret=True)
            if saved:
                resolved_key = str(saved.get("api_key") or "")
        try:
            models = await llm_gw.fetch_models(
                {
                    "protocol": payload.protocol,
                    "base_url": payload.base_url,
                    "api_key": resolved_key,
                    "extra_headers": payload.extra_headers,
                    "proxy_url": payload.proxy_url,
                }
            )
            return {"count": len(models), "models": models}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/providers/{provider_id}/default")
    async def make_default_provider(provider_id: str) -> dict[str, Any]:
        store.set_default_provider(provider_id)
        return {"ok": True}

    @app.post("/api/providers/{provider_id}/test")
    async def test_provider(provider_id: str) -> dict[str, Any]:
        prov = store.get_provider(provider_id, include_secret=True)
        if not prov:
            raise HTTPException(status_code=404, detail="Provider not found")
        try:
            return await llm_gw.test_provider(prov)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.delete("/api/providers/{provider_id}")
    async def remove_provider(provider_id: str) -> dict[str, Any]:
        return {"deleted": store.delete_provider(provider_id)}

    # --- GhostProxies & Dynamic Proxy Pool ---
    @app.get("/api/proxies")
    async def list_proxies() -> dict[str, Any]:
        slots: list[dict[str, Any]] = []
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            slots = s_res.get("slots", [])
        except Exception:
            slots = []
        return {"proxies": store.list_proxies(), "slots": slots}

    @app.post("/api/proxies/import")
    async def import_proxies(payload: ProxyImportPayload) -> dict[str, Any]:
        return store.add_proxy_entries_bulk(payload.raw_text, region_default=payload.region_default)

    @app.post("/api/proxies/{proxy_id}/check")
    async def check_proxy(proxy_id: str) -> dict[str, Any]:
        try:
            return await docker_mgr.check_proxy_entry(proxy_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/proxies/allocate")
    async def allocate_proxy_slot(payload: ProxyAllocatePayload) -> dict[str, Any]:
        try:
            return await docker_mgr.allocate_working_slot(
                slot_id=payload.slot_id,
                proxy_id=payload.proxy_id,
                region=payload.region,
                sticky_session=payload.sticky_session,
                allow_direct_fallback=payload.allow_direct_fallback,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/proxies/{proxy_id}")
    async def remove_proxy(proxy_id: str) -> dict[str, Any]:
        return {"deleted": store.delete_proxy(proxy_id)}

    # --- Maildesk (127.0.0.1:7777) Scoped Bridge ---
    @app.post("/api/maildesk/sync")
    async def maildesk_sync() -> dict[str, Any]:
        return await mail_gw.sync_accounts()

    @app.get("/api/maildesk/accounts")
    async def maildesk_accounts(search: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return mail_gw.list_cached_accounts(search=search, limit=limit, offset=offset)

    @app.get("/api/maildesk/leases")
    async def maildesk_leases() -> dict[str, Any]:
        return {"leases": mail_gw.list_leases()}

    @app.post("/api/maildesk/lease")
    async def maildesk_lease(payload: MailLeasePayload) -> dict[str, Any]:
        try:
            return await mail_gw.lease_address(
                target_scope=payload.target_scope,
                strategy=payload.strategy,
                specific_email=payload.specific_email,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/maildesk/messages")
    async def maildesk_messages(payload: MailQueryPayload) -> dict[str, Any]:
        try:
            msgs = await mail_gw.fetch_messages(
                payload.email,
                subject_keyword=payload.subject_keyword,
                sender_keyword=payload.sender_keyword,
                include_sanitized_body=payload.include_sanitized_body,
            )
            return {"email": payload.email, "messages": msgs}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/maildesk/icloud/alias")
    async def maildesk_icloud_alias(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_icloud_alias(payload.account_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Host External Directory Mount Broker ---
    @app.get("/api/mounts")
    async def list_mounts() -> dict[str, Any]:
        return {"grants": mount_broker.list_grants()}

    @app.post("/api/mounts/request")
    async def create_mount_request(payload: MountRequestPayload) -> dict[str, Any]:
        try:
            grant = mount_broker.request_access(
                host_path=payload.host_path,
                mode=payload.mode,
                reason=payload.reason,
                requested_by="user_ui",
                ttl_seconds=payload.ttl_seconds,
                auto_approve=payload.auto_approve,
            )
            return {"grant": grant}
        except (HostAccessDeniedError, FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/mounts/{grant_id}/approve")
    async def approve_mount(grant_id: str) -> dict[str, Any]:
        try:
            grant = mount_broker.approve_grant(grant_id)
            orchestrator.notify_mount_decision(grant_id)
            return {"grant": grant}
        except (HostAccessDeniedError, FileNotFoundError, KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mounts/{grant_id}/deny")
    async def deny_mount(grant_id: str) -> dict[str, Any]:
        try:
            grant = mount_broker.deny_grant(grant_id)
            orchestrator.notify_mount_decision(grant_id)
            return {"grant": grant}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/mounts/{grant_id}/revoke")
    async def revoke_mount(grant_id: str) -> dict[str, Any]:
        try:
            return {"grant": mount_broker.revoke_grant(grant_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/mounts/{grant_id}/sync-back")
    async def sync_back_mount(grant_id: str) -> dict[str, Any]:
        try:
            return mount_broker.sync_back_rw_grant(grant_id)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Direct Camoufox & REA & Sandbox VFS Controls for Web Console ---
    @app.get("/api/browser/status")
    async def browser_status() -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("GET", "browser/status", timeout=8.0)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/browser/start")
    async def browser_start(payload: BrowserStartPayload) -> dict[str, Any]:
        try:
            proxy_url = ""
            geo_profile: dict[str, Any] = {}
            if payload.use_proxy:
                slots_res = await docker_mgr.gateway_request("GET", "slots", timeout=5.0)
                slot = next(
                    (s for s in slots_res.get("slots", []) if s["slot_id"] == payload.use_slot_id),
                    None,
                )
                if not slot or slot["mode"] == "disabled":
                    alloc = await docker_mgr.allocate_working_slot(slot_id=payload.use_slot_id)
                    slot = alloc["slot"]
                proxy_url = slot.get("proxy_url", "")
                geo_profile = slot.get("geo_profile") or {}
            return await docker_mgr.sandbox_rpc(
                "POST",
                "browser/start",
                json_body={
                    "proxy_url": proxy_url,
                    "geo_profile": geo_profile,
                    "capture_id": payload.capture_id,
                    "block_heavy_media": payload.block_heavy_media,
                },
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/browser/goto")
    async def browser_goto(payload: BrowserGotoPayload) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("POST", "browser/goto", json_body={"url": payload.url})
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/browser/export-artifacts")
    async def browser_export() -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("POST", "browser/export-artifacts")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/browser/close")
    async def browser_close() -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("POST", "browser/close")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/rea/tools")
    async def rea_tools(keyword: str = "") -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("GET", "rea/tools", params={"keyword": keyword})
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/rea/ledger")
    async def rea_ledger() -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("GET", "rea/ledger")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/rea/call")
    async def rea_call(payload: ReaCallPayload) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc(
                "POST",
                "rea/call",
                json_body={"tool_name": payload.tool_name, "arguments": payload.arguments},
                timeout=180.0,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/rea/environment-build")
    async def rea_build_env(payload: ReaBuildEnvPayload) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc(
                "POST",
                "rea/environment-build",
                json_body={"har_path": payload.har_path, "output_dir": payload.output_dir},
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/sandbox/fs/list")
    async def sandbox_fs_list(path: str = "") -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("GET", "fs/list", params={"path": path})
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sandbox/fs/read")
    async def sandbox_fs_read(path: str) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc("GET", "fs/read", params={"path": path})
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/sandbox/fs/write")
    async def sandbox_fs_write(payload: SandboxWritePayload) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc(
                "POST", "fs/write", json_body={"path": payload.path, "content": payload.content}
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/sandbox/exec")
    async def sandbox_exec(payload: SandboxExecPayload) -> dict[str, Any]:
        try:
            return await docker_mgr.sandbox_rpc(
                "POST",
                "exec/python",
                json_body={
                    "code": payload.code,
                    "script_path": payload.script_path,
                    "proxy_url": payload.proxy_url,
                },
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # --- AI Agent Core Endpoints ---
    @app.get("/api/agent/runs")
    async def agent_runs() -> dict[str, Any]:
        return {"runs": store.list_agent_runs()}

    @app.get("/api/agent/runs/{run_id}")
    async def agent_get_run(run_id: str) -> dict[str, Any]:
        active = orchestrator.active_runs.get(run_id)
        if active:
            return {
                "id": active.run_id,
                "title": active.title,
                "provider_id": active.provider_id,
                "status": active.status,
                "messages": active.messages,
                "events": active.events,
            }
        saved = store.get_agent_run(run_id)
        if not saved:
            raise HTTPException(status_code=404, detail="Run not found")
        return saved

    @app.post("/api/agent/start")
    async def agent_start(payload: AgentStartPayload) -> dict[str, Any]:
        try:
            return await orchestrator.start_or_continue_run(
                prompt=payload.prompt,
                provider_id=payload.provider_id,
                run_id=payload.run_id,
                max_steps=payload.max_steps,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/agent/runs/{run_id}/resume")
    async def agent_resume(run_id: str, payload: AgentResumePayload) -> dict[str, Any]:
        try:
            return orchestrator.resume_from_human(run_id, note=payload.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/agent/runs/{run_id}/stop")
    async def agent_stop(run_id: str) -> dict[str, Any]:
        try:
            return orchestrator.stop_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/agent/runs/{run_id}/crystallize")
    async def agent_crystallize(run_id: str) -> dict[str, Any]:
        try:
            return await orchestrator.crystallize_run_to_script(run_id)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # --- Live Event Bus WebSocket ---
    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket) -> None:
        await ws.accept()
        hub.clients.add(ws)
        try:
            while True:
                _ = await ws.receive_text()
        except WebSocketDisconnect:
            hub.clients.discard(ws)
        except Exception:
            hub.clients.discard(ws)

    # --- Embedded noVNC HTTP + WebSocket Reverse Proxy on Single Port (:10000) ---
    @app.websocket("/novnc/websockify")
    @app.websocket("/websockify")
    async def proxy_novnc_websocket(ws: WebSocket) -> None:
        subprotocols = ws.headers.get("sec-websocket-protocol", "")
        offered = [p.strip() for p in subprotocols.split(",") if p.strip()]
        chosen = "binary" if "binary" in offered else (offered[0] if offered else None)
        await ws.accept(subprotocol=chosen)

        gw_ws_url = docker_mgr.gateway_url.replace("http://", "ws://").replace("https://", "wss://")
        target_ws = f"{gw_ws_url}/novnc-ws?token={docker_mgr.internal_token}"
        ws_kwargs: dict[str, Any] = {"max_size": None}
        if "proxy" in inspect.signature(websockets.connect).parameters:
            ws_kwargs["proxy"] = None
        if chosen:
            ws_kwargs["subprotocols"] = [chosen]

        try:
            async with websockets.connect(target_ws, **ws_kwargs) as upstream:
                async def c2u() -> None:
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

                async def u2c() -> None:
                    try:
                        async for data in upstream:
                            if isinstance(data, bytes):
                                await ws.send_bytes(data)
                            else:
                                await ws.send_text(data)
                    except Exception:
                        pass

                done, pending = await asyncio.wait(
                    [asyncio.create_task(c2u()), asyncio.create_task(u2c())],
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

    @app.get("/novnc/viewer.html")
    async def serve_clean_novnc_viewer() -> Response:
        html_doc = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Camoufox Live Stage</title>
  <style>
    html, body { margin: 0; padding: 0; width: 100%; height: 100%; background: #09090b; overflow: hidden; font-family: -apple-system, sans-serif; }
    #screen { width: 100%; height: 100%; display: flex; align-items: center; justify-content: center; }
    #banner {
      position: fixed; top: 12px; left: 50%; transform: translateX(-50%);
      background: rgba(21, 21, 25, 0.92); border: 1px solid #25252d; color: #9898a6;
      padding: 6px 14px; border-radius: 99px; font-size: 12px; display: flex; align-items: center; gap: 10px;
      z-index: 20; backdrop-filter: blur(6px); transition: opacity 0.25s;
    }
    #banner.hidden { opacity: 0; pointer-events: none; }
    #retryBtn {
      background: #f4f4f6; color: #09090b; border: none; border-radius: 5px;
      padding: 3px 9px; font-size: 11.5px; font-weight: 500; cursor: pointer; display: none;
    }
  </style>
  <script type="module">
    import RFB from './core/rfb.js';
    let rfb = null;
    const banner = document.getElementById('banner');
    const msgEl = document.getElementById('msg');
    const retryBtn = document.getElementById('retryBtn');

    function connect() {
      banner.classList.remove('hidden');
      retryBtn.style.display = 'none';
      msgEl.textContent = '正在连接实时桌面...';
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const wsUrl = `${proto}://${location.host}/novnc/websockify`;
      rfb = new RFB(document.getElementById('screen'), wsUrl);
      rfb.scaleViewport = true;
      rfb.background = '#09090b';
      rfb.addEventListener('connect', () => {
        msgEl.textContent = '实时桌面已连接';
        setTimeout(() => banner.classList.add('hidden'), 1200);
      });
      rfb.addEventListener('disconnect', (e) => {
        banner.classList.remove('hidden');
        msgEl.textContent = e.detail.clean ? '实时连接已关闭' : '画面连接中断，请点击重连';
        retryBtn.style.display = 'inline-block';
      });
    }
    retryBtn.addEventListener('click', connect);
    connect();
  </script>
</head>
<body>
  <div id="banner"><span id="msg">正在连接实时桌面...</span><button id="retryBtn">重新连接</button></div>
  <div id="screen"></div>
</body>
</html>"""
        return Response(content=html_doc, media_type="text/html; charset=utf-8")

    @app.get("/novnc/{subpath:path}")
    async def proxy_novnc_assets(subpath: str, request: Request) -> Response:
        url = f"{docker_mgr.gateway_url}/novnc/{subpath or 'vnc.html'}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, headers=docker_mgr.auth_headers)
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sandbox noVNC not running yet: {exc}") from exc

    # --- Static Web Console SPA ---
    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    async def serve_index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"))

    return app


app = create_workbench_app()

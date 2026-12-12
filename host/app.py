"""jinghong Host Supervisor & Web Console Server (listens on 127.0.0.1:10000)."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import mimetypes
import os
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent_orchestrator import AgentOrchestrator
from .app_updater import AppReleaseChecker, read_app_version
from .auth import AuthManager, FAILURE_DELAY, auth_disabled, client_key, request_ip
from .camoufox_provisioner import CamoufoxProvisioner
from .changelog import read_changelog
from .docker_manager import DockerSandboxManager
from .llm_gateway import UnifiedLLMGateway
from .log_utils import log_exception
from .maildesk_bridge import MaildeskScopedGateway
from .rea_provisioner import ReaProvisioner
from .state_db import PROJECT_ROOT, HostStateStore
from .tls_policy import allow_domain

WEB_DIR = PROJECT_ROOT / "web"
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}


def _resolve_sandbox_host_path(
    store: HostStateStore, raw_path: str, *, allow_root: bool = True
) -> tuple[Path, str]:
    """Strictly resolve a relative or `/sandbox/...` path inside `store.sandbox_root` without symlink escape."""
    root = store.sandbox_root.resolve()
    raw = (raw_path or "").strip()
    if raw in ("", ".", "/", "/sandbox"):
        sub = ""
    elif raw.startswith("/sandbox/"):
        sub = raw[len("/sandbox/") :]
    elif raw.startswith("/"):
        raise ValueError(f"禁止访问沙盒外部路径: {raw}")
    else:
        sub = raw

    cur = root
    clean_parts: list[str] = []
    for seg in sub.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise ValueError("禁止上级目录越界访问 (..)")
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"禁止访问沙盒软链接: {seg}")
        clean_parts.append(seg)

    resolved = cur.resolve()
    if resolved != root and not str(resolved).startswith(str(root) + os.sep):
        raise ValueError("沙盒目录边界校验失败")
    if not allow_root and resolved == root:
        raise ValueError("请选择具体文件而非根目录")
    return resolved, "/".join(clean_parts)


def _format_hex_preview(data: bytes, max_len: int = 1024) -> str:
    sample = data[:max_len]
    lines: list[str] = []
    for offset in range(0, len(sample), 16):
        chunk = sample[offset : offset + 16]
        hex_cols = " ".join(f"{b:02x}" for b in chunk)
        ascii_cols = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        lines.append(f"{offset:08x}  {hex_cols:<47}  |{ascii_cols}|")
    return "\n".join(lines)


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
    # 0 = 未指定：新建走默认值，编辑时保留原值（见 StateStore.upsert_provider）。
    max_tokens: int = 0
    is_default: bool = False
    is_vision: bool = False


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
    default_protocol: str = "socks5h"


class ProxyClearPayload(BaseModel):
    only_failed: bool = True


class ProxyAllocatePayload(BaseModel):
    slot_id: int = 1
    proxy_id: str = ""
    region: str = "any"
    sticky_session: str = ""
    allow_direct_fallback: bool | None = None


class MailImportPayload(BaseModel):
    raw_text: str
    default_kind: str = "auto"
    icloud_master_email: str = ""


class ICloudMasterPayload(BaseModel):
    email: str
    app_password: str = ""
    imap_host: str = "imap.mail.me.com"
    imap_port: int = 993


class MailLeasePayload(BaseModel):
    target_scope: str = "manual"
    strategy: str = "cursor"
    specific_email: str = ""
    provider: str = "any"


class MailQueryPayload(BaseModel):
    email: str
    top: int = 10
    subject_keyword: str = ""
    sender_keyword: str = ""
    include_sanitized_body: bool = True


class ICloudAliasPayload(BaseModel):
    account_id: str
    label: str = "jinghong"


class WorkspaceCleanupPayload(BaseModel):
    scope: Literal["tmp", "workspace", "both"]
    confirm: Literal[True]


def _clear_workspace(store: HostStateStore, scope: str) -> int:
    names = ("tmp", "workspace") if scope == "both" else (scope,)
    roots = []
    for name in names:
        if name not in {"tmp", "workspace"}:
            raise ValueError("无效的清理范围")
        root, _ = _resolve_sandbox_host_path(store, name, allow_root=False)
        root.mkdir(exist_ok=True)
        roots.append(root)
    removed = 0
    for root in roots:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.name, dir_fd=directory)
                    else:
                        os.unlink(entry.name, dir_fd=directory)
                    removed += 1
        finally:
            os.close(directory)
    return removed


class AgentStartPayload(BaseModel):
    prompt: str
    provider_id: str = ""
    run_id: str = ""
    folder_id: str = ""
    max_steps: int = 0


class AgentResumePayload(BaseModel):
    note: str = ""


class AgentRunPatchPayload(BaseModel):
    title: str | None = None
    is_pinned: bool | None = None
    is_archived: bool | None = None
    folder_id: str | None = None


class AgentAutoTitlePayload(BaseModel):
    provider_id: str = ""


class AgentFolderPayload(BaseModel):
    name: str


class RuntimeInstallPayload(BaseModel):
    version: str = ""
    mode: str = "install"


class AppUpdatePayload(BaseModel):
    tag: str = ""
    force: bool = False


class AppRollbackPayload(BaseModel):
    force: bool = False


class BrowserStartPayload(BaseModel):
    session_id: str = ""
    use_slot_id: int = 0
    use_proxy: bool = True
    capture_id: str = ""
    block_heavy_media: bool = False


class BrowserSessionPayload(BaseModel):
    session_id: str = ""
    include_children: bool = False


class LoginPayload(BaseModel):
    username: str = ""
    password: str = ""
    remember: bool = False


class SetupPayload(BaseModel):
    username: str = "admin"
    password: str = ""


class PasswordChangePayload(BaseModel):
    old_password: str = ""
    new_password: str = ""


class SessionRevokePayload(BaseModel):
    session_id: str = ""


class EventHub:
    """Broadcasts live agent and system events to connected Web Console tabs."""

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
        except Exception as exc:
            self.clients.discard(ws)
            log_exception("EventHub._safe_send: ws.send_text", exc)


def create_workbench_app(data_dir: Path | None = None) -> FastAPI:
    store = HostStateStore(data_dir=data_dir)
    cleanup_lock = asyncio.Lock()
    hub = EventHub()
    docker_mgr = DockerSandboxManager(store=store)
    mail_gw = MaildeskScopedGateway(store=store)
    llm_gw = UnifiedLLMGateway()
    orchestrator = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        llm_gw=llm_gw,
        event_broadcaster=hub.emit,
    )
    rea_provisioner = ReaProvisioner(store.data_dir)
    camoufox_provisioner = CamoufoxProvisioner(store.data_dir, docker_mgr=docker_mgr)
    app_updater = AppReleaseChecker(
        PROJECT_ROOT,
        data_dir=store.data_dir,
        docker_mgr=docker_mgr,
        orchestrator=orchestrator,
    )
    auth = AuthManager(store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.bind_loop(asyncio.get_running_loop())
        orchestrator.recover_interrupted_runs()
        yield

    app = FastAPI(title="jinghong Web Console", lifespan=lifespan)
    app.state.store = store
    app.state.docker_mgr = docker_mgr
    app.state.mail_gw = mail_gw
    app.state.llm_gw = llm_gw
    app.state.orchestrator = orchestrator
    app.state.rea_provisioner = rea_provisioner
    app.state.camoufox_provisioner = camoufox_provisioner
    app.state.app_updater = app_updater
    app.state.auth = auth

    # --- Authentication (session cookie issued by /api/auth/login) ---
    def _secure(request: Request) -> bool:
        return AuthManager.is_secure_request(
            request.url.scheme, request.headers.get("x-forwarded-proto", "")
        )

    def _set_session_cookie(response: Response, sid: str, remember: bool, secure: bool) -> None:
        max_age = 30 * 24 * 3600 if remember else 7 * 24 * 3600
        response.headers.append(
            "Set-Cookie", auth.build_cookie(sid, max_age=max_age, secure=secure)
        )

    @app.get("/api/auth/session")
    async def auth_session(request: Request) -> dict[str, Any]:
        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if auth_disabled():
            return {"authenticated": True, "auth_disabled": True, "username": auth.username()}
        return {
            "authenticated": bool(sid) and auth.validate_session(sid),
            "auth_disabled": False,
            "needs_setup": not auth.has_account(),
            "username": auth.username(),
        }

    @app.post("/api/auth/setup")
    async def auth_setup(payload: SetupPayload, request: Request) -> dict[str, Any]:
        if auth.has_account():
            raise HTTPException(status_code=409, detail="管理员账号已存在")
        try:
            auth.set_account(payload.username, payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sid = auth.create_session(ua=request.headers.get("user-agent", ""), ip=request_ip(request))
        resp = JSONResponse({"authenticated": True, "username": auth.username()})
        _set_session_cookie(resp, sid, False, _secure(request))
        return resp

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginPayload, request: Request) -> Response:
        if not auth.has_account():
            return JSONResponse(
                {"detail": "尚未设置管理员密码", "needs_setup": True}, status_code=428
            )
        key = client_key(request)
        try:
            ok = auth.check_login(
                payload.username or auth.username(), payload.password, key
            )
        except PermissionError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        if not ok:
            # Constant-ish delay so a failure costs the same regardless of which
            # field was wrong; the check itself runs in the threadpool.
            await asyncio.sleep(FAILURE_DELAY)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        sid = auth.create_session(
            ua=request.headers.get("user-agent", ""),
            ip=request_ip(request),
            remember=payload.remember,
        )
        resp = JSONResponse({"authenticated": True, "username": auth.username()})
        _set_session_cookie(resp, sid, payload.remember, _secure(request))
        return resp

    @app.get("/api/tls/allow")
    async def tls_allow(domain: str = "") -> Response:
        """Caddy's `ask` hook for on-demand TLS: 2xx approves, 4xx rejects."""
        ok, host = allow_domain(domain)
        if not ok:
            return JSONResponse(
                {"allow": False, "domain": host, "reason": "仅允许私有地址或 *.local 主机名"},
                status_code=403,
            )
        return JSONResponse({"allow": True, "domain": host})

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request) -> Response:
        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if sid:
            auth.revoke_session(sid)
        resp = JSONResponse({"ok": True})
        resp.headers.append("Set-Cookie", auth.clear_cookie(secure=_secure(request)))
        return resp

    @app.get("/api/auth/sessions")
    async def auth_sessions(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        current_id = ""
        if current:
            import hashlib as _hl

            current_id = _hl.sha256(current.encode("utf-8")).hexdigest()[:12]
        return {"sessions": auth.list_sessions(), "current_id": current_id}

    @app.post("/api/auth/sessions/revoke")
    async def auth_revoke_session(payload: SessionRevokePayload, request: Request) -> dict[str, Any]:
        if not payload.session_id:
            raise HTTPException(status_code=400, detail="缺少会话标识")
        try:
            removed = auth.revoke_by_prefix(payload.session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"revoked": removed}

    @app.post("/api/auth/sessions/revoke-others")
    async def auth_revoke_others(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        return {"revoked": auth.revoke_others(current)}

    @app.post("/api/auth/password")
    async def auth_change_password(payload: PasswordChangePayload) -> dict[str, Any]:
        try:
            auth.change_password(payload.old_password, payload.new_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    # --- System & Docker Lifecycle ---
    @app.get("/api/system/status")
    async def system_status() -> dict[str, Any]:
        docker_st = await docker_mgr.health()
        mail_counts = mail_gw.count_by_kind()
        cf_st, rea_st = await asyncio.gather(
            camoufox_provisioner.status_async(),
            rea_provisioner.status_async(),
        )
        return {
            "workbench": "jinghong",
            "app": app_updater.status(),
            "docker": docker_st,
            "mail_counts": mail_counts,
            "maildesk_cached_accounts": mail_counts["total"],
            "providers_count": len(store.list_providers()),
            "proxies_count": len(store.list_proxies()),
            "runtimes": {
                "camoufox_installed": bool(cf_st.get("installed")),
                "camoufox_update_available": bool(cf_st.get("update_available")),
                "rea_installed": bool(rea_st.get("installed")),
                "rea_update_available": bool(rea_st.get("update_available")),
                "ready_count": int(bool(cf_st.get("installed"))) + int(bool(rea_st.get("installed"))),
                "total_count": 2,
                "updates_count": int(bool(cf_st.get("update_available"))) + int(bool(rea_st.get("update_available"))),
            },
            "settings": store.get_settings(),
        }

    @app.put("/api/system/settings")
    async def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
        return {"settings": store.update_settings(patch)}

    @app.post("/api/system/docker/up")
    async def docker_up(build: bool = False) -> dict[str, Any]:
        return await docker_mgr.compose_up(build=build)

    # --- On-Demand Runtimes (Camoufox Browser + REA, persisted in data/ volumes, never baked into images) ---
    @app.get("/api/system/camoufox/status")
    async def camoufox_status() -> dict[str, Any]:
        return await camoufox_provisioner.status_async()

    @app.post("/api/system/camoufox/install")
    async def camoufox_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return camoufox_provisioner.start_install(version_tag=ver, mode=mode)

    @app.post("/api/system/camoufox/repair")
    async def camoufox_repair() -> dict[str, Any]:
        return await camoufox_provisioner.repair_async()

    @app.get("/api/system/rea/status")
    async def rea_status() -> dict[str, Any]:
        return await rea_provisioner.status_async()

    @app.post("/api/system/rea/install")
    async def rea_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return rea_provisioner.start_install(target_version=ver, mode=mode)

    @app.post("/api/system/rea/repair")
    async def rea_repair() -> dict[str, Any]:
        return await rea_provisioner.repair_async()

    @app.get("/api/system/app/version")
    async def app_version() -> dict[str, Any]:
        return app_updater.status()

    @app.get("/api/system/changelog")
    async def system_changelog() -> dict[str, Any]:
        st = app_updater.status()
        # Prefer the active code root so a hot-updated release ships its own changelog.
        root = Path(st.get("active_code_root") or PROJECT_ROOT)
        data = read_changelog(root)
        if not data["available"] and root != PROJECT_ROOT:
            data = read_changelog(PROJECT_ROOT)
        data["current"] = st.get("current_version", "")
        return data

    @app.post("/api/system/app/check-update")
    async def app_check_update() -> dict[str, Any]:
        return await app_updater.check_update_async()

    @app.post("/api/system/app/update")
    async def app_apply_update(payload: AppUpdatePayload | None = None) -> dict[str, Any]:
        tag = payload.tag if payload else ""
        force = payload.force if payload else False
        try:
            return app_updater.start_update(tag=tag, force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/system/app/rollback")
    async def app_rollback(payload: AppRollbackPayload | None = None) -> dict[str, Any]:
        force = payload.force if payload else False
        try:
            return app_updater.start_rollback(force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/system/runtimes/check-updates")
    async def runtimes_check_updates() -> dict[str, Any]:
        app_st, cf, rea = await asyncio.gather(
            app_updater.check_update_async(),
            camoufox_provisioner.check_update_async(),
            rea_provisioner.check_update_async(),
        )
        return {"app": app_st, "camoufox": cf, "rea": rea}

    @app.get("/api/system/rea/log")
    async def rea_log() -> dict[str, Any]:
        st = await rea_provisioner.status_async()
        return {
            "phase": st["phase"],
            "running": st["running"],
            "message": st["message"],
            "installed": st["installed"],
            "version": st["version"],
            "log": st["log"],
        }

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
            is_vision=payload.is_vision,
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

    # --- Multi-Protocol Custom Proxy Pool ---
    @app.get("/api/proxies")
    async def list_proxies() -> dict[str, Any]:
        slots: list[dict[str, Any]] = []
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            slots = s_res.get("slots", [])
        except Exception as exc:
            log_exception("list_proxies: gateway slots", exc)
            slots = []
        return {"proxies": store.list_proxies(), "slots": slots, "settings": store.get_settings()}

    @app.post("/api/proxies/import")
    async def import_proxies(payload: ProxyImportPayload) -> dict[str, Any]:
        return store.add_proxy_entries_bulk(
            payload.raw_text,
            region_default=payload.region_default,
            default_protocol=payload.default_protocol,
        )

    @app.post("/api/proxies/check-batch")
    async def check_proxies_batch(
        limit: int = 0,
        concurrency: int = 6,
        only_untested: bool = False,
    ) -> dict[str, Any]:
        """Kick off a background sweep over the pool (`limit=0` means every node)."""
        try:
            return await docker_mgr.start_proxy_batch(
                limit=max(0, limit),
                concurrency=max(1, min(concurrency, 16)),
                only_untested=only_untested,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/proxies/check-batch/status")
    async def check_proxies_batch_status() -> dict[str, Any]:
        return docker_mgr.proxy_batch_status()

    @app.post("/api/proxies/clear")
    async def clear_proxies(payload: ProxyClearPayload) -> dict[str, Any]:
        removed = store.clear_proxies(only_failed=payload.only_failed)
        return {"removed": removed}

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

    # --- Built-in Dual-Mailbox Manager (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
    @app.get("/api/mail/accounts")
    async def mail_list_accounts(
        search: str = "", source: str = "", limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        return mail_gw.list_cached_accounts(search=search, source=source, limit=limit, offset=offset)

    @app.post("/api/mail/import")
    async def mail_import_accounts(payload: MailImportPayload) -> dict[str, Any]:
        return store.import_mailboxes_bulk(
            payload.raw_text,
            default_kind=payload.default_kind,
            icloud_master_email=payload.icloud_master_email,
        )

    @app.delete("/api/mail/accounts/{email:path}")
    async def mail_delete_account(email: str) -> dict[str, Any]:
        return {"deleted": store.delete_mailbox(email)}

    @app.get("/api/mail/icloud/masters")
    async def mail_list_icloud_masters() -> dict[str, Any]:
        return {"masters": store.list_icloud_masters()}

    @app.post("/api/mail/icloud/masters")
    async def mail_save_icloud_master(payload: ICloudMasterPayload) -> dict[str, Any]:
        try:
            master = store.upsert_icloud_master(
                email=payload.email,
                app_password=payload.app_password,
                imap_host=payload.imap_host,
                imap_port=payload.imap_port,
            )
            return {"master": master}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/mail/icloud/masters/{email:path}")
    async def mail_delete_icloud_master(email: str) -> dict[str, Any]:
        return {"deleted": store.delete_icloud_master(email)}

    @app.get("/api/mail/icloud/prime/accounts")
    async def mail_icloud_prime_accounts() -> dict[str, Any]:
        try:
            return {"accounts": await mail_gw.list_icloud_prime_accounts()}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/icloud/prime/sync")
    async def mail_icloud_prime_sync(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.sync_icloud_prime_aliases(payload.account_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/icloud/prime/create")
    async def mail_icloud_create_alias(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_icloud_alias(payload.account_id, label=payload.label)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/lease")
    async def mail_lease(payload: MailLeasePayload) -> dict[str, Any]:
        try:
            return await mail_gw.lease_address(
                target_scope=payload.target_scope,
                strategy=payload.strategy,
                specific_email=payload.specific_email,
                provider=payload.provider,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/messages")
    async def mail_messages(payload: MailQueryPayload) -> dict[str, Any]:
        try:
            msgs = await mail_gw.fetch_messages(
                payload.email,
                top=min(max(payload.top, 1), 30),
                subject_keyword=payload.subject_keyword,
                sender_keyword=payload.sender_keyword,
                include_sanitized_body=payload.include_sanitized_body,
            )
            return {"email": payload.email, "messages": msgs}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Live Browser Power-On & Sandbox Workspace Explorer ---
    @app.post("/api/browser/start")
    async def browser_start(payload: BrowserStartPayload) -> dict[str, Any]:
        try:
            sid = (payload.session_id or "").strip()
            slot_id = payload.use_slot_id or orchestrator.get_slot_id_for_session(sid)
            proxy_url = ""
            geo_profile: dict[str, Any] = {}
            if payload.use_proxy:
                slots_res = await docker_mgr.gateway_request("GET", "slots", timeout=5.0)
                slot = next(
                    (s for s in slots_res.get("slots", []) if s["slot_id"] == slot_id),
                    None,
                )
                if not slot or slot["mode"] == "disabled":
                    alloc = await docker_mgr.allocate_working_slot(slot_id=slot_id)
                    slot = alloc["slot"]
                proxy_url = slot.get("proxy_url", "")
                geo_profile = slot.get("geo_profile") or {}
            return await docker_mgr.sandbox_rpc(
                "POST",
                "browser/start",
                json_body={
                    "session_id": sid,
                    "proxy_url": proxy_url,
                    "geo_profile": geo_profile,
                    "capture_id": payload.capture_id or sid,
                    "block_heavy_media": payload.block_heavy_media,
                },
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/browser/close")
    async def browser_close(payload: BrowserSessionPayload) -> dict[str, Any]:
        try:
            sid = (payload.session_id or "").strip()
            return await docker_mgr.sandbox_rpc(
                "POST",
                "browser/close",
                json_body={"session_id": sid, "include_children": payload.include_children},
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/sandbox/fs/list")
    async def sandbox_fs_list(path: str = "") -> dict[str, Any]:
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=True)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"目录不存在: {path}")
        if target.is_file():
            st = target.stat()
            sb_path = f"/sandbox/{rel_path}"
            return {
                "path": sb_path,
                "rel_path": rel_path,
                "parent_rel_path": "/".join(rel_path.split("/")[:-1]),
                "is_dir": False,
                "entries": [
                    {
                        "name": target.name,
                        "path": sb_path,
                        "rel_path": rel_path,
                        "is_dir": False,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    }
                ],
            }

        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name == ".DS_Store" or child.is_symlink():
                continue
            try:
                st = child.stat()
                c_rel = f"{rel_path}/{child.name}" if rel_path else child.name
                entries.append(
                    {
                        "name": child.name,
                        "path": f"/sandbox/{c_rel}",
                        "rel_path": c_rel,
                        "is_dir": child.is_dir(),
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    }
                )
            except OSError:
                continue

        parent_rel = None if not rel_path else ("/".join(rel_path.split("/")[:-1]) if "/" in rel_path else "")
        return {
            "path": f"/sandbox/{rel_path}" if rel_path else "/sandbox",
            "rel_path": rel_path,
            "parent_rel_path": parent_rel,
            "is_dir": True,
            "entries": entries,
        }

    @app.get("/api/sandbox/fs/read")
    async def sandbox_fs_read(path: str, max_bytes: int = 262144) -> dict[str, Any]:
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}")

        size = target.stat().st_size
        ext = target.suffix.lower()
        sb_path = f"/sandbox/{rel_path}"

        if ext in _IMAGE_EXTS and size <= 8 * 1024 * 1024:
            mime = mimetypes.guess_type(target.name)[0] or "image/png"
            b64 = base64.b64encode(target.read_bytes()).decode("ascii")
            return {
                "kind": "image",
                "path": sb_path,
                "rel_path": rel_path,
                "name": target.name,
                "ext": ext,
                "size": size,
                "truncated": False,
                "mime_type": mime,
                "data_url": f"data:{mime};base64,{b64}",
                "content": "",
            }

        with target.open("rb") as f:
            chunk = f.read(max(1024, min(max_bytes, 1048576)))

        if b"\x00" in chunk[:4096]:
            return {
                "kind": "binary",
                "path": sb_path,
                "rel_path": rel_path,
                "name": target.name,
                "ext": ext,
                "size": size,
                "truncated": size > 1024,
                "content": _format_hex_preview(chunk, max_len=1024),
            }

        return {
            "kind": "text",
            "path": sb_path,
            "rel_path": rel_path,
            "name": target.name,
            "ext": ext,
            "size": size,
            "truncated": size > len(chunk),
            "content": chunk.decode("utf-8", errors="replace"),
        }

    @app.get("/api/sandbox/fs/download")
    async def sandbox_fs_download(path: str) -> FileResponse:
        """Stream a file inside `/sandbox` as an attachment download (strictly sandboxed)."""
        try:
            target, _ = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(path=str(target), filename=target.name, media_type=mime)

    @app.post("/api/sandbox/fs/cleanup")
    async def sandbox_fs_cleanup(payload: WorkspaceCleanupPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中")
        async with cleanup_lock:
            if any(
                run.status in {"running", "waiting_for_human"} or (run.task and not run.task.done())
                for run in orchestrator.active_runs.values()
            ):
                raise HTTPException(status_code=409, detail="仍有任务在执行或等待人工处理，请结束任务后再清理")
            try:
                removed = await asyncio.to_thread(_clear_workspace, store, payload.scope)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except OSError as exc:
                store.log_audit("sandbox_fs", "cleanup_failed", {"scope": payload.scope, "errno": exc.errno})
                raise HTTPException(status_code=500, detail="清理未全部完成，请刷新检查文件及权限") from exc
            result = {"scope": payload.scope, "removed": removed}
            store.log_audit("sandbox_fs", "cleanup", result)
            return result

    @app.delete("/api/sandbox/fs/delete")
    async def sandbox_fs_delete(path: str) -> dict[str, Any]:
        """Delete a file or non-root subdirectory inside `/sandbox` (strictly sandboxed)."""
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if rel_path in ("", ".", "workspace", "tmp", "artifacts"):
            raise HTTPException(status_code=400, detail="不允许删除沙盒核心根目录")
        if not target.exists() and not target.is_symlink():
            raise HTTPException(status_code=404, detail=f"路径不存在: {path}")

        is_dir = target.is_dir() and not target.is_symlink()
        if is_dir:
            shutil.rmtree(target)
        else:
            target.unlink()

        sb_path = f"/sandbox/{rel_path}"
        store.log_audit("sandbox_fs", "delete", {"path": sb_path, "was_dir": is_dir})
        return {"deleted": True, "path": sb_path, "rel_path": rel_path, "was_dir": is_dir}

    # --- AI Agent Core Endpoints ---
    @app.get("/api/agent/folders")
    async def agent_list_folders() -> dict[str, Any]:
        return {"folders": store.list_run_folders()}

    @app.post("/api/agent/folders")
    async def agent_create_folder(payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            return {"folder": store.create_run_folder(payload.name)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/agent/folders/{folder_id}")
    async def agent_rename_folder(folder_id: str, payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            updated = store.rename_run_folder(folder_id, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"folder": updated}

    @app.delete("/api/agent/folders/{folder_id}")
    async def agent_delete_folder(folder_id: str) -> dict[str, Any]:
        if not store.delete_run_folder(folder_id):
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"deleted": True, "id": folder_id}

    @app.get("/api/agent/runs")
    async def agent_runs(archived: bool = False, search: str = "", limit: int = 60) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 200))
        return {
            "runs": store.list_agent_runs(archived=archived, search=search, limit=safe_limit),
            "counts": store.count_agent_runs(),
            "folders": store.list_run_folders(),
        }

    @app.get("/api/agent/runs/{run_id}")
    async def agent_get_run(run_id: str, include_messages: bool = False) -> dict[str, Any]:
        active = orchestrator.active_runs.get(run_id)
        saved_meta = store.get_agent_run_meta(run_id) if active else None
        if active:
            result = {
                "id": active.run_id,
                "title": active.title,
                "provider_id": active.provider_id,
                "status": active.status,
                "is_pinned": bool(saved_meta.get("is_pinned", False)) if saved_meta else False,
                "is_archived": bool(saved_meta.get("is_archived", False)) if saved_meta else False,
                "folder_id": str(saved_meta.get("folder_id") or active.folder_id) if saved_meta else active.folder_id,
                "events": active.events,
                "usage": dict(active.usage_totals),
                "checkpoint": active.checkpoint,
            }
            if include_messages:
                result["messages"] = active.messages
            return result
        saved = store.get_agent_run(run_id, include_messages=include_messages)
        if not saved:
            raise HTTPException(status_code=404, detail="Run not found")
        return saved

    @app.patch("/api/agent/runs/{run_id}")
    async def agent_patch_run(run_id: str, payload: AgentRunPatchPayload) -> dict[str, Any]:
        try:
            updated = orchestrator.update_run_meta(
                run_id,
                title=payload.title,
                is_pinned=payload.is_pinned,
                is_archived=payload.is_archived,
                folder_id=payload.folder_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": updated}

    @app.post("/api/agent/runs/{run_id}/auto-title")
    async def agent_auto_title_run(run_id: str, payload: AgentAutoTitlePayload | None = None) -> dict[str, Any]:
        try:
            return await orchestrator.auto_title_run(
                run_id,
                provider_id=(payload.provider_id if payload else ""),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/agent/start")
    async def agent_start(payload: AgentStartPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中，请稍后重试")
        try:
            return await orchestrator.start_or_continue_run(
                prompt=payload.prompt,
                provider_id=payload.provider_id,
                run_id=payload.run_id,
                folder_id=payload.folder_id,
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
            return await orchestrator.stop_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/agent/runs/{run_id}")
    async def agent_delete_run(run_id: str) -> dict[str, Any]:
        if not await orchestrator.delete_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True, "run_id": run_id}

    # --- Live Event Bus WebSocket ---
    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket) -> None:
        sid = auth.sid_from_cookie(ws.headers.get("cookie", ""))
        if not (sid and auth.validate_session(sid)):
            await ws.close(code=4401)
            return
        await ws.accept()
        hub.clients.add(ws)
        try:
            while True:
                _ = await ws.receive_text()
        except WebSocketDisconnect:
            hub.clients.discard(ws)
        except Exception as exc:
            hub.clients.discard(ws)
            log_exception("ws_events: receive loop", exc)

    # --- Embedded noVNC HTTP + WebSocket Reverse Proxy on Single Port (:10000) ---
    @app.websocket("/novnc/websockify")
    @app.websocket("/websockify")
    async def proxy_novnc_websocket(ws: WebSocket) -> None:
        sid = auth.sid_from_cookie(ws.headers.get("cookie", ""))
        if not (sid and auth.validate_session(sid)):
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
                    except Exception as exc:
                        log_exception("proxy_novnc_websocket: client->upstream relay", exc)

                async def u2c() -> None:
                    try:
                        async for data in upstream:
                            if isinstance(data, bytes):
                                await ws.send_bytes(data)
                            else:
                                await ws.send_text(data)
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

    @app.get("/novnc/viewer.html")
    async def serve_clean_novnc_viewer() -> Response:
        html_doc = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Camoufox Live Stage</title>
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
    #screen.native-mode {
      display: block;
      overflow: auto;
    }
    #screen canvas {
      outline: none;
      image-rendering: auto;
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
    let rfb = null;
    let scaleMode = 'fit';
    let autoRetryTimer = null;
    const screenEl = document.getElementById('screen');
    const banner = document.getElementById('banner');
    const msgEl = document.getElementById('msg');
    const retryBtn = document.getElementById('retryBtn');

    function applyScaleMode(mode) {
      scaleMode = mode === 'native' ? 'native' : 'fit';
      screenEl.classList.toggle('native-mode', scaleMode === 'native');
      if (rfb) {
        rfb.scaleViewport = scaleMode === 'fit';
        rfb.clipViewport = false;
      }
    }

    function notifyParent(payload) {
      try {
        if (window.parent && window.parent !== window) {
          window.parent.postMessage({ source: 'autowb_novnc', ...payload }, '*');
        }
      } catch (_) {}
    }

    function connect() {
      clearTimeout(autoRetryTimer);
      if (rfb) {
        try { rfb.disconnect(); } catch (_) {}
        rfb = null;
      }
      banner.classList.remove('hidden');
      retryBtn.style.display = 'none';
      msgEl.textContent = '正在连接高清实时画面...';
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const sid = new URLSearchParams(location.search).get('session_id') || '';
      const wsQs = sid ? `?session_id=${encodeURIComponent(sid)}` : '';
      const wsUrl = `${proto}://${location.host}/novnc/websockify${wsQs}`;
      rfb = new RFB(screenEl, wsUrl, { wsProtocols: ['binary'] });
      rfb.qualityLevel = 9;
      rfb.compressionLevel = 2;
      rfb.scaleViewport = scaleMode === 'fit';
      rfb.clipViewport = false;
      rfb.background = '#0f0f12';
      rfb.focusOnClick = true;

      rfb.addEventListener('connect', () => {
        banner.classList.add('hidden');
        notifyParent({ type: 'novnc_state', state: 'connected', scaleMode });
      });

      rfb.addEventListener('disconnect', (e) => {
        banner.classList.remove('hidden');
        notifyParent({ type: 'novnc_state', state: 'disconnected', clean: Boolean(e.detail?.clean) });
        if (e.detail && e.detail.clean) {
          msgEl.textContent = '实时画面连接已关闭';
          retryBtn.style.display = 'inline-block';
        } else {
          msgEl.textContent = '连接中断，正在尝试自动重连...';
          retryBtn.style.display = 'inline-block';
          autoRetryTimer = setTimeout(connect, 2200);
        }
      });
    }

    window.addEventListener('message', (ev) => {
      const d = ev.data || {};
      if (d.type === 'setScaleMode') {
        applyScaleMode(d.mode);
      } else if (d.type === 'reconnect') {
        connect();
      } else if (d.type === 'focus' && rfb) {
        rfb.focus();
      }
    });

    retryBtn.addEventListener('click', connect);
    connect();
  </script>
</head>
<body>
  <div id="banner"><span id="msg">正在连接高清实时画面...</span><button id="retryBtn">立即重连</button></div>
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
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.get(url, headers=docker_mgr.auth_headers)
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sandbox noVNC not running yet: {exc}") from exc

    # --- Session gate: everything except PUBLIC paths requires a valid cookie ---
    @app.middleware("http")
    async def require_session(request: Request, call_next):
        path = request.url.path
        if auth.is_public(path):
            return await call_next(request)

        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if sid and auth.validate_session(sid):
            return await call_next(request)

        wants_html = "text/html" in (request.headers.get("accept") or "")
        # Page routes redirect to /login; API and asset routes answer 401 JSON so the
        # SPA's fetch() handler can react. Unknown non-API GETs count as page loads.
        is_api = path.startswith("/api/") or path.startswith("/ws/")
        is_asset = path.startswith("/static/") or path.startswith("/novnc/")
        unauthorized = JSONResponse(
            {"detail": "未登录", "authenticated": False, "login_url": "/login"},
            status_code=401,
        )
        if is_api or is_asset:
            return unauthorized
        if wants_html or request.method in ("GET", "HEAD"):
            nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            target = "/login" + (f"?next={quote(nxt, safe='')}" if nxt and nxt != "/" else "")
            return RedirectResponse(url=target, status_code=302)
        return unauthorized

    @app.get("/login")
    async def serve_login() -> Response:
        login_path = WEB_DIR / "login.html"
        if not login_path.exists():
            return Response(content="login.html missing", media_type="text/plain", status_code=500)
        # Stamp the real version at serve time so the login page never shows a stale hardcoded one.
        html = login_path.read_text(encoding="utf-8").replace("__APP_VERSION__", f"v{read_app_version()}")
        return Response(
            content=html,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    # --- Static Web Console SPA (with automatic cache-busting & no-store headers) ---
    @app.middleware("http")
    async def disable_spa_stale_cache(request: Request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p == "/" or p.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/manifest.webmanifest")
    async def serve_manifest() -> Response:
        mf = WEB_DIR / "manifest.webmanifest"
        if not mf.exists():
            raise HTTPException(status_code=404, detail="manifest missing")
        return Response(
            content=mf.read_text(encoding="utf-8"),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/")
    async def serve_index() -> Response:
        index_path = WEB_DIR / "index.html"
        raw_html = index_path.read_text(encoding="utf-8")
        ver_parts = []
        for fname in ("styles.css", "app.js"):
            fp = WEB_DIR / fname
            if fp.exists():
                ver_parts.append(str(fp.stat().st_mtime_ns))
        ver = str(abs(hash("-".join(ver_parts))))[:10] if ver_parts else "1"
        versioned = raw_html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={ver}"').replace(
            'src="/static/app.js"', f'src="/static/app.js?v={ver}"'
        )
        # Stamp the real version into the shell so no view renders a hardcoded release number.
        versioned = versioned.replace("__APP_VERSION__", f"v{read_app_version()}")
        return Response(
            content=versioned,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    return app


app = create_workbench_app()

"""Authentication, system lifecycle, watchdog, runtimes, backup, and overview routes."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from ..app_updater import read_app_version
from ..auth import (
    AccountAlreadyExistsError,
    AuthManager,
    FAILURE_DELAY,
    auth_disabled,
    client_key,
    request_ip,
)
from ..backup_manager import BackupRestoreError, export_encrypted_backup, import_encrypted_backup
from ..changelog import read_changelog
from ..notifications import NotificationError
from ..remote_approval import render_mobile_approval_html
from ..state_db import PROJECT_ROOT
from ..tls_policy import allow_domain
from ..yescaptcha import DEFAULT_API_BASE, YesCaptchaClient, YesCaptchaError, normalize_api_base

from ..api_models import (
    RuntimeInstallPayload,
    AppUpdatePayload,
    AppRollbackPayload,
    YesCaptchaTestPayload,
    BackupExportPayload,
    BackupImportPayload,
    LoginPayload,
    SetupPayload,
    PasswordChangePayload,
    SessionRevokePayload,
    ResourceReclaimPayload,
)

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


def build_auth_system_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    docker_mgr = ctx.docker_mgr
    mail_gw = ctx.mail_gw
    watchdog = ctx.watchdog
    llm_gw = ctx.llm_gw
    remote_approval = ctx.remote_approval
    orchestrator = ctx.orchestrator
    feishu_callback = ctx.feishu_callback
    feishu_ws = ctx.feishu_ws
    source_runner = ctx.source_runner
    rea_provisioner = ctx.rea_provisioner
    rea_tools_provisioner = ctx.rea_tools_provisioner
    camoucat_provisioner = ctx.camoucat_provisioner
    chrome_provisioner = ctx.chrome_provisioner
    app_updater = ctx.app_updater
    resource_monitor = getattr(ctx, "resource_monitor", None)
    auth = ctx.auth

    # --- Authentication (session cookie issued by /api/auth/login) ---
    def _secure(request: Request) -> bool:
        peer = (request.client.host if request.client else "") or "unknown"
        return AuthManager.is_secure_request(
            request.url.scheme,
            request.headers.get("x-forwarded-proto", ""),
            peer=peer,
        )

    def _set_session_cookie(response: Response, sid: str, remember: bool, secure: bool) -> None:
        max_age = 30 * 24 * 3600 if remember else 7 * 24 * 3600
        response.headers.append(
            "Set-Cookie", auth.build_cookie(sid, max_age=max_age, secure=secure)
        )

    @router.get("/api/auth/session")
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

    @router.post("/api/auth/setup")
    async def auth_setup(payload: SetupPayload, request: Request) -> dict[str, Any]:
        try:
            auth.authorize_setup_request(request, provided_token=payload.setup_token)
            await asyncio.to_thread(auth.setup_account_once, payload.username, payload.password)
        except AccountAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            status = 429 if "次数过多" in str(exc) else 403
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sid = auth.create_session(ua=request.headers.get("user-agent", ""), ip=request_ip(request))
        resp = JSONResponse({"authenticated": True, "username": auth.username()})
        _set_session_cookie(resp, sid, False, _secure(request))
        return resp

    @router.post("/api/auth/login")
    async def auth_login(payload: LoginPayload, request: Request) -> Response:
        if not auth.has_account():
            return JSONResponse(
                {"detail": "尚未设置管理员密码", "needs_setup": True}, status_code=428
            )
        key = client_key(request)
        try:
            ok = await asyncio.to_thread(
                auth.check_login,
                payload.username or auth.username(),
                payload.password,
                key,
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

    @router.get("/api/tls/allow")
    async def tls_allow(domain: str = "") -> Response:
        """Caddy's `ask` hook for on-demand TLS: 2xx approves, 4xx rejects."""
        ok, host = allow_domain(domain)
        if not ok:
            return JSONResponse(
                {"allow": False, "domain": host, "reason": "仅允许私有地址或 *.local 主机名"},
                status_code=403,
            )
        return JSONResponse({"allow": True, "domain": host})

    @router.post("/api/auth/logout")
    async def auth_logout(request: Request) -> Response:
        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if sid:
            auth.revoke_session(sid)
        resp = JSONResponse({"ok": True})
        resp.headers.append("Set-Cookie", auth.clear_cookie(secure=_secure(request)))
        return resp

    @router.get("/api/auth/sessions")
    async def auth_sessions(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        current_id = ""
        if current:
            import hashlib as _hl

            current_id = _hl.sha256(current.encode("utf-8")).hexdigest()[:12]
        return {"sessions": auth.list_sessions(), "current_id": current_id}

    @router.post("/api/auth/sessions/revoke")
    async def auth_revoke_session(payload: SessionRevokePayload, request: Request) -> dict[str, Any]:
        if not payload.session_id:
            raise HTTPException(status_code=400, detail="缺少会话标识")
        try:
            removed = auth.revoke_by_prefix(payload.session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"revoked": removed}

    @router.post("/api/auth/sessions/revoke-others")
    async def auth_revoke_others(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        return {"revoked": auth.revoke_others(current)}

    @router.post("/api/auth/password")
    async def auth_change_password(payload: PasswordChangePayload) -> dict[str, Any]:
        try:
            auth.change_password(payload.old_password, payload.new_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    # --- System & Docker Lifecycle ---
    @router.get("/api/system/status")
    async def system_status() -> dict[str, Any]:
        try:
            docker_st = await docker_mgr.health(max_age=2.0)
        except TypeError:
            docker_st = await docker_mgr.health()

        def _collect_local_status() -> dict[str, Any]:
            mail_counts = mail_gw.count_by_kind()
            return {
                "app": app_updater.status(),
                "mail_counts": mail_counts,
                "providers_count": store.count_providers(),
                "proxies_count": store.count_proxies(),
                "db": store.get_db_metrics(),
                "settings": store.get_settings(),
            }

        cf_st, rea_st, chrome_st, local_st = await asyncio.gather(
            camoucat_provisioner.status_async(docker_health=docker_st),
            rea_provisioner.status_async(),
            chrome_provisioner.status_async(docker_health=docker_st),
            asyncio.to_thread(_collect_local_status),
        )
        mail_counts = local_st["mail_counts"]
        return {
            "workbench": "jinghong",
            "app": local_st["app"],
            "docker": docker_st,
            "mail_counts": mail_counts,
            "maildesk_cached_accounts": mail_counts["total"],
            "providers_count": local_st["providers_count"],
            "proxies_count": local_st["proxies_count"],
            "db": local_st["db"],
            "runtimes": {
                "camoucat_installed": bool(cf_st.get("installed")),
                "camoucat_update_available": bool(cf_st.get("update_available")),
                "chrome_installed": bool(chrome_st.get("installed")),
                "chrome_version": str(chrome_st.get("version") or ""),
                "chrome_update_available": bool(chrome_st.get("update_available")),
                "default_browser_engine": str(local_st["settings"].get("default_browser_engine") or "firefox"),
                "default_chrome_os": str(local_st["settings"].get("default_chrome_os") or "windows"),
                "humanize_default": str(local_st["settings"].get("humanize_default") or "balanced"),
                "rea_installed": bool(rea_st.get("installed")),
                "rea_update_available": bool(rea_st.get("update_available")),
                "ready_count": (
                    int(bool(cf_st.get("installed")))
                    + int(bool(chrome_st.get("installed")))
                    + int(bool(rea_st.get("installed")))
                ),
                "total_count": 3,
                "updates_count": (
                    int(bool(cf_st.get("update_available")))
                    + int(bool(chrome_st.get("update_available")))
                    + int(bool(rea_st.get("update_available")))
                ),
            },
            "resources": resource_monitor.summary() if resource_monitor is not None else None,
            "settings": local_st["settings"],
        }

    @router.get("/api/health")
    async def health(refresh: bool = False) -> dict[str, Any]:
        try:
            docker_st = await docker_mgr.health(max_age=0.0 if refresh else 2.0)
        except TypeError:
            docker_st = await docker_mgr.health()
        db_metrics = await asyncio.to_thread(store.get_db_metrics)
        res_summary: dict[str, Any] | None = None
        if resource_monitor is not None:
            if refresh or float(resource_monitor.last_report().get("checked_at") or 0.0) <= 0.0:
                await resource_monitor.inspect(
                    trigger="health_refresh" if refresh else "health",
                    write_audit=bool(refresh),
                )
            res_summary = resource_monitor.summary()
        docker_online = bool(docker_st.get("online"))
        sandbox_ok = bool(docker_st.get("sandbox_reachable"))
        res_status = str((res_summary or {}).get("status") or "healthy")
        if not docker_online or not sandbox_ok or res_status == "degraded":
            overall = "degraded"
        elif res_status == "warning":
            overall = "warning"
        else:
            overall = "ok"
        return {
            "status": overall,
            "workbench": "jinghong",
            "version": read_app_version(),
            "docker": {
                "online": docker_online,
                "sandbox_reachable": sandbox_ok,
                "active_slots": int(docker_st.get("active_slots") or 0),
                "http_clients": docker_st.get("http_clients") or {},
            },
            "db": db_metrics,
            "resources": res_summary,
        }

    @router.get("/api/system/resources/leaks")
    async def system_resource_leaks(refresh: bool = False) -> dict[str, Any]:
        if resource_monitor is None:
            raise HTTPException(status_code=503, detail="资源巡检服务尚未初始化")
        if refresh or float(resource_monitor.last_report().get("checked_at") or 0.0) <= 0.0:
            return await resource_monitor.inspect(trigger="manual", write_audit=True)
        return resource_monitor.last_report()

    @router.post("/api/system/resources/reclaim")
    async def system_resource_reclaim(payload: ResourceReclaimPayload) -> dict[str, Any]:
        if resource_monitor is None:
            raise HTTPException(status_code=503, detail="资源巡检服务尚未初始化")
        try:
            return await resource_monitor.reclaim(
                targets=payload.targets,
                dry_run=payload.dry_run,
                preview_id=payload.preview_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/system/resources/history")
    async def system_resource_history(limit: int = 20) -> dict[str, Any]:
        from ..resource_monitor import summarize_reclaim_audit_entry

        safe_limit = max(1, min(int(limit or 20), 100))
        res = await asyncio.to_thread(
            store.list_audit_logs,
            category="resource_monitor",
            action="reclaim",
            limit=safe_limit,
            offset=0,
        )
        rows = res.get("logs") if isinstance(res, dict) else []
        items = [summarize_reclaim_audit_entry(r) for r in rows if isinstance(r, dict)]
        return {
            "items": items,
            "total": int((res or {}).get("total") or len(items)),
        }

    @router.post("/api/system/db/compact")
    async def system_db_compact(include_mail_vault: bool = True) -> dict[str, Any]:
        def _compact() -> dict[str, Any]:
            res = store.compact_database(include_mail_vault=include_mail_vault)
            store.log_audit(
                "system",
                "db_compact",
                {
                    "include_mail_vault": bool(include_mail_vault),
                    "before_size_bytes": int(res.get("before_size_bytes") or 0),
                    "after_size_bytes": int(res.get("after_size_bytes") or 0),
                    "reclaimed_bytes": int(res.get("reclaimed_bytes") or 0),
                    "before_freelist_pages": int(res.get("before_freelist_pages") or 0),
                    "after_freelist_pages": int(res.get("after_freelist_pages") or 0),
                    "duration_ms": float(res.get("duration_ms") or 0.0),
                },
            )
            return res

        try:
            return await asyncio.to_thread(_compact)
        except TimeoutError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"数据库压缩失败：{exc}") from exc

    @router.get("/api/system/diagnostics/summary")
    async def system_diagnostics_summary(days: int = 7) -> dict[str, Any]:
        return await asyncio.to_thread(orchestrator.diagnostics.global_summary, days=days)

    @router.put("/api/system/settings")
    async def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            if not isinstance(patch, dict):
                raise ValueError("配置参数须为 JSON 对象")
            wd_keys = {k: v for k, v in patch.items() if str(k).startswith("watchdog_")}
            other_keys = {k: v for k, v in patch.items() if not str(k).startswith("watchdog_")}
            if wd_keys:
                from ..watchdog.policy import validate_config_patch

                validate_config_patch(wd_keys, actor="host_api")
            if other_keys:
                cur_settings = store.get_settings()
                prev_rea_tools = bool(cur_settings.get("rea_extended_tools", False))
                if "default_browser_engine" in other_keys:
                    req_eng = str(other_keys["default_browser_engine"] or "").strip().lower()
                    cur_eng = str(cur_settings.get("default_browser_engine") or "firefox").strip().lower()
                    if req_eng in ("chrome", "firefox") and req_eng != cur_eng:
                        if req_eng == "chrome":
                            ch_st = await chrome_provisioner.status_async()
                            ch_first_installing = bool(ch_st.get("running")) and (
                                not bool(ch_st.get("installed")) or str(ch_st.get("mode") or "") == "install"
                            )
                            if not bool(ch_st.get("installed")) or ch_first_installing:
                                raise ValueError(
                                    "Chrome 159 + Patchright 尚未安装完成，请等待安装并通过自检后再设为默认浏览器引擎"
                                    if ch_first_installing
                                    else "Chrome 159 + Patchright 尚未安装，请先在「系统设置 → 版本与环境」完成安装后再设为默认浏览器引擎"
                                )
                        else:
                            cf_st = await camoucat_provisioner.status_async()
                            cf_first_installing = bool(cf_st.get("running")) and (
                                not bool(cf_st.get("installed")) or str(cf_st.get("mode") or "") == "install"
                            )
                            if not bool(cf_st.get("installed")) or cf_first_installing:
                                raise ValueError(
                                    "Camoucat (Firefox) 尚未安装完成，请等待安装完成后再设为默认浏览器引擎"
                                    if cf_first_installing
                                    else "Camoucat (Firefox) 尚未安装，请先在「系统设置 → 版本与环境」完成安装后再设为默认浏览器引擎"
                                )
                store.update_settings(other_keys)
                if any(
                    k in other_keys
                    for k in (
                        "proxy_direct_static_cdns",
                        "proxy_direct_domains",
                        "proxy_block_trackers",
                        "proxy_chain_mode",
                        "proxy_chain_url",
                    )
                ) and hasattr(docker_mgr, "sync_gateway_traffic_policy"):
                    await docker_mgr.sync_gateway_traffic_policy()
                if "rea_extended_tools" in other_keys:
                    new_rea_tools = bool(other_keys["rea_extended_tools"])
                    if new_rea_tools and not prev_rea_tools:
                        rea_tools_provisioner.start_install()
                    elif not new_rea_tools and (
                        prev_rea_tools
                        or rea_tools_provisioner.home.exists()
                        or bool(rea_tools_provisioner._task and not rea_tools_provisioner._task.done())
                    ):
                        await rea_tools_provisioner.remove_async()
            if wd_keys:
                await asyncio.to_thread(watchdog.update_config, wd_keys, actor="host_api")
            return {"settings": store.get_settings()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, YesCaptchaError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/system/backup/export")
    async def system_backup_export(payload: BackupExportPayload) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(export_encrypted_backup, store, password=payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    backup_import_lock = asyncio.Lock()

    @router.post("/api/system/backup/import")
    async def system_backup_import(payload: BackupImportPayload) -> dict[str, Any]:
        if backup_import_lock.locked():
            raise HTTPException(status_code=409, detail="备份恢复正在执行中，请勿重复提交")
        async with backup_import_lock:
            if (
                any(
                    run.status in {"running", "waiting_for_human"}
                    or (run.task and not run.task.done())
                    or bool(getattr(run, "persist_inflight", False))
                    for run in orchestrator.active_runs.values()
                )
                or orchestrator.has_running_subagents()
                or bool(source_runner.list_active_executions())
            ):
                raise HTTPException(status_code=409, detail="仍有任务或源码脚本正在执行中，请等待结束或停止后再导入备份")
            try:
                res = await asyncio.to_thread(
                    import_encrypted_backup,
                    store,
                    bundle=payload.bundle,
                    password=payload.password,
                    mode=payload.mode,
                )
                llm_gw.key_pool.clear_all() if hasattr(llm_gw.key_pool, "clear_all") else None
                auth.invalidate_session_cache()
                for rid, rstate in list(orchestrator.active_runs.items()):
                    if (
                        rstate.status not in {"running", "waiting_for_human"}
                        and not (rstate.task and not rstate.task.done())
                        and not getattr(rstate, "persist_inflight", False)
                    ):
                        orchestrator.active_runs.pop(rid, None)
                await orchestrator.clear_inactive_subagents()
                return res
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except BackupRestoreError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.get("/api/site-health")
    async def site_health_list(site: str = "", kind: str = "", limit: int = 100) -> dict[str, Any]:
        stats = await asyncio.to_thread(
            store.list_site_resource_stats,
            site=site,
            kind=kind,
            limit=limit,
        )
        return {"stats": stats}

    @router.get("/remote-action/{token}")
    async def remote_action_page(token: str) -> Response:
        state = remote_approval.inspect_pending_state(token, orchestrator)
        page_html = render_mobile_approval_html(token, state)
        return Response(
            content=page_html,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            },
        )

    @router.post("/api/public/remote-action/{token}")
    async def remote_action_submit(
        token: str,
        request: Request,
        x_remote_confirm: str = Header(default=""),
    ) -> dict[str, Any]:
        ip = request_ip(request)
        if not remote_approval.check_rate_limit(ip):
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
        if x_remote_confirm.strip() != "1":
            remote_approval.record_failure(ip)
            raise HTTPException(status_code=400, detail="缺少交互确认请求头")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {}
        try:
            return await remote_approval.submit_action(
                token,
                body,
                orchestrator=orchestrator,
                store=store,
                client_ip=ip,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/public/feishu/callback")
    async def feishu_card_callback(request: Request) -> JSONResponse:
        ip = request_ip(request)
        if not remote_approval.check_rate_limit(ip, bucket="feishu"):
            return JSONResponse({"detail": "请求过于频繁，请稍后再试"}, status_code=429)
        content_len = request.headers.get("content-length") or ""
        if content_len.isdigit() and int(content_len) > 1024 * 1024:
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
        raw_body = await request.body()
        if len(raw_body) > 1024 * 1024:
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
        cfg = store.get_notification_settings(include_secrets=True)
        status_code, resp_body = await feishu_callback.handle_http_callback(
            raw_body,
            dict(request.headers),
            cfg,
            client_ip=ip,
        )
        return JSONResponse(resp_body, status_code=status_code)

    @router.post("/api/system/yescaptcha/test")
    async def yescaptcha_test(payload: YesCaptchaTestPayload | None = None) -> dict[str, Any]:
        settings = store.get_settings()
        try:
            # Explicit `api_base` (including `""`) follows the exact same normalization rule as `PUT /api/system/settings`
            # (`""` -> DEFAULT_API_BASE). Omitting `api_base` tests the currently stored endpoint.
            if payload is not None and payload.api_base is not None:
                target_base = normalize_api_base(payload.api_base)
            else:
                target_base = normalize_api_base(str(settings.get("yescaptcha_api_base") or DEFAULT_API_BASE))

            supplied_key = (payload.client_key or "").strip() if payload and payload.client_key is not None else ""
            if supplied_key:
                raw_key = supplied_key
            else:
                stored_key = store.get_yescaptcha_client_key()
                if not stored_key:
                    if settings.get("yescaptcha_key_status") == "corrupted":
                        raise YesCaptchaError(
                            "已保存的 YesCaptcha 密钥无法解密（主密钥可能已变更），请先清除或重新填写 clientKey"
                        )
                    raise YesCaptchaError("尚未配置 YesCaptcha clientKey")
                bound_base = store.get_yescaptcha_key_api_base()
                if bound_base and target_base != bound_base:
                    raise YesCaptchaError(
                        "已保存的 clientKey 仅绑定原服务地址；测试其他 API Base 时请单独输入 clientKey"
                    )
                raw_key = stored_key

            client = YesCaptchaClient(
                client_key=raw_key,
                api_base=target_base,
            )
            return await client.get_balance()
        except (ValueError, YesCaptchaError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/system/notifications")
    async def get_notifications() -> dict[str, Any]:
        return {
            "notifications": store.get_notification_settings(include_secrets=False),
            "feishu_ws_status": feishu_ws.status(),
        }

    @router.put("/api/system/notifications")
    async def update_notifications(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            updated = store.update_notification_settings(patch)
        except (ValueError, NotificationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await feishu_ws.reconcile()
        return {"notifications": updated, "feishu_ws_status": feishu_ws.status()}

    @router.post("/api/system/notifications/feishu/reconnect")
    async def reconnect_feishu_ws() -> dict[str, Any]:
        await feishu_ws.stop()
        await feishu_ws.reconcile()
        return {"ok": True, "feishu_ws_status": feishu_ws.status()}

    @router.post("/api/system/notifications/test")
    async def test_notifications(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await orchestrator.notifier.send_test(payload or None)
        except (ValueError, NotificationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/system/audit-logs")
    async def get_audit_logs(
        category: str = "",
        action: str = "",
        q: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.list_audit_logs,
            category=category,
            action=action,
            query=q,
            limit=limit,
            offset=offset,
        )

    # --- System Watchdog Policy & Redacted Ledger (Auth-protected; never exposed to model tools) ---
    @router.get("/api/system/watchdog/status")
    async def get_watchdog_status() -> dict[str, Any]:
        return await asyncio.to_thread(watchdog.status)

    @router.put("/api/system/watchdog/config")
    async def update_watchdog_config(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(watchdog.update_config, patch, actor="host_api")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/system/watchdog/ledger")
    async def get_watchdog_ledger(
        direction: str = "",
        action: str = "",
        rule_id: str = "",
        run_id: str = "",
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            watchdog.list_ledger,
            direction=direction,
            action=action,
            rule_id=rule_id,
            run_id=run_id,
            query=q,
            limit=limit,
            offset=offset,
        )

    @router.post("/api/system/docker/up")
    async def docker_up(build: bool = False) -> dict[str, Any]:
        return await docker_mgr.compose_up(build=build)

    # --- On-Demand Runtimes (Camoucat Browser + REA, persisted in data/ volumes, never baked into images) ---
    @router.get("/api/system/camoucat/status")
    async def camoucat_status() -> dict[str, Any]:
        return await camoucat_provisioner.status_async()

    @router.post("/api/system/camoucat/install")
    async def camoucat_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return camoucat_provisioner.start_install(version_tag=ver, mode=mode)

    @router.post("/api/system/camoucat/repair")
    async def camoucat_repair() -> dict[str, Any]:
        return await camoucat_provisioner.repair_async()

    @router.get("/api/system/chrome/status")
    async def chrome_status() -> dict[str, Any]:
        return await chrome_provisioner.status_async()

    @router.post("/api/system/chrome/install")
    async def chrome_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        try:
            return chrome_provisioner.start_install(version_tag=ver, mode=mode)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/system/chrome/repair")
    async def chrome_repair() -> dict[str, Any]:
        return await chrome_provisioner.repair_async()

    @router.get("/api/system/rea/status")
    async def rea_status() -> dict[str, Any]:
        return await rea_provisioner.status_async()

    @router.post("/api/system/rea/install")
    async def rea_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return rea_provisioner.start_install(target_version=ver, mode=mode)

    @router.post("/api/system/rea/repair")
    async def rea_repair() -> dict[str, Any]:
        return await rea_provisioner.repair_async()

    @router.get("/api/system/app/version")
    async def app_version() -> dict[str, Any]:
        return app_updater.status()

    @router.get("/api/system/changelog")
    async def system_changelog() -> dict[str, Any]:
        st = app_updater.status()
        # Prefer the active code root so a hot-updated release ships its own changelog.
        root = Path(st.get("active_code_root") or PROJECT_ROOT)
        data = read_changelog(root)
        if not data["available"] and root != PROJECT_ROOT:
            data = read_changelog(PROJECT_ROOT)
        data["current"] = st.get("current_version", "")
        return data

    @router.post("/api/system/app/check-update")
    async def app_check_update() -> dict[str, Any]:
        return await app_updater.check_update_async()

    @router.post("/api/system/app/update")
    async def app_apply_update(payload: AppUpdatePayload | None = None) -> dict[str, Any]:
        tag = payload.tag if payload else ""
        force = payload.force if payload else False
        try:
            return app_updater.start_update(tag=tag, force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/system/app/rollback")
    async def app_rollback(payload: AppRollbackPayload | None = None) -> dict[str, Any]:
        force = payload.force if payload else False
        try:
            return app_updater.start_rollback(force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/system/runtimes/check-updates")
    async def runtimes_check_updates() -> dict[str, Any]:
        app_st, cf, rea, chrome = await asyncio.gather(
            app_updater.check_update_async(),
            camoucat_provisioner.check_update_async(),
            rea_provisioner.check_update_async(),
            chrome_provisioner.check_update_async(),
        )
        return {"app": app_st, "camoucat": cf, "rea": rea, "chrome": chrome}

    @router.get("/api/system/rea/log")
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

    # --- Opt-in REA extended analyzer toolchain (downloaded only after enabling) ---
    @router.get("/api/system/rea/tools/status")
    async def rea_tools_status() -> dict[str, Any]:
        return await rea_tools_provisioner.status_async()

    @router.post("/api/system/rea/tools/enable")
    async def rea_tools_enable() -> dict[str, Any]:
        store.update_settings({"rea_extended_tools": True})
        rea_tools_provisioner.start_install()
        return await rea_tools_provisioner.status_async()

    @router.post("/api/system/rea/tools/disable")
    async def rea_tools_disable() -> dict[str, Any]:
        store.update_settings({"rea_extended_tools": False})
        return await rea_tools_provisioner.remove_async()

    @router.post("/api/system/rea/tools/repair")
    async def rea_tools_repair() -> dict[str, Any]:
        store.update_settings({"rea_extended_tools": True})
        rea_tools_provisioner.start_install(force=True)
        return await rea_tools_provisioner.status_async()

    # --- Overview (首页统计) ---
    @router.get("/api/overview")
    async def overview() -> dict[str, Any]:
        counts = await asyncio.to_thread(store.overview_counts)
        return {
            **counts,
            "app_version": read_app_version(),
            "generated_at": time.time(),
        }

    return router

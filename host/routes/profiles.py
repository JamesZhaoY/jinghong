"""Visual Browser Profiles Manager API routes."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from ..agent_orchestrator import (
    make_browser_session_key,
    normalize_browser_id,
    parse_browser_session_key,
)
from ..browser_profiles_service import (
    capture_profile_state,
    clone_profile,
    export_cookies_format,
    get_enriched_profile,
    import_profile_cookies,
    list_enriched_profiles_with_facets,
    mark_profile_used,
    update_profile_meta,
)
from ._ctx import AppContext


class _ProfilePatchPayload(BaseModel):
    name: str | None = None
    site: str | None = None
    engine: str | None = None
    proxy_region: str | None = None
    proxy_id: str | None = None
    vault_entry_id: str | None = None
    mail_email: str | None = None
    locale: str | None = None
    timezone: str | None = None
    notes: str | None = None
    tags: list[str] | None = None
    fingerprint: dict[str, Any] | None = None


class _ProfileClonePayload(BaseModel):
    name: str = ""
    include_cookies: bool = True


class _ProfileCookiesImportPayload(BaseModel):
    content: str
    format: str = "auto"
    merge: bool = True


class _ProfileCookiesExportPayload(BaseModel):
    format: str = "json"


class _ProfileCapturePayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""


class _ProfileLaunchPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    use_proxy: bool | None = None
    reset: bool = True


def _safe_filename_slug(name: str, fallback: str = "profile") -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._-")
    return (slug[:48] or fallback)


def _resolve_session_target(
    session_id: str = "", run_id: str = "", browser_id: str = ""
) -> tuple[str, str, str]:
    rid = (run_id or "").strip()
    bid = normalize_browser_id(browser_id) if (browser_id or "").strip() else ""
    sid = (session_id or "").strip() or (make_browser_session_key(rid, bid or "default") if rid else "default")
    parsed_rid, parsed_bid = parse_browser_session_key(sid)
    eff_rid = rid or (parsed_rid if parsed_rid and parsed_rid != "default" else "")
    eff_bid = bid or parsed_bid or "default"
    return sid, eff_rid, eff_bid


def build_profiles_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    docker_mgr = ctx.docker_mgr
    orchestrator = ctx.orchestrator

    @router.get("/api/browser-profiles/enriched")
    async def browser_profiles_enriched_list(
        site: str = "", tag: str = "", q: str = ""
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            list_enriched_profiles_with_facets,
            store,
            site=site,
            tag=tag,
            query=q,
        )

    @router.get("/api/browser-profiles/{profile_id}")
    async def browser_profiles_get_one(profile_id: str) -> dict[str, Any]:
        prof = await asyncio.to_thread(get_enriched_profile, store, profile_id, include_state=False)
        if not prof:
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"profile": prof}

    @router.patch("/api/browser-profiles/{profile_id}")
    async def browser_profiles_patch(
        profile_id: str, payload: _ProfilePatchPayload
    ) -> dict[str, Any]:
        patch_data = payload.model_dump(exclude_unset=True)
        try:
            prof = await asyncio.to_thread(update_profile_meta, store, profile_id, patch_data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not prof:
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"profile": prof}

    @router.post("/api/browser-profiles/{profile_id}/clone")
    async def browser_profiles_clone(
        profile_id: str, payload: _ProfileClonePayload | None = None
    ) -> dict[str, Any]:
        req = payload or _ProfileClonePayload()
        try:
            prof = await asyncio.to_thread(
                clone_profile,
                store,
                profile_id,
                new_name=req.name,
                include_cookies=req.include_cookies,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not prof:
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"profile": prof}

    @router.post("/api/browser-profiles/{profile_id}/cookies/import")
    async def browser_profiles_cookies_import(
        profile_id: str, payload: _ProfileCookiesImportPayload
    ) -> dict[str, Any]:
        try:
            res = await asyncio.to_thread(
                import_profile_cookies,
                store,
                profile_id,
                payload.content,
                fmt=payload.format,
                merge=payload.merge,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not res:
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"profile": res["profile"], "imported_count": int(res["imported_count"])}

    @router.post("/api/browser-profiles/{profile_id}/cookies/export")
    async def browser_profiles_cookies_export(
        profile_id: str,
        response: Response,
        payload: _ProfileCookiesExportPayload | None = None,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        req = payload or _ProfileCookiesExportPayload()
        fmt = (req.format or "json").strip().lower()
        try:
            prof = await asyncio.to_thread(get_enriched_profile, store, profile_id, include_state=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not prof:
            raise HTTPException(status_code=404, detail="环境档案不存在")

        storage_state = prof.get("storage_state") if isinstance(prof.get("storage_state"), dict) else {"cookies": [], "origins": []}
        try:
            content, _media_type = export_cookies_format(storage_state, fmt=fmt)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cookies = storage_state.get("cookies") if isinstance(storage_state.get("cookies"), list) else []
        ext = "txt" if fmt == "netscape" else "json"
        slug = _safe_filename_slug(str(prof.get("name") or ""), fallback=prof["id"])
        filename = f"{slug}_{prof['id']}_cookies.{ext}"

        await asyncio.to_thread(
            store.log_audit,
            "browser_profile",
            "export_cookies",
            {"profile_id": prof["id"], "format": fmt, "cookie_count": len(cookies)},
        )
        return {
            "format": fmt,
            "filename": filename,
            "content": content,
            "cookie_count": len(cookies),
        }

    @router.post("/api/browser-profiles/{profile_id}/capture")
    async def browser_profiles_capture(
        profile_id: str, payload: _ProfileCapturePayload | None = None
    ) -> dict[str, Any]:
        req = payload or _ProfileCapturePayload()
        existing = await asyncio.to_thread(get_enriched_profile, store, profile_id, include_state=False)
        if not existing:
            raise HTTPException(status_code=404, detail="环境档案不存在")

        sid, _eff_rid, _eff_bid = _resolve_session_target(req.session_id, req.run_id, req.browser_id)
        try:
            exported = await docker_mgr.sandbox_rpc("POST", "browser/storage-state", json_body={"session_id": sid})
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"导出当前浏览器会话状态失败：{exc}") from exc

        exported_dict = exported if isinstance(exported, dict) else {}
        storage_state = (
            exported_dict.get("storage_state")
            if isinstance(exported_dict.get("storage_state"), dict)
            else {"cookies": [], "origins": []}
        )
        fingerprint = (
            dict(exported_dict["fingerprint"])
            if isinstance(exported_dict.get("fingerprint"), dict) and exported_dict.get("fingerprint")
            else None
        )
        locale = str(exported_dict.get("locale") or "").strip()
        tz = str(exported_dict.get("timezone_id") or exported_dict.get("timezone") or "").strip()
        captured_site = ""
        if exported_dict.get("current_url"):
            try:
                captured_site = (urlsplit(str(exported_dict["current_url"])).hostname or "").strip().lower()
            except Exception:
                captured_site = ""

        try:
            updated = await asyncio.to_thread(
                capture_profile_state,
                store,
                profile_id,
                storage_state=storage_state,
                fingerprint=fingerprint,
                locale=locale,
                timezone=tz,
                site=captured_site,
                session_id=sid,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"profile": updated, "session_id": sid, "cookie_count": updated["cookie_count"]}

    @router.post("/api/browser-profiles/{profile_id}/launch")
    async def browser_profiles_launch(
        profile_id: str, payload: _ProfileLaunchPayload | None = None
    ) -> dict[str, Any]:
        req = payload or _ProfileLaunchPayload()
        try:
            prof = await asyncio.to_thread(get_enriched_profile, store, profile_id, include_state=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not prof:
            raise HTTPException(status_code=404, detail="环境档案不存在")

        sid, eff_rid, eff_bid = _resolve_session_target(req.session_id, req.run_id, req.browser_id)
        prof_engine = str(prof.get("engine") or "chrome").strip().lower()
        if prof_engine not in ("chrome", "camoucat"):
            prof_engine = "chrome"

        bound_proxy_id = str(prof.get("proxy_id") or "").strip()
        prof_region = str(prof.get("proxy_region") or "any").strip().lower()
        wants_proxy = (
            req.use_proxy
            if req.use_proxy is not None
            else bool(bound_proxy_id or (prof_region and prof_region != "any"))
        )

        proxy_url = ""
        geo_profile: dict[str, Any] = {}
        if wants_proxy:
            slot_id = 1
            if orchestrator is not None and hasattr(orchestrator, "get_slot_id_for_session"):
                slot_id = int(orchestrator.get_slot_id_for_session(sid, run_id=eff_rid) or 1)
            alloc_kw: dict[str, Any] = {
                "slot_id": slot_id,
                "owner_run_id": eff_rid,
                "session_key": sid,
            }
            if bound_proxy_id:
                alloc_kw["proxy_id"] = bound_proxy_id
            if prof_region and prof_region != "any":
                alloc_kw["region"] = prof_region
            if prof.get("site"):
                alloc_kw["target_site"] = str(prof["site"])
            try:
                alloc = await docker_mgr.allocate_working_slot(**alloc_kw)
                slot = alloc.get("slot") if isinstance(alloc, dict) and isinstance(alloc.get("slot"), dict) else {}
                proxy_url = str(slot.get("proxy_url") or "")
                geo_profile = dict(slot.get("geo_profile") or {})
                if slot_id > 0 and orchestrator is not None and hasattr(orchestrator, "register_session_slot"):
                    orchestrator.register_session_slot(sid, slot_id, run_id=eff_rid, slot_info=slot)
            except Exception as exc:
                if req.use_proxy is True or bound_proxy_id:
                    raise HTTPException(status_code=400, detail=f"分配代理通道失败：{exc}") from exc
                proxy_url = ""
                geo_profile = {}
                if orchestrator is not None and hasattr(orchestrator, "register_direct_browser"):
                    orchestrator.register_direct_browser(sid, run_id=eff_rid, browser_id=eff_bid)
        else:
            if orchestrator is not None and hasattr(orchestrator, "register_direct_browser"):
                orchestrator.register_direct_browser(sid, run_id=eff_rid, browser_id=eff_bid)

        profile_filled_geo = False
        if prof.get("locale") and not geo_profile.get("locale"):
            geo_profile["locale"] = str(prof["locale"])
            profile_filled_geo = True
        if prof.get("timezone") and not geo_profile.get("timezone"):
            geo_profile["timezone"] = str(prof["timezone"])
            profile_filled_geo = True
        if profile_filled_geo and not str(geo_profile.get("ip") or "").strip():
            geo_profile.setdefault("source", "profile")

        sys_settings = await asyncio.to_thread(store.get_settings)
        merged_fp: dict[str, Any] = (
            dict(prof["fingerprint"]) if isinstance(prof.get("fingerprint"), dict) else {}
        )
        if prof_engine == "chrome" and not str(merged_fp.get("os") or "").strip():
            eff_chrome_os = str(sys_settings.get("default_chrome_os") or "windows").strip().lower()
            merged_fp["os"] = eff_chrome_os if eff_chrome_os in ("windows", "linux", "macos") else "windows"

        prof_humanize = merged_fp.get("humanize")
        if isinstance(prof_humanize, str) and prof_humanize.strip().lower() in ("off", "balanced", "strict"):
            eff_humanize = prof_humanize.strip().lower()
        elif isinstance(prof_humanize, bool):
            eff_humanize = "balanced" if prof_humanize else "off"
        else:
            sys_hz = str(sys_settings.get("humanize_default") or "").strip().lower()
            eff_humanize = sys_hz if sys_hz in ("off", "balanced", "strict") else "balanced"

        start_body: dict[str, Any] = {
            "session_id": sid,
            "run_id": eff_rid,
            "browser_id": eff_bid,
            "proxy_url": proxy_url,
            "geo_profile": geo_profile,
            "capture_id": f"{eff_rid}_{eff_bid}" if eff_rid else sid,
            "block_heavy_media": bool(sys_settings.get("block_heavy_media_default", False)),
            "block_trackers": bool(sys_settings.get("proxy_block_trackers", False)),
            "reset": bool(req.reset),
            "browser_engine": prof_engine,
            "profile_id": prof["id"],
            "storage_state": prof.get("storage_state") or {"cookies": [], "origins": []},
            "humanize": eff_humanize,
        }
        if merged_fp:
            start_body["fingerprint"] = merged_fp

        try:
            res = await docker_mgr.sandbox_rpc("POST", "browser/start", json_body=start_body)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"启动浏览器环境失败：{exc}") from exc

        actual_sid = str(res.get("session_id") or sid) if isinstance(res, dict) else sid
        await asyncio.to_thread(mark_profile_used, store, prof["id"])
        await asyncio.to_thread(
            store.log_audit,
            "browser_profile",
            "launch",
            {
                "profile_id": prof["id"],
                "engine": prof_engine,
                "session_id": actual_sid,
                "proxy_id": bound_proxy_id,
            },
        )
        if eff_rid and orchestrator is not None and hasattr(orchestrator, "mark_browser_opened"):
            orchestrator.mark_browser_opened(eff_rid, eff_bid, session_id=actual_sid, engine=prof_engine)

        return {
            "launched": True,
            "session_id": actual_sid,
            "profile_id": prof["id"],
            "engine": prof_engine,
            "result": res,
        }

    return router

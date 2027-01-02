"""Live browser network inspector API routes."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..network_inspector import (
    build_curl_snippet,
    build_httpx_snippet,
    build_reverse_prompt,
    fetch_live_network_entries,
    resolve_network_session_id,
)
from ._ctx import AppContext


class NetworkExportSnippetPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    entry_index: int = Field(..., ge=0)
    format: Literal["curl", "httpx"] = "curl"


class NetworkReversePromptPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    entry_index: int = Field(..., ge=0)
    goal: str = ""


def _collect_orchestrator_cvvs(ctx: AppContext, eff_rid: str, eff_bid: str) -> list[tuple[str, str]]:
    orch = getattr(ctx, "orchestrator", None)
    if not eff_rid or orch is None:
        return []
    getter = getattr(orch, "_get_all_cvv_scrubbers", None)
    if not callable(getter):
        return []
    try:
        pairs = getter((eff_rid, eff_bid))
        return [(str(k), str(v)) for k, v in (pairs or ())]
    except Exception:
        return []


def build_network_inspector_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    docker_mgr = ctx.docker_mgr
    store = ctx.store
    watchdog = ctx.watchdog

    @router.get("/api/browser/network")
    async def browser_network_list(
        session_id: str = "",
        run_id: str = "",
        browser_id: str = "",
        q: str = "",
        method: str = "",
        status_code: int = 0,
        body_q: str = "",
        skip_static: bool = True,
        resource_type: str = "",
        limit: int = Query(default=60, ge=1, le=200),
        entry_index: int | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        sid, eff_rid, eff_bid = resolve_network_session_id(session_id, run_id, browser_id)
        extra_pairs = _collect_orchestrator_cvvs(ctx, eff_rid, eff_bid)
        return await fetch_live_network_entries(
            docker_mgr,
            store,
            watchdog,
            session_id=sid,
            url_keyword=q,
            method=method,
            status_code=status_code,
            body_keyword=body_q,
            skip_static=skip_static,
            resource_type=resource_type,
            limit=limit,
            entry_index=entry_index,
            extra_secret_pairs=extra_pairs,
        )

    @router.post("/api/browser/network/export-snippet")
    async def browser_network_export_snippet(payload: NetworkExportSnippetPayload) -> dict[str, Any]:
        sid, eff_rid, eff_bid = resolve_network_session_id(
            payload.session_id,
            payload.run_id,
            payload.browser_id,
        )
        extra_pairs = _collect_orchestrator_cvvs(ctx, eff_rid, eff_bid)
        res = await fetch_live_network_entries(
            docker_mgr,
            store,
            watchdog,
            session_id=sid,
            skip_static=False,
            limit=1,
            entry_index=payload.entry_index,
            extra_secret_pairs=extra_pairs,
        )
        if not res.get("active"):
            raise HTTPException(
                status_code=409,
                detail=str(res.get("message") or "当前没有运行中的浏览器实例"),
            )
        detail = res.get("detail")
        if not isinstance(detail, dict):
            raise HTTPException(status_code=404, detail="未找到指定的网络请求记录")

        snippet = (
            build_httpx_snippet(detail)
            if payload.format == "httpx"
            else build_curl_snippet(detail)
        )
        return {
            "format": payload.format,
            "snippet": snippet,
            "summary": {
                "entry_index": detail["entry_index"],
                "method": detail["method"],
                "url": detail["url"],
                "status": detail["status"],
                "mime_type": detail.get("mime_type", ""),
                "resource_type": detail.get("resource_type", "other"),
            },
        }

    @router.post("/api/browser/network/reverse-prompt")
    async def browser_network_reverse_prompt(payload: NetworkReversePromptPayload) -> dict[str, Any]:
        sid, eff_rid, eff_bid = resolve_network_session_id(
            payload.session_id,
            payload.run_id,
            payload.browser_id,
        )
        extra_pairs = _collect_orchestrator_cvvs(ctx, eff_rid, eff_bid)
        res = await fetch_live_network_entries(
            docker_mgr,
            store,
            watchdog,
            session_id=sid,
            skip_static=False,
            limit=1,
            entry_index=payload.entry_index,
            extra_secret_pairs=extra_pairs,
        )
        if not res.get("active"):
            raise HTTPException(
                status_code=409,
                detail=str(res.get("message") or "当前没有运行中的浏览器实例"),
            )
        detail = res.get("detail")
        if not isinstance(detail, dict):
            raise HTTPException(status_code=404, detail="未找到指定的网络请求记录")

        prompt = build_reverse_prompt(detail, session_id=sid, user_goal=payload.goal)
        return {
            "prompt": prompt,
            "summary": f"{detail['method']} {detail['url']} ({detail['status']})",
            "url": detail["url"],
            "method": detail["method"],
            "status": detail["status"],
            "entry_index": detail["entry_index"],
        }

    return router

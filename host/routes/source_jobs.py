"""FastAPI router for Source Library Cron Scheduling & Batch Concurrent Jobs."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from ..cron_expr import describe_cron, preview_cron_runs, validate_cron_expression
from ..source_batch_jobs import (
    SourceBatchCoordinator,
    get_source_cron_state,
    update_source_cron,
)
from ..state_db import RedactionUnavailable
from ._ctx import AppContext


class SourceCronPreviewPayload(BaseModel):
    cron_expr: str
    tz_name: str = "UTC"
    count: int = Field(default=5, ge=1, le=50)


class SourceCronUpdatePayload(BaseModel):
    enabled: bool
    cron_expr: str = ""
    tz_name: str = "UTC"
    interval_min: int = 0
    params: dict[str, Any] | None = None


class SourceBatchItemPayload(BaseModel):
    label: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    mail_email: str = ""


class SourceBatchMailSelectPayload(BaseModel):
    count: int = 5
    tag: str = ""
    provider: str = "any"
    exclude_site: str | bool = ""
    site: str = ""
    domain: str = ""


class SourceBatchCreatePayload(BaseModel):
    concurrency: int = 3
    items: list[SourceBatchItemPayload] | None = None
    mail_auto_select: SourceBatchMailSelectPayload | None = None
    base_params: dict[str, Any] = Field(default_factory=dict)
    use_proxy: bool | None = None
    proxy_region: str | None = None
    use_mail: bool | None = None
    mail_provider: str | None = None
    mail_domain: str | None = None
    auto_save_vault: bool = False
    timeout_sec: float = 300.0
    vault_ids: list[str] | None = None


def build_source_jobs_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    local_coord: SourceBatchCoordinator | None = None

    def _get_coordinator() -> SourceBatchCoordinator:
        nonlocal local_coord
        coord = getattr(ctx, "source_batch", None)
        if coord is not None:
            return coord
        if local_coord is None:
            local_coord = SourceBatchCoordinator(ctx.store, ctx.source_runner)
            try:
                setattr(ctx, "source_batch", local_coord)
            except Exception:
                pass
        return local_coord

    # --- Cron Scheduling ---
    @router.post("/api/sources/cron/preview")
    async def sources_cron_preview(payload: SourceCronPreviewPayload) -> dict[str, Any]:
        tz_name = (payload.tz_name or "UTC").strip() or "UTC"
        try:
            normalized = validate_cron_expression(payload.cron_expr)
            next_runs = preview_cron_runs(normalized, count=payload.count, tz_name=tz_name)
            description = describe_cron(normalized)
        except ValueError as exc:
            return {
                "valid": False,
                "normalized": "",
                "description": "",
                "next_runs": [],
                "tz_name": tz_name,
                "error": str(exc),
            }
        return {
            "valid": True,
            "normalized": normalized,
            "description": description,
            "next_runs": next_runs,
            "tz_name": tz_name,
        }

    @router.get("/api/sources/{source_id}/cron")
    async def sources_cron_get(source_id: str) -> dict[str, Any]:
        state = await asyncio.to_thread(get_source_cron_state, store, source_id)
        if not state:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"cron": state}

    @router.put("/api/sources/{source_id}/cron")
    async def sources_cron_update(source_id: str, payload: SourceCronUpdatePayload) -> dict[str, Any]:
        try:
            updated = await asyncio.to_thread(
                update_source_cron,
                store,
                source_id,
                enabled=payload.enabled,
                cron_expr=payload.cron_expr,
                tz_name=payload.tz_name,
                interval_min=payload.interval_min,
                params=payload.params,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="源码不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"source": updated}

    # --- Batch Concurrent Jobs ---
    @router.get("/api/sources/batch-jobs")
    async def sources_batch_list(source_id: str = "", limit: int = 30) -> dict[str, Any]:
        coord = _get_coordinator()
        jobs = await asyncio.to_thread(coord.list_jobs, source_id=source_id, limit=limit)
        return {"jobs": jobs}

    @router.post("/api/sources/{source_id}/batch-jobs")
    async def sources_batch_create(source_id: str, payload: SourceBatchCreatePayload) -> dict[str, Any]:
        coord = _get_coordinator()
        raw_items = [it.model_dump() for it in payload.items] if payload.items is not None else None
        raw_mail_sel = payload.mail_auto_select.model_dump() if payload.mail_auto_select is not None else None
        try:
            job = await coord.create_and_start_job(
                source_id,
                concurrency=payload.concurrency,
                items=raw_items,
                mail_auto_select=raw_mail_sel,
                base_params=payload.base_params,
                use_proxy=payload.use_proxy,
                proxy_region=payload.proxy_region,
                use_mail=payload.use_mail,
                mail_provider=payload.mail_provider,
                mail_domain=payload.mail_domain,
                auto_save_vault=payload.auto_save_vault,
                timeout_sec=payload.timeout_sec,
                vault_ids=payload.vault_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="源码不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"job": job}

    @router.get("/api/sources/batch-jobs/{job_id}")
    async def sources_batch_detail(job_id: str) -> dict[str, Any]:
        coord = _get_coordinator()
        detail = await asyncio.to_thread(coord.get_job_detail, job_id)
        if not detail:
            raise HTTPException(status_code=404, detail="批量作业不存在")
        job, items = detail
        return {"job": job, "items": items}

    @router.post("/api/sources/batch-jobs/{job_id}/cancel")
    async def sources_batch_cancel(job_id: str) -> dict[str, Any]:
        coord = _get_coordinator()
        try:
            job = await coord.cancel_job(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="批量作业不存在") from exc
        return {"job": job}

    @router.post("/api/sources/batch-jobs/{job_id}/retry-failed")
    async def sources_batch_retry_failed(job_id: str) -> dict[str, Any]:
        coord = _get_coordinator()
        try:
            new_job = await coord.retry_failed_items(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="批量作业不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"job": new_job}

    @router.get("/api/sources/batch-jobs/{job_id}/export")
    async def sources_batch_export(job_id: str) -> Response:
        coord = _get_coordinator()
        try:
            filename, csv_text = await asyncio.to_thread(coord.export_job_csv, job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="批量作业不存在") from exc
        except RedactionUnavailable as exc:
            raise HTTPException(status_code=503, detail="凭据脱敏保护当前不可用，已阻止明文导出") from exc
        return Response(
            content=csv_text.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    return router

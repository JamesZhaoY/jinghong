"""HTTP API routes for the Account Asset Ledger and custom template export."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from ..asset_ledger import (
    ALLOWED_EXPORT_FIELDS,
    ALLOWED_IMPORT_FIELDS,
    DEFAULT_EXPORT_TEMPLATES,
    DEFAULT_IMPORT_TEMPLATES,
    EXPORT_FIELD_SPECS,
    MAX_PREVIEW_ROWS,
    SECRET_EXPORT_FIELDS,
    import_ledger_assets,
    list_ledger_assets,
    list_ledger_sites,
    normalize_output_format,
    preview_ledger_import,
    render_ledger_export,
    template_uses_secrets,
    validate_export_template,
)
from ..auth import verify_password
from ._ctx import AppContext


class LedgerExportPreviewPayload(BaseModel):
    asset_keys: list[str] | None = None
    site: str = ""
    status: str = ""
    q: str = ""
    has_profile: bool | None = None
    has_totp: bool | None = None
    template: str = "{{email}}----{{password}}"
    format: str = "text"
    include_header: bool = False


class LedgerExportPayload(LedgerExportPreviewPayload):
    password: str = Field(default="", max_length=512)


class LedgerImportPayload(BaseModel):
    content: str = Field(..., min_length=1, max_length=2_200_000)
    format: str = "auto"
    template: str = ""
    default_site: str = ""
    default_status: str = "active"
    on_conflict: str = "skip"


def _set_no_store_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"


def _requires_password_for_secrets(auth: Any) -> bool:
    if auth is None:
        return False
    try:
        return bool(auth.has_account()) and not bool(auth.is_public("/api/ledger/export"))
    except Exception:
        return False


def _verify_admin_password(auth: Any, password: str) -> bool:
    if not password:
        return False
    if hasattr(auth, "verify_admin_password") and callable(auth.verify_admin_password):
        return bool(auth.verify_admin_password(password))
    try:
        sec = auth._secrets() if hasattr(auth, "_secrets") else {}
    except Exception:
        return False
    if not isinstance(sec, dict):
        return False
    auth_record = sec.get("auth")
    if not isinstance(auth_record, dict) or not auth_record.get("hash"):
        return False
    return verify_password(password, auth_record)


def build_asset_ledger_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    auth = ctx.auth

    @router.get("/api/ledger/sites")
    async def ledger_list_sites(response: Response) -> dict[str, Any]:
        _set_no_store_headers(response)
        sites = await asyncio.to_thread(list_ledger_sites, store)
        return {"sites": sites}

    @router.get("/api/ledger/assets")
    async def ledger_list_assets(
        response: Response,
        site: str = "",
        status: str = "",
        q: str = "",
        has_profile: bool | None = None,
        has_totp: bool | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        _set_no_store_headers(response)
        result = await asyncio.to_thread(
            list_ledger_assets,
            store,
            site=site,
            status=status,
            query=q,
            has_profile=has_profile,
            has_totp=has_totp,
            limit=limit,
            offset=offset,
        )
        return {
            "assets": result["assets"],
            "total": result["total"],
            "templates": DEFAULT_EXPORT_TEMPLATES,
            "import_templates": DEFAULT_IMPORT_TEMPLATES,
            "allowed_fields": list(ALLOWED_EXPORT_FIELDS),
            "allowed_import_fields": list(ALLOWED_IMPORT_FIELDS),
            "secret_fields": list(SECRET_EXPORT_FIELDS),
            "field_specs": EXPORT_FIELD_SPECS,
            "requires_password_for_secrets": _requires_password_for_secrets(auth),
        }

    @router.post("/api/ledger/export/preview")
    async def ledger_export_preview(
        payload: LedgerExportPreviewPayload,
        response: Response,
    ) -> dict[str, Any]:
        _set_no_store_headers(response)
        try:
            validate_export_template(payload.template)
            result = await asyncio.to_thread(
                render_ledger_export,
                store,
                asset_keys=payload.asset_keys,
                site=payload.site,
                status=payload.status,
                query=payload.q,
                has_profile=payload.has_profile,
                has_totp=payload.has_totp,
                template=payload.template,
                output_format=payload.format,
                mask_secrets=True,
                include_header=payload.include_header,
                max_rows=MAX_PREVIEW_ROWS,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return result

    @router.post("/api/ledger/export")
    async def ledger_export(
        payload: LedgerExportPayload,
        response: Response,
    ) -> dict[str, Any]:
        _set_no_store_headers(response)
        try:
            fields = validate_export_template(payload.template)
            fmt = normalize_output_format(payload.format)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        includes_secrets = template_uses_secrets(fields)
        if includes_secrets and _requires_password_for_secrets(auth):
            ok = await asyncio.to_thread(_verify_admin_password, auth, payload.password)
            if not ok:
                await asyncio.to_thread(
                    store.log_audit,
                    "asset_ledger",
                    "export_denied",
                    {
                        "site": payload.site,
                        "format": fmt,
                        "fields": fields,
                        "includes_secrets": True,
                        "reason": "invalid_password" if payload.password else "missing_password",
                    },
                )
                raise HTTPException(
                    status_code=403,
                    detail="导出包含敏感字段，请提供正确的管理员密码进行二次验证",
                )

        try:
            result = await asyncio.to_thread(
                render_ledger_export,
                store,
                asset_keys=payload.asset_keys,
                site=payload.site,
                status=payload.status,
                query=payload.q,
                has_profile=payload.has_profile,
                has_totp=payload.has_totp,
                template=payload.template,
                output_format=payload.format,
                mask_secrets=False,
                include_header=payload.include_header,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await asyncio.to_thread(
            store.log_audit,
            "asset_ledger",
            "export",
            {
                "site": payload.site,
                "count": result["count"],
                "format": result["format"],
                "fields": fields,
                "includes_secrets": includes_secrets,
            },
        )
        return {
            "filename": result["filename"],
            "media_type": result["media_type"],
            "content": result["content"],
            "count": result["count"],
            "total_matched": result["total_matched"],
            "truncated": result["truncated"],
            "format": result["format"],
            "fields": result["fields"],
            "uses_secrets": result["uses_secrets"],
        }

    @router.post("/api/ledger/import/preview")
    async def ledger_import_preview(
        payload: LedgerImportPayload,
        response: Response,
    ) -> dict[str, Any]:
        _set_no_store_headers(response)
        try:
            return await asyncio.to_thread(
                preview_ledger_import,
                store,
                payload.content,
                fmt=payload.format,
                template=payload.template,
                default_site=payload.default_site,
                default_status=payload.default_status,
                on_conflict=payload.on_conflict,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/ledger/import")
    async def ledger_import(
        payload: LedgerImportPayload,
        response: Response,
    ) -> dict[str, Any]:
        _set_no_store_headers(response)
        try:
            result = await asyncio.to_thread(
                import_ledger_assets,
                store,
                payload.content,
                fmt=payload.format,
                template=payload.template,
                default_site=payload.default_site,
                default_status=payload.default_status,
                on_conflict=payload.on_conflict,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await asyncio.to_thread(
            store.log_audit,
            "asset_ledger",
            "import",
            {
                "format": result["detected_format"],
                "default_site": payload.default_site,
                "on_conflict": payload.on_conflict,
                "total_rows": result["total_rows"],
                "rows_imported": result["rows_imported"],
                "created_entries": result["created_entries"],
                "updated_entries": result["updated_entries"],
                "skipped_entries": result["skipped_entries"],
                "failed_rows": result["failed_rows"],
            },
        )
        return result

    return router


__all__ = ["build_asset_ledger_router"]

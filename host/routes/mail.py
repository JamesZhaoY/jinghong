"""Built-in dual-mailbox, tags, site usage, domain temp mail, and iCloud routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from ..cf_temp_email import CfTempEmailError
from ..mail_site_usage import MailSiteUsageConflictError

from ..api_models import (
    MailImportPayload,
    ICloudMasterPayload,
    MailLeasePayload,
    MailTagCreatePayload,
    MailTagUpdatePayload,
    MailAccountTagsSetPayload,
    MailAccountTagsBatchPayload,
    MailSiteUsageReportPayload,
    MailQueryPayload,
    ICloudAliasPayload,
    DomainMailProviderPayload,
    DomainMailProviderTestPayload,
    DomainMailCreatePayload,
    DomainMailSyncPayload,
    MailAccountsBatchDeletePayload,
)

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


def build_mail_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    mail_gw = ctx.mail_gw

    # --- Built-in Dual-Mailbox Manager (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
    @router.get("/api/mail/accounts")
    async def mail_list_accounts(
        search: str = "",
        source: str = "",
        status: str = "",
        limit: int = 100,
        offset: int = 0,
        tag_id: str = "",
        tag_ids: str = "",
        exclude_tag_ids: str = "",
        site_key: str = "",
        unused_for_site: str = "",
        usage_status: str = "",
        purpose: str = "",
    ) -> dict[str, Any]:
        inc_list = [x.strip() for x in f"{tag_id},{tag_ids}".split(",") if x.strip()]
        exc_list = [x.strip() for x in exclude_tag_ids.split(",") if x.strip()]
        try:
            return await asyncio.to_thread(
                mail_gw.list_cached_accounts,
                search=search,
                source=source,
                status=status,
                limit=limit,
                offset=offset,
                tag_ids=inc_list or None,
                exclude_tag_ids=exc_list or None,
                site_key=site_key,
                unused_for_site=unused_for_site,
                usage_status=usage_status,
                purpose=purpose,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/accounts/batch-delete")
    async def mail_batch_delete_accounts(payload: MailAccountsBatchDeletePayload) -> dict[str, Any]:
        seen: set[str] = set()
        emails: list[str] = []
        for raw in payload.emails:
            em = str(raw or "").strip().lower()
            if em and em not in seen:
                seen.add(em)
                emails.append(em)
            if len(emails) >= 200:
                break

        def _do_batch_delete() -> dict[str, Any]:
            deleted = 0
            preserved_usages = 0
            for email in emails:
                report = store.delete_mailbox_with_report(email)
                if report.get("deleted"):
                    deleted += 1
                    preserved_usages += int(report.get("preserved_usage_count") or 0)
            if deleted > 0:
                store.log_audit(
                    "mailbox",
                    "batch_delete",
                    {"deleted": deleted, "requested": len(emails), "preserved_usage_count": preserved_usages},
                )
            return {"deleted": deleted, "requested": len(emails), "preserved_usage_count": preserved_usages}

        return await asyncio.to_thread(_do_batch_delete)

    @router.get("/api/mail/tags")
    async def mail_list_tags() -> dict[str, Any]:
        return {"tags": await asyncio.to_thread(store.list_mail_tags)}

    @router.post("/api/mail/tags")
    async def mail_create_tag(payload: MailTagCreatePayload) -> dict[str, Any]:
        try:
            tag = await asyncio.to_thread(
                store.create_mail_tag,
                payload.name,
                color=payload.color,
                sort_order=payload.sort_order,
            )
            return {"tag": tag}
        except ValueError as exc:
            msg = str(exc)
            code = 409 if "已存在" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc

    @router.put("/api/mail/tags/{tag_id}")
    async def mail_update_tag(tag_id: str, payload: MailTagUpdatePayload) -> dict[str, Any]:
        try:
            tag = await asyncio.to_thread(
                store.update_mail_tag,
                tag_id,
                name=payload.name,
                color=payload.color,
                sort_order=payload.sort_order,
            )
            return {"tag": tag}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            msg = str(exc)
            code = 409 if "已存在" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc

    @router.delete("/api/mail/tags/{tag_id}")
    async def mail_delete_tag(tag_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(store.delete_mail_tag, tag_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/accounts/tags/batch")
    async def mail_batch_update_account_tags(payload: MailAccountTagsBatchPayload) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.batch_update_mail_account_tags,
                emails=payload.emails,
                add_tag_ids=payload.add_tag_ids,
                remove_tag_ids=payload.remove_tag_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/api/mail/accounts/{email:path}/tags")
    async def mail_set_account_tags(email: str, payload: MailAccountTagsSetPayload) -> dict[str, Any]:
        try:
            tags = await asyncio.to_thread(store.set_mail_account_tags, email, payload.tag_ids)
            return {"email": email.strip().lower(), "tags": tags}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/mail/site-usages")
    async def mail_list_site_usages(
        email: str = "",
        site_key: str = "",
        purpose: str = "",
        status: str = "",
        run_id: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.list_mail_site_usages,
                email=email,
                site_key=site_key,
                purpose=purpose,
                status=status,
                run_id=run_id,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/mail/accounts/{email:path}/site-usages")
    async def mail_get_account_site_usages(email: str, limit: int = 60, offset: int = 0) -> dict[str, Any]:
        addr = email.strip().lower()

        def _do_load() -> dict[str, Any]:
            listing = store.list_mail_site_usages(email=addr, limit=limit, offset=offset)
            return {**listing, "email": addr, "counts": store.count_mail_site_usages(addr)}

        return await asyncio.to_thread(_do_load)

    @router.post("/api/mail/site-usages/{usage_id}/report")
    async def mail_report_site_usage(usage_id: str, payload: MailSiteUsageReportPayload) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.report_mail_site_usage,
                usage_id=usage_id,
                status=payload.status,
                run_id=payload.run_id,
                actor="operator",
                evidence=payload.evidence,
                note=payload.note,
                allow_manual_override=True,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except MailSiteUsageConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/leases/{lease_id}/release")
    async def mail_release_temp_lease(lease_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(store.release_mail_lease, lease_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/import")
    async def mail_import_accounts(payload: MailImportPayload) -> dict[str, Any]:
        try:
            if payload.files is not None and len(payload.files) > 0:
                files_data = [{"filename": item.filename, "content": item.content} for item in payload.files]
                return await asyncio.to_thread(
                    store.import_mailboxes_files,
                    files_data,
                    default_kind=payload.default_kind,
                    icloud_master_email=payload.icloud_master_email,
                    allow_kind_overwrite=bool(payload.allow_kind_overwrite),
                )
            return await asyncio.to_thread(
                store.import_mailboxes_bulk,
                payload.raw_text,
                default_kind=payload.default_kind,
                icloud_master_email=payload.icloud_master_email,
                allow_kind_overwrite=bool(payload.allow_kind_overwrite),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/mail/accounts/{email:path}")
    async def mail_delete_account(email: str, delete_remote: bool = False) -> dict[str, Any]:
        try:
            return await mail_gw.delete_mailbox(email, delete_remote=delete_remote)
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in ("INVALID_URL", "SSRF_BLOCKED", "INVALID_ADDRESS_ID", "INVALID_CREDENTIAL", "ADMIN_AUTH_REQUIRED")
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/mail/domain/providers")
    async def mail_list_domain_providers() -> dict[str, Any]:
        return {"providers": await asyncio.to_thread(store.list_cf_temp_email_providers)}

    @router.post("/api/mail/domain/providers")
    async def mail_save_domain_provider(payload: DomainMailProviderPayload) -> dict[str, Any]:
        try:
            provider = await asyncio.to_thread(
                store.upsert_cf_temp_email_provider,
                provider_id=payload.id,
                name=payload.name,
                base_url=payload.base_url,
                admin_password=payload.admin_password,
                clear_admin_password=payload.clear_admin_password,
                site_password=payload.site_password,
                clear_site_password=payload.clear_site_password,
                default_domain=payload.default_domain,
                domains=payload.domains,
                random_subdomain_domains=payload.random_subdomain_domains,
                enable_prefix=payload.enable_prefix,
                enable_random_subdomain=payload.enable_random_subdomain,
                name_prefix=payload.name_prefix,
                name_length=payload.name_length,
                auto_create_on_lease=payload.auto_create_on_lease,
                enabled=payload.enabled,
                disable_admin_password_check=payload.disable_admin_password_check,
                server_version=payload.server_version,
            )
            return {"provider": provider}
        except (ValueError, CfTempEmailError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/mail/domain/providers/{provider_id}")
    async def mail_delete_domain_provider(provider_id: str) -> dict[str, Any]:
        return {"deleted": await asyncio.to_thread(store.delete_cf_temp_email_provider, provider_id)}

    @router.post("/api/mail/domain/providers/test")
    async def mail_test_domain_provider(payload: DomainMailProviderTestPayload) -> dict[str, Any]:
        try:
            return await mail_gw.test_cf_email_provider(
                base_url=payload.base_url,
                provider_id=payload.provider_id,
                admin_password=payload.admin_password,
                clear_admin_password=payload.clear_admin_password,
                site_password=payload.site_password,
                clear_site_password=payload.clear_site_password,
            )
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in (
                    "INVALID_URL",
                    "INVALID_SCHEME",
                    "INVALID_PORT",
                    "INVALID_HOST",
                    "SSRF_BLOCKED",
                    "INVALID_CREDENTIAL",
                    "ADMIN_AUTH_REQUIRED",
                )
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/domain/create")
    async def mail_create_domain_address(payload: DomainMailCreatePayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_cf_email_address(
                payload.provider_id,
                name=payload.name,
                domain=payload.domain,
                label=payload.label,
                enable_prefix=payload.enable_prefix,
                enable_random_subdomain=payload.enable_random_subdomain,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in (
                    "ADDRESS_EXISTS",
                    "INVALID_DOMAIN",
                    "RANDOM_SUBDOMAIN_NOT_ALLOWED",
                    "INVALID_URL",
                    "SSRF_BLOCKED",
                    "INVALID_CREDENTIAL",
                )
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/mail/domain/sync")
    async def mail_sync_domain_addresses(payload: DomainMailSyncPayload) -> dict[str, Any]:
        try:
            return await mail_gw.sync_cf_email_addresses(
                payload.provider_id,
                max_count=payload.max_count,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code in ("INVALID_URL", "SSRF_BLOCKED", "INVALID_CREDENTIAL", "ADMIN_AUTH_REQUIRED")
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/mail/icloud/masters")
    async def mail_list_icloud_masters() -> dict[str, Any]:
        return {"masters": await asyncio.to_thread(store.list_icloud_masters)}

    @router.post("/api/mail/icloud/masters")
    async def mail_save_icloud_master(payload: ICloudMasterPayload) -> dict[str, Any]:
        try:
            master = await asyncio.to_thread(
                store.upsert_icloud_master,
                email=payload.email,
                app_password=payload.app_password,
                imap_host=payload.imap_host,
                imap_port=payload.imap_port,
            )
            return {"master": master}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/mail/icloud/masters/{email:path}")
    async def mail_delete_icloud_master(email: str) -> dict[str, Any]:
        return {"deleted": await asyncio.to_thread(store.delete_icloud_master, email)}

    @router.get("/api/mail/icloud/prime/accounts")
    async def mail_icloud_prime_accounts() -> dict[str, Any]:
        try:
            return {"accounts": await mail_gw.list_icloud_prime_accounts()}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/mail/icloud/prime/sync")
    async def mail_icloud_prime_sync(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.sync_icloud_prime_aliases(payload.account_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/mail/icloud/prime/create")
    async def mail_icloud_create_alias(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_icloud_alias(payload.account_id, label=payload.label)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/mail/lease")
    async def mail_lease(payload: MailLeasePayload) -> dict[str, Any]:
        try:
            return await mail_gw.lease_address(
                target_scope=payload.target_scope,
                strategy=payload.strategy,
                specific_email=payload.specific_email,
                provider=payload.provider,
                domain=payload.domain,
                site_key=payload.site_key,
                purpose=payload.purpose,
                include_tag_ids=payload.include_tag_ids or None,
                exclude_tag_ids=payload.exclude_tag_ids or None,
                run_id=payload.run_id,
                browser_id=payload.browser_id,
            )
        except MailSiteUsageConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/mail/messages")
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

    return router

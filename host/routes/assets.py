"""Vault entries, research documents, source scripts, global search, and proposals routes."""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..document_parser import parse_builtin_document
from ..source_params import inspect_source_parameters
from ..site_archive import archive_domain, site_archive
from ..totp import generate_totp

from ..api_models import (
    VaultEntryPayload,
    VaultEntryPatchPayload,
    VaultRevealPayload,
    VaultTotpPayload,
    DocumentPayload,
    DocumentPatchPayload,
    DocumentUploadPayload,
    ProposalPatchPayload,
    ProposalApprovePayload,
    ProposalRejectPayload,
    SourceScriptPayload,
    SourceImportPayload,
    SourceScriptPatchPayload,
    SourceInspectPayload,
    SourceRunPayload,
    VaultBatchIdsPayload,
    VaultBatchStatusPayload,
)

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


class _ProposalBatchItem(BaseModel):
    proposal_id: str
    expected_hash: str | None = None
    note: str = ""


class _ProposalBatchPayload(BaseModel):
    items: list[_ProposalBatchItem] = Field(default_factory=list)
    note: str = ""


def build_assets_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    hub = ctx.hub
    docker_mgr = ctx.docker_mgr
    orchestrator = ctx.orchestrator
    source_runner = ctx.source_runner

    @router.get("/api/site-archive")
    def archived_sites(response: Response, site: str = "") -> dict:
        response.headers["Cache-Control"] = "private, no-store"
        return site_archive(store, site.strip().lower())

    # --- Vault (凭据保险库：列表永不返回密文/明文) ---
    @router.get("/api/vault/entries")
    def vault_list_entries(site: str = "", kind: str = "", q: str = "", status: str = "", domain: str = "") -> dict[str, Any]:
        entries = store.list_vault_entries(site=site, kind=kind, query=q, status=status)
        if domain:
            entries = [entry for entry in entries if archive_domain(entry["site"]) == domain.lower()]
        return {"entries": entries}

    @router.post("/api/vault/entries/batch-delete")
    async def vault_batch_delete(payload: VaultBatchIdsPayload) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(x or "").strip() for x in payload.ids if str(x or "").strip()))[:200]

        def _do_batch_delete() -> dict[str, Any]:
            deleted = 0
            for eid in ids:
                if store.delete_vault_entry(eid):
                    deleted += 1
            if deleted > 0:
                store.log_audit("vault", "batch_delete", {"deleted": deleted, "requested": len(ids)})
            return {"deleted": deleted, "requested": len(ids)}

        return await asyncio.to_thread(_do_batch_delete)

    @router.post("/api/vault/entries/batch-status")
    async def vault_batch_status(payload: VaultBatchStatusPayload) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(x or "").strip() for x in payload.ids if str(x or "").strip()))[:200]

        def _do_batch_status() -> dict[str, Any]:
            updated = 0
            errors: list[dict[str, str]] = []
            for eid in ids:
                try:
                    if store.update_vault_entry(eid, {"status": payload.status}):
                        updated += 1
                except ValueError as exc:
                    errors.append({"id": eid, "error": str(exc)})
            if updated > 0:
                store.log_audit("vault", "batch_status", {"updated": updated, "requested": len(ids), "status": payload.status})
            return {"updated": updated, "requested": len(ids), "status": payload.status, "errors": errors}

        return await asyncio.to_thread(_do_batch_status)

    @router.get("/api/vault/entries/{entry_id}")
    async def vault_get_entry(entry_id: str) -> dict[str, Any]:
        entry = await asyncio.to_thread(store.get_vault_entry, entry_id, reveal=False)
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"entry": entry}

    @router.get("/api/vault/sites")
    async def vault_list_sites() -> dict[str, Any]:
        return {"sites": await asyncio.to_thread(store.list_vault_sites)}

    @router.post("/api/vault/entries")
    async def vault_create_entry(payload: VaultEntryPayload) -> dict[str, Any]:
        try:
            entry = await asyncio.to_thread(
                store.create_vault_entry,
                site=payload.site,
                kind=payload.kind,
                label=payload.label,
                account=payload.account,
                secret=payload.secret,
                card_number=payload.card_number,
                card_expiry=payload.card_expiry,
                card_cvv=payload.card_cvv,
                note=payload.note,
                status=payload.status,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"entry": entry}

    @router.patch("/api/vault/entries/{entry_id}")
    async def vault_update_entry(entry_id: str, payload: VaultEntryPatchPayload) -> dict[str, Any]:
        try:
            entry = await asyncio.to_thread(
                store.update_vault_entry,
                entry_id,
                payload.model_dump(exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"entry": entry}

    @router.delete("/api/vault/entries/{entry_id}")
    async def vault_delete_entry(entry_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(store.delete_vault_entry, entry_id):
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"deleted": True, "id": entry_id}

    @router.post("/api/vault/entries/{entry_id}/reveal")
    async def vault_reveal_entry(entry_id: str, payload: VaultRevealPayload) -> dict[str, Any]:
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要二次确认才能显示敏感值")

        def _do_reveal() -> dict[str, Any] | None:
            entry = store.get_vault_entry(entry_id, reveal=True)
            if not entry:
                return None
            action = "copy" if payload.purpose == "copy" else "reveal"
            audit_detail: dict[str, Any] = {
                "entry_id": entry_id,
                "site": entry.get("site", ""),
                "label": entry.get("label", ""),
            }
            resp: dict[str, Any] = {"entry": entry, "revealed_at": time.time()}
            if str(entry.get("kind") or "") == "bank_card":
                if not isinstance(entry.get("card_secret"), dict):
                    raise ValueError("银行卡密文数据损坏，无法解析指定字段")
                card_sec = dict(entry["card_secret"])
                audit_detail["field"] = payload.field
                if payload.field == "card_number":
                    entry_out = dict(entry)
                    entry_out.pop("secret", None)
                    entry_out["card_secret"] = {
                        "card_number": card_sec.get("card_number", ""),
                        "card_number_formatted": card_sec.get("card_number_formatted", ""),
                        "expiry": card_sec.get("expiry", ""),
                    }
                    resp["entry"] = entry_out
                    resp["secret"] = card_sec.get("card_number", "")
                elif payload.field == "cvv":
                    entry_out = dict(entry)
                    entry_out.pop("secret", None)
                    entry_out["card_secret"] = {"cvv": card_sec.get("cvv", "")}
                    resp["entry"] = entry_out
                    resp["secret"] = card_sec.get("cvv", "")
                else:
                    entry_out = dict(entry)
                    entry_out["secret"] = (
                        f"{card_sec.get('card_number_formatted') or card_sec.get('card_number', '')} "
                        f"· {card_sec.get('expiry', '')} · CVV {card_sec.get('cvv') or '—'}"
                    )
                    resp["entry"] = entry_out
                    resp["card_secret"] = card_sec
            store.log_audit("vault", action, audit_detail)
            return resp

        try:
            resp = await asyncio.to_thread(_do_reveal)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if resp is None:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return resp

    @router.post("/api/vault/entries/{entry_id}/totp")
    async def vault_totp_entry(entry_id: str, payload: VaultTotpPayload) -> dict[str, Any]:
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要确认才能生成动态验证码")

        def _do_totp() -> dict[str, Any] | None:
            # Validate metadata BEFORE calling reveal=True so wrong-kind / expired requests
            # never decrypt the secret or mutate `last_used_at`.
            meta = store.get_vault_entry(entry_id, reveal=False)
            if not meta:
                return None
            if str(meta.get("kind") or "") != "totp":
                raise ValueError("该条目不是 2FA/TOTP 令牌类型")
            if str(meta.get("status") or "") == "expired":
                raise ValueError("该 2FA 令牌已标记为过期，请先更新或重新启用")
            entry = store.get_vault_entry(entry_id, reveal=True)
            if not entry:
                return None
            raw_secret = str(entry.get("secret") or "").strip()
            if not raw_secret:
                raise ValueError("该条目未保存 TOTP 密钥")
            totp_data = generate_totp(raw_secret)
            store.log_audit(
                "vault",
                "totp_code",
                {"entry_id": entry_id, "site": entry.get("site", ""), "purpose": payload.purpose},
            )
            return totp_data

        try:
            totp_data = await asyncio.to_thread(_do_totp)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if totp_data is None:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return totp_data

    @router.post("/api/vault/lock")
    async def vault_lock() -> dict[str, Any]:
        locked_at = time.time()
        orchestrator.clear_all_browser_frames()
        await asyncio.to_thread(store.log_audit, "vault", "lock", {"locked_at": locked_at})
        return {"ok": True, "locked_at": locked_at}

    # --- Research Documents (列表不含 body_md 全文) ---
    @router.get("/api/documents")
    async def documents_list(site: str = "", q: str = "") -> dict[str, Any]:
        def _do_list() -> dict[str, Any]:
            return {
                "documents": store.list_documents(site=site, query=q),
                "sites": store.list_document_sites(),
            }

        return await asyncio.to_thread(_do_list)

    # 必须注册在 /api/documents/{doc_id} 之前，否则 "template" / "upload" 会被当成 doc_id 吞掉。
    @router.get("/api/documents/template")
    async def documents_template(lang: str = "") -> dict[str, Any]:
        return {"template": await asyncio.to_thread(store.document_template, lang=lang)}

    @router.post("/api/documents/upload")
    async def documents_upload(payload: DocumentUploadPayload) -> dict[str, Any]:
        def _do_upload() -> dict[str, Any]:
            parsed = parse_builtin_document(payload.content, filename=payload.filename)
            existing_sites = {
                str(row.get("site") or "").strip().lower(): str(row.get("site") or "").strip()
                for row in store.list_document_sites()
                if str(row.get("site") or "").strip()
            }
            parsed_site = parsed["site"]
            matched_site = existing_sites.get(parsed_site.lower(), "")
            target_site = matched_site or parsed_site
            site_created = not bool(matched_site)

            doc = store.create_document(
                site=target_site,
                title=parsed["title"],
                summary=parsed["summary"],
                body_md=parsed["body_md"],
                tags=parsed["tags"],
                confidence=parsed["confidence"],
            )
            store.log_audit(
                "document",
                "upload",
                {
                    "doc_id": doc["id"],
                    "site": target_site,
                    "site_created": site_created,
                    "filename": (payload.filename or "")[:120],
                },
            )
            return {
                "document": doc,
                "site": target_site,
                "site_created": site_created,
                "parsed": {
                    "site": target_site,
                    "title": parsed["title"],
                    "summary": parsed["summary"],
                    "confidence": parsed["confidence"],
                    "tags": parsed["tags"],
                    "sections": parsed["sections"],
                },
            }

        try:
            return await asyncio.to_thread(_do_upload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/documents/{doc_id}")
    async def documents_get(doc_id: str) -> dict[str, Any]:
        doc = await asyncio.to_thread(store.get_document, doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"document": doc}

    @router.post("/api/documents")
    async def documents_create(payload: DocumentPayload) -> dict[str, Any]:
        try:
            doc = await asyncio.to_thread(
                store.create_document,
                site=payload.site,
                title=payload.title,
                summary=payload.summary,
                body_md=payload.body_md,
                tags=payload.tags,
                confidence=payload.confidence,
                source_run_id=payload.source_run_id,
                evidence=payload.evidence,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"document": doc}

    @router.patch("/api/documents/{doc_id}")
    async def documents_update(doc_id: str, payload: DocumentPatchPayload) -> dict[str, Any]:
        try:
            doc = await asyncio.to_thread(
                store.update_document,
                doc_id,
                payload.model_dump(exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not doc:
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"document": doc}

    @router.delete("/api/documents/{doc_id}")
    async def documents_delete(doc_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(store.delete_document, doc_id):
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"deleted": True, "id": doc_id}

    # --- Source Code Management (源码管理 & 动态参数一键执行) ---
    @router.get("/api/sources")
    async def sources_list(site: str = "", q: str = "", language: str = "") -> dict[str, Any]:
        def _do_list() -> tuple[Any, Any]:
            return (
                store.list_source_scripts(site=site, query=q, language=language),
                store.list_source_sites(),
            )

        sources, sites = await asyncio.to_thread(_do_list)
        return {
            "sources": sources,
            "sites": sites,
            "active_executions": source_runner.list_active_executions(),
        }

    @router.post("/api/sources")
    async def sources_create(payload: SourceScriptPayload) -> dict[str, Any]:
        try:
            src = await asyncio.to_thread(
                store.create_source_script,
                site=payload.site,
                title=payload.title,
                filename=payload.filename,
                language=payload.language,
                description=payload.description,
                code=payload.code,
                tags=payload.tags,
                default_use_proxy=payload.default_use_proxy,
                default_proxy_region=payload.default_proxy_region,
                default_use_mail=payload.default_use_mail,
                default_mail_provider=payload.default_mail_provider,
                default_mail_domain=payload.default_mail_domain,
                source_run_id=payload.source_run_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"source": src}

    @router.post("/api/sources/import")
    async def sources_import(payload: SourceImportPayload) -> dict[str, Any]:
        try:
            items_data = [item.model_dump() for item in payload.items]
            return await asyncio.to_thread(
                store.import_source_scripts,
                items=items_data,
                zip_b64=payload.zip_b64,
                default_site=payload.default_site,
                default_tags=payload.default_tags,
                default_use_proxy=payload.default_use_proxy,
                default_use_mail=payload.default_use_mail,
                conflict_mode=payload.conflict_mode,
                dry_run=payload.dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/sources/inspect-params")
    async def sources_inspect_params(payload: SourceInspectPayload) -> dict[str, Any]:
        return await asyncio.to_thread(inspect_source_parameters, payload.code, language=payload.language)

    @router.get("/api/sources/executions/{exec_id}")
    async def sources_execution_get(exec_id: str) -> dict[str, Any]:
        live = source_runner.get_live_execution(exec_id)
        rec = await asyncio.to_thread(store.get_source_execution, exec_id)
        if live is not None:
            merged = {**(rec or {}), **live}
            return {"execution": merged}
        if not rec:
            raise HTTPException(status_code=404, detail="执行记录不存在")
        return {"execution": rec}

    @router.post("/api/sources/executions/{exec_id}/stop")
    async def sources_execution_stop(exec_id: str) -> dict[str, Any]:
        try:
            rec = await source_runner.stop_execution(exec_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="执行记录不存在") from exc
        return {"execution": rec}

    @router.get("/api/sources/{source_id}")
    async def sources_get(source_id: str) -> dict[str, Any]:
        def _do_get() -> tuple[Any, Any] | None:
            src = store.get_source_script(source_id)
            if not src:
                return None
            return src, store.list_source_executions(source_id, limit=25)

        loaded = await asyncio.to_thread(_do_get)
        if not loaded:
            raise HTTPException(status_code=404, detail="源码不存在")
        src, executions = loaded
        return {
            "source": src,
            "executions": executions,
            "active_executions": source_runner.list_active_executions(source_id),
        }

    @router.patch("/api/sources/{source_id}")
    async def sources_update(source_id: str, payload: SourceScriptPatchPayload) -> dict[str, Any]:
        try:
            src = await asyncio.to_thread(
                store.update_source_script,
                source_id,
                payload.model_dump(exclude_unset=True),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not src:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"source": src}

    @router.delete("/api/sources/{source_id}")
    async def sources_delete(source_id: str) -> dict[str, Any]:
        for active in source_runner.list_active_executions(source_id):
            try:
                await source_runner.stop_execution(str(active["id"]))
            except Exception:
                pass
        if not await asyncio.to_thread(store.delete_source_script, source_id):
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"deleted": True, "id": source_id}

    @router.get("/api/sources/{source_id}/executions")
    async def sources_executions_list(source_id: str, limit: int = 25) -> dict[str, Any]:
        def _do_list() -> Any:
            if not store.get_source_script(source_id):
                return None
            return store.list_source_executions(source_id, limit=limit)

        executions = await asyncio.to_thread(_do_list)
        if executions is None:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {
            "executions": executions,
            "active_executions": source_runner.list_active_executions(source_id),
        }

    @router.post("/api/sources/{source_id}/run")
    async def sources_run(source_id: str, payload: SourceRunPayload | None = None) -> dict[str, Any]:
        req = payload or SourceRunPayload()
        try:
            execution = await source_runner.start_execution(
                source_id,
                params=req.params,
                extra_args=req.extra_args,
                extra_env=req.extra_env,
                use_proxy=req.use_proxy,
                proxy_region=req.proxy_region,
                use_mail=req.use_mail,
                mail_provider=req.mail_provider,
                mail_domain=req.mail_domain,
                timeout_sec=req.timeout_sec,
                vault_ids=req.vault_ids,
                auto_save_vault=req.auto_save_vault,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="源码不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"execution": execution}

    @router.get("/api/sources/{source_id}/revisions")
    async def sources_revisions_list(source_id: str, limit: int = 25) -> dict[str, Any]:
        def _do_list() -> Any:
            if not store.get_source_script(source_id):
                return None
            return store.list_source_revisions(source_id, limit=limit)

        revisions = await asyncio.to_thread(_do_list)
        if revisions is None:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"revisions": revisions}

    @router.get("/api/sources/{source_id}/revisions/{rev_id}")
    async def sources_revision_get(source_id: str, rev_id: str) -> dict[str, Any]:
        rev = await asyncio.to_thread(store.get_source_revision, source_id, rev_id)
        if not rev:
            raise HTTPException(status_code=404, detail="历史版本不存在")
        return {"revision": rev}

    @router.post("/api/sources/{source_id}/revisions/{rev_id}/restore")
    async def sources_revision_restore(source_id: str, rev_id: str) -> dict[str, Any]:
        try:
            restored = await asyncio.to_thread(store.restore_source_revision, source_id, rev_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not restored:
            raise HTTPException(status_code=404, detail="源码或历史版本不存在")
        return {"source": restored}

    @router.post("/internal/exec-bridge/{action:path}")
    async def internal_exec_bridge(
        action: str,
        request: Request,
        x_workbench_token: str = Header(default=""),
        x_exec_token: str = Header(default=""),
    ) -> dict[str, Any]:
        """Least-privilege internal runtime bridge called via proxy-gateway from sandbox scripts."""
        if not x_workbench_token or not hmac.compare_digest(x_workbench_token, docker_mgr.internal_token):
            raise HTTPException(status_code=401, detail="Unauthorized internal bridge call")
        try:
            body_bytes = await request.body()
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes.strip() else {}
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无效请求体：{exc}") from exc
        try:
            return await source_runner.handle_bridge_action(action, payload, exec_token=x_exec_token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Approval Proposals (Agent 提案 → 用户批准后才落库) ---
    @router.get("/api/search")
    async def global_search_api(q: str = "", limit: int = 6) -> dict[str, Any]:
        return await asyncio.to_thread(store.global_search, q, limit=limit)

    @router.get("/api/proposals")
    async def proposals_list(status: str = "pending") -> dict[str, Any]:
        try:
            proposals = await asyncio.to_thread(store.list_proposals, status=status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"proposals": proposals, "count": len(proposals)}

    @router.get("/api/proposals/count")
    async def proposals_count() -> dict[str, Any]:
        return {"pending": await asyncio.to_thread(store.count_pending_proposals)}

    @router.post("/api/proposals/batch-approve")
    async def proposals_batch_approve(payload: _ProposalBatchPayload) -> dict[str, Any]:
        deduped: list[_ProposalBatchItem] = []
        seen_ids: set[str] = set()
        for item in payload.items:
            pid = str(item.proposal_id or "").strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            deduped.append(item)
        if not deduped:
            raise HTTPException(status_code=400, detail="至少选择一条待审核提案")
        if len(deduped) > 100:
            raise HTTPException(status_code=400, detail="单次最多批量处理 100 条提案，请分批操作")

        results: list[dict[str, Any]] = []
        approved = 0
        failed = 0
        resolved_events: list[tuple[str, str]] = []
        pending_count = 0

        def _run_batch() -> None:
            nonlocal approved, failed, pending_count
            try:
                for item in deduped:
                    pid = str(item.proposal_id).strip()
                    expected_hash = str(item.expected_hash or "").strip()
                    item_note = (item.note or payload.note or "").strip()
                    if not expected_hash:
                        failed += 1
                        results.append({"proposal_id": pid, "ok": False, "status": 400, "detail": "缺少内容校验哈希"})
                        continue
                    try:
                        proposal = store.approve_proposal(pid, expected_hash=expected_hash, note=item_note)
                    except KeyError:
                        failed += 1
                        results.append({"proposal_id": pid, "ok": False, "status": 404, "detail": "提案不存在"})
                        continue
                    except ValueError as exc:
                        failed += 1
                        status_code = 409 if "内容已变更" in str(exc) else 400
                        results.append({"proposal_id": pid, "ok": False, "status": status_code, "detail": str(exc)})
                        continue
                    approved += 1
                    resolved_events.append((str(proposal.get("run_id") or "").strip(), str(proposal.get("id") or pid)))
                    results.append({"proposal_id": pid, "ok": True, "status": 200, "proposal": proposal})
            finally:
                try:
                    pending_count = store.count_pending_proposals()
                except Exception:
                    pending_count = 0
                if approved > 0:
                    try:
                        store.log_audit(
                            "approval",
                            "batch_approve",
                            {"approved": approved, "failed": failed, "total": len(deduped)},
                        )
                    except Exception:
                        pass

        try:
            await asyncio.to_thread(_run_batch)
        finally:
            for run_id, resolved_id in resolved_events:
                hub.emit(
                    "agent_event",
                    {
                        "ts": time.time(),
                        "run_id": run_id,
                        "kind": "proposal_resolved",
                        "proposal_id": resolved_id,
                        "status": "approved",
                        "pending_proposals": pending_count,
                    },
                )
        return {
            "ok": failed == 0,
            "approved": approved,
            "failed": failed,
            "total": len(deduped),
            "pending_proposals": pending_count,
            "results": results,
        }

    @router.post("/api/proposals/batch-reject")
    async def proposals_batch_reject(payload: _ProposalBatchPayload) -> dict[str, Any]:
        deduped: list[_ProposalBatchItem] = []
        seen_ids: set[str] = set()
        for item in payload.items:
            pid = str(item.proposal_id or "").strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            deduped.append(item)
        if not deduped:
            raise HTTPException(status_code=400, detail="至少选择一条待审核提案")
        if len(deduped) > 100:
            raise HTTPException(status_code=400, detail="单次最多批量处理 100 条提案，请分批操作")

        results: list[dict[str, Any]] = []
        rejected = 0
        failed = 0
        resolved_events: list[tuple[str, str]] = []
        pending_count = 0

        def _run_batch() -> None:
            nonlocal rejected, failed, pending_count
            try:
                for item in deduped:
                    pid = str(item.proposal_id).strip()
                    item_note = (item.note or payload.note or "").strip()
                    expected_hash = item.expected_hash.strip() if isinstance(item.expected_hash, str) else None
                    try:
                        proposal = store.reject_proposal(pid, note=item_note, expected_hash=expected_hash)
                    except KeyError:
                        failed += 1
                        results.append({"proposal_id": pid, "ok": False, "status": 404, "detail": "提案不存在"})
                        continue
                    except ValueError as exc:
                        failed += 1
                        status_code = 409 if "内容已变更" in str(exc) else 400
                        results.append({"proposal_id": pid, "ok": False, "status": status_code, "detail": str(exc)})
                        continue
                    rejected += 1
                    resolved_events.append((str(proposal.get("run_id") or "").strip(), str(proposal.get("id") or pid)))
                    results.append({"proposal_id": pid, "ok": True, "status": 200, "proposal": proposal})
            finally:
                try:
                    pending_count = store.count_pending_proposals()
                except Exception:
                    pending_count = 0
                if rejected > 0:
                    try:
                        store.log_audit(
                            "approval",
                            "batch_reject",
                            {"rejected": rejected, "failed": failed, "total": len(deduped)},
                        )
                    except Exception:
                        pass

        try:
            await asyncio.to_thread(_run_batch)
        finally:
            for run_id, resolved_id in resolved_events:
                hub.emit(
                    "agent_event",
                    {
                        "ts": time.time(),
                        "run_id": run_id,
                        "kind": "proposal_resolved",
                        "proposal_id": resolved_id,
                        "status": "rejected",
                        "pending_proposals": pending_count,
                    },
                )
        return {
            "ok": failed == 0,
            "rejected": rejected,
            "failed": failed,
            "total": len(deduped),
            "pending_proposals": pending_count,
            "results": results,
        }

    @router.get("/api/proposals/{proposal_id}")
    async def proposals_get(proposal_id: str) -> dict[str, Any]:
        proposal = await asyncio.to_thread(store.get_proposal, proposal_id)
        if not proposal:
            raise HTTPException(status_code=404, detail="提案不存在")
        return {"proposal": proposal}

    @router.get("/api/proposals/{proposal_id}/baseline")
    async def proposals_baseline(proposal_id: str) -> dict[str, Any]:
        try:
            baseline = await asyncio.to_thread(store.get_proposal_baseline, proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        return {"baseline": baseline}

    @router.patch("/api/proposals/{proposal_id}")
    async def proposals_update(proposal_id: str, payload: ProposalPatchPayload) -> dict[str, Any]:
        try:
            proposal = await asyncio.to_thread(
                store.update_proposal,
                proposal_id,
                payload.payload,
                summary=payload.summary,
                expected_hash=payload.expected_hash,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        return {"proposal": proposal}

    @router.post("/api/proposals/{proposal_id}/approve")
    async def proposals_approve(proposal_id: str, payload: ProposalApprovePayload) -> dict[str, Any]:
        def _do_approve() -> tuple[dict[str, Any], int]:
            proposal = store.approve_proposal(
                proposal_id, expected_hash=payload.expected_hash, note=payload.note
            )
            pending_count = store.count_pending_proposals()
            return proposal, pending_count

        try:
            proposal, pending_count = await asyncio.to_thread(_do_approve)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            # 内容变更 → 409；其余（重复批准、字段非法）→ 400
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        hub.emit(
            "agent_event",
            {
                "ts": time.time(),
                "run_id": str(proposal.get("run_id") or "").strip(),
                "kind": "proposal_resolved",
                "proposal_id": str(proposal.get("id") or proposal_id),
                "status": str(proposal.get("status") or "approved"),
                "pending_proposals": pending_count,
            },
        )
        return {"proposal": proposal}

    @router.post("/api/proposals/{proposal_id}/reveal")
    async def proposals_reveal_secret(proposal_id: str, payload: VaultRevealPayload) -> dict[str, Any]:
        """人工核对凭据提案：明文只在本次响应返回，调用方负责隐藏与超时。"""
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要二次确认后才能查看密钥值")

        def _do_reveal() -> dict[str, Any]:
            data = store.reveal_proposal_secret(proposal_id, field=payload.field)
            action = "copy" if payload.purpose == "copy" else "reveal"
            audit_detail: dict[str, Any] = {"proposal_id": proposal_id, "site": data.get("site", "")}
            if data.pop("cred_kind", None) == "bank_card":
                audit_detail["field"] = payload.field
            store.log_audit("approval", action, audit_detail)
            data["revealed_at"] = time.time()
            return data

        try:
            return await asyncio.to_thread(_do_reveal)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/proposals/{proposal_id}/reject")
    async def proposals_reject(proposal_id: str, payload: ProposalRejectPayload | None = None) -> dict[str, Any]:
        def _do_reject() -> tuple[dict[str, Any], int]:
            proposal = store.reject_proposal(
                proposal_id,
                note=(payload.note if payload else ""),
                expected_hash=(payload.expected_hash if payload else None),
            )
            pending_count = store.count_pending_proposals()
            return proposal, pending_count

        try:
            proposal, pending_count = await asyncio.to_thread(_do_reject)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        hub.emit(
            "agent_event",
            {
                "ts": time.time(),
                "run_id": str(proposal.get("run_id") or "").strip(),
                "kind": "proposal_resolved",
                "proposal_id": str(proposal.get("id") or proposal_id),
                "status": str(proposal.get("status") or "rejected"),
                "pending_proposals": pending_count,
            },
        )
        return {"proposal": proposal}

    return router

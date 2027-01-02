"""Vault credential, document archive, and source script asset tool handlers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..bank_card import parse_bank_card_secret, serialize_bank_card_secret
from ..document_parser import find_archive_secret_hit, find_local_evidence_paths
from ..orchestrator_models import (
    ActiveRunState,
    TOOL_RESULT_INLINE_LIMIT,
    VaultHandleGrant,
    _DOC_CONFIDENCE_LEVELS,
    _SPLIT_PART_RE,
    _VAULT_ENTRY_KINDS,
    _operator_requested_write,
    _validate_proposed_account,
    _validate_proposed_secret,
)
from ..source_params import (
    MAX_SOURCE_CODE_BYTES,
    infer_language_from_filename,
    inspect_source_parameters,
    normalize_source_filename,
)
from ..state_db import mask_secret
from ..totp import generate_totp, parse_totp_input

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from . import ToolExecContext, ToolHandler


async def _handle_vault_propose_credential(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    raw_site = str(args.get("site") or "").strip()
    site = (
        (urlsplit(raw_site).hostname or raw_site).strip().lower().rstrip(".")
        if raw_site.lower().startswith(("http://", "https://"))
        else raw_site
    )
    kind = str(args.get("kind") or "account").strip().lower()
    label = str(args.get("label") or "").strip()
    account = str(args.get("account") or "").strip()
    secret = str(args.get("secret") or "")
    card_number = str(args.get("card_number") or "").strip()
    card_expiry = str(args.get("card_expiry") or "").strip()
    card_cvv = str(args.get("card_cvv") or "").strip()
    note = str(args.get("note") or "").strip()
    replace_proposal_id = str(args.get("replace_proposal_id") or "").strip()
    if kind not in _VAULT_ENTRY_KINDS:
        return {"ok": False, "error": f"kind 必须是 {'/'.join(_VAULT_ENTRY_KINDS)} 之一。"}
    if account:
        acct_err = _validate_proposed_account(account)
        if acct_err:
            return {"ok": False, "error": acct_err, "error_kind": "invalid_account_placeholder"}
    card: Any = None
    if kind == "bank_card":
        if not site or not label:
            return {"ok": False, "error": "site、label 均不能为空。"}
        if card_number or card_expiry or card_cvv:
            for field_val in (card_number, card_cvv):
                if field_val:
                    err = _validate_proposed_secret(field_val)
                    if err:
                        return {"ok": False, "error": err, "error_kind": "invalid_secret_placeholder"}
            try:
                secret, card = serialize_bank_card_secret(
                    card_number=card_number,
                    expiry=card_expiry,
                    cvv=card_cvv,
                    require_cvv=True,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "error_kind": "invalid_bank_card"}
        else:
            secret_err = _validate_proposed_secret(secret)
            if secret_err:
                return {"ok": False, "error": secret_err, "error_kind": "invalid_secret_placeholder"}
            try:
                parsed_card = parse_bank_card_secret(secret, require_cvv=True)
                secret, card = serialize_bank_card_secret(
                    card_number=parsed_card.card_number,
                    expiry=parsed_card.expiry,
                    cvv=parsed_card.cvv,
                    require_cvv=True,
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "error_kind": "invalid_bank_card"}
        prop_payload: dict[str, Any] = {
            "site": site,
            "kind": kind,
            "label": label,
            "account": account,
            "note": note[:2000],
            "card_masked": card.masked_number,
            "card_expiry": card.expiry,
            **({"card_brand": card.brand} if card.brand else {}),
            **({"account_masked": mask_secret(account)} if account else {}),
        }
        prop_summary = f"银行卡凭据待审核：{card.masked_number}（有效期 {card.expiry}）"[:500]
        display_masked = card.masked_number
    else:
        if not site or not label or not account:
            return {"ok": False, "error": "site、label、account 均不能为空。"}
        secret_err = _validate_proposed_secret(secret)
        if secret_err:
            return {"ok": False, "error": secret_err, "error_kind": "invalid_secret_placeholder"}
        if kind == "totp":
            try:
                parse_totp_input(secret)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "error_kind": "invalid_totp_secret"}
        prop_payload = {
            "site": site,
            "kind": kind,
            "label": label,
            "account": account,
            "note": note[:2000],
            "account_masked": mask_secret(account),
        }
        prop_summary = f"{kind} 凭据待审核：{account}"[:500]
        display_masked = mask_secret(account)
    prop_title = f"{site} · {label}"[:200]
    try:
        proposal = await asyncio.to_thread(
            orch.store.create_proposal,
            kind="credential",
            title=prop_title,
            site=site,
            summary=prop_summary,
            payload=prop_payload,
            secret=secret,
            agent_label=str(run.title or "Agent")[:120],
            run_id=run.run_id,
            replace_proposal_id=replace_proposal_id,
        )
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    pid = str(proposal.get("id") or "")
    was_replaced = bool(proposal.get("replaced"))
    if pid and secret:
        run.seen_vault_secrets[f"proposal_{pid}"] = secret
        if kind == "bank_card":
            run.seen_vault_secrets[f"proposal_card_{pid}"] = card.card_number
    orch._record_event(
        run,
        "vault_proposal_created",
        {"proposal_id": pid, "site": site, "kind": kind, "title": prop_title[:120], "replaced": was_replaced},
    )
    orch._notify_safe(
        "proposal_created",
        run=run,
        title=run.title,
        summary=f"新凭据提案待审核：{prop_title[:120]}",
        run_id=run.run_id,
        site=site,
    )
    return {
        "ok": True,
        "proposal_id": pid,
        "replaced": was_replaced,
        "status": proposal.get("status", "pending"),
        "kind": "credential",
        "site": site,
        "label": label,
        "account_masked": display_masked,
        "next": (
            f"已原地更新待审核提案 {pid}，等待用户在「待审核」中批准后写入保险库。"
            if was_replaced
            else f"已提交待审核提案 {pid}，等待用户批准。若需修正任何字段请传入 replace_proposal_id='{pid}' 原地更新，勿重复创建。"
        ),
    }


async def _handle_document_propose_archive(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    site = str(args.get("site") or "").strip()
    title = str(args.get("title") or "").strip()
    summary = str(args.get("summary") or "").strip()
    body_md = str(args.get("body_md") or "")
    raw_tags = args.get("tags") if isinstance(args.get("tags"), list) else []
    tags = [str(item).strip()[:40] for item in raw_tags[:20] if str(item).strip()]
    confidence = str(args.get("confidence") or "medium").strip().lower()
    replace_proposal_id = str(args.get("replace_proposal_id") or "").strip()
    append_body = args.get("append_body") is True
    if confidence not in _DOC_CONFIDENCE_LEVELS:
        confidence = "medium"
    if not _operator_requested_write(run, "document"):
        return {
            "ok": False,
            "error": (
                "当前对话中操作员未明确要求写入/归档文档（或已取消写入要求），禁止主动提交文档提案。"
                "请直接在对话中简明汇报结论；仅当操作员明确要求写入/保存/归档文档时，方可调用 document_propose_archive。"
            ),
            "error_kind": "operator_write_not_requested",
            "retryable": False,
        }
    if append_body and not replace_proposal_id:
        return {"ok": False, "error": "append_body=true 时必须提供 replace_proposal_id 以合并到同一待审核提案。"}
    if not append_body and (not site or not title):
        return {"ok": False, "error": "site、title 不能为空。"}
    if not body_md.strip():
        return {"ok": False, "error": "body_md 不能为空；请整理关键分析、结论与核心代码实现后通过本工具提交。"}
    if not replace_proposal_id and _SPLIT_PART_RE.search(title):
        existing_pending = await asyncio.to_thread(orch.store.list_proposals, status="pending")
        if any(
            str(p.get("run_id") or "") == run.run_id and str(p.get("kind") or "") == "document"
            for p in existing_pending
        ):
            return {
                "ok": False,
                "error": (
                    "禁止将同一份文档拆分成多个提案！"
                    "请传入已有待审核提案的 replace_proposal_id 并设 append_body=true 原地合并到同一提案；"
                    "若交付的是完整可执行脚本，请改用 source_propose_code 提交至源码管理。"
                ),
                "error_kind": "split_proposal_forbidden",
                "retryable": False,
            }
    local_ev_hits = find_local_evidence_paths("\n".join((title, summary, body_md)))
    if local_ev_hits:
        preview_hits = "、".join(local_ev_hits[:4])
        return {
            "ok": False,
            "error": (
                f"文档中禁止留存本地/沙盒证据路径（命中：{preview_hits}）。"
                "请删除所有 /sandbox/... 本地文件路径与证据索引，仅保留关键分析、结论与可复用的核心代码实现后重新提交。"
            ),
            "error_kind": "local_evidence_forbidden",
        }
    scan_hit = find_archive_secret_hit("\n".join((title, summary, body_md)))
    if scan_hit:
        return {
            "ok": False,
            "error": (
                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），文档不能包含明文凭据。"
                "请删除该片段并改为占位符（如 <密码> / $ENV_VAR）或保险库记录 ID（形如 vault_xxx / cred_xxx），"
                "或用 vault_propose_credential 先提交待审核。"
            ),
            "error_kind": "secret_detected",
        }
    try:
        doc_payload: dict[str, Any] = {"body_md": body_md, "source_run_id": run.run_id}
        if "evidence_ids" in args:
            ids = args["evidence_ids"]
            if not isinstance(ids, list) or len(ids) > 6:
                raise ValueError("最多关联 6 条证据")
            for key in ids:
                if not isinstance(key, str) or (run.analysis_mode == "manual" and key not in run.selected_evidence):
                    raise ValueError("证据不在选定范围内")
                item = await asyncio.to_thread(orch.evidence_center.get, run.run_id, key)
                if not item or item.get("expired"):
                    raise ValueError("证据不存在或已过期")
            doc_payload["evidence"] = list(dict.fromkeys(ids))
        if not append_body:
            doc_payload.update(
                {
                    "site": site,
                    "title": title[:200],
                    "summary": summary[:1000],
                    "tags": tags,
                    "confidence": confidence,
                }
            )
        else:
            if "site" in args and site:
                doc_payload["site"] = site
            if "title" in args and title:
                doc_payload["title"] = title[:200]
            if "summary" in args and summary:
                doc_payload["summary"] = summary[:1000]
            if "tags" in args and tags:
                doc_payload["tags"] = tags
            if "confidence" in args:
                doc_payload["confidence"] = confidence
        proposal = await asyncio.to_thread(
            orch.store.create_proposal,
            kind="document",
            title=title[:200],
            site=site,
            summary=summary[:1000],
            payload=doc_payload,
            run_id=run.run_id,
            replace_proposal_id=replace_proposal_id,
            append_mode=append_body,
        )
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    pid = str(proposal.get("id") or "")
    was_replaced = bool(proposal.get("replaced"))
    final_payload = proposal.get("payload") if isinstance(proposal.get("payload"), dict) else {}
    final_body = str(final_payload.get("body_md") or body_md)
    final_site = str(final_payload.get("site") or proposal.get("site") or site)
    final_title = str(final_payload.get("title") or proposal.get("title") or title)
    final_tags = final_payload.get("tags") if isinstance(final_payload.get("tags"), list) else tags
    final_conf = str(final_payload.get("confidence") or confidence)
    orch._record_event(
        run,
        "document_proposal_created",
        {"proposal_id": pid, "site": final_site, "title": final_title[:120], "replaced": was_replaced},
    )
    orch._notify_safe(
        "proposal_created",
        run=run,
        title=run.title,
        summary=f"新文档提案待审核：{final_title[:120]}",
        run_id=run.run_id,
        site=final_site,
    )
    return {
        "ok": True,
        "proposal_id": pid,
        "replaced": was_replaced,
        "appended": append_body,
        "status": proposal.get("status", "pending"),
        "kind": "document",
        "site": final_site,
        "title": final_title[:200],
        "tags": final_tags,
        "confidence": final_conf,
        "body_chars": len(final_body),
        "next": (
            f"已原地更新待审核文档提案 {pid}，等待用户在「待审核」中批准后归档。"
            if was_replaced
            else f"已提交待审核文档提案 {pid}，等待用户批准。若需修订或续写请传入 replace_proposal_id='{pid}'（续写时加 append_body=true），勿拆成多个提案。"
        ),
    }


async def _handle_source_propose_code(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    site = str(args.get("site") or "").strip()
    title = str(args.get("title") or "").strip()
    raw_filename = str(args.get("filename") or "").strip()
    raw_language = str(args.get("language") or "").strip()
    description = str(args.get("description") or "").strip()
    sandbox_path = str(args.get("sandbox_path") or "").strip()
    code_str = str(args.get("code") or "")
    raw_tags = args.get("tags") if isinstance(args.get("tags"), list) else []
    tags = [str(item).strip()[:40] for item in raw_tags[:20] if str(item).strip()]
    replace_proposal_id = str(args.get("replace_proposal_id") or "").strip()
    append_code = args.get("append_code") is True
    default_use_proxy = bool(args.get("default_use_proxy", True))
    default_proxy_region = str(args.get("default_proxy_region") or "any").strip() or "any"
    default_use_mail = bool(args.get("default_use_mail", True))
    default_mail_provider = str(args.get("default_mail_provider") or "any").strip().lower() or "any"
    default_mail_domain = str(args.get("default_mail_domain") or "").strip().lower()

    if not _operator_requested_write(run, "source_code"):
        return {
            "ok": False,
            "error": (
                "当前对话中操作员未明确要求交付/保存源码（或已取消保存要求），禁止主动提交源码提案。"
                "请直接在对话中汇报结果；仅当操作员明确要求保存/交付/入库源码或脚本文件时，方可调用 source_propose_code。"
            ),
            "error_kind": "operator_write_not_requested",
            "retryable": False,
        }
    if append_code and not replace_proposal_id:
        return {"ok": False, "error": "append_code=true 时必须提供 replace_proposal_id 以合并到同一待审核提案。"}
    if not title and not append_code:
        return {"ok": False, "error": "title 不能为空。"}

    if sandbox_path:
        read_params: dict[str, Any] = {
            "path": sandbox_path,
            "max_bytes": MAX_SOURCE_CODE_BYTES + 1,
            "session_id": sid,
            "run_id": run.run_id,
        }
        if bid != "default":
            read_params["browser_id"] = bid
        try:
            fs_res = await orch.docker_mgr.sandbox_rpc("GET", "fs/read", params=read_params)
        except Exception as exc:
            return {"ok": False, "error": f"读取沙盒源码文件失败（{sandbox_path}）：{exc}"}
        if fs_res.get("truncated"):
            return {
                "ok": False,
                "error": f"沙盒源码文件超出大小上限（最大 {MAX_SOURCE_CODE_BYTES // 1024} KB）。",
            }
        code_str = str(fs_res.get("content") or "")
        if not raw_filename:
            raw_filename = Path(str(fs_res.get("path") or sandbox_path)).name

    if not code_str.strip():
        return {
            "ok": False,
            "error": "源码内容不能为空；请提供 sandbox_path（推荐，直接读取沙盒内完整测试通过的脚本）或 code。",
        }
    if "\x00" in code_str:
        return {
            "ok": False,
            "error": "检测到空字节（疑似二进制文件），源码管理仅允许提交纯文本源代码。",
        }

    lang = infer_language_from_filename(raw_filename, explicit=raw_language) if (raw_filename or raw_language or not append_code) else ""
    fname = ""
    if raw_filename or not append_code:
        try:
            fname = normalize_source_filename(raw_filename, language=lang or "python", title=title)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

    if not replace_proposal_id and (_SPLIT_PART_RE.search(title) or _SPLIT_PART_RE.search(fname)):
        existing_pending = await asyncio.to_thread(orch.store.list_proposals, status="pending")
        if any(
            str(p.get("run_id") or "") == run.run_id and str(p.get("kind") or "") == "source_code"
            for p in existing_pending
        ):
            return {
                "ok": False,
                "error": (
                    "禁止将同一个脚本拆分成多份提案！"
                    "请将完整代码写入沙盒单个临时文件（可用 sandbox_fs append=true）后通过 sandbox_path 一次性提交，"
                    "或传入已有提案的 replace_proposal_id 并设 append_code=true 原地合并。"
                ),
                "error_kind": "split_proposal_forbidden",
                "retryable": False,
            }

    scan_hit = find_archive_secret_hit("\n".join((title, description, code_str)))
    if scan_hit:
        return {
            "ok": False,
            "error": (
                f"敏感扫描命中（{scan_hit[0]} 后跟明文赋值），源码中严禁硬编码明文凭据。"
                "请改为命令行参数（argparse）、环境变量（os.getenv）或 jinghong_runtime 系统运行时接口后重新提交。"
            ),
            "error_kind": "secret_detected",
        }

    target_source_id = str(args.get("source_id") or "").strip()
    try:
        if append_code:
            # Preserve original proposal's metadata unless explicitly passed in this append call.
            src_payload: dict[str, Any] = {"code": code_str, "source_run_id": run.run_id}
            if target_source_id:
                src_payload["source_id"] = target_source_id
            if "site" in args:
                src_payload["site"] = site
            if "title" in args and title:
                src_payload["title"] = title[:200]
            if "filename" in args and fname:
                src_payload["filename"] = fname
            if "language" in args and lang:
                src_payload["language"] = lang
            if "description" in args and description:
                src_payload["description"] = description[:1000]
            if "tags" in args and tags:
                src_payload["tags"] = tags
            if "default_use_proxy" in args:
                src_payload["default_use_proxy"] = default_use_proxy
            if "default_proxy_region" in args and str(args.get("default_proxy_region") or "").strip():
                src_payload["default_proxy_region"] = default_proxy_region
            if "default_use_mail" in args:
                src_payload["default_use_mail"] = default_use_mail
            if "default_mail_provider" in args and str(args.get("default_mail_provider") or "").strip():
                src_payload["default_mail_provider"] = default_mail_provider
            if "default_mail_domain" in args:
                src_payload["default_mail_domain"] = default_mail_domain
        else:
            src_payload = {
                "site": site,
                "title": title[:200],
                "filename": fname,
                "language": lang,
                "description": description[:1000],
                "code": code_str,
                "tags": tags,
                "default_use_proxy": default_use_proxy,
                "default_proxy_region": default_proxy_region,
                "default_use_mail": default_use_mail,
                "default_mail_provider": default_mail_provider,
                "default_mail_domain": default_mail_domain,
                "source_run_id": run.run_id,
            }
            if target_source_id:
                src_payload["source_id"] = target_source_id
        proposal = await asyncio.to_thread(
            orch.store.create_proposal,
            kind="source_code",
            title=title[:200],
            site=site,
            summary=description[:1000],
            payload=src_payload,
            run_id=run.run_id,
            replace_proposal_id=replace_proposal_id,
            append_mode=append_code,
        )
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}

    pid = str(proposal.get("id") or "")
    was_replaced = bool(proposal.get("replaced"))
    final_payload = proposal.get("payload") if isinstance(proposal.get("payload"), dict) else {}
    final_code = str(final_payload.get("code") or code_str)
    final_fname = str(final_payload.get("filename") or fname)
    final_lang = str(final_payload.get("language") or lang)
    final_title = str(final_payload.get("title") or proposal.get("title") or title)
    final_site = str(final_payload.get("site") or proposal.get("site") or site)
    params_schema = final_payload.get("params_schema") or inspect_source_parameters(final_code, language=final_lang)
    orch._record_event(
        run,
        "source_proposal_created",
        {
            "proposal_id": pid,
            "site": final_site,
            "title": final_title[:120],
            "filename": final_fname,
            "language": final_lang,
            "replaced": was_replaced,
        },
    )
    orch._notify_safe(
        "proposal_created",
        run=run,
        title=run.title,
        summary=f"新源码提案待审核：{final_title[:120]} ({final_fname})",
        run_id=run.run_id,
        site=final_site,
    )
    return {
        "ok": True,
        "proposal_id": pid,
        "replaced": was_replaced,
        "appended": append_code,
        "status": proposal.get("status", "pending"),
        "kind": "source_code",
        "site": final_site,
        "title": final_title[:200],
        "filename": final_fname,
        "language": final_lang,
        "code_lines": len(final_code.splitlines()),
        "code_chars": len(final_code),
        "detected_params_count": len(params_schema.get("params") or []),
        "syntax_error": params_schema.get("syntax_error") or "",
        "next": (
            f"已原地更新待审核源码提案 {pid}（{final_fname}），等待用户在「待审核」中批准后入库「源码管理」。"
            if was_replaced
            else f"已提交完整源码提案 {pid}（{final_fname}），等待用户批准后存入「源码管理」并支持一键执行。若需修订请传入 replace_proposal_id='{pid}'，勿拆成多份提案。"
        ),
    }


async def _handle_source_search(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    site = str(args.get("site") or "").strip()
    query = str(args.get("query") or "").strip()
    language = str(args.get("language") or "").strip()
    try:
        rows = await asyncio.to_thread(
            orch.store.list_source_scripts, site=site, query=query, language=language
        )
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    return {
        "ok": True,
        "count": len(rows),
        "sources": [
            {
                "id": r["id"],
                "site": r["site"],
                "title": r["title"],
                "filename": r["filename"],
                "language": r["language"],
                "description": r["description"],
                "tags": r["tags"],
                "code_lines": int(r.get("code_lines") or 0),
                "version": int(r.get("version") or 1),
                "params_count": r["params_count"],
                "last_run_status": r["last_run_status"],
            }
            for r in rows[:50]
        ],
        "note": "仅返回元数据；读取完整源码正文请调用 source_reference(source_id)，可能触发人工授权。",
    }


async def _handle_source_reference(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    source_id = str(args.get("source_id") or "").strip()
    if not source_id:
        return {"error": "source_id 不能为空；请先调用 source_search 检索源码库取得 src_xxx。"}
    try:
        src = await asyncio.to_thread(orch.store.get_source_script, source_id)
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    if not src:
        return {"error": f"源码 {source_id} 不存在。"}
    title = str(src.get("title") or "").strip()
    filename = str(src.get("filename") or "").strip()
    site = str(src.get("site") or "").strip()
    language = str(src.get("language") or "python").strip()
    display_label = (
        f"{title} ({filename})"
        if title and filename and filename != title
        else (title or filename or source_id)
    )
    allowed, scope = await orch._authorize_reference(
        run,
        ctx.name,
        source_id,
        display_label,
        "source",
        detail={"site": site, "filename": filename, "language": language},
    )
    if not allowed:
        return {
            "ok": False,
            "error": "操作员未授权读取该源码。" if scope == "denied" else "等待授权超时，未读取该源码。",
            "error_kind": "reference_not_authorized",
            "retryable": False,
        }
    code = str(src.get("code") or "")
    try:
        offset = max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        raw_limit = int(args.get("limit") or TOOL_RESULT_INLINE_LIMIT)
    except (TypeError, ValueError):
        raw_limit = TOOL_RESULT_INLINE_LIMIT
    limit = max(1, min(TOOL_RESULT_INLINE_LIMIT, raw_limit))
    chunk = code[offset : offset + limit]
    orch._record_event(
        run,
        "reference_used",
        {
            "id": source_id,
            "ref_kind": "source",
            "label": (title or filename or source_id)[:160],
            "site": (site or filename)[:120],
            "authorization": scope,
        },
    )
    params_schema = src.get("params_schema") if isinstance(src.get("params_schema"), dict) else {}
    return {
        "ok": True,
        "source_id": source_id,
        "site": site,
        "title": title,
        "filename": filename,
        "language": language,
        "description": str(src.get("description") or ""),
        "tags": src.get("tags") or [],
        "version": int(src.get("version") or 1),
        "code_lines": int(src.get("code_lines") or len(code.splitlines())),
        "params": params_schema.get("params") or [],
        "runtime_hints": src.get("runtime_hints") or {},
        "default_use_proxy": bool(src.get("default_use_proxy", True)),
        "default_proxy_region": str(src.get("default_proxy_region") or "any"),
        "default_use_mail": bool(src.get("default_use_mail", True)),
        "default_mail_provider": str(src.get("default_mail_provider") or "any"),
        "default_mail_domain": str(src.get("default_mail_domain") or ""),
        "last_run_status": str(src.get("last_run_status") or ""),
        "code": chunk,
        "offset": offset,
        "total_chars": len(code),
        "has_more": offset + len(chunk) < len(code),
        "authorization": scope,
    }


async def _handle_vault_search(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    site = str(args.get("site") or "").strip()
    query = str(args.get("query") or "").strip()
    try:
        rows = await asyncio.to_thread(
            orch.store.list_vault_entries, site=site, query=query
        )
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    entries = []
    for row in rows[:50]:
        item_out: dict[str, Any] = {
            "id": str(row.get("id") or ""),
            "site": str(row.get("site") or ""),
            "kind": str(row.get("kind") or ""),
            "label": str(row.get("label") or ""),
            "account": mask_secret(str(row.get("account") or "")),
            "status": str(row.get("status") or ""),
        }
        if str(row.get("kind") or "") == "bank_card" and isinstance(row.get("card_info"), dict):
            ci = row["card_info"]
            item_out["card_masked"] = str(ci.get("masked_number") or "")
            item_out["card_expiry"] = str(ci.get("expiry") or "")
            if ci.get("brand"):
                item_out["card_brand"] = str(ci["brand"])
            item_out["has_cvv"] = bool(ci.get("has_cvv"))
        entries.append(item_out)
    return {
        "ok": True,
        "count": len(rows),
        "entries": entries,
        "note": "仅返回元数据；保险库密钥无法被 Agent 读取。",
    }


async def _handle_document_search(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    site = str(args.get("site") or "").strip()
    query = str(args.get("query") or "").strip()
    try:
        rows = await asyncio.to_thread(orch.store.list_documents, site=site, query=query)
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    documents = [
        {
            "id": str(row.get("id") or ""),
            "site": str(row.get("site") or ""),
            "title": str(row.get("title") or ""),
            "summary": str(row.get("summary") or "")[:300],
            "tags": row.get("tags") or [],
            "version": int(row.get("version") or 1),
        }
        for row in rows[:50]
    ]
    return {
        "ok": True,
        "count": len(rows),
        "documents": documents,
        "note": "仅返回元数据；读取正文请调用 document_reference，可能触发人工授权。",
    }


async def _handle_document_reference(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    doc_id = str(args.get("doc_id") or "").strip()
    if not doc_id:
        return {"error": "doc_id 不能为空；请先用文档列表或 vault/文档检索取得 doc_xxx。"}
    try:
        doc = await asyncio.to_thread(orch.store.get_document, doc_id)
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    if not doc:
        return {"error": f"文档 {doc_id} 不存在。"}
    title = str(doc.get("title") or "")
    allowed, scope = await orch._authorize_reference(
        run, ctx.name, doc_id, title or doc_id, "document"
    )
    if not allowed:
        return {
            "ok": False,
            "error": "操作员未授权读取该文档。" if scope == "denied" else "等待授权超时，未读取该文档。",
            "error_kind": "reference_not_authorized",
            "retryable": False,
        }
    body = str(doc.get("body_md") or "")
    offset = max(0, int(args.get("offset") or 0))
    limit = max(1, min(TOOL_RESULT_INLINE_LIMIT, int(args.get("limit") or TOOL_RESULT_INLINE_LIMIT)))
    chunk = body[offset : offset + limit]
    orch._record_event(
        run,
        "reference_used",
        {
            "id": doc_id,
            "ref_kind": "document",
            "label": (title or doc_id)[:160],
            "site": str(doc.get("site") or "")[:120],
            "authorization": scope,
        },
    )
    return {
        "ok": True,
        "doc_id": doc_id,
        "site": str(doc.get("site") or ""),
        "title": title,
        "summary": str(doc.get("summary") or ""),
        "tags": doc.get("tags") or [],
        "version": int(doc.get("version") or 1),
        "body_md": chunk,
        "offset": offset,
        "total_chars": len(body),
        "has_more": offset + len(chunk) < len(body),
        "authorization": scope,
    }


async def _handle_vault_reference(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    entry_id = str(args.get("entry_id") or "").strip()
    if not entry_id:
        return {"error": "entry_id 不能为空；请先用 vault_search 取得 cred_xxx。"}
    # Validate metadata BEFORE authorizing or calling reveal=True so denied calls
    # never decrypt secrets or bump `last_used_at`, and `kind='totp'` seeds can
    # never be handed out as raw handles.
    meta = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=False)
    if not meta:
        return {"error": f"保险库条目 {entry_id} 不存在。"}
    if str(meta.get("kind") or "") == "totp":
        return {
            "ok": False,
            "error": f"条目 {entry_id} 为 2FA/TOTP 令牌类型，禁止通过 vault_reference 获取原始种子句柄；请改用 vault_totp_code 工具获取一次性动态验证码。",
            "error_kind": "totp_requires_totp_tool",
            "retryable": False,
        }
    expected = str(args.get("site") or "").strip()
    if expected and expected != str(meta.get("site") or ""):
        return {"error": f"站点不匹配：该条目属于 {meta.get('site')}，调用方声明的是 {expected}。"}
    label = str(meta.get("label") or "")
    auth_detail: dict[str, Any] | None = None
    if str(meta.get("kind") or "") == "bank_card" and isinstance(meta.get("card_info"), dict):
        ci = meta["card_info"]
        auth_detail = {
            "entry_kind": "bank_card",
            "card_masked": str(ci.get("masked_number") or ""),
            "card_expiry": str(ci.get("expiry") or ""),
            "card_brand": str(ci.get("brand") or ""),
        }
    allowed, scope = await orch._authorize_reference(
        run, ctx.name, entry_id, label or entry_id, "vault", detail=auth_detail
    )
    if not allowed:
        return {
            "ok": False,
            "error": "操作员未授权读取该密钥。" if scope == "denied" else "等待授权超时，未读取该密钥。",
            "error_kind": "reference_not_authorized",
            "retryable": False,
        }
    try:
        entry = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=True)
    except (ValueError, KeyError) as exc:
        return {"error": str(exc)}
    if not entry:
        return {"error": f"保险库条目 {entry_id} 已被删除。"}
    if str(entry.get("kind") or "") == "totp":
        return {
            "ok": False,
            "error": f"条目 {entry_id} 为 2FA/TOTP 令牌类型，请改用 vault_totp_code。",
            "error_kind": "totp_requires_totp_tool",
            "retryable": False,
        }
    if expected and expected != str(entry.get("site") or ""):
        return {"error": f"站点不匹配：该条目属于 {entry.get('site')}，调用方声明的是 {expected}。"}
    label = str(entry.get("label") or label)
    secret = str(entry.get("secret") or "")
    if not secret:
        return {"error": f"条目 {entry_id} 没有可读取的密钥值。"}
    entry_kind = str(entry.get("kind") or "").strip()[:32]
    if entry_kind == "bank_card":
        try:
            card = parse_bank_card_secret(secret, require_cvv=False)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        num_handle = f"{{{{vault:{entry_id}.card_number}}}}"
        existing = run.vault_handles.get(num_handle)
        if scope == "session" or ("vault_reference", entry_id) in run.reference_grants or (existing and existing.scope == "session"):
            grant_scope = "session"
            remaining_uses: int | None = None
        elif scope == "operator-picked":
            grant_scope = "operator-picked"
            remaining_uses = None
        else:
            grant_scope = "once"
            remaining_uses = 1
        run.vault_handles[num_handle] = VaultHandleGrant(
            handle=num_handle,
            entry_id=entry_id,
            secret=card.card_number,
            scope=grant_scope,
            turn_id=run.turn_seq,
            remaining_uses=remaining_uses,
            redact=True,
        )
        run.seen_vault_secrets[entry_id] = secret
        orch._record_event(
            run,
            "reference_used",
            {
                "id": entry_id,
                "ref_kind": "vault",
                "label": (label or str(entry.get("site") or "") or entry_id)[:160],
                "site": str(entry.get("site") or "")[:120],
                "entry_kind": "bank_card",
                "account_masked": card.masked_number,
                "authorization": grant_scope,
            },
        )
        return {
            "ok": True,
            "entry_id": entry_id,
            "site": str(entry.get("site") or ""),
            "kind": "bank_card",
            "label": label,
            "account": str(entry.get("account") or ""),
            "card_masked": card.masked_number,
            "card_brand": card.brand,
            "card_expiry": card.expiry,
            "has_cvv": bool(card.cvv),
            "card_number_handle": num_handle,
            "secret_handle": num_handle,
            "requires_cvv_approval": True,
            "authorization": grant_scope,
            "remaining_uses": remaining_uses,
            "handling": (
                "卡号明文不会进入对话上下文，有效日期（card_expiry）可直接明文使用。"
                "请仅在受控提交接口 browser_type（text）或 protocol_http_request 中填入 card_number_handle；"
                "CVV 安全码不会随 vault_reference 返回，如需填写 CVV 必须单独调用 vault_card_cvv 申请独立人工审批。"
            ),
        }
    handle = f"{{{{vault:{entry_id}}}}}"
    existing = run.vault_handles.get(handle)
    if scope == "session" or ("vault_reference", entry_id) in run.reference_grants or (existing and existing.scope == "session"):
        grant_scope = "session"
        remaining_uses = None
    elif scope == "operator-picked":
        grant_scope = "operator-picked"
        remaining_uses = None
    else:
        grant_scope = "once"
        remaining_uses = 1
    run.vault_handles[handle] = VaultHandleGrant(
        handle=handle,
        entry_id=entry_id,
        secret=secret,
        scope=grant_scope,
        turn_id=run.turn_seq,
        remaining_uses=remaining_uses,
    )
    run.seen_vault_secrets[entry_id] = secret
    ref_used_payload: dict[str, Any] = {
        "id": entry_id,
        "ref_kind": "vault",
        "label": (label or str(entry.get("site") or "") or entry_id)[:160],
        "site": str(entry.get("site") or "")[:120],
        "authorization": grant_scope,
    }
    if entry_kind:
        ref_used_payload["entry_kind"] = entry_kind
    acct_masked = mask_secret(str(entry.get("account") or ""))
    if acct_masked:
        ref_used_payload["account_masked"] = acct_masked
    orch._record_event(run, "reference_used", ref_used_payload)
    return {
        "ok": True,
        "entry_id": entry_id,
        "site": str(entry.get("site") or ""),
        "kind": str(entry.get("kind") or ""),
        "label": label,
        "account": str(entry.get("account") or ""),
        "secret_handle": handle,
        "authorization": grant_scope,
        "remaining_uses": remaining_uses,
        "handling": (
            "密钥值不会进入对话上下文。仅限用于受控凭据提交接口 browser_type（text）或 "
            "protocol_http_request（headers/body/json_body/cookies），直接填入 secret_handle，"
            "执行层会在发出前替换真实值并对返回结果脱敏。严禁传给 sandbox_run_python 或写入文件；"
            "若授权范围为 once，将在单次提交或本轮结束后立即失效。"
        ),
    }


async def _handle_vault_totp_code(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    entry_id = str(args.get("entry_id") or "").strip()
    if not entry_id:
        return {"ok": False, "error": "entry_id 不能为空；请先用 vault_search 取得 kind=totp 的条目 ID。"}
    # Fetch metadata with reveal=False BEFORE authorizing so denied/invalid calls never
    # decrypt secrets or mutate `last_used_at`, and re-fetch after approval to pick up
    # any concurrent deletion, rotation, or expiration.
    meta = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=False)
    if not meta:
        return {"ok": False, "error": f"保险库条目 {entry_id} 不存在。"}
    if str(meta.get("kind") or "") != "totp":
        return {"ok": False, "error": f"条目 {entry_id} 的类型为 {meta.get('kind')}，不是 totp 2FA 令牌。"}
    if str(meta.get("status") or "") == "expired":
        return {"ok": False, "error": f"条目 {entry_id} 已标记为过期，无法生成动态验证码。"}
    expected = str(args.get("site") or "").strip()
    if expected and expected != str(meta.get("site") or ""):
        return {"ok": False, "error": f"站点不匹配：该条目属于 {meta.get('site')}，调用方声明的是 {expected}。"}
    label = str(meta.get("label") or "")
    allowed, scope = await orch._authorize_reference(
        run, ctx.name, entry_id, label or entry_id, "vault"
    )
    if not allowed:
        return {
            "ok": False,
            "error": "操作员未授权获取该 2FA 动态码。" if scope == "denied" else "等待授权超时，未生成 2FA 动态码。",
            "error_kind": "reference_not_authorized",
            "retryable": False,
        }
    try:
        entry = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=True)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    if not entry:
        return {"ok": False, "error": f"保险库条目 {entry_id} 在等待审批期间已被删除。"}
    if str(entry.get("kind") or "") != "totp":
        return {"ok": False, "error": f"条目 {entry_id} 的类型已变更为 {entry.get('kind')}，不是 totp 2FA 令牌。"}
    if str(entry.get("status") or "") == "expired":
        return {"ok": False, "error": f"条目 {entry_id} 已标记为过期，无法生成动态验证码。"}
    if expected and expected != str(entry.get("site") or ""):
        return {"ok": False, "error": f"站点不匹配：该条目属于 {entry.get('site')}，调用方声明的是 {expected}。"}
    label = str(entry.get("label") or label)
    secret = str(entry.get("secret") or "")
    if not secret:
        return {"ok": False, "error": f"条目 {entry_id} 缺少 TOTP 种子密钥。"}
    run.seen_vault_secrets[entry_id] = secret
    try:
        totp_res = generate_totp(secret)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    logger = getattr(orch.store, "log_audit", None)
    if callable(logger):
        try:
            logger(
                "vault",
                "totp_code",
                {"entry_id": entry_id, "site": str(entry.get("site") or ""), "source": "agent", "run_id": run.run_id},
            )
        except Exception:
            pass
    ref_used_payload: dict[str, Any] = {
        "id": entry_id,
        "ref_kind": "vault",
        "label": (label or str(entry.get("site") or "") or entry_id)[:160],
        "site": str(entry.get("site") or "")[:120],
        "entry_kind": "totp",
        "authorization": scope,
    }
    acct_masked = mask_secret(str(entry.get("account") or ""))
    if acct_masked:
        ref_used_payload["account_masked"] = acct_masked
    orch._record_event(run, "reference_used", ref_used_payload)
    return {
        "ok": True,
        "entry_id": entry_id,
        "site": str(entry.get("site") or ""),
        "label": label,
        "code": totp_res["code"],
        "remaining_seconds": totp_res["remaining_seconds"],
        "period": totp_res["period"],
        "digits": totp_res["digits"],
        "authorization": scope,
    }


async def _handle_vault_card_cvv(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    entry_id = str(args.get("entry_id") or "").strip()
    if not entry_id:
        return {"ok": False, "error": "entry_id 不能为空；请先用 vault_search 取得 kind=bank_card 的条目 ID。"}
    # Validate metadata with reveal=False BEFORE prompting so invalid/expired calls
    # never decrypt secrets or bump `last_used_at`.
    meta = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=False)
    if not meta:
        return {"ok": False, "error": f"保险库条目 {entry_id} 不存在。"}
    if str(meta.get("kind") or "") != "bank_card":
        return {"ok": False, "error": f"条目 {entry_id} 的类型为 {meta.get('kind')}，不是 bank_card 银行卡类型。"}
    if str(meta.get("status") or "") == "expired":
        return {"ok": False, "error": f"银行卡条目 {entry_id} 已标记为失效，无法获取 CVV。"}
    expected = str(args.get("site") or "").strip()
    if expected and expected != str(meta.get("site") or ""):
        return {"ok": False, "error": f"站点不匹配：该条目属于 {meta.get('site')}，调用方声明的是 {expected}。"}
    meta_ci = meta.get("card_info") if isinstance(meta.get("card_info"), dict) else {}
    if not meta_ci.get("has_cvv", True):
        return {"ok": False, "error": f"银行卡条目 {entry_id} 未保存 CVV 安全码。"}
    label = str(meta.get("label") or "")
    card_auth_detail = {
        "entry_kind": "bank_card",
        "card_masked": str(meta_ci.get("masked_number") or ""),
        "card_expiry": str(meta_ci.get("expiry") or ""),
        "card_brand": str(meta_ci.get("brand") or ""),
    }
    allowed, scope = await orch._authorize_reference(
        run, ctx.name, entry_id, label or entry_id, "vault", detail=card_auth_detail
    )
    if not allowed:
        return {
            "ok": False,
            "error": "操作员未批准获取该银行卡的 CVV 安全码。" if scope == "denied" else "等待 CVV 审批超时，已取消获取。",
            "error_kind": "reference_not_authorized",
            "retryable": False,
        }
    try:
        entry = await asyncio.to_thread(orch.store.get_vault_entry, entry_id, reveal=True)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc)}
    if not entry:
        return {"ok": False, "error": f"银行卡条目 {entry_id} 在等待审批期间已被删除。"}
    if str(entry.get("kind") or "") != "bank_card":
        return {"ok": False, "error": f"条目 {entry_id} 的类型已变更为 {entry.get('kind')}，不是 bank_card 银行卡类型。"}
    if str(entry.get("status") or "") == "expired":
        return {"ok": False, "error": f"银行卡条目 {entry_id} 已标记为失效，无法获取 CVV。"}
    if expected and expected != str(entry.get("site") or ""):
        return {"ok": False, "error": f"站点不匹配：该条目属于 {entry.get('site')}，调用方声明的是 {expected}。"}
    label = str(entry.get("label") or label)
    secret = str(entry.get("secret") or "")
    try:
        card = parse_bank_card_secret(secret, require_cvv=True)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    cvv_handle = f"{{{{vault:{entry_id}.cvv}}}}"
    # Single-use, current-turn-only grant; redact=False avoids false-positive scrubbing
    # of 3-4 digit numbers in general text while PAN remains protected via seen_vault_secrets.
    run.vault_handles[cvv_handle] = VaultHandleGrant(
        handle=cvv_handle,
        entry_id=entry_id,
        secret=card.cvv,
        scope="once",
        turn_id=run.turn_seq,
        remaining_uses=1,
        redact=False,
    )
    run.seen_vault_secrets[entry_id] = secret
    logger = getattr(orch.store, "log_audit", None)
    if callable(logger):
        try:
            logger(
                "vault",
                "card_cvv",
                {
                    "entry_id": entry_id,
                    "site": str(entry.get("site") or ""),
                    "card_masked": card.masked_number,
                    "source": "agent",
                    "run_id": run.run_id,
                },
            )
        except Exception:
            pass
    orch._record_event(
        run,
        "reference_used",
        {
            "id": entry_id,
            "ref_kind": "vault",
            "label": (label or str(entry.get("site") or "") or entry_id)[:160],
            "site": str(entry.get("site") or "")[:120],
            "entry_kind": "bank_card",
            "account_masked": card.masked_number,
            "authorization": "once",
            "tool": "vault_card_cvv",
        },
    )
    return {
        "ok": True,
        "entry_id": entry_id,
        "site": str(entry.get("site") or ""),
        "kind": "bank_card",
        "label": label,
        "card_masked": card.masked_number,
        "card_brand": card.brand,
        "card_expiry": card.expiry,
        "cvv_handle": cvv_handle,
        "authorization": "once",
        "remaining_uses": 1,
        "handling": (
            "CVV 安全码明文不会进入对话上下文。该句柄为一次性授权（单次使用或本轮结束即失效），"
            "仅限用于受控提交接口 browser_type（text）或 protocol_http_request（headers/body/json_body），"
            "严禁传给 sandbox_run_python 或写入文件。"
        ),
    }


HANDLERS: dict[str, ToolHandler] = {
    "vault_propose_credential": _handle_vault_propose_credential,
    "document_propose_archive": _handle_document_propose_archive,
    "source_propose_code": _handle_source_propose_code,
    "source_search": _handle_source_search,
    "source_reference": _handle_source_reference,
    "vault_search": _handle_vault_search,
    "document_search": _handle_document_search,
    "document_reference": _handle_document_reference,
    "vault_reference": _handle_vault_reference,
    "vault_totp_code": _handle_vault_totp_code,
    "vault_card_cvv": _handle_vault_card_cvv,
}

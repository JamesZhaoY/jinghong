"""Built-in mailbox account, site usage, and verification tool handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from ..orchestrator_models import ActiveRunState
    from . import ToolExecContext, ToolHandler


async def _handle_mail_list_accounts(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    inc_tags = args.get("include_tags") if isinstance(args.get("include_tags"), list) else None
    exc_tags = args.get("exclude_tags") if isinstance(args.get("exclude_tags"), list) else None
    raw_prov = str(args.get("provider") or "any").strip().lower()
    src_filter = "" if raw_prov in ("", "any") else raw_prov
    limit_val = max(1, min(int(args.get("limit") or 30), 100))
    offset_val = max(0, int(args.get("offset") or 0))
    include_full_usages = bool(args.get("include_site_usages", False))
    listed = orch.mail_gw.list_cached_accounts(
        search=str(args.get("search") or ""),
        source=src_filter,
        status=str(args.get("status") or ""),
        limit=limit_val,
        offset=offset_val,
        tag_ids=[str(x) for x in inc_tags] if inc_tags else None,
        exclude_tag_ids=[str(x) for x in exc_tags] if exc_tags else None,
        site_key=str(args.get("site_key") or ""),
        unused_for_site=str(args.get("unused_for_site") or ""),
        usage_status=str(args.get("usage_status") or ""),
        purpose=str(args.get("purpose") or ""),
    )
    page_emails = [
        str(a.get("email") or "")
        for a in (listed.get("accounts") or [])
        if isinstance(a, dict) and a.get("email")
    ]
    full_usages_map = (
        orch.store.get_mail_site_usages_map(page_emails, limit_per_email=50)
        if include_full_usages and page_emails
        else {}
    )
    compact_accounts: list[dict[str, Any]] = []
    for acc in listed.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        em_addr = str(acc.get("email") or "")
        entry: dict[str, Any] = {
            "email": em_addr,
            "source": str(acc.get("source") or ""),
            "kind": str(acc.get("kind") or ""),
            "label": str(acc.get("label") or ""),
            "status": str(acc.get("status") or ""),
            "has_token": bool(acc.get("has_token", 1)),
            "tags": [
                {
                    "id": str(t.get("id") or ""),
                    "name": str(t.get("name") or ""),
                    "color": str(t.get("color") or "slate"),
                    "is_system": bool(t.get("is_system")),
                }
                for t in (acc.get("tags") or [])
                if isinstance(t, dict)
            ],
            "usage_summary": acc.get("usage_summary") or {},
        }
        if include_full_usages:
            entry["site_usages"] = [
                {
                    "id": str(u.get("id") or ""),
                    "site_key": str(u.get("site_key") or ""),
                    "purpose": str(u.get("purpose") or ""),
                    "status": str(u.get("status") or ""),
                    "source": str(u.get("source") or ""),
                    "note": str(u.get("note") or ""),
                    "evidence": str(u.get("evidence") or ""),
                    "registered_at": u.get("registered_at"),
                    "updated_at": u.get("updated_at"),
                }
                for u in (full_usages_map.get(em_addr.lower()) or [])
            ]
        compact_accounts.append(entry)
    compact_tags = [
        {
            "id": str(t.get("id") or ""),
            "name": str(t.get("name") or ""),
            "color": str(t.get("color") or "slate"),
            "is_system": bool(t.get("is_system")),
            "account_count": int(t.get("account_count") or 0),
        }
        for t in (listed.get("mail_tags") or [])
        if isinstance(t, dict)
    ]
    return {
        "ok": True,
        "total": int(listed.get("total") or 0),
        "returned": len(compact_accounts),
        "offset": offset_val,
        "counts": listed.get("counts") or {},
        "tags": compact_tags,
        "accounts": compact_accounts,
    }


async def _handle_mail_list_site_usages(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    limit_val = max(1, min(int(args.get("limit") or 50), 200))
    offset_val = max(0, int(args.get("offset") or 0))
    res_u = orch.store.list_mail_site_usages(
        email=str(args.get("email") or ""),
        site_key=str(args.get("site_key") or ""),
        purpose=str(args.get("purpose") or ""),
        status=str(args.get("status") or ""),
        limit=limit_val,
        offset=offset_val,
    )
    usages = res_u.get("usages") or []
    return {
        "ok": True,
        "total": int(res_u.get("total") or 0),
        "returned": len(usages),
        "offset": offset_val,
        "usages": usages,
    }


async def _handle_mail_lease_address(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    inc_tags = args.get("include_tags") if isinstance(args.get("include_tags"), list) else None
    exc_tags = args.get("exclude_tags") if isinstance(args.get("exclude_tags"), list) else None
    return await orch.mail_gw.lease_address(
        target_scope=str(args.get("target_scope") or run.run_id),
        strategy=str(args.get("strategy") or "cursor"),
        specific_email=str(args.get("specific_email") or ""),
        provider=str(args.get("provider") or "any"),
        domain=str(args.get("domain") or ""),
        site_key=str(args.get("site_key") or ""),
        purpose=str(args.get("purpose") or "register"),
        include_tag_ids=[str(x) for x in inc_tags] if inc_tags else None,
        exclude_tag_ids=[str(x) for x in exc_tags] if exc_tags else None,
        run_id=run.run_id,
        browser_id=ctx.bid,
    )


async def _handle_mail_report_usage(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    usage_id = str(args.get("usage_id") or "").strip()
    status = str(args.get("status") or "").strip().lower()
    evidence = str(args.get("evidence") or "").strip()
    note = str(args.get("note") or "").strip()
    return orch.store.report_mail_site_usage(
        usage_id=usage_id,
        status=status,
        run_id=run.run_id,
        actor="task",
        evidence=evidence,
        note=note,
        allow_manual_override=False,
    )


async def _handle_mail_read_messages(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    target_em = str(args["email"]).strip()
    top_val = max(1, min(int(args.get("top") or 5), 20))
    include_body = True if args.get("include_body") is None else bool(args.get("include_body"))
    msgs = await orch.mail_gw.fetch_messages(
        target_em,
        top=top_val,
        subject_keyword=str(args.get("subject_keyword") or ""),
        sender_keyword=str(args.get("sender_keyword") or ""),
        since_epoch=float(args.get("since_epoch") or 0.0),
        include_sanitized_body=include_body,
    )
    first_code = next(
        (str(m.get("primary_code") or "").strip() for m in msgs if isinstance(m, dict) and str(m.get("primary_code") or "").strip()),
        "",
    )
    first_link = next(
        (str(m.get("primary_link") or "").strip() for m in msgs if isinstance(m, dict) and str(m.get("primary_link") or "").strip()),
        "",
    )
    return {
        "ok": True,
        "email": target_em,
        "count": len(msgs),
        "messages": msgs,
        "primary_code": first_code,
        "primary_link": first_link,
    }


async def _handle_mail_wait_verification(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch.mail_gw.wait_for_verification(
        str(args["email"]),
        subject_keyword=str(args.get("subject_keyword") or ""),
        sender_keyword=str(args.get("sender_keyword") or ""),
        timeout_sec=float(args.get("timeout_sec") or 60.0),
    )


HANDLERS: dict[str, ToolHandler] = {
    "mail_list_accounts": _handle_mail_list_accounts,
    "mail_list_site_usages": _handle_mail_list_site_usages,
    "mail_lease_address": _handle_mail_lease_address,
    "mail_report_usage": _handle_mail_report_usage,
    "mail_read_messages": _handle_mail_read_messages,
    "mail_wait_verification": _handle_mail_wait_verification,
}

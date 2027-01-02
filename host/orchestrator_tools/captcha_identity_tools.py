"""CAPTCHA solving, password/identity generation, and task planning/validation tool handlers."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from .. import identity_gen, password_gen
from ..log_utils import log_exception
from ..orchestrator_models import (
    ActiveRunState,
    _INTERNAL_PROMPT_RE,
    _sanitize_checkpoint_value,
    _successful_tool_call_ids,
)
from ..state_db import redact_secret_values
from ..task_validation import build_validation_report
from ..workflow_plan import (
    apply_plan_update,
    compute_plan_summary,
    synthesize_plan_from_checkpoint,
)

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from . import ToolExecContext, ToolHandler


async def _handle_vision_solve_captcha(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    orch._emit_browser_action(run, ctx.bid, "vision_solve_captcha", "正在处理人机验证", active=True)
    try:
        return await orch._vision_solve_captcha(run, ctx.sid, args)
    finally:
        orch._emit_browser_action(run, ctx.bid, "vision_solve_captcha", "正在处理人机验证", active=False)


async def _handle_captcha_driver(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    orch._emit_browser_action(run, ctx.bid, "captcha_driver", "正在处理人机验证", active=True)
    try:
        return await orch._captcha_driver(run, ctx.sid, args)
    finally:
        orch._emit_browser_action(run, ctx.bid, "captcha_driver", "正在处理人机验证", active=False)


async def _handle_judge_captcha(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    orch._emit_browser_action(run, ctx.bid, "judge_captcha", "正在判断人机验证", active=True)
    try:
        return await orch._judge_captcha(run, ctx.sid, args)
    finally:
        orch._emit_browser_action(run, ctx.bid, "judge_captcha", "正在判断人机验证", active=False)


async def _handle_captcha_solve_external(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._captcha_solve_external(run, ctx.sid, args)


async def _handle_password_generate(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    try:
        return password_gen.generate_password(
            complexity=str(args.get("complexity") or "medium"),
            length=args.get("length"),
            count=int(args.get("count") or 1),
            template=str(args.get("template") or ""),
            require_upper=args.get("require_upper"),
            require_lower=args.get("require_lower"),
            require_digit=args.get("require_digit"),
            require_symbol=args.get("require_symbol"),
            symbols=str(args.get("symbols") or password_gen.DEFAULT_SYMBOLS),
            exclude_ambiguous=bool(args.get("exclude_ambiguous", False)),
            exclude_chars=str(args.get("exclude_chars") or ""),
            must_start_with_letter=bool(args.get("must_start_with_letter", False)),
            max_repeat=int(args.get("max_repeat") or 0),
        )
    except password_gen.PasswordGenerationError as exc:
        return {"error": str(exc)}


async def _handle_identity_generate(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    explicit_cc = str(args.get("country_code") or "").strip()
    geo: dict[str, Any] = {}
    geo_source = "explicit"
    geo_warning = ""
    if explicit_cc:
        target_cc = explicit_cc
    elif run.is_subagent:
        # Subagents are air-gapped from proxy slots and gateway GeoIP probes.
        geo_source = "subagent_offline"
        target_cc = "US"
    else:
        cur_slot = (
            run.browser_slots.get(sid)
            or run.proxy_slots.get(sid)
            or (run.active_slot if bid == "default" else {})
        )
        slot_geo = cur_slot.get("geo_profile") if isinstance(cur_slot, dict) else None
        if isinstance(slot_geo, dict) and str(slot_geo.get("country_code") or "").strip():
            geo = slot_geo
            geo_source = "active_slot"
        else:
            try:
                slot_id = orch.get_slot_id_for_session(sid, run_id=run.run_id)
                probe_slot_id = slot_id
                if isinstance(cur_slot, dict) and (cur_slot.get("slot_id") or cur_slot.get("proxy_url")):
                    # Reuse the already-allocated slot without rotating its exit IP; just probe GeoIP.
                    if isinstance(cur_slot.get("slot_id"), int) and cur_slot["slot_id"] > 0:
                        probe_slot_id = cur_slot["slot_id"]
                    cand_geo: dict[str, Any] = {}
                else:
                    alloc_res = await orch.docker_mgr.allocate_working_slot(
                        slot_id=slot_id,
                        owner_run_id=run.run_id,
                        session_key=sid,
                    )
                    probed_slot = alloc_res.get("slot") if isinstance(alloc_res, dict) else None
                    if isinstance(probed_slot, dict):
                        run.proxy_slots[sid] = probed_slot
                        if sid in run.browser_slots or (run.run_id, bid) in orch._browser_active_sids:
                            run.browser_slots[sid] = probed_slot
                        if bid == "default" or not run.active_slot:
                            run.active_slot = probed_slot
                        cur_slot = probed_slot
                        if isinstance(probed_slot.get("slot_id"), int) and probed_slot["slot_id"] > 0:
                            probe_slot_id = probed_slot["slot_id"]
                    cand_geo = (
                        (cur_slot.get("geo_profile") if isinstance(cur_slot, dict) else None)
                        or (alloc_res.get("geo_profile") if isinstance(alloc_res, dict) else None)
                        or {}
                    )
                if isinstance(cand_geo, dict) and str(cand_geo.get("country_code") or "").strip():
                    geo = cand_geo
                    geo_source = "probed_slot"
                else:
                    probe_res = await orch.docker_mgr.gateway_request(
                        "POST", f"slots/{probe_slot_id}/probe", timeout=15.0
                    )
                    p_geo = (
                        (probe_res.get("geo_profile") if isinstance(probe_res, dict) else None)
                        or (
                            (probe_res.get("slot") or {}).get("geo_profile")
                            if isinstance(probe_res, dict)
                            else None
                        )
                        or {}
                    )
                    if isinstance(p_geo, dict) and str(p_geo.get("country_code") or "").strip():
                        geo = p_geo
                        geo_source = "probed_slot"
                        if isinstance(cur_slot, dict) and cur_slot:
                            cur_slot = {**cur_slot, "geo_profile": p_geo}
                            run.proxy_slots[sid] = cur_slot
                            if sid in run.browser_slots or (run.run_id, bid) in orch._browser_active_sids:
                                run.browser_slots[sid] = cur_slot
                            if bid == "default":
                                run.active_slot = cur_slot
                    else:
                        geo_source = "fallback"
                        geo_warning = "出口 IP 归属地探测未返回国家码，已按默认地区 US 生成"
            except Exception as exc:
                log_exception("AgentOrchestrator.identity_generate: exit IP probe fallback", exc)
                geo_source = "fallback"
                geo_warning = f"无法探测当前代理出口 IP（{exc}），已按默认地区 US 生成"
        target_cc = str(geo.get("country_code") or "US").strip() or "US"

    try:
        res_id = identity_gen.generate_identity(
            country_code=target_cc,
            locale=str(geo.get("locale") or ""),
            country=str(geo.get("country") or ""),
            city=str(args.get("city") or geo.get("city") or ""),
            exit_ip=str(geo.get("ip") or ""),
            geo_source=geo_source,
            gender=str(args.get("gender") or "any"),
            min_age=identity_gen.DEFAULT_MIN_AGE if args.get("min_age") is None else args.get("min_age"),
            max_age=identity_gen.DEFAULT_MAX_AGE if args.get("max_age") is None else args.get("max_age"),
            count=1 if args.get("count") is None else args.get("count"),
            username_min_length=6 if args.get("username_min_length") is None else args.get("username_min_length"),
            username_max_length=16 if args.get("username_max_length") is None else args.get("username_max_length"),
            username_style=str(args.get("username_style") or "auto"),
            allow_underscore=True if args.get("allow_underscore") is None else bool(args.get("allow_underscore")),
            allow_dot=False if args.get("allow_dot") is None else bool(args.get("allow_dot")),
        )
        if geo_warning:
            res_id["geo_warning"] = geo_warning
        return res_id
    except identity_gen.IdentityGenerationError as exc:
        return {"error": str(exc)}


async def _handle_task_plan(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    async with run.plan_lock:
        if run.deleted:
            return {"ok": False, "error": "当前会话已删除。"}
        plan_redaction_pairs = orch._collect_redaction_pairs(run)

        def _plan_sanitizer(val: Any) -> Any:
            redacted = redact_secret_values(val, plan_redaction_pairs) if plan_redaction_pairs else val
            return _sanitize_checkpoint_value(redacted)

        fallback_goal = ""
        for msg in reversed(run.messages):
            if msg.get("role") == "user":
                raw_u = str(msg.get("content") or "").strip()
                if raw_u and not _INTERNAL_PROMPT_RE.match(raw_u):
                    fallback_goal = str(_plan_sanitizer(raw_u))[:200]
                    break
        plan, warnings, err = apply_plan_update(
            run.workflow_plan,
            args if isinstance(args, dict) else {},
            fallback_goal=fallback_goal or str(_plan_sanitizer(run.title))[:200],
            sanitizer=_plan_sanitizer,
        )
        if err:
            return {"ok": False, "error": err, **({"warnings": warnings} if warnings else {})}
        if len(json.dumps(plan, ensure_ascii=False)) > 16_000:
            return {"ok": False, "error": "工作流计划超过 16KB，请精简步骤描述与备注。"}
        summary = compute_plan_summary(plan)
        prev_plan = run.workflow_plan
        prev_event_seq = run.event_seq
        run.workflow_plan = plan
        plan_ev = orch._record_event(
            run,
            "workflow_plan",
            {"plan": plan, "summary": summary},
            persist=False,
            broadcast=False,
        )
        orch._persist_run(run)
        persisted_ok, persist_err = await orch._flush_persist(run)
        if not persisted_ok or run.deleted:
            run.workflow_plan = prev_plan
            if plan_ev is not None and plan_ev in run.events:
                run.events.remove(plan_ev)
            if plan_ev is not None and run.event_seq == plan_ev.get("event_seq"):
                run.event_seq = prev_event_seq
            if run.persist_inflight and not run.deleted:
                orch._persist_run(run)
            return {"ok": False, "error": persist_err or "无法将工作流计划写入持久化存储。"}
        if plan_ev is not None and not run.is_subagent:
            orch._broadcast("agent_event", plan_ev)
        out_plan: dict[str, Any] = {"ok": True, "plan": plan, "summary": summary, "saved": True}
        if warnings:
            out_plan["warnings"] = warnings
        return out_plan


async def _handle_task_checkpoint(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    async with run.plan_lock:
        if run.deleted:
            return {"ok": False, "error": "当前会话已删除。"}
        cp_redaction_pairs = orch._collect_redaction_pairs(run)

        def _cp_sanitizer(val: Any) -> Any:
            redacted = redact_secret_values(val, cp_redaction_pairs) if cp_redaction_pairs else val
            return _sanitize_checkpoint_value(redacted)

        checkpoint = {
            "label": str(_cp_sanitizer(str(args.get("label") or "检查点")))[:120],
            "completed": [
                str(_cp_sanitizer(item))[:500]
                for item in (args.get("completed") or [])[:30]
            ],
            "state": _cp_sanitizer(args.get("state") if isinstance(args.get("state"), dict) else {}),
            "next_action": str(_cp_sanitizer(args.get("next_action") or ""))[:1000],
            "acceptance_criteria": [
                str(_cp_sanitizer(item))[:500]
                for item in (args.get("acceptance_criteria") or [])[:30]
            ],
            "saved_at": time.time(),
        }
        if len(json.dumps(checkpoint, ensure_ascii=False)) > 16_000:
            return {"error": "检查点超过 16KB，请缩短 state 和条目内容。", "ok": False}
        auto_plan = synthesize_plan_from_checkpoint(
            checkpoint,
            run.workflow_plan,
            fallback_goal=str(_cp_sanitizer(run.title))[:200],
            sanitizer=_cp_sanitizer,
        )
        if auto_plan is not None and len(json.dumps(auto_plan, ensure_ascii=False)) > 16_000:
            auto_plan = None
        prev_cp = run.checkpoint
        prev_plan = run.workflow_plan
        prev_event_seq = run.event_seq
        run.checkpoint = checkpoint
        if auto_plan is not None:
            run.workflow_plan = auto_plan
        appended_evs: list[dict[str, Any]] = []
        cp_ev = orch._record_event(
            run,
            "task_checkpoint",
            {"checkpoint": checkpoint},
            persist=False,
            broadcast=False,
        )
        if cp_ev is not None:
            appended_evs.append(cp_ev)
        if auto_plan is not None:
            plan_ev = orch._record_event(
                run,
                "workflow_plan",
                {"plan": auto_plan, "summary": compute_plan_summary(auto_plan)},
                persist=False,
                broadcast=False,
            )
            if plan_ev is not None:
                appended_evs.append(plan_ev)
        orch._persist_run(run)
        persisted_ok, persist_err = await orch._flush_persist(run)
        if not persisted_ok or run.deleted:
            run.checkpoint = prev_cp
            run.workflow_plan = prev_plan
            for ev in appended_evs:
                if ev in run.events:
                    run.events.remove(ev)
            if appended_evs and run.event_seq == appended_evs[-1].get("event_seq"):
                run.event_seq = prev_event_seq
            if run.persist_inflight and not run.deleted:
                orch._persist_run(run)
            return {"ok": False, "error": persist_err or "无法将检查点写入持久化存储。"}
        if not run.is_subagent:
            for ev in appended_evs:
                orch._broadcast("agent_event", ev)
        folded_cnt = 0
        if args.get("fold_exploration", True) is not False:
            folded_cnt = await orch._fold_completed_phase_explorations_async(run)
            if folded_cnt > 0:
                orch._persist_run(run)
        out_cp: dict[str, Any] = {"ok": True, "checkpoint": checkpoint, "saved": True}
        if folded_cnt > 0:
            out_cp["phase_folded_messages"] = folded_cnt
        return out_cp


async def _handle_task_validate(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    report = build_validation_report(
        args.get("goal"),
        args.get("checks"),
        successful_tool_call_ids=_successful_tool_call_ids(run.events),
    )
    if not report.get("ok"):
        report["hint"] = (
            "部分检查项未通过校验；如任务已实际完成，请补充本次运行中真实成功工具调用的 "
            "evidence_tool_call_id 后重新调用 task_validate，否则请先补齐未完成项。"
        )
    run.validation_attempted = True
    run.validation_passed = bool(report.get("ok"))
    orch._record_event(run, "task_validation", {"report": report})
    return report


HANDLERS: dict[str, ToolHandler] = {
    "vision_solve_captcha": _handle_vision_solve_captcha,
    "captcha_driver": _handle_captcha_driver,
    "judge_captcha": _handle_judge_captcha,
    "captcha_solve_external": _handle_captcha_solve_external,
    "password_generate": _handle_password_generate,
    "identity_generate": _handle_identity_generate,
    "task_plan": _handle_task_plan,
    "task_checkpoint": _handle_task_checkpoint,
    "task_validate": _handle_task_validate,
}

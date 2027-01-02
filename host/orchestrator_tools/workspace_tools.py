"""Sandbox workspace, REA analysis, batch execution, evidence read, and subagent tool handlers."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ..document_parser import is_local_doc_filename
from ..log_utils import log_exception
from ..orchestrator_models import ActiveRunState, _scrub_cvv_values
from ..workflow_batch import run_parameterized_batch

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from . import ToolExecContext, ToolHandler


_SUBAGENT_MUTATING_FS_ACTIONS = frozenset(
    {
        "write",
        "append",
        "create",
        "edit",
        "replace",
        "overwrite",
        "save",
        "delete",
        "remove",
        "rm",
        "mkdir",
        "move",
        "rename",
    }
)


def _is_allowed_subagent_write_path(
    raw_path: Any,
    *,
    subagent_name: str,
    sandbox_scope_id: str,
    allow_dir_itself: bool = False,
) -> bool:
    """Enforce that a teammate's mutating sandbox_fs target stays strictly inside `sub_<name>/`."""
    sname = (subagent_name or "").strip().lower()
    if not sname:
        return False
    raw = str(raw_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw:
        return False
    raw_parts = [seg for seg in raw.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in raw_parts):
        return False
    if raw.startswith("/"):
        if not raw.startswith("/sandbox/"):
            return False
        raw = raw[len("/sandbox/") :]
    parts = [seg for seg in raw.split("/") if seg and seg != "."]
    if not parts:
        return False
    if parts[0] in ("workspace", "artifacts"):
        return False
    scope_dir = sandbox_scope_id if sandbox_scope_id.startswith("run_") else f"run_{sandbox_scope_id}"
    while parts and parts[0] == "tmp":
        parts = parts[1:]
    if parts and parts[0].startswith("run_"):
        if parts[0] != scope_dir:
            return False
        while parts and parts[0] == scope_dir:
            parts = parts[1:]
    expected_dir = f"sub_{sname}"
    min_depth = 1 if allow_dir_itself else 2
    return len(parts) >= min_depth and parts[0] == expected_dir


def _subagent_evidence_id_visible(run: ActiveRunState, evidence_id: str) -> bool:
    """Return True if `evidence_id` was passed to or produced during this subagent's own conversation."""
    eid = (evidence_id or "").strip()
    if not eid:
        return False
    for msg in run.messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if eid in content:
                return True
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and eid in str(block.get("text") or ""):
                    return True
                if isinstance(block, str) and eid in block:
                    return True
    return False


async def _handle_subagent_spawn(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._tool_subagent_spawn(run, args)


async def _handle_subagent_wait(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._tool_subagent_wait(run, args)


async def _handle_subagent_list(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._tool_subagent_list(run, args)


async def _handle_subagent_send(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._tool_subagent_send(run, args)


async def _handle_subagent_stop(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch._tool_subagent_stop(run, args)


async def _handle_rea_analyze_js_bundle(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    rea_args: dict[str, Any] = {
        "input_path": args["input_path"],
        "format": "auto",
        "detail": "summary",
    }
    if args.get("source_paths"):
        rea_args["source_paths"] = args["source_paths"]
    return await orch.docker_mgr.sandbox_rpc(
        "POST",
        "rea/call",
        json_body={"session_id": ctx.sandbox_sid, "tool_name": "analyze_javascript_application", "arguments": rea_args},
        timeout=180.0,
    )


async def _handle_rea_inspect_har_capture(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    rea_args: dict[str, Any] = {"capture_path": args["capture_path"], "format": "har"}
    if args.get("record_ordinals"):
        rea_args["record_ordinals"] = args["record_ordinals"]
    return await orch.docker_mgr.sandbox_rpc(
        "POST",
        "rea/call",
        json_body={"session_id": ctx.sandbox_sid, "tool_name": "inspect_web_network_capture", "arguments": rea_args},
        timeout=150.0,
    )


async def _handle_rea_inspect_evidence_view(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch.docker_mgr.sandbox_rpc(
        "POST",
        "rea/call",
        json_body={
            "session_id": ctx.sandbox_sid,
            "tool_name": "inspect_analysis_view",
            "arguments": {
                "source": {"kind": "retained-evidence", "evidence_id": args["evidence_id"]},
                "view": args["view"],
            },
        },
    )


async def _handle_rea_call_any_tool(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch.docker_mgr.sandbox_rpc(
        "POST",
        "rea/call",
        json_body={"session_id": ctx.sandbox_sid, "tool_name": args["tool_name"], "arguments": args.get("arguments") or {}},
        timeout=180.0,
    )


async def _handle_rea_build_agent_env(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch.docker_mgr.sandbox_rpc(
        "POST",
        "rea/environment-build",
        json_body={"session_id": ctx.sandbox_sid, "har_path": args["har_path"], "output_dir": args["output_dir"]},
        timeout=150.0,
    )


async def _handle_sandbox_fs(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    bid = ctx.bid
    sandbox_scope_id = ctx.sandbox_scope_id
    sandbox_sid = ctx.sandbox_sid
    act = args["action"]
    p = args["path"]
    if run.is_subagent:
        if args.get("persist") is True:
            return {
                "ok": False,
                "error": (
                    "子代理禁止使用 persist=true 写入持久化工作区；"
                    f"请将临时文件写入 `sub_{run.subagent_name}/` 并将成果汇报给 Lead。"
                ),
                "error_kind": "policy_denied",
                "retryable": False,
            }
        act_low = str(act or "").strip().lower()
        if act_low in _SUBAGENT_MUTATING_FS_ACTIONS:
            check_paths = [p]
            if act_low in ("move", "rename"):
                for extra_k in ("dst", "new_path", "target", "dest", "to"):
                    if extra_k in args and args.get(extra_k) is not None:
                        check_paths.append(args.get(extra_k))
            for candidate_path in check_paths:
                if not _is_allowed_subagent_write_path(
                    candidate_path,
                    subagent_name=run.subagent_name,
                    sandbox_scope_id=sandbox_scope_id,
                    allow_dir_itself=(act_low == "mkdir"),
                ):
                    return {
                        "ok": False,
                        "error": (
                            f"子代理仅允许在专属目录 `sub_{run.subagent_name}/`（或 `tmp/sub_{run.subagent_name}/`）内写入或修改文件，"
                            f"禁止修改 Lead 或其他子代理的文件（拒绝路径：{candidate_path}）。"
                        ),
                        "error_kind": "policy_denied",
                        "retryable": False,
                    }
    if act == "list":
        return await orch.docker_mgr.sandbox_rpc("GET", "fs/list", params={"path": p})
    if act == "read":
        read_params: dict[str, Any] = {"path": p, "session_id": sandbox_sid, "run_id": sandbox_scope_id}
        if bid != "default":
            read_params["browser_id"] = bid
        return await orch.docker_mgr.sandbox_rpc("GET", "fs/read", params=read_params)
    if act == "write":
        if is_local_doc_filename(p):
            return {
                "ok": False,
                "error": (
                    f"禁止在本地沙盒落地文档性文件（{p}）。"
                    "所有分析报告与文档只能通过 document_propose_archive 提交至文档库"
                    "（包含关键分析、结论与核心代码实现，不含本地证据路径）。"
                ),
                "error_kind": "local_doc_forbidden",
                "retryable": False,
            }
        return await orch.docker_mgr.sandbox_rpc(
            "POST", "fs/write", json_body={
                "path": p, "content": str(args.get("content") or ""),
                "session_id": sandbox_sid, "run_id": sandbox_scope_id,
                "browser_id": "" if bid == "default" else bid,
                "persist": False if run.is_subagent else (args.get("persist") is True),
                "append": args.get("append") is True,
            }
        )
    raise ValueError(f"Unknown sandbox_fs action: {act}")


async def _handle_sandbox_run_python(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    sandbox_scope_id = ctx.sandbox_scope_id
    sandbox_sid = ctx.sandbox_sid
    use_px = bool(args.get("use_active_proxy", False))
    use_direct = bool(args.get("use_direct_egress", False))
    direct_proxy_url = ""
    if run.is_subagent:
        if use_px or use_direct:
            return {
                "ok": False,
                "error": "子代理不支持使用外网代理槽位或本机直连出口，请仅执行离线分析，或将需要外网访问的步骤交由 Lead 执行。",
                "error_kind": "policy_denied",
                "retryable": False,
            }
        px_url = ""
        direct_proxy_url = ""
    else:
        settings = orch.store.get_settings()
        direct_url = orch._get_direct_egress_url()
        if use_px:
            cur_slot = run.proxy_slots.get(sid) or run.browser_slots.get(sid) or run.active_slot
            px_url = cur_slot.get("proxy_url", "") if isinstance(cur_slot, dict) else ""
            if direct_url and (use_direct or bool(settings.get("proxy_direct_downloads", True))):
                direct_proxy_url = direct_url
        elif use_direct:
            px_url = direct_url
            if direct_url:
                direct_proxy_url = direct_url
        else:
            px_url = ""
    py_body: dict[str, Any] = {
        "session_id": sandbox_sid,
        "run_id": sandbox_scope_id,
        "browser_id": "" if bid == "default" else bid,
        "code": str(args.get("code") or ""),
        "script_path": str(args.get("script_path") or ""),
        "proxy_url": px_url,
    }
    if run.is_subagent:
        py_body["direct_proxy_url"] = ""
    elif direct_proxy_url:
        py_body["direct_proxy_url"] = direct_proxy_url
    if isinstance(args.get("args"), list):
        py_body["args"] = [str(x) for x in args["args"][:64]]
    if args.get("timeout_sec") is not None:
        try:
            py_body["timeout_sec"] = max(1.0, min(float(args["timeout_sec"]), 300.0))
        except (TypeError, ValueError):
            pass
    return await orch.docker_mgr.sandbox_rpc("POST", "exec/python", json_body=py_body)


async def _handle_workflow_run_batch(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await run_parameterized_batch(orch, run, args, tool_call_id=ctx.tool_call_id)


async def _handle_result_read(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    evidence_id = str(args.get("evidence_id") or "")
    if run.analysis_mode == "manual" and evidence_id not in run.selected_evidence:
        if not (run.is_subagent and _subagent_evidence_id_visible(run, evidence_id)):
            return {"error": "手动模式只允许读取操作员选择的证据。"}
    # Subagent evidence is retained under `sandbox_scope_id` (Lead's run_id) so Lead
    # and teammates share a single clean namespace; keep legacy child-id fallbacks too.
    scope_id = run.sandbox_scope_id
    if run.is_subagent:
        read_ids = [scope_id] if scope_id == run.run_id else [scope_id, run.run_id]
    else:
        read_ids = [run.run_id]
        for rec in orch._subagent_records_for(run.run_id).values():
            if rec.run_id and rec.run_id not in read_ids:
                read_ids.append(rec.run_id)
    page: Any = None
    last_error = ""
    redaction_pairs = orch._collect_redaction_pairs(run, include_mail_otp=True)
    for rid in read_ids:
        try:
            page = await asyncio.to_thread(
                orch.evidence.read,
                rid,
                evidence_id,
                secret_pairs=redaction_pairs,
                path=str(args.get("path") or ""),
                offset=int(args.get("offset") or 0),
                limit=max(1, min(8000, int(args.get("limit") or 8000))),
            )
            break
        except (KeyError, ValueError) as exc:
            last_error = str(exc)
    if page is None:
        return {"error": last_error or f"证据不存在：{evidence_id}"}
    cvv_pairs = orch._collect_cvv_pairs_for_run(run)
    if cvv_pairs:
        page = _scrub_cvv_values(page, cvv_pairs)

    try:
        await asyncio.to_thread(orch.evidence_memory.record, scope_id, evidence_id, ref_line=evidence_id)
    except Exception as exc:
        log_exception("record_evidence", exc)
    return page


HANDLERS: dict[str, ToolHandler] = {
    "subagent_spawn": _handle_subagent_spawn,
    "subagent_wait": _handle_subagent_wait,
    "subagent_list": _handle_subagent_list,
    "subagent_send": _handle_subagent_send,
    "subagent_stop": _handle_subagent_stop,
    "rea_analyze_js_bundle": _handle_rea_analyze_js_bundle,
    "rea_inspect_har_capture": _handle_rea_inspect_har_capture,
    "rea_inspect_evidence_view": _handle_rea_inspect_evidence_view,
    "rea_call_any_tool": _handle_rea_call_any_tool,
    "rea_build_agent_env": _handle_rea_build_agent_env,
    "sandbox_fs": _handle_sandbox_fs,
    "sandbox_run_python": _handle_sandbox_run_python,
    "workflow_run_batch": _handle_workflow_run_batch,
    "result_read": _handle_result_read,
}

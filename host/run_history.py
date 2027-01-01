"""Run history slicing helpers shared by the web API layer."""

from __future__ import annotations

import bisect
import copy
import json
import re
from typing import Any


class ForkConflictError(ValueError):
    """Raised when a run cannot be safely forked at the requested round (maps to HTTP 409)."""


_FORK_STRIP_EVENT_FIELDS = frozenset(
    {
        "execution_id",
        "slot_id",
        "session_key",
        "browser_session_key",
        "run_id",
    }
)
_RECOVERY_USER_PREFIX = "[恢复信息]"


def _is_internal_user_msg(msg: Any) -> bool:
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    raw = str(msg.get("content") or "")
    at = raw.find(_OPERATOR_REF_MARKER)
    stripped = (raw[:at] if at >= 0 else raw).strip()
    return bool(stripped and _INTERNAL_USER_MSG_RE.match(stripped))


def _is_recovery_user_msg(msg: Any) -> bool:
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    return str(msg.get("content") or "").lstrip().startswith(_RECOVERY_USER_PREFIX)


_FORK_STRIP_EVENT_KINDS = frozenset(
    {
        "waiting_for_human",
        "human_input_requested",
        "hitl_request",
        "hitl_resumed",
        "reference_requested",
        "reference_approval_requested",
        "reference_decision",
        "browser_action",
        "browser_preview",
        "status_change",
        "task_checkpoint",
        "workflow_plan",
        "workflow_stall",
        "context_compacted",
        "context_compacting",
    }
)

_INTERNAL_USER_MSG_RE = re.compile(r"^\[(?:熔断|恢复信息|系统|内部|提示|人工接管)")
_STEER_MSG_PREFIX = "[操作员运行中插话纠偏]"
_OPERATOR_REF_MARKER = "\n\n[操作员手动引用]"


def _is_visible_round_start(msg: Any) -> bool:
    """Match frontend `events.ts` visible non-steered user turn boundaries."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    raw = str(msg.get("content") or "")
    at = raw.find(_OPERATOR_REF_MARKER)
    stripped = raw[:at] if at >= 0 else raw
    steered = bool(msg.get("steered")) or stripped.startswith(_STEER_MSG_PREFIX)
    if steered:
        return False
    text = stripped.strip()
    if not text or _INTERNAL_USER_MSG_RE.match(text):
        return False
    return True


def validate_tool_call_pairing(messages: list[Any]) -> None:
    """Validate that every assistant tool_call in `messages` has a matching tool result and vice versa."""
    pending_call_ids: list[str] = []
    pending_set: set[str] = set()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "assistant":
            if pending_call_ids:
                raise ForkConflictError("选定轮次内存在未闭合的工具调用，暂无法分支。")
            raw_tcs = msg.get("tool_calls")
            if isinstance(raw_tcs, list) and raw_tcs:
                for tc in raw_tcs:
                    if not isinstance(tc, dict):
                        raise ForkConflictError("选定轮次内存在损坏的工具调用记录，暂无法分支。")
                    cid = str(tc.get("id") or "").strip()
                    if not cid:
                        raise ForkConflictError("选定轮次内存在缺少编号的工具调用，暂无法分支。")
                    if cid in pending_set:
                        raise ForkConflictError("选定轮次内存在重复的工具调用编号，暂无法分支。")
                    pending_call_ids.append(cid)
                    pending_set.add(cid)
        elif role == "tool":
            cid = str(msg.get("tool_call_id") or "").strip()
            if not cid or cid not in pending_set:
                raise ForkConflictError("选定轮次内存在孤立的工具返回消息，暂无法分支。")
            pending_set.remove(cid)
            pending_call_ids.remove(cid)
        elif role == "user":
            if pending_call_ids:
                raise ForkConflictError("选定轮次内工具调用缺少对应结果，暂无法分支。")
    if pending_call_ids:
        raise ForkConflictError("选定轮次末尾仍有未完成的工具调用，请等待该轮结束后再分支。")


def slice_run_for_fork(
    messages: list[Any],
    events: list[Any],
    *,
    round_index: int,
    is_active_turn_open: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Slice complete `messages` (and best-effort `events`) through 1-based `round_index` for forking."""
    visible_starts = [idx for idx, m in enumerate(messages) if _is_visible_round_start(m)]
    total_rounds = len(visible_starts)
    if total_rounds == 0:
        raise ForkConflictError("该任务暂无可分支的对话轮次。")
    if round_index < 1 or round_index > total_rounds:
        raise ValueError(f"指定的分支轮次超出范围（有效范围 1..{total_rounds}）。")
    if is_active_turn_open and round_index == total_rounds:
        raise ForkConflictError("当前轮次尚未结束，请等待完成或选择更早的已完成轮次进行分支。")

    round_start_msg_idx = visible_starts[round_index - 1]
    cut_end = visible_starts[round_index] if round_index < total_rounds else len(messages)
    # Trim trailing internal user messages (e.g. `[恢复信息]` prepended for the NEXT round)
    # sitting after the final assistant message of `round_index` (P2-02).
    while cut_end > round_start_msg_idx + 1 and _is_internal_user_msg(messages[cut_end - 1]):
        cut_end -= 1

    round_slice = messages[round_start_msg_idx:cut_end]
    if not any(isinstance(m, dict) and m.get("role") == "assistant" for m in round_slice):
        raise ForkConflictError("所选轮次尚未产出完整助手回复，暂无法分支。")

    # Drop any stale `[恢复信息]` recovery notices whose checkpoints/plans are cleared on fork.
    fork_messages = [
        copy.deepcopy(m)
        for m in messages[:cut_end]
        if isinstance(m, dict) and not _is_recovery_user_msg(m)
    ]
    validate_tool_call_pairing(fork_messages)

    # Events are auxiliary display data (may already be truncated to last 300/400 entries).
    slice_call_ids, slice_msg_ids = _collect_msg_refs(fork_messages)
    user_ev_idxs = [
        i for i, ev in enumerate(events) if isinstance(ev, dict) and ev.get("kind") == "user_message"
    ]
    ev_offset = total_rounds - len(user_ev_idxs)
    ev_round_end = round_index - ev_offset

    ev_hi = 0
    if user_ev_idxs and ev_round_end > 0:
        ev_hi = user_ev_idxs[ev_round_end] if ev_round_end < len(user_ev_idxs) else len(events)
        if (
            ev_round_end < len(user_ev_idxs)
            and ev_hi > 0
            and isinstance(events[ev_hi - 1], dict)
            and events[ev_hi - 1].get("kind") == "reference_picked"
        ):
            ev_hi -= 1

    fork_events: list[dict[str, Any]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        if kind in _FORK_STRIP_EVENT_KINDS:
            continue
        mid = str(ev.get("msg_id") or "").strip()
        in_range = idx < ev_hi
        if in_range or _event_matches_call_ids(ev, slice_call_ids) or (mid and mid in slice_msg_ids):
            cleaned_ev = copy.deepcopy(ev)
            for stale_field in _FORK_STRIP_EVENT_FIELDS:
                cleaned_ev.pop(stale_field, None)
            fork_events.append(cleaned_ev)

    meta = {
        "round_index": round_index,
        "total_rounds": total_rounds,
        "messages_count": len(fork_messages),
        "events_count": len(fork_events),
    }
    return fork_messages, fork_events, meta


def _collect_msg_refs(msgs: list[Any]) -> tuple[set[str], set[str]]:
    call_ids: set[str] = set()
    msg_ids: set[str] = set()
    for m in msgs:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("msg_id") or "").strip()
        if mid:
            msg_ids.add(mid)
        role = m.get("role")
        if role == "assistant":
            tcs = m.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict):
                        cid = str(tc.get("id") or "").strip()
                        if cid:
                            call_ids.add(cid)
        elif role == "tool":
            cid = str(m.get("tool_call_id") or "").strip()
            if cid:
                call_ids.add(cid)
    return call_ids, msg_ids


def _event_call_id(ev: Any) -> str:
    if not isinstance(ev, dict):
        return ""
    return str(ev.get("tool_call_id") or ev.get("call_id") or ev.get("id") or "").strip()


def _event_matches_call_ids(ev: Any, call_ids: set[str]) -> bool:
    if not isinstance(ev, dict) or not call_ids:
        return False
    cid = _event_call_id(ev)
    if cid and cid in call_ids:
        return True
    if ev.get("kind") == "tool_plan":
        edges = ev.get("edges")
        if isinstance(edges, list):
            for edge in edges:
                if isinstance(edge, dict):
                    eid = str(edge.get("id") or "").strip()
                    if eid and eid in call_ids:
                        return True
    return False


def _slice_run_history(
    messages: list[Any],
    events: list[Any],
    *,
    tail_rounds: int | None = None,
    before_msg_index: int | None = None,
    limit_rounds: int = 2,
) -> tuple[list[Any], list[Any], dict[str, Any]]:
    """Slice a run's `messages` and `events` on round boundaries for fast initial switch + pull-up pagination."""
    total_messages = len(messages)
    visible_starts = [idx for idx, m in enumerate(messages) if _is_visible_round_start(m)]
    round_starts = list(visible_starts)
    if total_messages > 0:
        if not round_starts:
            round_starts = [0]
        elif round_starts[0] > 0:
            has_leading_assistant = any(
                isinstance(m, dict) and m.get("role") == "assistant"
                for m in messages[: round_starts[0]]
            )
            if has_leading_assistant:
                round_starts.insert(0, 0)
    total_rounds = len(round_starts)

    tool_results_ok: dict[str, bool] = {}
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "tool":
            cid = str(m.get("tool_call_id") or "").strip()
            if cid:
                raw_c = str(m.get("content") or "")
                is_fail = False
                if raw_c.lstrip().startswith("{"):
                    try:
                        parsed_c = json.loads(raw_c)
                        if isinstance(parsed_c, dict) and (parsed_c.get("ok") is False or bool(parsed_c.get("error"))):
                            is_fail = True
                    except Exception:
                        pass
                tool_results_ok[cid] = not is_fail

    msg_tool_calls = 0
    has_doc_archived = False
    has_source_proposed = False
    has_cred_proposed = False
    used_browser = False
    used_rea = False
    used_protocol = False
    ran_python = False
    used_mail = False
    wrote_workspace = False
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant":
            tcs = m.get("tool_calls")
            if isinstance(tcs, list):
                msg_tool_calls += len(tcs)
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tname = str(tc.get("name") or fn.get("name") or "").strip()
                    if not tname:
                        continue
                    cid = str(tc.get("id") or "").strip()
                    is_ok = tool_results_ok.get(cid, True)
                    if tname == "document_propose_archive" and is_ok:
                        has_doc_archived = True
                    elif tname == "source_propose_code" and is_ok:
                        has_source_proposed = True
                    elif tname == "vault_propose_credential" and is_ok:
                        has_cred_proposed = True
                    elif tname.startswith("browser_") and tname != "browser_close_session":
                        used_browser = True
                    elif tname.startswith("rea_"):
                        used_rea = True
                    elif tname == "protocol_http_request" and is_ok:
                        used_protocol = True
                    elif tname == "sandbox_run_python" and is_ok:
                        ran_python = True
                    elif tname in ("mail_wait_verification", "mail_lease_address"):
                        used_mail = True
                    if is_ok:
                        if tname == "browser_export_artifacts":
                            wrote_workspace = True
                        elif tname == "sandbox_fs":
                            raw_args = tc.get("arguments") if "arguments" in tc else fn.get("arguments")
                            if isinstance(raw_args, str):
                                try:
                                    raw_args = json.loads(raw_args)
                                except Exception:
                                    raw_args = {}
                            if isinstance(raw_args, dict) and str(raw_args.get("action") or "").strip().lower() == "write":
                                wrote_workspace = True

    tool_summary = {
        "has_doc_archived": has_doc_archived,
        "has_source_proposed": has_source_proposed,
        "has_cred_proposed": has_cred_proposed,
        "used_browser": used_browser,
        "used_rea": used_rea,
        "used_protocol": used_protocol,
        "ran_python": ran_python,
        "used_mail": used_mail,
        "wrote_workspace": wrote_workspace,
    }
    ev_tool_starts = sum(
        1 for ev in events if isinstance(ev, dict) and ev.get("kind") == "tool_start"
    )
    total_tool_calls = max(msg_tool_calls, ev_tool_starts)

    if before_msg_index is None and tail_rounds is None:
        return (
            messages,
            events,
            {
                "mode": "full",
                "msg_start": 0,
                "msg_end": total_messages,
                "total_messages": total_messages,
                "round_start": 0,
                "round_end": total_rounds,
                "total_rounds": total_rounds,
                "has_more": False,
                "remaining_rounds": 0,
                "total_tool_calls": total_tool_calls,
                "tool_summary": tool_summary,
            },
        )

    if before_msg_index is not None:
        safe_before = max(0, min(int(before_msg_index), total_messages))
        safe_limit = max(1, min(int(limit_rounds or 2), 20))
        end_round_idx = bisect.bisect_left(round_starts, safe_before)
        start_round_idx = max(0, end_round_idx - safe_limit)
        if safe_before == 0 or start_round_idx >= end_round_idx:
            msg_start = 0
            msg_end = 0
            round_start = 0
            round_end = 0
        else:
            msg_start = 0 if start_round_idx == 0 else round_starts[start_round_idx]
            msg_end = safe_before
            round_start = start_round_idx
            round_end = end_round_idx
        sliced_messages = messages[msg_start:msg_end]
        slice_call_ids, slice_msg_ids = _collect_msg_refs(sliced_messages)
        user_ev_idxs = [
            i for i, ev in enumerate(events) if isinstance(ev, dict) and ev.get("kind") == "user_message"
        ]
        # Align event rounds from the tail if events_json still retains user_message boundaries.
        ev_offset = total_rounds - len(user_ev_idxs)
        ev_lo = -1
        ev_hi = -1
        if user_ev_idxs and round_end > round_start:
            ev_round_start = round_start - ev_offset
            ev_round_end = round_end - ev_offset
            if ev_round_end > 0 and ev_round_start < len(user_ev_idxs):
                ev_lo = user_ev_idxs[max(0, ev_round_start)]
                if ev_lo > 0 and isinstance(events[ev_lo - 1], dict) and events[ev_lo - 1].get("kind") == "reference_picked":
                    ev_lo -= 1
                ev_hi = user_ev_idxs[ev_round_end] if ev_round_end < len(user_ev_idxs) else len(events)
                if (
                    ev_round_end < len(user_ev_idxs)
                    and ev_hi > ev_lo
                    and isinstance(events[ev_hi - 1], dict)
                    and events[ev_hi - 1].get("kind") == "reference_picked"
                ):
                    ev_hi -= 1
        sliced_events: list[Any] = []
        for idx, ev in enumerate(events):
            if not isinstance(ev, dict):
                continue
            mid = str(ev.get("msg_id") or "").strip()
            in_range = ev_lo >= 0 and ev_lo <= idx < ev_hi
            if in_range or _event_matches_call_ids(ev, slice_call_ids) or (mid and mid in slice_msg_ids):
                sliced_events.append(ev)
        has_more = msg_start > 0 and round_start > 0
        return (
            sliced_messages,
            sliced_events,
            {
                "mode": "before",
                "msg_start": msg_start,
                "msg_end": msg_end,
                "total_messages": total_messages,
                "round_start": round_start,
                "round_end": round_end,
                "total_rounds": total_rounds,
                "has_more": has_more,
                "remaining_rounds": round_start if has_more else 0,
                "total_tool_calls": total_tool_calls,
                "tool_summary": tool_summary,
            },
        )

    # Tail mode: return only the latest `tail_rounds` rounds.
    safe_tail = max(1, min(int(tail_rounds or 1), 50))
    start_round_idx = max(0, total_rounds - safe_tail)
    msg_start = 0 if start_round_idx == 0 or not round_starts else round_starts[start_round_idx]
    msg_end = total_messages
    sliced_messages = messages[msg_start:msg_end]
    if msg_start == 0:
        sliced_events = events
    else:
        slice_call_ids, slice_msg_ids = _collect_msg_refs(sliced_messages)
        older_call_ids, older_msg_ids = _collect_msg_refs(messages[:msg_start])
        rounds_returned = max(1, total_rounds - start_round_idx)
        user_ev_idxs = [
            i for i, ev in enumerate(events) if isinstance(ev, dict) and ev.get("kind") == "user_message"
        ]
        if len(user_ev_idxs) >= rounds_returned:
            tail_ev_start = user_ev_idxs[-rounds_returned]
            if (
                tail_ev_start > 0
                and isinstance(events[tail_ev_start - 1], dict)
                and events[tail_ev_start - 1].get("kind") == "reference_picked"
            ):
                tail_ev_start -= 1
            sliced_events = []
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                if idx >= tail_ev_start:
                    sliced_events.append(ev)
                    continue
                mid = str(ev.get("msg_id") or "").strip()
                if _event_matches_call_ids(ev, slice_call_ids) or (mid and mid in slice_msg_ids):
                    sliced_events.append(ev)
        else:
            last_older_ev_idx = -1
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                mid = str(ev.get("msg_id") or "").strip()
                if _event_matches_call_ids(ev, older_call_ids) or (mid and mid in older_msg_ids):
                    last_older_ev_idx = idx
            if last_older_ev_idx >= 0:
                first_slice_ev_idx = -1
                for idx in range(last_older_ev_idx + 1, len(events)):
                    ev = events[idx]
                    if not isinstance(ev, dict):
                        continue
                    mid = str(ev.get("msg_id") or "").strip()
                    if _event_matches_call_ids(ev, slice_call_ids) or (mid and mid in slice_msg_ids):
                        first_slice_ev_idx = idx
                        break
                tail_cut = first_slice_ev_idx if first_slice_ev_idx >= 0 else last_older_ev_idx + 1
                if (
                    tail_cut > last_older_ev_idx + 1
                    and isinstance(events[tail_cut - 1], dict)
                    and events[tail_cut - 1].get("kind") == "reference_picked"
                ):
                    tail_cut -= 1
            else:
                tail_cut = 0
            sliced_events = []
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                mid = str(ev.get("msg_id") or "").strip()
                if (
                    idx >= tail_cut
                    or _event_matches_call_ids(ev, slice_call_ids)
                    or (mid and mid in slice_msg_ids)
                ):
                    sliced_events.append(ev)
    has_more = msg_start > 0 and start_round_idx > 0
    return (
        sliced_messages,
        sliced_events,
        {
            "mode": "tail",
            "msg_start": msg_start,
            "msg_end": msg_end,
            "total_messages": total_messages,
            "round_start": start_round_idx,
            "round_end": total_rounds,
            "total_rounds": total_rounds,
            "has_more": has_more,
            "remaining_rounds": start_round_idx if has_more else 0,
            "total_tool_calls": total_tool_calls,
            "tool_summary": tool_summary,
        },
    )

"""Structured multi-step workflow plan engine (pure standard library).

Provides normalized, dependency-aware workflow plans that persist alongside
checkpoints, survive context compaction and restarts, expose live progress to
the workbench UI, and allow both the agent (`task_plan`) and operator
(focus / skip / retry step actions) to evolve the plan mid-run.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, Callable

MAX_PLAN_STEPS = 20
MAX_GOAL_CHARS = 500
MAX_STEP_TITLE_CHARS = 200
MAX_STEP_NOTE_CHARS = 400
MAX_STEP_ID_CHARS = 32

VALID_STATUSES = ("pending", "in_progress", "completed", "blocked", "skipped")
TERMINAL_STEP_STATUSES = frozenset({"completed", "skipped"})

_STATUS_ALIASES: dict[str, str] = {
    "pending": "pending",
    "todo": "pending",
    "queued": "pending",
    "waiting": "pending",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "running": "in_progress",
    "active": "in_progress",
    "doing": "in_progress",
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "passed": "completed",
    "ok": "completed",
    "blocked": "blocked",
    "failed": "blocked",
    "error": "blocked",
    "stuck": "blocked",
    "skipped": "skipped",
    "skip": "skipped",
    "cancelled": "skipped",
    "canceled": "skipped",
}

_STEP_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def normalize_step_status(raw: Any, *, default: str = "pending") -> str:
    text = str(raw or "").strip().lower().replace(" ", "_")
    return _STATUS_ALIASES.get(text, default)


def _safe_ts(raw: Any, default: float) -> float:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if math.isfinite(val) and val >= 0 else default


def _clean_dep_id(raw: Any) -> str:
    return _STEP_ID_RE.sub("_", str(raw or "").strip()).strip("_-")[:MAX_STEP_ID_CHARS]


def _normalize_step_id(raw: Any, fallback_index: int) -> str:
    cleaned = _clean_dep_id(raw)
    return cleaned or f"s{fallback_index}"


def _dedupe_step_id(base_id: str, used_ids_lower: set[str]) -> str:
    base = (base_id or "s1")[:MAX_STEP_ID_CHARS]
    sid = base
    suffix = 2
    while sid.lower() in used_ids_lower:
        tail = f"_{suffix}"
        prefix_limit = max(1, MAX_STEP_ID_CHARS - len(tail))
        sid = f"{base[:prefix_limit]}{tail}"[:MAX_STEP_ID_CHARS]
        suffix += 1
    used_ids_lower.add(sid.lower())
    return sid


def _break_dependency_cycles(steps: list[dict[str, Any]]) -> list[str]:
    """Remove any dependency edges that form a cycle and return warning notes."""
    warnings: list[str] = []
    by_id = {s["id"]: s for s in steps}
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(sid: str) -> None:
        state[sid] = 1
        step = by_id[sid]
        kept: list[str] = []
        for dep in step.get("depends_on") or []:
            if dep == sid or dep not in by_id:
                continue
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                warnings.append(f"已移除步骤 {sid} -> {dep} 的循环依赖")
                continue
            kept.append(dep)
            if dep_state == 0:
                dfs(dep)
        step["depends_on"] = kept
        state[sid] = 2

    for s in steps:
        if state.get(s["id"], 0) == 0:
            dfs(s["id"])
    return warnings


def normalize_workflow_plan(
    raw: Any,
    *,
    prev: Mapping[str, Any] | None = None,
    fallback_goal: str = "",
    sanitizer: Callable[[Any], Any] | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Normalize a raw workflow plan dict into a canonical, cycle-free structure."""
    clean_fn = sanitizer or (lambda x: x)
    ts = _safe_ts(now, time.time())
    prev_dict = dict(prev) if isinstance(prev, Mapping) else {}
    prev_steps_by_lower = {
        str(item.get("id") or "").strip().lower(): item
        for item in (prev_dict.get("steps") or [])
        if isinstance(item, Mapping) and str(item.get("id") or "").strip()
    }

    if not isinstance(raw, Mapping):
        raw = {}

    raw_goal = str(clean_fn(str(raw.get("goal") or "").strip()))[:MAX_GOAL_CHARS].strip()
    prev_goal = str(clean_fn(str(prev_dict.get("goal") or "").strip()))[:MAX_GOAL_CHARS].strip()
    goal = raw_goal or prev_goal or str(clean_fn(str(fallback_goal or "").strip()))[:MAX_GOAL_CHARS].strip()

    raw_steps = raw.get("steps")
    steps_seq: Sequence[Any] = raw_steps if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)) else ()

    warnings: list[str] = []
    if len(steps_seq) > MAX_PLAN_STEPS:
        warnings.append(f"计划步骤数超过上限 {MAX_PLAN_STEPS}，已截断超出部分")

    normalized_steps: list[dict[str, Any]] = []
    used_ids_lower: set[str] = set()
    for idx, entry in enumerate(steps_seq[:MAX_PLAN_STEPS], start=1):
        if isinstance(entry, str):
            title = str(clean_fn(entry.strip()))[:MAX_STEP_TITLE_CHARS].strip()
            if not title:
                continue
            sid = _dedupe_step_id(_normalize_step_id("", idx), used_ids_lower)
            prev_step = prev_steps_by_lower.get(sid.lower())
            normalized_steps.append(
                {
                    "id": sid,
                    "title": title,
                    "status": "pending",
                    "depends_on": [],
                    "note": "",
                    "updated_at": _safe_ts(prev_step.get("updated_at") if prev_step else None, ts),
                }
            )
            continue

        if not isinstance(entry, Mapping):
            continue

        title = str(clean_fn(str(entry.get("title") or entry.get("name") or "").strip()))[:MAX_STEP_TITLE_CHARS].strip()
        if not title:
            continue

        raw_id_val = entry.get("id") if entry.get("id") is not None else entry.get("step_id")
        sanitized_raw_id = str(clean_fn(str(raw_id_val or "").strip())) if raw_id_val is not None else ""
        base_id = _normalize_step_id(sanitized_raw_id, idx)
        sid = _dedupe_step_id(base_id, used_ids_lower)

        prev_step = prev_steps_by_lower.get(sid.lower())
        status = normalize_step_status(entry.get("status"), default="pending")
        note = str(clean_fn(str(entry.get("note") or entry.get("detail") or "").strip()))[:MAX_STEP_NOTE_CHARS].strip()
        raw_deps = entry.get("depends_on")
        deps: list[str] = []
        if isinstance(raw_deps, str) and raw_deps.strip():
            norm_d = _clean_dep_id(clean_fn(raw_deps.strip()))
            if norm_d:
                deps = [norm_d]
        elif isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes)):
            for d in raw_deps[:10]:
                d_str = str(d or "").strip()
                if d_str:
                    norm_d = _clean_dep_id(clean_fn(d_str))
                    if norm_d and norm_d not in deps:
                        deps.append(norm_d)

        prev_unchanged = (
            prev_step is not None
            and str(prev_step.get("title") or "") == title
            and str(prev_step.get("status") or "") == status
            and str(prev_step.get("note") or "") == note
            and [str(x).lower() for x in (prev_step.get("depends_on") or [])] == [x.lower() for x in deps]
        )
        fallback_step_ts = _safe_ts(prev_step.get("updated_at") if prev_unchanged and prev_step else None, ts)
        step_ts = _safe_ts(entry.get("updated_at"), fallback_step_ts)
        normalized_steps.append(
            {
                "id": sid,
                "title": title,
                "status": status,
                "depends_on": deps,
                "note": note,
                "updated_at": step_ts,
            }
        )

    id_by_lower = {s["id"].lower(): s["id"] for s in normalized_steps}
    for s in normalized_steps:
        canon_deps: list[str] = []
        for d in s["depends_on"]:
            canon = id_by_lower.get(d.lower())
            if canon and canon != s["id"] and canon not in canon_deps:
                canon_deps.append(canon)
        s["depends_on"] = canon_deps

    warnings.extend(_break_dependency_cycles(normalized_steps))

    source = str(raw.get("source") or "").strip().lower()
    if source not in ("explicit", "auto"):
        source = "explicit"

    prev_rev = int(prev_dict.get("revision") or 0) if prev_dict else 0
    explicit_rev = int(raw.get("revision") or 0) if isinstance(raw.get("revision"), int) and not isinstance(raw.get("revision"), bool) else 0
    revision = explicit_rev if explicit_rev > 0 else max(1, prev_rev + 1)

    plan = {
        "goal": goal,
        "revision": revision,
        "source": source,
        "steps": normalized_steps,
        "updated_at": _safe_ts(raw.get("updated_at"), ts),
    }
    return plan, warnings


def _find_step_index(steps: list[dict[str, Any]], step_id: str) -> int:
    target = str(step_id or "").strip()
    if not target:
        return -1
    low = target.lower()
    for idx, s in enumerate(steps):
        if str(s.get("id") or "").lower() == low:
            return idx
    if target.isdigit():
        num_idx = int(target) - 1
        if 0 <= num_idx < len(steps):
            return num_idx
    return -1


def apply_plan_update(
    current_plan: Mapping[str, Any] | None,
    args: Mapping[str, Any],
    *,
    fallback_goal: str = "",
    sanitizer: Callable[[Any], Any] | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], list[str], str | None]:
    """Apply a `task_plan` tool call (full steps list OR incremental step status update).

    Returns `(plan, warnings, error_message)`.
    """
    clean_fn = sanitizer or (lambda x: x)
    ts = _safe_ts(now, time.time())
    raw_steps = args.get("steps")
    has_full_steps = isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)) and len(raw_steps) > 0

    if has_full_steps:
        plan, warnings = normalize_workflow_plan(
            {
                "goal": args.get("goal"),
                "steps": raw_steps,
                "source": "explicit",
                "updated_at": ts,
            },
            prev=current_plan,
            fallback_goal=fallback_goal,
            sanitizer=clean_fn,
            now=ts,
        )
        if not plan["steps"]:
            return {}, warnings, "计划步骤列表不能为空，每条步骤需提供非空 title。"
        return plan, warnings, None

    # Incremental update mode: single `step_id` or batch `updates` against an existing plan.
    if not isinstance(current_plan, Mapping) or not current_plan.get("steps"):
        return {}, [], "当前尚无已建立的工作流计划，请先传入 steps 列表创建计划。"

    steps = [
        {
            "id": str(s.get("id") or ""),
            "title": str(s.get("title") or ""),
            "status": normalize_step_status(s.get("status")),
            "depends_on": list(s.get("depends_on") or []),
            "note": str(s.get("note") or ""),
            "updated_at": _safe_ts(s.get("updated_at"), ts),
        }
        for s in current_plan.get("steps") or []
        if isinstance(s, Mapping)
    ]

    patch_items: list[Mapping[str, Any]] = []
    if isinstance(args.get("updates"), Sequence) and not isinstance(args.get("updates"), (str, bytes)):
        patch_items.extend(item for item in args["updates"] if isinstance(item, Mapping))
    if str(args.get("step_id") or "").strip():
        patch_items.append(args)

    if not patch_items and not str(args.get("goal") or "").strip():
        return {}, [], "请传入 steps 列表创建/修订计划，或传入 step_id（或 updates）推进具体步骤状态。"

    warnings: list[str] = []
    applied = 0
    for patch in patch_items:
        target_id = str(patch.get("step_id") or patch.get("id") or "").strip()
        idx = _find_step_index(steps, target_id)
        if idx < 0:
            warnings.append(f"未找到步骤 '{target_id}'")
            continue
        step = steps[idx]
        if "status" in patch and patch.get("status") is not None:
            step["status"] = normalize_step_status(patch.get("status"), default=step["status"])
        if "title" in patch and str(patch.get("title") or "").strip():
            step["title"] = str(clean_fn(str(patch["title"]).strip()))[:MAX_STEP_TITLE_CHARS].strip()
        if "note" in patch and patch.get("note") is not None:
            step["note"] = str(clean_fn(str(patch["note"]).strip()))[:MAX_STEP_NOTE_CHARS].strip()
        if "depends_on" in patch and isinstance(patch.get("depends_on"), Sequence) and not isinstance(patch.get("depends_on"), (str, bytes)):
            clean_deps: list[str] = []
            for d in patch["depends_on"][:10]:
                d_str = str(d or "").strip()
                if d_str:
                    norm_d = _clean_dep_id(clean_fn(d_str))
                    if norm_d and norm_d not in clean_deps:
                        clean_deps.append(norm_d)
            step["depends_on"] = clean_deps
        step["updated_at"] = ts
        applied += 1

    if patch_items and applied == 0:
        avail = ", ".join(s["id"] for s in steps)
        return {}, warnings, f"未匹配到任何可更新的步骤（当前可用步骤 ID：{avail}）。"

    next_goal = str(clean_fn(str(args.get("goal") or "").strip()))[:MAX_GOAL_CHARS].strip() or str(current_plan.get("goal") or "")
    plan, norm_warnings = normalize_workflow_plan(
        {
            "goal": next_goal,
            "steps": steps,
            "source": "explicit",
            "updated_at": ts,
        },
        prev=current_plan,
        fallback_goal=fallback_goal,
        sanitizer=clean_fn,
        now=ts,
    )
    return plan, warnings + norm_warnings, None


def compute_plan_summary(plan: Mapping[str, Any] | None) -> dict[str, Any]:
    """Compute progress counts, current active step, and dependency-ready next steps."""
    if not isinstance(plan, Mapping):
        return {
            "total": 0,
            "completed": 0,
            "in_progress": 0,
            "pending": 0,
            "blocked": 0,
            "skipped": 0,
            "done": 0,
            "percent": 0,
            "completion_percent": 0,
            "progress_percent": 0,
            "outcome": "empty",
            "current_step": None,
            "ready_steps": [],
            "blocked_steps": [],
        }
    steps = [s for s in (plan.get("steps") or []) if isinstance(s, Mapping)]
    counts = {st: 0 for st in VALID_STATUSES}
    status_by_id: dict[str, str] = {}
    for s in steps:
        st = normalize_step_status(s.get("status"))
        counts[st] += 1
        sid = str(s.get("id") or "")
        if sid:
            status_by_id[sid] = st

    total = len(steps)
    done = counts["completed"] + counts["skipped"]
    completion_percent = int(round((counts["completed"] / total) * 100)) if total > 0 else 0
    progress_percent = int(round((done / total) * 100)) if total > 0 else 0
    percent = completion_percent

    if total == 0:
        outcome = "empty"
    elif done == total and counts["skipped"] == 0:
        outcome = "completed"
    elif done == total and counts["completed"] == 0:
        outcome = "all_skipped"
    elif done == total and counts["skipped"] > 0:
        outcome = "partial"
    elif counts["blocked"] > 0:
        outcome = "blocked"
    else:
        outcome = "in_progress"

    current_step: dict[str, Any] | None = None
    ready_steps: list[dict[str, str]] = []
    blocked_steps: list[dict[str, str]] = []

    for s in steps:
        sid = str(s.get("id") or "")
        title = str(s.get("title") or "")
        st = normalize_step_status(s.get("status"))
        if st == "in_progress" and current_step is None:
            current_step = {"id": sid, "title": title, "status": st}
        elif st == "blocked":
            blocked_steps.append({"id": sid, "title": title, "note": str(s.get("note") or "")})
        elif st == "pending":
            deps = [str(d) for d in (s.get("depends_on") or []) if str(d) in status_by_id]
            if all(status_by_id[d] in TERMINAL_STEP_STATUSES for d in deps):
                ready_steps.append({"id": sid, "title": title})

    if current_step is None and ready_steps:
        current_step = {"id": ready_steps[0]["id"], "title": ready_steps[0]["title"], "status": "pending"}

    return {
        "total": total,
        "completed": counts["completed"],
        "in_progress": counts["in_progress"],
        "pending": counts["pending"],
        "blocked": counts["blocked"],
        "skipped": counts["skipped"],
        "done": done,
        "percent": percent,
        "completion_percent": completion_percent,
        "progress_percent": progress_percent,
        "outcome": outcome,
        "current_step": current_step,
        "ready_steps": ready_steps,
        "blocked_steps": blocked_steps,
    }


def synthesize_plan_from_checkpoint(
    checkpoint: Mapping[str, Any] | None,
    current_plan: Mapping[str, Any] | None = None,
    *,
    fallback_goal: str = "",
    sanitizer: Callable[[Any], Any] | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Derive an automatic workflow plan from a `task_checkpoint` when no explicit plan exists.

    Never overwrites a model/operator-managed `source == "explicit"` plan.
    """
    if (
        isinstance(current_plan, Mapping)
        and str(current_plan.get("source") or "") == "explicit"
        and bool(current_plan.get("steps"))
    ):
        return None
    if not isinstance(checkpoint, Mapping):
        return None

    raw_completed = checkpoint.get("completed")
    completed_seq = raw_completed if isinstance(raw_completed, Sequence) and not isinstance(raw_completed, (str, bytes)) else ()
    completed = [str(x).strip() for x in completed_seq if str(x).strip()]
    next_action = str(checkpoint.get("next_action") or "").strip()
    raw_criteria = checkpoint.get("acceptance_criteria")
    criteria_seq = raw_criteria if isinstance(raw_criteria, Sequence) and not isinstance(raw_criteria, (str, bytes)) else ()
    criteria = [str(x).strip() for x in criteria_seq if str(x).strip()]
    label = str(checkpoint.get("label") or "").strip()

    raw_steps: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seq = 0
    for item in completed[:12]:
        key = item.lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        seq += 1
        raw_steps.append({"id": f"s{seq}", "title": item, "status": "completed"})

    if next_action and next_action.lower() not in seen_titles:
        seen_titles.add(next_action.lower())
        seq += 1
        deps = [f"s{seq - 1}"] if seq > 1 else []
        raw_steps.append({"id": f"s{seq}", "title": next_action, "status": "in_progress", "depends_on": deps})

    if not raw_steps:
        return None

    # Append acceptance criteria as pending verification tail if not already represented.
    if criteria and len(raw_steps) < MAX_PLAN_STEPS:
        summary_crit = "；".join(criteria[:3])
        if summary_crit.lower() not in seen_titles:
            seq += 1
            raw_steps.append(
                {
                    "id": f"s{seq}",
                    "title": f"核验验收标准：{summary_crit}"[:MAX_STEP_TITLE_CHARS],
                    "status": "pending",
                    "depends_on": [f"s{seq - 1}"] if seq > 1 else [],
                }
            )

    goal = str(fallback_goal or "").strip() or label
    plan, _ = normalize_workflow_plan(
        {
            "goal": goal,
            "steps": raw_steps,
            "source": "auto",
            "updated_at": _safe_ts(checkpoint.get("saved_at"), _safe_ts(now, time.time())),
        },
        prev=current_plan,
        fallback_goal=goal,
        sanitizer=sanitizer,
        now=now,
    )
    return plan if plan.get("steps") else None


def apply_operator_step_action(
    current_plan: Mapping[str, Any] | None,
    step_id: str,
    action: str,
    *,
    note: str = "",
    sanitizer: Callable[[Any], Any] | None = None,
    now: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply an operator action (`focus` / `skip` / `retry`) to a workflow plan step."""
    if not isinstance(current_plan, Mapping) or not current_plan.get("steps"):
        raise ValueError("当前会话尚无工作流计划")
    act = str(action or "").strip().lower()
    if act not in ("focus", "skip", "retry"):
        raise ValueError("不支持的计划操作（仅支持 focus / skip / retry）")

    ts = _safe_ts(now, time.time())
    clean_fn = sanitizer or (lambda x: x)
    # Normalize current plan shape first (preserving revision) so empty-title or >MAX_PLAN_STEPS
    # entries cannot shift indices during step lookup.
    base_plan, _ = normalize_workflow_plan(
        {
            "goal": current_plan.get("goal"),
            "steps": current_plan.get("steps"),
            "source": current_plan.get("source") or "explicit",
            "revision": current_plan.get("revision") if isinstance(current_plan.get("revision"), int) and not isinstance(current_plan.get("revision"), bool) else 1,
            "updated_at": current_plan.get("updated_at"),
        },
        prev=current_plan,
        sanitizer=clean_fn,
        now=ts,
    )
    steps = [dict(s, depends_on=list(s.get("depends_on") or [])) for s in base_plan.get("steps") or []]
    if not steps:
        raise ValueError("当前会话尚无工作流计划")

    idx = _find_step_index(steps, step_id)
    if idx < 0:
        raise KeyError(f"未找到步骤 {step_id}")

    clean_note = str(clean_fn(str(note or "").strip()))[:MAX_STEP_NOTE_CHARS].strip()
    target = steps[idx]
    target_id = str(target["id"])
    if act == "skip":
        target["status"] = "skipped"
        if clean_note:
            target["note"] = clean_note
        elif not target["note"]:
            target["note"] = "操作员标记跳过"
    else:
        for other_idx, other in enumerate(steps):
            if other_idx != idx and other["status"] == "in_progress":
                other["status"] = "pending"
                other["updated_at"] = ts
        target["status"] = "in_progress"
        if clean_note:
            target["note"] = clean_note
    target["updated_at"] = ts

    updated_plan, _ = normalize_workflow_plan(
        {
            "goal": base_plan.get("goal"),
            "steps": steps,
            "source": "explicit",
            "updated_at": ts,
        },
        prev=current_plan,
        sanitizer=clean_fn,
        now=ts,
    )
    matched = next((s for s in updated_plan["steps"] if str(s.get("id") or "").lower() == target_id.lower()), None)
    if matched is None:
        raise KeyError(f"未找到步骤 {step_id}")
    return updated_plan, matched

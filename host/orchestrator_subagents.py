"""Lead + teammate subagent orchestration (spawn mode, independent context).

A teammate is an in-memory child `ActiveRunState` driven by the same `_agent_loop` as the
Lead, but:

- it has its own conversation/context and a dedicated teammate system prompt;
- it shares the Lead run's sandbox scope (`/sandbox/.../run_<lead>/`) so it can inspect the
  artifacts the Lead downloaded, while its own scratch goes under `tmp/sub_<name>/`;
- it is restricted to an analysis-only tool allowlist (no browser/proxy/mail/vault/proposal
  or human-approval tools);
- it never appears in the operator's session list, is never persisted, and never broadcasts
  its own run events. The Lead sees spawn/finish notifications on its own event stream.
"""

from __future__ import annotations

import asyncio
import copy
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .budget import BudgetLimits, normalize_budget_limits
from .log_utils import log_exception
from .orchestrator_models import ActiveRunState, MAX_STEER_QUEUE_SIZE, _scrub_cvv_values
from .orchestrator_prompt import build_subagent_system_prompt
from .orchestrator_tool_schema import SUBAGENT_ALLOWED_TOOL_NAMES
from .state_common import redact_secret_values

_SUBAGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
_MAX_TASK_CHARS = 24_000
_MAX_MESSAGE_CHARS = 4_000
_MAX_RESULT_CHARS = 8_000
_MAX_RESULT_PREVIEW_CHARS = 400
_EPHEMERAL_EMPTY_HINT = (
    "当前会话尚未启动任何子代理"
    "（注：子代理仅存于内存中，若服务刚重启则原内存子代理已清空，请重新调用 subagent_spawn 启动）。"
)


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


@dataclass
class SubagentRecord:
    name: str
    parent_run_id: str
    run_id: str
    description: str
    role: str
    task: str
    max_steps: int = 24
    status: str = "running"  # running | completed | error | stopped
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    error: str = ""
    result: str = ""
    stop_reason: str = ""
    rolled_up_prompt_tokens: int = 0
    rolled_up_completion_tokens: int = 0
    rolled_up_cached_tokens: int = 0
    rolled_up_calls: int = 0
    rolled_up_cost_usd: float = 0.0
    run: ActiveRunState | None = None
    task_handle: asyncio.Task[Any] | None = None


def _text_of_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") in ("text", "output_text", None) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else str(content)


class SubagentMixin:
    """Lead-side teammate lifecycle + the `subagent_*` workbench tools."""

    def _ensure_subagent_registry(self) -> dict[str, dict[str, SubagentRecord]]:
        registry = getattr(self, "_subagent_registry", None)
        if not isinstance(registry, dict):
            registry = {}
            self._subagent_registry = registry
        return registry

    def _subagent_records_for(self, parent_run_id: str) -> dict[str, SubagentRecord]:
        return self._ensure_subagent_registry().get(parent_run_id, {})

    def _find_subagent(self, parent_run_id: str, name: str) -> SubagentRecord | None:
        norm = str(name or "").strip().lower()
        return self._subagent_records_for(parent_run_id).get(norm)

    def _running_subagent_count(self, *, parent_run_id: str = "") -> int:
        registry = self._ensure_subagent_registry()
        total = 0
        for pid, records in registry.items():
            if parent_run_id and pid != parent_run_id:
                continue
            for record in records.values():
                if record.task_handle is not None and not record.task_handle.done():
                    total += 1
        return total

    def has_running_subagents(self, *, parent_run_id: str = "") -> bool:
        """Return True if any teammate subagent (optionally scoped to one parent) is still running."""
        return self._running_subagent_count(parent_run_id=parent_run_id) > 0

    async def clear_inactive_subagents(self) -> int:
        """Drop finished/stopped subagent records from RAM (returns count removed)."""
        registry = self._ensure_subagent_registry()
        removed = 0
        for pid in list(registry.keys()):
            records = registry.get(pid)
            if not records:
                registry.pop(pid, None)
                continue
            for name in list(records.keys()):
                rec = records[name]
                running = rec.task_handle is not None and not rec.task_handle.done()
                if not running:
                    if rec.run is not None:
                        rec.run.vault_handles.clear()
                        rec.run.seen_vault_secrets.clear()
                        rec.run.watchdog_runtime_secrets.clear()
                    records.pop(name, None)
                    removed += 1
            if not records:
                registry.pop(pid, None)
        return removed

    def _check_subagent_capacity(self, parent_run_id: str) -> dict[str, Any] | None:
        max_per_parent = _env_int("JINGHONG_MAX_SUBAGENTS_PER_RUN", 4, low=1, high=12)
        max_global = _env_int("JINGHONG_MAX_SUBAGENTS", 8, low=1, high=24)
        if self._running_subagent_count(parent_run_id=parent_run_id) >= max_per_parent:
            return {
                "ok": False,
                "error": f"当前会话并行子代理已达上限（{max_per_parent} 个），请先 subagent_wait 收集或 subagent_stop 停止。",
                "error_kind": "subagent_limit",
                "retryable": True,
            }
        if self._running_subagent_count() >= max_global:
            return {
                "ok": False,
                "error": f"系统并行子代理总数已达上限（{max_global} 个），请稍后再试。",
                "error_kind": "subagent_limit",
                "retryable": True,
            }
        return None

    @staticmethod
    def _compute_child_budget_limits(
        parent: ActiveRunState, *, max_steps: int
    ) -> tuple[BudgetLimits | None, dict[str, Any] | None]:
        rem_tokens = 0
        if parent.budget_limits.max_tokens > 0:
            parent_total_tokens = int(parent.usage_totals.get("prompt_tokens") or 0) + int(
                parent.usage_totals.get("completion_tokens") or 0
            )
            used_tokens = max(0, parent_total_tokens - int(getattr(parent, "budget_token_baseline", 0) or 0))
            rem_tokens = max(0, parent.budget_limits.max_tokens - used_tokens)
            if rem_tokens <= 0:
                return None, {
                    "ok": False,
                    "error": f"主会话 Token 预算已耗尽（上限 {parent.budget_limits.max_tokens:,}），无法启动或续跑子代理。",
                    "error_kind": "budget_exceeded",
                    "retryable": False,
                }

        rem_cost = 0.0
        if parent.budget_limits.max_cost_usd > 0:
            raw_est = parent.usage_totals.get("estimated_cost_usd")
            est_cost = (
                float(raw_est)
                if isinstance(raw_est, (int, float)) and not isinstance(raw_est, bool) and math.isfinite(float(raw_est))
                else 0.0
            )
            baseline_cost = float(getattr(parent, "budget_cost_baseline", 0.0) or 0.0)
            used_cost = max(
                float(parent.turn_cost_usd) if getattr(parent, "turn_cost_priced", False) else 0.0,
                max(0.0, est_cost - baseline_cost),
            )
            rem_cost = max(0.0, round(float(parent.budget_limits.max_cost_usd) - used_cost, 6))
            if rem_cost <= 0.0:
                return None, {
                    "ok": False,
                    "error": f"主会话费用预算已耗尽（上限 ${parent.budget_limits.max_cost_usd:.4f}），无法启动或续跑子代理。",
                    "error_kind": "budget_exceeded",
                    "retryable": False,
                }

        return normalize_budget_limits(max_steps=max_steps, max_tokens=rem_tokens, max_cost_usd=rem_cost), None

    @staticmethod
    def _snapshot_parent_secrets_to_child(parent: ActiveRunState, child: ActiveRunState) -> None:
        """Snapshot parent's in-memory secrets into child so redaction holds even if parent leaves active_runs."""
        for k, v in (parent.seen_vault_secrets or {}).items():
            if v:
                child.seen_vault_secrets[str(k)] = str(v)
        for grant in (parent.vault_handles or {}).values():
            if grant.redact and grant.secret:
                child.seen_vault_secrets[str(grant.entry_id)] = str(grant.secret)
        for k, v in (parent.watchdog_runtime_secrets or {}).items():
            if v:
                child.watchdog_runtime_secrets[str(k)] = str(v)

    def _redact_subagent_text(
        self,
        text: str,
        *,
        parent: ActiveRunState | None = None,
        child: ActiveRunState | None = None,
    ) -> str:
        if not text:
            return ""
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        collector = getattr(self, "_collect_redaction_pairs", None)
        if callable(collector):
            for run_obj in (parent, child):
                if run_obj is None:
                    continue
                for pair in collector(run_obj, include_mail_otp=True):
                    if pair not in seen:
                        seen.add(pair)
                        pairs.append(pair)
        out = str(redact_secret_values(text, pairs)) if pairs else text
        cvv_collector = getattr(self, "_collect_cvv_pairs_for_run", None)
        if callable(cvv_collector):
            cvv_pairs: list[tuple[str, str]] = []
            seen_cvv: set[tuple[str, str]] = set()
            for run_obj in (parent, child):
                if run_obj is None:
                    continue
                for pair in cvv_collector(run_obj):
                    if pair not in seen_cvv:
                        seen_cvv.add(pair)
                        cvv_pairs.append(pair)
            if cvv_pairs:
                out = str(_scrub_cvv_values(out, cvv_pairs))
        return out

    def _rollup_subagent_usage(self, record: SubagentRecord, parent: ActiveRunState | None) -> None:
        """Fold un-accounted usage deltas from child into parent without double-counting."""
        child = record.run
        if child is None or parent is None or parent.deleted:
            return
        cu = child.usage_totals or {}
        cur_prompt = int(cu.get("prompt_tokens") or 0)
        cur_comp = int(cu.get("completion_tokens") or 0)
        cur_cached = int(cu.get("cached_tokens") or 0)
        cur_calls = int(cu.get("calls") or 0)
        raw_cost = cu.get("estimated_cost_usd")
        cur_cost = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and math.isfinite(float(raw_cost))
            else 0.0
        )

        d_prompt = max(0, cur_prompt - record.rolled_up_prompt_tokens)
        d_comp = max(0, cur_comp - record.rolled_up_completion_tokens)
        d_cached = max(0, cur_cached - record.rolled_up_cached_tokens)
        d_calls = max(0, cur_calls - record.rolled_up_calls)
        d_cost = max(0.0, round(cur_cost - record.rolled_up_cost_usd, 6)) if cur_cost > record.rolled_up_cost_usd else 0.0

        if not (d_prompt or d_comp or d_cached or d_calls or d_cost > 0.0):
            return

        record.rolled_up_prompt_tokens += d_prompt
        record.rolled_up_completion_tokens += d_comp
        record.rolled_up_cached_tokens += d_cached
        record.rolled_up_calls += d_calls
        record.rolled_up_cost_usd = round(record.rolled_up_cost_usd + d_cost, 6)

        pu = parent.usage_totals
        pu["prompt_tokens"] = int(pu.get("prompt_tokens") or 0) + d_prompt
        pu["completion_tokens"] = int(pu.get("completion_tokens") or 0) + d_comp
        pu["cached_tokens"] = int(pu.get("cached_tokens") or 0) + d_cached
        pu["calls"] = int(pu.get("calls") or 0) + d_calls
        if d_cost > 0.0:
            prev_cost = pu.get("estimated_cost_usd")
            base_cost = (
                float(prev_cost)
                if isinstance(prev_cost, (int, float)) and not isinstance(prev_cost, bool) and math.isfinite(float(prev_cost))
                else 0.0
            )
            pu["estimated_cost_usd"] = round(base_cost + d_cost, 6)
            parent.turn_cost_usd = round(parent.turn_cost_usd + d_cost, 6)
            parent.turn_cost_priced = True

        if parent.status in ("running", "waiting_for_human"):
            self._broadcast(
                "agent_event",
                {
                    "ts": time.time(),
                    "run_id": parent.run_id,
                    "kind": "usage",
                    "step": 0,
                    "reported": True,
                    "subagent_rollup": record.name,
                    "last_turn_prompt_tokens": int(pu.get("last_turn_prompt_tokens") or 0),
                    "context_window": int(pu.get("context_window") or 0),
                    "context_window_estimated": bool(pu.get("context_window_estimated", True)),
                    "estimated_cost_usd": pu.get("estimated_cost_usd"),
                    "totals": dict(pu),
                },
            )

    @staticmethod
    def _subagent_cancel_error(record: SubagentRecord) -> str:
        reason = record.stop_reason or (record.run.stop_reason if record.run is not None else "")
        if reason in ("parent_finished", "parent_stopped", "parent_deleted", "cancelled_with_parent"):
            return "cancelled_with_parent: 主任务已结束或停止，子代理随之取消。"
        return "stopped_by_lead: 已由 Lead 停止子代理。"

    async def _abort_subagent_sandbox_best_effort(self, record: SubagentRecord) -> None:
        child = record.run
        if child is None or not child.active_tools or child.run_id == record.parent_run_id:
            return
        docker_mgr = getattr(self, "docker_mgr", None)
        if docker_mgr is None:
            return
        try:
            await docker_mgr.sandbox_rpc(
                "POST",
                "abort",
                json_body={"session_id": f"{child.run_id}::default", "run_id": child.run_id},
                timeout=2.0,
            )
        except Exception as exc:
            log_exception("SubagentMixin._abort_subagent_sandbox_best_effort", exc)

    # ------------------------------------------------------------------ tools

    async def _tool_subagent_spawn(self, parent: ActiveRunState, args: dict[str, Any]) -> dict[str, Any]:
        if parent.is_subagent:
            return {"ok": False, "error": "子代理不能再派生子代理（仅支持一层团队）。", "error_kind": "policy_denied", "retryable": False}
        if parent.deleted or parent.stop_requested:
            return {"ok": False, "error": "主任务正在停止或已删除，无法启动新子代理。", "error_kind": "stopped", "retryable": False}
        name = str(args.get("name") or "").strip().lower()
        if not _SUBAGENT_NAME_RE.match(name):
            return {
                "ok": False,
                "error": "name 需为小写字母/数字/连字符，1-24 字符，且以字母或数字开头（如 js-analyst）。",
                "error_kind": "invalid_arguments",
                "retryable": False,
            }
        task = str(args.get("task") or "").strip()
        if not task:
            return {"ok": False, "error": "task 不能为空：请给出自包含的任务书。", "error_kind": "invalid_arguments", "retryable": False}
        if len(task) > _MAX_TASK_CHARS:
            return {"ok": False, "error": f"task 过长（最多 {_MAX_TASK_CHARS} 字符）。", "error_kind": "invalid_arguments", "retryable": False}

        registry = self._ensure_subagent_registry()
        records = registry.setdefault(parent.run_id, {})
        existing = records.get(name)
        if existing is not None:
            running = existing.task_handle is not None and not existing.task_handle.done()
            return {
                "ok": False,
                "error": f"子代理 `{name}` 已存在且{'仍在运行' if running else '已结束'}；"
                + ("用 subagent_wait 收集结果，或换一个 name。" if running else "用 subagent_send 继续它，或换一个 name。"),
                "error_kind": "duplicate_name",
                "retryable": False,
            }

        max_total_per_run = _env_int("JINGHONG_MAX_SUBAGENTS_TOTAL_PER_RUN", 16, low=2, high=64)
        if len(records) >= max_total_per_run:
            return {
                "ok": False,
                "error": f"当前会话累计派生子代理已达上限（{max_total_per_run} 个），请用 subagent_send 复用已有子代理或自行收尾。",
                "error_kind": "subagent_limit",
                "retryable": False,
            }

        cap_err = self._check_subagent_capacity(parent.run_id)
        if cap_err is not None:
            return cap_err

        default_steps = _env_int("JINGHONG_SUBAGENT_MAX_STEPS", 24, low=4, high=80)
        raw_steps = args.get("max_steps")
        try:
            max_steps = int(raw_steps) if raw_steps is not None else default_steps
        except (TypeError, ValueError):
            max_steps = default_steps
        max_steps = max(2, min(80, max_steps))

        provider_id = str(args.get("provider_id") or "").strip() or parent.provider_id
        if provider_id != parent.provider_id:
            provider = self.store.get_provider(provider_id, include_secret=True)
            if not provider:
                return {"ok": False, "error": f"供应商不存在：{provider_id}", "error_kind": "invalid_arguments", "retryable": False}
            if not provider.get("enabled", True):
                return {"ok": False, "error": f"供应商已禁用：{provider_id}", "error_kind": "invalid_arguments", "retryable": False}

        child_budget, budget_err = self._compute_child_budget_limits(parent, max_steps=max_steps)
        if budget_err is not None:
            return budget_err
        assert child_budget is not None

        role = str(args.get("role") or "").strip()[:60]
        description = str(args.get("description") or "").strip()[:200] or task.splitlines()[0][:120]
        child_id = f"run_{uuid.uuid4().hex[:10]}"
        scope_id = parent.sandbox_scope_id
        child = ActiveRunState(
            run_id=child_id,
            title=f"{parent.title} · {name}"[:80],
            provider_id=provider_id,
            status="running",
            messages=[{"role": "user", "content": task, "ts": time.time()}],
            is_subagent=True,
            parent_run_id=parent.run_id,
            subagent_name=name,
            subagent_role=role,
            subagent_description=description,
            system_prompt_override=build_subagent_system_prompt(name=name, role=role, parent_run_id=scope_id),
            tool_allowlist=SUBAGENT_ALLOWED_TOOL_NAMES,
            sandbox_scope_run_id=scope_id,
            unlocked_tool_groups={"rea"},
            policy=parent.policy,
            permissions=copy.deepcopy(parent.permissions),
            analysis_mode=parent.analysis_mode,
            selected_evidence=list(parent.selected_evidence),
            execution_id="exec_" + uuid.uuid4().hex,
        )
        child.budget_limits = child_budget
        self._snapshot_parent_secrets_to_child(parent, child)
        if provider_id == parent.provider_id and parent.reasoning_effort_override:
            child.reasoning_effort = parent.reasoning_effort
            child.reasoning_effort_override = True

        record = SubagentRecord(
            name=name,
            parent_run_id=parent.run_id,
            run_id=child_id,
            description=description,
            role=role,
            task=task,
            max_steps=max_steps,
            run=child,
        )
        records[name] = record
        handle = asyncio.create_task(self._run_subagent(record))
        record.task_handle = handle
        child.task = handle

        self._record_event(
            parent,
            "subagent_spawned",
            {
                "name": name,
                "subagent_run_id": child_id,
                "role": role,
                "description": description,
                "max_steps": max_steps,
            },
        )
        return {
            "ok": True,
            "name": name,
            "run_id": child_id,
            "status": "running",
            "role": role,
            "max_steps": max_steps,
            "hint": "子代理已在后台运行。继续你的主线工作，需要结果时调用 subagent_wait（可只等其中几个）。",
        }

    async def _tool_subagent_wait(self, parent: ActiveRunState, args: dict[str, Any]) -> dict[str, Any]:
        records = self._subagent_records_for(parent.run_id)
        if not records:
            return {"ok": False, "error": _EPHEMERAL_EMPTY_HINT, "error_kind": "not_found", "retryable": False}
        raw_names = args.get("names")
        if isinstance(raw_names, str):
            names = [raw_names.strip().lower()] if raw_names.strip() else []
        elif isinstance(raw_names, list):
            names = [str(n).strip().lower() for n in raw_names if str(n).strip()]
        else:
            names = []
        if names:
            missing = [n for n in names if n not in records]
            if missing:
                return {
                    "ok": False,
                    "error": f"未知子代理：{', '.join(missing)}。可用：{', '.join(records)}",
                    "error_kind": "not_found",
                    "retryable": False,
                }
            targets = [records[n] for n in names]
        else:
            targets = list(records.values())

        try:
            timeout = float(args.get("timeout_sec") or 120.0)
        except (TypeError, ValueError):
            timeout = 120.0
        timeout = max(1.0, min(300.0, timeout))

        pending = [r.task_handle for r in targets if r.task_handle is not None and not r.task_handle.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

        running_names = [r.name for r in targets if r.status == "running"]
        timed_out = bool(running_names)
        per_agent_cap = min(_MAX_RESULT_CHARS, max(1600, 14_000 // max(1, len(targets))))
        agents = [
            self._subagent_summary(r, include_result=True, parent=parent, result_cap=per_agent_cap)
            for r in targets
        ]
        result: dict[str, Any] = {"ok": True, "timed_out": timed_out, "agents": agents}
        if timed_out:
            result["running"] = running_names
            result["hint"] = "仍有子代理在运行；可继续主线工作后再 wait，或调大 timeout_sec（上限 300s）。"
        return result

    async def _tool_subagent_list(self, parent: ActiveRunState, args: dict[str, Any]) -> dict[str, Any]:
        records = self._subagent_records_for(parent.run_id)
        return {
            "ok": True,
            "agents": [self._subagent_summary(r, include_result=False, parent=parent) for r in records.values()],
        }

    async def _tool_subagent_send(self, parent: ActiveRunState, args: dict[str, Any]) -> dict[str, Any]:
        if parent.deleted or parent.stop_requested:
            return {"ok": False, "error": "主任务正在停止或已删除，无法向子代理发送指令。", "error_kind": "stopped", "retryable": False}
        name = str(args.get("name") or "").strip().lower()
        message = str(args.get("message") or "").strip()
        if not message:
            return {"ok": False, "error": "message 不能为空。", "error_kind": "invalid_arguments", "retryable": False}
        if len(message) > _MAX_MESSAGE_CHARS:
            return {"ok": False, "error": f"message 过长（最多 {_MAX_MESSAGE_CHARS} 字符）。", "error_kind": "invalid_arguments", "retryable": False}
        records = self._subagent_records_for(parent.run_id)
        if not records:
            return {"ok": False, "error": _EPHEMERAL_EMPTY_HINT, "error_kind": "not_found", "retryable": False}
        record = records.get(name)
        if record is None or record.run is None:
            return {
                "ok": False,
                "error": f"未知子代理：{name}。可用：{', '.join(records)}",
                "error_kind": "not_found",
                "retryable": False,
            }
        child = record.run
        running = record.task_handle is not None and not record.task_handle.done()
        if running:
            if child.finishing or child.stop_requested:
                return {"ok": False, "error": f"子代理 `{name}` 正在结束，请稍候用 subagent_wait 收取结果后再 send。", "error_kind": "busy", "retryable": True}
            if len(child.steer_queue) >= MAX_STEER_QUEUE_SIZE:
                return {"ok": False, "error": f"子代理 `{name}` 的追加指令队列已满（最多 {MAX_STEER_QUEUE_SIZE} 条）。", "error_kind": "busy", "retryable": True}
            child.steer_queue.append(
                {
                    "id": f"steer_{uuid.uuid4().hex[:8]}",
                    "content": message,
                    "references": [],
                    "reference_grants": {},
                    "reference_grant_kinds": {},
                    "attachments": [],
                    "attachment_block": "",
                    "ts": time.time(),
                }
            )
            return {"ok": True, "name": name, "status": "running", "queued": True, "queue_len": len(child.steer_queue)}

        # Finished teammate: enforce concurrency cap and parent remaining budget before resuming.
        cap_err = self._check_subagent_capacity(parent.run_id)
        if cap_err is not None:
            return cap_err
        child_budget, budget_err = self._compute_child_budget_limits(parent, max_steps=record.max_steps)
        if budget_err is not None:
            return budget_err
        assert child_budget is not None

        child.budget_limits = child_budget
        child.budget_token_baseline = int(child.usage_totals.get("prompt_tokens") or 0) + int(
            child.usage_totals.get("completion_tokens") or 0
        )
        child.turn_cost_usd = 0.0
        child.turn_cost_priced = False
        self._snapshot_parent_secrets_to_child(parent, child)
        child.messages.append({"role": "user", "content": f"[Lead 追加指示] {message}", "ts": time.time()})
        child.messages_revision += 1
        child.turn_seq += 1
        child.execution_id = "exec_" + uuid.uuid4().hex
        child.status = "running"
        child.stop_requested = False
        child.stop_emitted = False
        child.stop_reason = ""
        child.finishing = False
        child.truncation_retried = False
        child.tools_executed = False
        child.validation_attempted = False
        child.validation_passed = False
        child.pre_completion_gate_retried = False
        child.steer_queue.clear()
        child.failure_guard.reset_for_new_turn()
        child.workflow_governor.reset_for_new_turn()
        record.status = "running"
        record.finished_at = 0.0
        record.error = ""
        record.result = ""
        record.stop_reason = ""
        handle = asyncio.create_task(self._run_subagent(record))
        record.task_handle = handle
        child.task = handle
        return {"ok": True, "name": name, "status": "running", "resumed": True}

    async def _tool_subagent_stop(self, parent: ActiveRunState, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("name") or "").strip().lower()
        records = self._subagent_records_for(parent.run_id)
        if not records:
            return {"ok": False, "error": _EPHEMERAL_EMPTY_HINT, "error_kind": "not_found", "retryable": False}
        record = records.get(name)
        if record is None:
            return {
                "ok": False,
                "error": f"未知子代理：{name}。可用：{', '.join(records)}",
                "error_kind": "not_found",
                "retryable": False,
            }
        if record.task_handle is not None and not record.task_handle.done():
            record.stop_reason = "stopped_by_lead"
            if record.run is not None:
                record.run.stop_reason = "stopped_by_lead"
                record.run.stop_requested = True
            await self._abort_subagent_sandbox_best_effort(record)
            record.task_handle.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(record.task_handle, return_exceptions=True), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            except Exception as exc:
                log_exception("SubagentMixin._tool_subagent_stop", exc)
            record.status = "stopped"
            record.error = self._subagent_cancel_error(record)
            record.finished_at = record.finished_at or time.time()
            self._rollup_subagent_usage(record, parent)
        return {"ok": True, "name": name, "status": record.status}

    # ------------------------------------------------------------- lifecycle

    async def _run_subagent(self, record: SubagentRecord) -> None:
        run = record.run
        if run is None:
            return
        try:
            await self._agent_loop(run, max_steps=record.max_steps)
        except asyncio.CancelledError:
            run.status = "stopped"
            record.status = "stopped"
            record.error = self._subagent_cancel_error(record)
            raise
        except Exception as exc:
            run.status = "error"
            record.status = "error"
            record.error = str(exc).strip() or type(exc).__name__
            log_exception("SubagentMixin._run_subagent", exc)
        else:
            status = str(run.status or "")
            if status == "completed":
                record.status = "completed"
            elif status == "validation_failed":
                record.status = "completed"
            elif status == "stopped":
                record.status = "stopped"
                if record.stop_reason or run.stop_reason:
                    record.error = self._subagent_cancel_error(record)
                else:
                    record.error = self._subagent_stop_reason(run)
            else:
                record.status = "error"
                record.error = self._subagent_error_text(run) or f"子代理异常结束（{status or 'unknown'}）"
            record.result = self._extract_subagent_result(run)
        finally:
            record.finished_at = record.finished_at or time.time()
            parent = getattr(self, "active_runs", {}).get(record.parent_run_id)
            self._rollup_subagent_usage(record, parent)
            if record.error:
                record.error = self._redact_subagent_text(record.error, parent=parent, child=run)
            if record.result:
                record.result = self._redact_subagent_text(record.result, parent=parent, child=run)
            if parent is not None and not parent.deleted and parent.status in ("running", "waiting_for_human"):
                preview = self._redact_subagent_text(
                    (record.result or record.error)[: _MAX_RESULT_PREVIEW_CHARS * 2],
                    parent=parent,
                    child=run,
                )[:_MAX_RESULT_PREVIEW_CHARS]
                self._record_event(
                    parent,
                    "subagent_finished",
                    {
                        "name": record.name,
                        "subagent_run_id": record.run_id,
                        "status": record.status,
                        "elapsed_ms": round((record.finished_at - record.created_at) * 1000, 1),
                        "result_preview": preview,
                    },
                )

    def _cancel_subagents_for_parent(self, parent_run_id: str, *, reason: str = "parent_finished") -> int:
        """Cancel still-running teammates when their Lead reaches a terminal state."""
        records = self._subagent_records_for(parent_run_id)
        cancelled = 0
        for record in records.values():
            handle = record.task_handle
            if handle is None or handle.done():
                continue
            record.stop_reason = reason
            if record.run is not None:
                record.run.stop_reason = reason
                record.run.stop_requested = True
            record.error = record.error or self._subagent_cancel_error(record)
            handle.cancel()
            cancelled += 1
        return cancelled

    async def _stop_subagents_for_run(
        self,
        parent_run_id: str,
        *,
        reason: str = "stopped_by_lead",
        timeout_sec: float = 5.0,
    ) -> int:
        """Cascade-stop every teammate of `parent_run_id` with a bounded wait."""
        records = self._subagent_records_for(parent_run_id)
        handles: list[asyncio.Task[Any]] = []
        active_records: list[SubagentRecord] = []
        for record in records.values():
            handle = record.task_handle
            if handle is None or handle.done():
                continue
            record.stop_reason = reason
            if record.run is not None:
                record.run.stop_reason = reason
                record.run.stop_requested = True
            record.error = record.error or self._subagent_cancel_error(record)
            active_records.append(record)
            handles.append(handle)
        if active_records:
            await asyncio.gather(
                *(self._abort_subagent_sandbox_best_effort(r) for r in active_records),
                return_exceptions=True,
            )
            for handle in handles:
                if not handle.done():
                    handle.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*handles, return_exceptions=True),
                    timeout=max(0.5, float(timeout_sec)),
                )
            except asyncio.TimeoutError:
                pass
        parent = getattr(self, "active_runs", {}).get(parent_run_id)
        for record in records.values():
            if record in active_records and record.status == "running":
                record.status = "stopped"
                record.error = record.error or self._subagent_cancel_error(record)
                record.finished_at = record.finished_at or time.time()
            self._rollup_subagent_usage(record, parent)
        return len(handles)

    def _drop_subagent_registry(self, parent_run_id: str) -> list[str]:
        registry = self._ensure_subagent_registry()
        records = registry.pop(parent_run_id, None) or {}
        ids: list[str] = []
        for record in records.values():
            if record.run is not None:
                record.run.vault_handles.clear()
                record.run.seen_vault_secrets.clear()
                record.run.watchdog_runtime_secrets.clear()
            ids.append(record.run_id)
        return ids

    # ---------------------------------------------------------------- helpers

    def _subagent_summary(
        self,
        record: SubagentRecord,
        *,
        include_result: bool,
        parent: ActiveRunState | None = None,
        result_cap: int = _MAX_RESULT_CHARS,
    ) -> dict[str, Any]:
        now = time.time()
        end = record.finished_at or now
        result_text = self._redact_subagent_text(record.result or "", parent=parent, child=record.run)
        error_text = self._redact_subagent_text(record.error or "", parent=parent, child=record.run)
        cap = max(200, int(result_cap or _MAX_RESULT_CHARS))
        entry: dict[str, Any] = {
            "name": record.name,
            "run_id": record.run_id,
            "role": record.role,
            "description": record.description,
            "status": record.status,
            "elapsed_ms": round(max(0.0, end - record.created_at) * 1000, 1),
        }
        if error_text:
            entry["error"] = error_text[:600]
        if include_result:
            if len(result_text) > cap:
                entry["result"] = result_text[:cap]
                entry["result_truncated"] = True
                entry["result_chars"] = len(result_text)
            else:
                entry["result"] = result_text
        elif result_text:
            entry["result_preview"] = result_text[:_MAX_RESULT_PREVIEW_CHARS]
        if record.run is not None:
            usage = record.run.usage_totals
            entry["tokens"] = {
                "prompt": int(usage.get("prompt_tokens") or 0),
                "completion": int(usage.get("completion_tokens") or 0),
                "calls": int(usage.get("calls") or 0),
            }
        return entry

    @staticmethod
    def _extract_subagent_result(run: ActiveRunState) -> str:
        for msg in reversed(run.messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            text = _text_of_content(msg.get("content")).strip()
            if text:
                return text
        return ""

    @staticmethod
    def _subagent_error_text(run: ActiveRunState) -> str:
        for ev in reversed(run.events):
            if isinstance(ev, dict) and ev.get("kind") == "error":
                return str(ev.get("error") or ev.get("reason") or "")[:600]
        return ""

    @staticmethod
    def _subagent_stop_reason(run: ActiveRunState) -> str:
        for ev in reversed(run.events):
            if isinstance(ev, dict) and ev.get("kind") == "status_change":
                stop_code = str(ev.get("stop_code") or "")
                reason = str(ev.get("reason") or ev.get("note") or "")
                if stop_code:
                    return f"{stop_code}: {reason}"[:600]
                if reason:
                    return reason[:600]
        return "子代理已停止"

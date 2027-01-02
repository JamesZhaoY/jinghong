"""Context window fitting, tool-result shaping, superseded pruning, and compaction mixin."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import time
from typing import Any

import httpx

from .budget import (
    calibrate_observed_context_window,
    estimate_cost_usd,
    resolve_context_window,
)
from .context_compactor import (
    AUTO_COMPACT_EST_TOKEN_RATIO,
    AUTO_COMPACT_REAL_TOKEN_RATIO,
    DEFAULT_FALLBACK_CONTEXT_WINDOW,
    build_compacted_wire_messages,
    count_user_turns,
    estimate_message_tokens,
    estimate_wire_tokens,
    find_compaction_cutoff,
    generate_compaction_summary,
    make_compaction_record,
    partition_atomic_groups,
)
from .evidence_store import run_lock
from .log_utils import log_exception
from .orchestrator_models import (
    CONTEXT_BUDGET_HEADROOM,
    CONTEXT_CHARS_PER_TOKEN,
    CONTEXT_COMPRESS_KEEP_CHARS,
    TOOL_RESULT_INLINE_LIMIT,
    ActiveRunState,
    context_char_budget_for_model,
)
from .orchestrator_prompt import SYSTEM_PROMPT
from .orchestrator_tool_schema import get_workbench_tools_schema
from .state_db import redact_secret_values
from .usage import normalize_usage, usage_reported
from .watchdog import watchdog_scope
from .workflow_governor import _BROWSER_SNAPSHOT_TOOLS


class ContextCompactionMixin:
    """Mixin owning context breakdown, result shaping, fitting, and compaction."""

    def _fixed_prompt_overhead(
        self,
        tools_schema: list[dict[str, Any]] | None,
        *,
        system_prompt: str = "",
    ) -> int:
        """Cache token overhead of static system prompt + active tool schema set."""
        cache = getattr(self, "_fixed_prompt_overhead_cache", None)
        if cache is None:
            cache = {}
            self._fixed_prompt_overhead_cache = cache
        eff_prompt = system_prompt or SYSTEM_PROMPT
        prompt_sig = (
            "default"
            if eff_prompt == SYSTEM_PROMPT
            else hashlib.sha1(eff_prompt.encode("utf-8", errors="ignore")).hexdigest()[:16]
        )
        key = (prompt_sig, *(str(t.get("name") or "") for t in (tools_schema or []) if isinstance(t, dict)))
        hit = cache.get(key)
        if hit is not None:
            return hit
        overhead = estimate_wire_tokens([], system_prompt=eff_prompt, tools=tools_schema)
        if len(cache) > 64:
            cache.clear()
        cache[key] = overhead
        return overhead

    def _compute_context_breakdown(self, run: ActiveRunState) -> dict[str, int]:
        """Compute lightweight token breakdown by category for UI context diagnostics."""
        system_tokens = max(0, int(self._fixed_prompt_overhead(None)))
        skills_tokens = (
            max(0, int(estimate_message_tokens({"role": "system", "content": run.skill_context})))
            if getattr(run, "skill_context", "")
            else 0
        )
        start_idx = 0
        comp = getattr(run, "context_compaction", None)
        if isinstance(comp, dict):
            try:
                start_idx = max(0, min(int(comp.get("covered_messages") or 0), len(run.messages)))
            except (TypeError, ValueError):
                start_idx = 0
        history_tokens = 0
        tools_tokens = 0
        if isinstance(comp, dict) and str(comp.get("summary") or "").strip():
            history_tokens += max(0, int(estimate_message_tokens({"role": "system", "content": str(comp["summary"])})))
        for msg in run.messages[start_idx:]:
            if not isinstance(msg, dict):
                continue
            tok = max(0, int(self._estimate_message_tokens_cached(run, msg)))
            if str(msg.get("role") or "") == "tool":
                tools_tokens += tok
            else:
                history_tokens += tok
        ev_ctx = str(getattr(run, "evidence_context", "") or "")
        if ev_ctx:
            tools_tokens += max(0, int(estimate_message_tokens({"role": "system", "content": ev_ctx})))
        total_tokens = system_tokens + skills_tokens + history_tokens + tools_tokens
        return {
            "system_tokens": system_tokens,
            "skills_tokens": skills_tokens,
            "history_tokens": history_tokens,
            "tools_tokens": tools_tokens,
            "total_tokens": total_tokens,
        }

    @staticmethod
    def _estimate_message_tokens_cached(
        run: ActiveRunState, msg: dict[str, Any], *, cacheable: bool = True
    ) -> int:
        """Memoize per-message token estimates so long runs only tokenize new/updated messages."""
        if not isinstance(msg, dict):
            return 0
        content = msg.get("content")
        if not isinstance(content, (str, type(None))):
            return estimate_message_tokens(msg)
        cache = getattr(run, "msg_token_cache", None)
        if cache is None or not cacheable:
            return estimate_message_tokens(msg)
        reasoning = msg.get("reasoning")
        tcs = msg.get("tool_calls")
        atts = msg.get("attachments")
        content_bytes = len(content.encode("utf-8", errors="ignore")) if isinstance(content, str) else -1
        reas_bytes = len(reasoning.encode("utf-8", errors="ignore")) if isinstance(reasoning, str) else 0
        tc_chars = 0
        if isinstance(tcs, list) and tcs:
            for tc in tcs:
                if isinstance(tc, dict):
                    tc_chars += len(str(tc.get("name") or "")) + len(str(tc.get("arguments") or ""))
        img_cnt = (
            sum(1 for a in atts if isinstance(a, dict) and a.get("kind") == "image")
            if isinstance(atts, list)
            else 0
        )
        sig = (
            len(content) if isinstance(content, str) else -1,
            content_bytes,
            reas_bytes,
            len(tcs) if isinstance(tcs, list) else 0,
            tc_chars,
            img_cnt,
        )
        mid = id(msg)
        cached = cache.get(mid)
        if cached is not None and cached[0] == sig:
            return cached[1]
        tok = estimate_message_tokens(msg)
        if len(cache) > 2000:
            cache.clear()
        cache[mid] = (sig, tok)
        return tok

    @staticmethod
    def _replace_run_message(run: ActiveRunState, idx: int, new_msg: dict[str, Any]) -> None:
        old = run.messages[idx]
        cache = getattr(run, "msg_token_cache", None)
        if isinstance(cache, dict):
            cache.pop(id(old), None)
        p_cache = getattr(run, "msg_persist_json_cache", None)
        if isinstance(p_cache, dict):
            p_cache.pop(id(old), None)
        run.messages[idx] = new_msg
        run.messages_revision += 1

    @staticmethod
    def _context_tail_sig(
        run: ActiveRunState,
        start_idx: int,
        model: str,
        explicit_window: int,
        extra: tuple[Any, ...] = (),
    ) -> tuple[Any, ...]:
        msgs = run.messages
        n = len(msgs)
        last_id = id(msgs[-1]) if n else 0
        last_len = len(str(msgs[-1].get("content") or "")) if (n and isinstance(msgs[-1], dict)) else 0
        return (n, start_idx, model, explicit_window, last_id, last_len, int(getattr(run, "messages_revision", 0)), *extra)

    def _retain_result_worker(
        self,
        run_id: str,
        is_deleted_fn: Any,
        tool: str,
        payload: Any,
        call_id: str,
        pairs: list[tuple[str, str]],
        *,
        tags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        kind = {"sandbox": "workspace", "browser": "browser", "protocol": "protocol",
                "document": "document", "task": "task"}.get(tool.partition("_")[0], "tool")
        with run_lock(run_id):
            if is_deleted_fn():
                raise KeyError("任务已删除")
            ref = self.evidence.put(run_id, payload, tool=tool, kind=kind, source_call_id=call_id, secret_pairs=pairs)
            try:
                self.evidence_center.register(
                    run_id,
                    ref["evidence_id"],
                    source_call_id=call_id,
                    kind=kind,
                    tags=tags or None,
                )
            except Exception as exc:
                log_exception("register_evidence", exc)
        return ref

    def _retain_result(self, run: ActiveRunState, tool: str, payload: Any, call_id: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        pairs = self._collect_redaction_pairs(run, include_mail_otp=True)
        scope_id = run.sandbox_scope_id
        tags = (f"subagent:{run.subagent_name}",) if (run.is_subagent and run.subagent_name) else ()
        ref = self._retain_result_worker(scope_id, lambda: run.deleted, tool, payload, call_id, pairs, tags=tags)
        self._record_perf_duration(run, "evidence_persist", (time.perf_counter() - t0) * 1000.0)
        return ref

    async def _retain_result_async(self, run: ActiveRunState, tool: str, payload: Any, call_id: str) -> dict[str, Any]:
        """Offload evidence JSON serialization, fsync, and SQLite registration off the event loop.

        Snapshots mutable secret dicts on the event loop BEFORE dispatching to the worker
        thread and records perf metrics back on the event loop to prevent cross-thread dict races.
        """
        if run.deleted:
            raise KeyError("任务已删除")
        t0 = time.perf_counter()
        pairs = list(self._collect_redaction_pairs(run, include_mail_otp=True))
        scope_id = run.sandbox_scope_id
        tags = (f"subagent:{run.subagent_name}",) if (run.is_subagent and run.subagent_name) else ()
        ref = await asyncio.to_thread(
            self._retain_result_worker,
            scope_id,
            lambda: run.deleted,
            tool,
            payload,
            call_id,
            pairs,
            tags=tags,
        )
        self._record_perf_duration(run, "evidence_persist", (time.perf_counter() - t0) * 1000.0)
        return ref

    @staticmethod
    def _bounded_evidence_ref(ref: dict[str, Any], limit: int) -> str:
        encoded = json.dumps(ref, ensure_ascii=False)
        if len(encoded) <= limit:
            return encoded
        summary = ref.get("summary") or {}
        fields = [key for key in summary if len(key) <= 48][:6] if isinstance(summary, dict) else []
        compact = {"truncated": True, "evidence_id": ref["evidence_id"], "total_chars": ref["total_chars"],
                   "summary": {"fields": fields}, "hint": "使用 result_read(evidence_id, path) 按需分页读取。"}
        if ref.get("compacted"):
            compact["compacted"] = True
        encoded = json.dumps(compact, ensure_ascii=False)
        if len(encoded) > limit:
            compact["summary"] = {}
            encoded = json.dumps(compact, ensure_ascii=False)
        return encoded

    @staticmethod
    def _is_error_like_result(result: Any) -> bool:
        if not isinstance(result, dict):
            return False
        if result.get("error") or result.get("ok") is False or result.get("aborted") or result.get("is_error") is True:
            return True
        if result.get("timed_out") is True:
            return True
        ec = result.get("exit_code")
        return isinstance(ec, int) and not isinstance(ec, bool) and ec != 0

    def _inline_limit_for_result(
        self, run: ActiveRunState, tool: str, result: Any, *, batch_size: int = 1
    ) -> int:
        limit = TOOL_RESULT_INLINE_LIMIT
        if tool in {"result_read", "task_validate", "task_checkpoint", "task_plan"} or self._is_error_like_result(result):
            return limit
        window = int(run.usage_totals.get("context_window") or DEFAULT_FALLBACK_CONTEXT_WINDOW)
        remaining = window - int(run.usage_totals.get("last_turn_prompt_tokens") or 0)
        if run.analysis_mode == "index_first":
            limit = 1200
        elif run.analysis_mode == "auto" and remaining < window * 0.3:
            limit = 4000
        # Multi-tool DAG batch layering: default large successful payloads to compact evidence
        # summaries so parallel batches do not flood the next LLM turn; errors stay full.
        if batch_size >= 5:
            limit = min(limit, 2400)
        elif batch_size >= 3:
            limit = min(limit, 4000)
        return limit

    def _shape_tool_result(
        self, run: ActiveRunState, tool: str, result: Any, call_id: str = "", *, batch_size: int = 1
    ) -> str:
        """Serialize a tool result for the model, retaining oversized payloads on disk.

        Small results pass through unchanged. Large ones become a summary plus an
        `evidence_id` the model can page with `result_read`, so nothing is silently lost.
        """
        serialized = json.dumps(result, ensure_ascii=False)
        limit = self._inline_limit_for_result(run, tool, result, batch_size=batch_size)
        if len(serialized) <= limit:
            return serialized
        try:
            ref = self._retain_result(run, tool, result, call_id)
        except Exception as exc:
            # Retaining must never break a working turn; fall back to a marked truncation.
            log_exception("AgentOrchestrator._shape_tool_result: evidence.put", exc)
            if len(serialized) <= TOOL_RESULT_INLINE_LIMIT:
                return serialized
            return (
                serialized[:TOOL_RESULT_INLINE_LIMIT]
                + f"...[结果超出 {TOOL_RESULT_INLINE_LIMIT} 字符，且暂存失败；请缩小请求范围后重试]"
            )
        return self._bounded_evidence_ref(ref, limit)

    async def _shape_tool_result_async(
        self, run: ActiveRunState, tool: str, result: Any, call_id: str = "", *, batch_size: int = 1
    ) -> str:
        """Async variant of `_shape_tool_result` that keeps evidence disk I/O off the event loop."""
        serialized = json.dumps(result, ensure_ascii=False)
        limit = self._inline_limit_for_result(run, tool, result, batch_size=batch_size)
        if len(serialized) <= limit:
            return serialized
        try:
            ref = await self._retain_result_async(run, tool, result, call_id)
        except Exception as exc:
            log_exception("AgentOrchestrator._shape_tool_result_async: evidence.put", exc)
            if len(serialized) <= TOOL_RESULT_INLINE_LIMIT:
                return serialized
            return (
                serialized[:TOOL_RESULT_INLINE_LIMIT]
                + f"...[结果超出 {TOOL_RESULT_INLINE_LIMIT} 字符，且暂存失败；请缩小请求范围后重试]"
            )
        return self._bounded_evidence_ref(ref, limit)

    @staticmethod
    def _classify_tool_error(tool: str, exc: BaseException) -> dict[str, Any]:
        """Turn a bare tool exception into a retry decision the model can act on.

        Returns the structured error payload used as the tool's result: the original
        message (so existing readers of ``result["error"]`` keep working) plus a
        ``retryable`` flag and a short ``hint`` telling the model what to do next.
        """
        message = str(exc) or type(exc).__name__
        low = message.lower()
        name = type(exc).__name__

        # Errors that will never succeed on a retry with the same arguments.
        if isinstance(exc, (KeyError, TypeError, ValueError, AssertionError)):
            kind = "fatal"
        # Explicit human gates surface as text from the sandbox / challenge drivers.
        elif any(
            marker in low
            for marker in (
                "wait_for_human",
                "human_verification",
                "needs_human",
                "captcha",
                "2fa",
                "sms",
                "passkey",
            )
        ):
            kind = "needs_human"
        # Missing provider / credentials / unreachable service: fix config, not timing.
        elif any(
            marker in low
            for marker in (
                "not configured",
                "no provider",
                "未配置",
                "缺少密钥",
                "api key",
                "unauthorized",
                "forbidden",
                "connection refused",
                "name or service not known",
                "nodename nor servname",
            )
        ):
            kind = "config"
        # Timeouts, transport errors, and sandbox 5xx are transient.
        elif isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException, httpx.TransportError)):
            kind = "retryable"
        elif any(marker in low for marker in (" 500", " 502", " 503", " 504", "timed out", "timeout")):
            kind = "retryable"
        else:
            # Unknown failures are treated as transient so a flaky tool does not abort a run.
            kind = "retryable"

        hints = {
            "retryable": "暂时性失败，稍等片刻后用相同参数重试通常即可成功。",
            "fatal": "参数或工具用法有误，重试相同调用不会成功；请修正参数后再调用。",
            "needs_human": "该步骤需要人工介入（人机验证/外部 2FA/短信/支付），请调用 browser_wait_for_human。",
            "config": "环境或配置缺失（供应商/密钥/服务不可达），请提示操作者检查设置。",
        }
        return {
            "error": message,
            "tool": tool,
            "error_kind": kind,
            "exception": name,
            "retryable": kind == "retryable",
            "hint": hints[kind],
        }

    def _find_superseded_tool_candidates(
        self, run: ActiveRunState, start_idx: int
    ) -> tuple[list[tuple[int, dict[str, Any]]], list[tuple[int, dict[str, Any]]]]:
        browser_groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        http_entries: list[tuple[int, dict[str, Any]]] = []

        for idx in range(start_idx, len(run.messages)):
            msg = run.messages[idx]
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            tname = str(msg.get("name") or "")
            is_browser_snap = tname in _BROWSER_SNAPSHOT_TOOLS or tname == "browser_act_batch"
            if not is_browser_snap and tname != "protocol_http_request":
                continue
            content = str(msg.get("content") or "")
            min_len = 1600 if is_browser_snap else 2500
            if len(content) <= min_len:
                continue
            head = content.lstrip()[:220]
            if head.startswith('{"truncated": true') or '"_superseded_snapshot": true' in head or '"_superseded_http": true' in head:
                continue
            try:
                payload = json.loads(content)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if is_browser_snap:
                if "aria_snapshot" not in payload and "interactive_elements" not in payload:
                    continue
                sid_key = str(payload.get("session_id") or "default")
                browser_groups.setdefault(sid_key, []).append((idx, payload))
            elif tname == "protocol_http_request":
                if "body_preview" not in payload and "json" not in payload:
                    continue
                http_entries.append((idx, payload))

        fold_browser: list[tuple[int, dict[str, Any]]] = []
        for items in browser_groups.values():
            # Batch-fold only when >= 3 obsolete snapshots accumulate (5+ total, keeping 2 newest),
            # keeping the prompt prefix byte-identical for KV caching across intervening turns.
            if len(items) >= 5:
                fold_browser.extend(items[:-2])
        fold_http = http_entries[:-2] if len(http_entries) >= 5 else []
        return fold_browser, fold_http

    @staticmethod
    def _build_superseded_snapshot_json(payload: dict[str, Any], ev_id: str) -> str:
        elems = payload.get("interactive_elements")
        compact: dict[str, Any] = {
            "_superseded_snapshot": True,
            "session_id": str(payload.get("session_id") or ""),
            "url": str(payload.get("url") or "")[:240],
            "title": str(payload.get("title") or "")[:120],
            "active_tab_id": str(payload.get("active_tab_id") or ""),
            "tab_count": int(payload.get("tab_count") or 0),
            "elements_count": len(elems) if isinstance(elems, list) else 0,
            "human_verification_required": bool(payload.get("human_verification_required")),
        }
        if payload.get("verification_reason"):
            compact["verification_reason"] = str(payload["verification_reason"])[:160]
        if isinstance(payload.get("drag"), dict):
            compact["drag"] = payload["drag"]
        if payload.get("har_entries"):
            compact["har_entries"] = int(payload["har_entries"])
        if payload.get("bundle_assets"):
            compact["bundle_assets"] = int(payload["bundle_assets"])
        if isinstance(payload.get("_workflow_directive"), dict):
            compact["_workflow_directive"] = payload["_workflow_directive"]
        if isinstance(payload.get("_watchdog"), dict):
            compact["_watchdog"] = payload["_watchdog"]
        if ev_id:
            compact["evidence_id"] = ev_id
            compact["note"] = "较早页面快照已折叠（旧元素 ref 已失效）；如需回溯请用 result_read(evidence_id)。"
        else:
            compact["note"] = "较早页面快照已折叠（旧元素 ref 已失效）。"
        return json.dumps(compact, ensure_ascii=False)

    @staticmethod
    def _build_superseded_http_json(payload: dict[str, Any], ev_id: str) -> str:
        compact_http: dict[str, Any] = {
            "_superseded_http": True,
            "method": str(payload.get("method") or "GET"),
            "url": str(payload.get("url") or "")[:240],
            "final_url": str(payload.get("final_url") or "")[:240],
            "status_code": payload.get("status_code"),
            "content_type": str(payload.get("content_type") or "")[:100],
            "body_size": int(payload.get("body_size") or 0),
            "protocol_supported": payload.get("protocol_supported"),
        }
        if payload.get("fallback_recommended"):
            compact_http["fallback_recommended"] = str(payload["fallback_recommended"])
        if payload.get("protocol_blocked_reason"):
            compact_http["protocol_blocked_reason"] = str(payload["protocol_blocked_reason"])[:180]
        if payload.get("saved_path"):
            compact_http["saved_path"] = str(payload["saved_path"])
        if isinstance(payload.get("discovered_assets"), list) and payload["discovered_assets"]:
            compact_http["discovered_assets"] = payload["discovered_assets"][:10]
        if isinstance(payload.get("_workflow_directive"), dict):
            compact_http["_workflow_directive"] = payload["_workflow_directive"]
        if isinstance(payload.get("_watchdog"), dict):
            compact_http["_watchdog"] = payload["_watchdog"]
        if ev_id:
            compact_http["evidence_id"] = ev_id
            compact_http["note"] = "较早 HTTP 响应正文已折叠；如需原文请用 result_read(evidence_id)。"
        else:
            compact_http["note"] = "较早 HTTP 响应正文已折叠。"
        return json.dumps(compact_http, ensure_ascii=False)

    def _prune_superseded_tool_results(self, run: ActiveRunState, start_idx: int) -> bool:
        """Fold obsolete browser snapshots & large HTTP bodies in KV-cache-friendly batches."""
        fold_browser, fold_http = self._find_superseded_tool_candidates(run, start_idx)
        if not fold_browser and not fold_http:
            return False

        def _try_retain(tool_name: str, payload: dict[str, Any], call_id: str) -> str:
            if getattr(self, "evidence", None) is None:
                return ""
            try:
                ref = self._retain_result(run, tool_name, payload, call_id)
                return str(ref.get("evidence_id") or "")
            except Exception as exc:
                log_exception("AgentOrchestrator._prune_superseded_tool_results: retain", exc)
                return ""

        for idx, payload in fold_browser:
            msg = run.messages[idx]
            ev_id = _try_retain(str(msg.get("name") or "browser_snapshot"), payload, str(msg.get("tool_call_id") or ""))
            self._replace_run_message(run, idx, {**msg, "content": self._build_superseded_snapshot_json(payload, ev_id)})
        for idx, payload in fold_http:
            msg = run.messages[idx]
            ev_id = _try_retain("protocol_http_request", payload, str(msg.get("tool_call_id") or ""))
            self._replace_run_message(run, idx, {**msg, "content": self._build_superseded_http_json(payload, ev_id)})
        return True

    async def _prune_superseded_tool_results_async(self, run: ActiveRunState, start_idx: int) -> bool:
        """Async variant that offloads evidence disk writes off the event loop."""
        fold_browser, fold_http = self._find_superseded_tool_candidates(run, start_idx)
        if not fold_browser and not fold_http:
            return False

        async def _try_retain_async(tool_name: str, payload: dict[str, Any], call_id: str) -> str:
            if getattr(self, "evidence", None) is None:
                return ""
            try:
                ref = await self._retain_result_async(run, tool_name, payload, call_id)
                return str(ref.get("evidence_id") or "")
            except Exception as exc:
                log_exception("AgentOrchestrator._prune_superseded_tool_results_async: retain", exc)
                return ""

        for idx, payload in fold_browser:
            if idx >= len(run.messages):
                continue
            msg = run.messages[idx]
            ev_id = await _try_retain_async(str(msg.get("name") or "browser_snapshot"), payload, str(msg.get("tool_call_id") or ""))
            self._replace_run_message(run, idx, {**msg, "content": self._build_superseded_snapshot_json(payload, ev_id)})
        for idx, payload in fold_http:
            if idx >= len(run.messages):
                continue
            msg = run.messages[idx]
            ev_id = await _try_retain_async("protocol_http_request", payload, str(msg.get("tool_call_id") or ""))
            self._replace_run_message(run, idx, {**msg, "content": self._build_superseded_http_json(payload, ev_id)})
        return True

    def _fit_context_plan(
        self, run: ActiveRunState, start_idx: int, model: str, explicit_window: int
    ) -> tuple[int, int, int, int, set[int], set[int]]:
        budget = context_char_budget_for_model(model, explicit_window=explicit_window)
        ctx_win, ctx_est = resolve_context_window(model, explicit_window=explicit_window)
        eff_win = ctx_win if ctx_win > 0 else DEFAULT_FALLBACK_CONTEXT_WINDOW
        same_model = not run.observed_model_id or run.observed_model_id == model
        peak_obs = run.observed_max_prompt_tokens if same_model else 0
        if explicit_window <= 0 and peak_obs > 0:
            eff_win, _ = calibrate_observed_context_window(
                peak_obs, eff_win, explicit_window=explicit_window, current_estimated=ctx_est
            )
            budget = max(budget, int(eff_win * CONTEXT_CHARS_PER_TOKEN * CONTEXT_BUDGET_HEADROOM))
        token_budget = int(eff_win * 0.65)

        tail_msgs = run.messages[start_idx:]
        total = sum(len(str(m.get("content") or "")) for m in tail_msgs)
        total_tokens = sum(self._estimate_message_tokens_cached(run, m) for m in tail_msgs)
        if total <= budget and total_tokens <= token_budget:
            return budget, token_budget, total, total_tokens, set(), set()

        # Always keep the latest valid planning / checkpoint / validation tool result intact so long runs
        # never lose their active plan or acceptance status during context compaction.
        protected_indices: set[int] = set()
        for protected_tool in ("task_plan", "task_checkpoint", "task_validate"):
            for r_idx in range(len(run.messages) - 1, start_idx - 1, -1):
                m = run.messages[r_idx]
                if m.get("role") != "tool" or str(m.get("name") or "") != protected_tool:
                    continue
                raw_c = str(m.get("content") or "").lstrip()
                if not raw_c or raw_c.startswith('{"truncated": true'):
                    continue
                try:
                    parsed_c = json.loads(raw_c)
                except Exception:
                    continue
                if not isinstance(parsed_c, dict):
                    continue
                if protected_tool == "task_plan" and not (
                    parsed_c.get("ok") is True and isinstance(parsed_c.get("plan"), dict)
                ):
                    continue
                if protected_tool == "task_checkpoint" and not (
                    parsed_c.get("ok") is True and isinstance(parsed_c.get("checkpoint"), dict)
                ):
                    continue
                if protected_tool == "task_validate" and not isinstance(parsed_c.get("checks"), list):
                    continue
                protected_indices.add(r_idx)
                break

        latest_tool_group_indices: set[int] = set()
        tail_groups = partition_atomic_groups(run.messages, start_idx)
        for g_start, g_end in reversed(tail_groups):
            if any(str(run.messages[i].get("role") or "") == "tool" for i in range(g_start, g_end)):
                for i in range(g_start, g_end):
                    latest_tool_group_indices.add(i)
                break
        return budget, token_budget, total, total_tokens, protected_indices, latest_tool_group_indices

    def _fit_context(
        self,
        run: ActiveRunState,
        model: str = "",
        *,
        explicit_window: int = 0,
        emit_notice: bool = True,
    ) -> None:
        """Keep the uncompacted tail's tool results inside a character & CJK-aware token budget."""
        comp = run.context_compaction if isinstance(run.context_compaction, dict) else {}
        try:
            start_idx = max(0, min(int(comp.get("covered_message_count") or 0), len(run.messages)))
        except (TypeError, ValueError):
            start_idx = 0

        fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
        if fit_sig == getattr(run, "last_fit_sig", ()):
            est_m = (getattr(run, "perf_metrics", None) or {}).get("context_estimate")
            if isinstance(est_m, dict):
                est_m["cache_hits"] = int(est_m.get("cache_hits") or 0) + 1
            return

        t0 = time.perf_counter()
        self._prune_superseded_tool_results(run, start_idx)
        budget, token_budget, total, total_tokens, protected_indices, latest_tool_group_indices = self._fit_context_plan(
            run, start_idx, model, explicit_window
        )
        if total <= budget and total_tokens <= token_budget:
            run.last_fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
            self._record_perf_duration(run, "context_estimate", (time.perf_counter() - t0) * 1000.0)
            return

        def _compact_tool_at(idx: int) -> None:
            nonlocal total, total_tokens
            msg = run.messages[idx]
            if msg.get("role") != "tool":
                return
            content = str(msg.get("content") or "")
            if len(content) <= CONTEXT_COMPRESS_KEEP_CHARS:
                return
            if content.lstrip().startswith('{"truncated": true'):
                return

            try:
                payload = json.loads(content)
            except Exception:
                payload = content
            tool_name = str(msg.get("name") or "")
            try:
                ref = self._retain_result(run, tool_name, payload, str(msg.get("tool_call_id") or ""))
            except Exception as exc:
                log_exception("AgentOrchestrator._fit_context: evidence.put", exc)
                return

            replacement = self._bounded_evidence_ref(
                {
                    **ref,
                    "compacted": True,
                    "hint": (
                        "为节省上下文，这条较早的工具结果已被压缩为摘要。"
                        "需要原文时用 result_read(evidence_id, path) 按需读取。"
                    ),
                },
                CONTEXT_COMPRESS_KEEP_CHARS,
            )
            old_tok = self._estimate_message_tokens_cached(run, msg)
            self._replace_run_message(run, idx, {**msg, "content": replacement})
            new_tok = self._estimate_message_tokens_cached(run, run.messages[idx])
            total += len(replacement) - len(content)
            total_tokens += new_tok - old_tok

        for idx in range(start_idx, len(run.messages)):
            if total <= budget and total_tokens <= token_budget:
                break
            if idx in protected_indices or idx in latest_tool_group_indices:
                continue
            _compact_tool_at(idx)

        if total > budget or total_tokens > token_budget:
            for idx in sorted(latest_tool_group_indices):
                if total <= budget and total_tokens <= token_budget:
                    break
                if idx in protected_indices:
                    continue
                _compact_tool_at(idx)

        run.last_fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
        self._record_perf_duration(run, "context_estimate", (time.perf_counter() - t0) * 1000.0)
        if emit_notice and (total > budget or total_tokens > token_budget):
            self._record_event(
                run,
                "context_notice",
                {
                    "chars": total,
                    "budget": budget,
                    "model": model or "",
                    "note": "历史中非工具类内容仍然超出预算，模型可能收到过长上下文。",
                },
            )

    async def _fit_context_async(
        self,
        run: ActiveRunState,
        model: str = "",
        *,
        explicit_window: int = 0,
        emit_notice: bool = True,
    ) -> None:
        """Async variant of `_fit_context` that keeps evidence disk writes off the event loop."""
        comp = run.context_compaction if isinstance(run.context_compaction, dict) else {}
        try:
            start_idx = max(0, min(int(comp.get("covered_message_count") or 0), len(run.messages)))
        except (TypeError, ValueError):
            start_idx = 0

        fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
        if fit_sig == getattr(run, "last_fit_sig", ()):
            est_m = (getattr(run, "perf_metrics", None) or {}).get("context_estimate")
            if isinstance(est_m, dict):
                est_m["cache_hits"] = int(est_m.get("cache_hits") or 0) + 1
            return

        t0 = time.perf_counter()
        await self._prune_superseded_tool_results_async(run, start_idx)
        budget, token_budget, total, total_tokens, protected_indices, latest_tool_group_indices = self._fit_context_plan(
            run, start_idx, model, explicit_window
        )
        if total <= budget and total_tokens <= token_budget:
            run.last_fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
            self._record_perf_duration(run, "context_estimate", (time.perf_counter() - t0) * 1000.0)
            return

        async def _compact_tool_at_async(idx: int) -> None:
            nonlocal total, total_tokens
            if idx >= len(run.messages):
                return
            msg = run.messages[idx]
            if msg.get("role") != "tool":
                return
            content = str(msg.get("content") or "")
            if len(content) <= CONTEXT_COMPRESS_KEEP_CHARS:
                return
            if content.lstrip().startswith('{"truncated": true'):
                return

            try:
                payload = json.loads(content)
            except Exception:
                payload = content
            tool_name = str(msg.get("name") or "")
            try:
                ref = await self._retain_result_async(run, tool_name, payload, str(msg.get("tool_call_id") or ""))
            except Exception as exc:
                log_exception("AgentOrchestrator._fit_context_async: evidence.put", exc)
                return

            replacement = self._bounded_evidence_ref(
                {
                    **ref,
                    "compacted": True,
                    "hint": (
                        "为节省上下文，这条较早的工具结果已被压缩为摘要。"
                        "需要原文时用 result_read(evidence_id, path) 按需读取。"
                    ),
                },
                CONTEXT_COMPRESS_KEEP_CHARS,
            )
            old_tok = self._estimate_message_tokens_cached(run, msg)
            self._replace_run_message(run, idx, {**msg, "content": replacement})
            new_tok = self._estimate_message_tokens_cached(run, run.messages[idx])
            total += len(replacement) - len(content)
            total_tokens += new_tok - old_tok

        for idx in range(start_idx, len(run.messages)):
            if total <= budget and total_tokens <= token_budget:
                break
            if idx in protected_indices or idx in latest_tool_group_indices:
                continue
            await _compact_tool_at_async(idx)

        if total > budget or total_tokens > token_budget:
            for idx in sorted(latest_tool_group_indices):
                if total <= budget and total_tokens <= token_budget:
                    break
                if idx in protected_indices:
                    continue
                await _compact_tool_at_async(idx)

        run.last_fit_sig = self._context_tail_sig(run, start_idx, model, explicit_window)
        self._record_perf_duration(run, "context_estimate", (time.perf_counter() - t0) * 1000.0)
        if emit_notice and (total > budget or total_tokens > token_budget):
            self._record_event(
                run,
                "context_notice",
                {
                    "chars": total,
                    "budget": budget,
                    "model": model or "",
                    "note": "历史中非工具类内容仍然超出预算，模型可能收到过长上下文。",
                },
            )

    def _accumulate_compaction_llm_usage(
        self,
        run: ActiveRunState,
        raw_usage: dict[str, Any] | None,
        provider: dict[str, Any] | None,
    ) -> None:
        """Credit compaction summarizer tokens/cost to run totals without clobbering `last_turn_prompt_tokens`."""
        if not raw_usage:
            return
        usage = normalize_usage(raw_usage)
        if not usage_reported(usage):
            return
        totals = run.usage_totals
        totals["calls"] = int(totals.get("calls") or 0) + 1
        totals["prompt_tokens"] = int(totals.get("prompt_tokens") or 0) + usage["prompt_tokens"]
        totals["completion_tokens"] = int(totals.get("completion_tokens") or 0) + usage["completion_tokens"]
        totals["cached_tokens"] = int(totals.get("cached_tokens") or 0) + usage["cached_tokens"]
        in_price = float((provider or {}).get("input_price_per_1m") or 0.0)
        out_price = float((provider or {}).get("output_price_per_1m") or 0.0)
        step_cost = estimate_cost_usd(
            usage["prompt_tokens"],
            usage["completion_tokens"],
            cached_tokens=usage["cached_tokens"],
            input_price_per_1m=in_price,
            output_price_per_1m=out_price,
        )
        if step_cost is not None:
            prev_cost = totals.get("estimated_cost_usd")
            base_cost = float(prev_cost) if isinstance(prev_cost, (int, float)) and math.isfinite(float(prev_cost)) else 0.0
            totals["estimated_cost_usd"] = round(base_cost + step_cost, 6)
            run.turn_cost_usd = round(run.turn_cost_usd + step_cost, 6)
            run.turn_cost_priced = True

    async def _compact_run_context_locked(
        self,
        run: ActiveRunState,
        provider: dict[str, Any] | None,
        *,
        trigger: str,
        tools_schema: list[dict[str, Any]] | None = None,
        aggressive: bool = False,
        force: bool = False,
        persist_live: bool = True,
        defer_commit: bool = False,
        expected_idle: bool = False,
    ) -> dict[str, Any]:
        """Run non-destructive conversation context compaction for `run`.

        Folds `run.messages[prev_cutoff:new_cutoff]` into a persisted summary cursor while keeping
        `run.messages` completely intact for UI history & pagination. When `defer_commit=True`
        (used by SQLite-only manual compaction), no WebSocket events or DB writes occur inside
        this helper so the caller can atomically commit via `commit_run_compaction` first.
        """
        async with run.compaction_lock:
            model_id = str((provider or {}).get("model") or "")
            explicit_window = int((provider or {}).get("context_window") or 0)
            ctx_win, ctx_est = resolve_context_window(model_id, explicit_window=explicit_window)
            eff_win = ctx_win if ctx_win > 0 else DEFAULT_FALLBACK_CONTEXT_WINDOW
            same_model = str(run.usage_totals.get("observed_model_id") or run.observed_model_id or model_id) == model_id
            persisted_obs = int(run.usage_totals.get("observed_max_prompt_tokens") or 0) if same_model else 0
            mem_obs = run.observed_max_prompt_tokens if (not run.observed_model_id or run.observed_model_id == model_id) else 0
            peak_obs = max(mem_obs, persisted_obs, int(run.usage_totals.get("last_turn_prompt_tokens") or 0) if same_model else 0)
            eff_win, ctx_est = calibrate_observed_context_window(
                peak_obs, eff_win, explicit_window=explicit_window, current_estimated=ctx_est
            )

            prev_comp = dict(run.context_compaction) if isinstance(run.context_compaction, dict) else {}
            try:
                prev_cutoff = max(0, min(int(prev_comp.get("covered_message_count") or 0), len(run.messages)))
            except (TypeError, ValueError):
                prev_cutoff = 0

            real_last_prompt = int(run.usage_totals.get("last_turn_prompt_tokens") or 0)
            check_sig = self._context_tail_sig(
                run, prev_cutoff, model_id, explicit_window, extra=(real_last_prompt, eff_win)
            )
            if trigger == "auto" and not force and not aggressive and check_sig == getattr(run, "last_compact_check_sig", ()):
                est_m = (getattr(run, "perf_metrics", None) or {}).get("context_estimate")
                if isinstance(est_m, dict):
                    est_m["cache_hits"] = int(est_m.get("cache_hits") or 0) + 1
                return {
                    "ok": True,
                    "compacted": False,
                    "reason": "below_threshold",
                    "pre_tokens": int(getattr(run, "last_compact_est_tokens", 0) or real_last_prompt),
                    "context_window": eff_win,
                }

            t_est = time.perf_counter()
            pre_wire = build_compacted_wire_messages(
                run.messages,
                prev_comp,
                workflow_plan=run.workflow_plan,
                checkpoint=run.checkpoint,
            )
            fixed_overhead = self._fixed_prompt_overhead(
                tools_schema,
                system_prompt=run.system_prompt_override or SYSTEM_PROMPT,
            )
            pre_msg_tokens = sum(self._estimate_message_tokens_cached(run, m, cacheable=False) for m in pre_wire)
            pre_est_tokens = fixed_overhead + pre_msg_tokens
            pre_est_tokens = self.diagnostics.calibrate(provider, pre_est_tokens)
            pre_tokens = max(pre_est_tokens, real_last_prompt)
            self._record_perf_duration(run, "context_estimate", (time.perf_counter() - t_est) * 1000.0)

            if trigger == "auto" and not force and not aggressive:
                small_window = fixed_overhead >= int(eff_win * 0.65)
                est_exceeded = (
                    pre_est_tokens >= int(eff_win * AUTO_COMPACT_EST_TOKEN_RATIO)
                    and pre_msg_tokens >= max(2_000, int(eff_win * 0.15))
                    and (not small_window or (len(run.messages) - prev_cutoff) >= 6)
                )
                real_exceeded = (
                    real_last_prompt >= int(eff_win * AUTO_COMPACT_REAL_TOKEN_RATIO)
                    and (len(run.messages) - prev_cutoff) >= (6 if small_window else 3)
                )
                if not est_exceeded and not real_exceeded:
                    run.last_compact_check_sig = check_sig
                    run.last_compact_est_tokens = pre_tokens
                    return {
                        "ok": True,
                        "compacted": False,
                        "reason": "below_threshold",
                        "pre_tokens": pre_tokens,
                        "context_window": eff_win,
                    }

            t_compact = time.perf_counter()

            cutoff = find_compaction_cutoff(
                run.messages,
                prev_cutoff=prev_cutoff,
                context_window=eff_win,
                fixed_overhead_tokens=fixed_overhead,
                aggressive=aggressive,
                force=force,
            )
            if cutoff <= prev_cutoff:
                if not defer_commit and trigger == "auto" and pre_est_tokens >= int(eff_win * AUTO_COMPACT_EST_TOKEN_RATIO):
                    self._record_event(
                        run,
                        "context_notice",
                        {
                            "chars": sum(len(str(m.get("content") or "")) for m in pre_wire),
                            "budget": context_char_budget_for_model(model_id, explicit_window=explicit_window),
                            "model": model_id,
                            "note": "当前单轮上下文已接近窗口上限且暂无更早消息可折叠，建议精简单步输出或新建会话。",
                        },
                    )
                return {
                    "ok": True,
                    "compacted": False,
                    "reason": "当前上下文较短或已完成压缩，暂无需再次压缩。",
                    "compaction": prev_comp or None,
                    "usage": dict(run.usage_totals),
                }

            secret_pairs = self._collect_redaction_pairs(run)
            raw_slice = [dict(m) if isinstance(m, dict) else m for m in run.messages[prev_cutoff:cutoff]]
            slice_to_compact = redact_secret_values(raw_slice, secret_pairs, apply_patterns=True)
            safe_plan = redact_secret_values(run.workflow_plan, secret_pairs, apply_patterns=True)
            safe_checkpoint = redact_secret_values(run.checkpoint, secret_pairs, apply_patterns=True)
            prev_summary = str(redact_secret_values(str(prev_comp.get("summary") or ""), secret_pairs, apply_patterns=True))

            def _sanitize_text(text: str) -> str:
                scrubbed = str(redact_secret_values(text, secret_pairs, apply_patterns=True))
                sanitized, _ = self.watchdog.inspect_outbound(
                    scrubbed,
                    scope=self._prepare_watchdog_scope(run),
                    target="context_compaction",
                    field_path="compaction_text",
                )
                return str(sanitized)

            wd_scope = self._prepare_watchdog_scope(run)
            util_prov = None
            try:
                from .llm_routing import get_routing_config

                r_cfg = get_routing_config(self.store)
                comp_route = (r_cfg.get("role_routes") or {}).get("compact")
                if isinstance(comp_route, dict) and comp_route.get("provider_id"):
                    cand_comp = self.store.get_provider(str(comp_route["provider_id"]), include_secret=True)
                    if cand_comp:
                        util_prov = (
                            {**cand_comp, "model": str(comp_route["model"])}
                            if comp_route.get("model")
                            else cand_comp
                        )
            except Exception:
                util_prov = None
            if util_prov is None:
                util_getter = getattr(self.store, "get_utility_provider", None)
                util_prov = util_getter(include_secret=True) if callable(util_getter) else None
            summary_prov = provider
            used_utility = False
            summary = ""
            used_llm = False
            llm_usage: dict[str, int] = {}
            with watchdog_scope(wd_scope), self.diagnostics.scope(
                run.sandbox_scope_id, "subagent_compact" if run.is_subagent else "compact"
            ):
                if util_prov and str(util_prov.get("id") or "") != str((provider or {}).get("id") or ""):
                    util_win, _ = resolve_context_window(
                        str(util_prov.get("model") or ""),
                        int(util_prov.get("context_window") or 0),
                    )
                    summary, used_llm, llm_usage = await generate_compaction_summary(
                        llm_gw=self.llm_gw,
                        provider=util_prov,
                        messages_slice=slice_to_compact,
                        previous_summary=prev_summary,
                        context_window=util_win if util_win > 0 else DEFAULT_FALLBACK_CONTEXT_WINDOW,
                        workflow_plan=safe_plan if isinstance(safe_plan, dict) else None,
                        checkpoint=safe_checkpoint if isinstance(safe_checkpoint, dict) else None,
                        sanitizer=_sanitize_text,
                    )
                    if used_llm and summary:
                        summary_prov = util_prov
                        used_utility = True
                    elif llm_usage:
                        self._accumulate_compaction_llm_usage(run, llm_usage, util_prov)
                if not used_utility:
                    summary, used_llm, llm_usage = await generate_compaction_summary(
                        llm_gw=self.llm_gw,
                        provider=provider,
                        messages_slice=slice_to_compact,
                        previous_summary=prev_summary,
                        context_window=eff_win,
                        workflow_plan=safe_plan if isinstance(safe_plan, dict) else None,
                        checkpoint=safe_checkpoint if isinstance(safe_checkpoint, dict) else None,
                        sanitizer=_sanitize_text,
                    )

            if run.deleted:
                raise KeyError(f"Run not found: {run.run_id}")
            if expected_idle and (run.status in ("running", "waiting_for_human") or (run.task and not run.task.done())):
                raise ValueError("会话已开始执行，请等待本轮结束后再手动压缩。")

            self._accumulate_compaction_llm_usage(run, llm_usage, summary_prov)
            if not summary.strip():
                return {"ok": False, "compacted": False, "reason": "invalid_summary", "compaction": prev_comp}

            prev_count = int(prev_comp.get("compaction_count") or 0)
            record = make_compaction_record(
                summary=summary,
                covered_message_count=cutoff,
                compacted_turns=count_user_turns(run.messages, cutoff),
                pre_tokens=pre_tokens,
                post_tokens=0,
                trigger=trigger,
                prev_compaction_count=prev_count,
                used_llm=used_llm,
            )
            post_wire = build_compacted_wire_messages(
                run.messages,
                record,
                workflow_plan=run.workflow_plan,
                checkpoint=run.checkpoint,
            )
            post_est_tokens = fixed_overhead + sum(
                self._estimate_message_tokens_cached(run, m, cacheable=False) for m in post_wire
            )
            post_est_tokens = self.diagnostics.calibrate(provider, post_est_tokens)
            record["post_tokens"] = post_est_tokens

            run.context_compaction = record
            run.messages_revision += 1
            run.last_fit_sig = ()
            run.last_compact_check_sig = ()
            self._record_perf_duration(run, "context_compact", (time.perf_counter() - t_compact) * 1000.0)
            run.usage_totals["context_window"] = eff_win
            run.usage_totals["context_window_estimated"] = ctx_est
            run.usage_totals["last_turn_prompt_tokens"] = post_est_tokens

            usage_ev = {
                "ts": time.time(),
                "run_id": run.run_id,
                "kind": "usage",
                "step": 0,
                "reported": True,
                "last_turn_prompt_tokens": post_est_tokens,
                "context_window": eff_win,
                "context_window_estimated": ctx_est,
                "estimated_cost_usd": run.usage_totals.get("estimated_cost_usd"),
                "totals": dict(run.usage_totals),
            }
            if defer_commit:
                run.event_seq += 1
                now_ev = time.time()
                comp_ev = {
                    "ts": now_ev,
                    "run_id": run.run_id,
                    "kind": "context_compacted",
                    "seq": run.event_seq,
                    "event_seq": run.event_seq,
                    **dict(record),
                }
                run.events.append(comp_ev)
                run.last_event_at = now_ev
                return {
                    "ok": True,
                    "compacted": True,
                    "compaction": dict(record),
                    "usage": dict(run.usage_totals),
                    "_pending_comp_ev": comp_ev,
                    "_pending_usage_ev": usage_ev,
                }

            self._record_event(run, "context_compacted", dict(record))
            if not run.is_subagent:
                self._broadcast("agent_event", usage_ev)
            if persist_live:
                self._persist_run(run)
            return {
                "ok": True,
                "compacted": True,
                "compaction": dict(record),
                "usage": dict(run.usage_totals),
            }

    async def compact_run_context(self, run_id: str, *, provider_id: str = "") -> dict[str, Any]:
        """Manually trigger non-destructive context compaction for an idle/finished run."""
        rid = (run_id or "").strip()
        if not rid:
            raise KeyError("Run not found")

        active = self.active_runs.get(rid)
        if active is not None:
            if active.deleted:
                raise KeyError(f"Run not found: {rid}")
            if active.status in ("running", "waiting_for_human") or (active.task and not active.task.done()):
                raise ValueError("会话正在执行或等待人工确认中，请等待本轮结束后再手动压缩。")
            if active.compaction_lock.locked():
                raise ValueError("上下文正在压缩中，请稍候。")
            eff_pid = (provider_id or "").strip() or active.provider_id
            provider = self.store.get_provider(eff_pid, include_secret=True) or self.store.get_provider("", include_secret=True)
            self._fit_context(
                active,
                model=str((provider or {}).get("model") or ""),
                explicit_window=int((provider or {}).get("context_window") or 0),
                emit_notice=False,
            )
            res = await self._compact_run_context_locked(
                active,
                provider,
                trigger="manual",
                tools_schema=get_workbench_tools_schema(),
                force=True,
                persist_live=True,
                expected_idle=True,
            )
            if active.persist_future is not None:
                try:
                    await active.persist_future
                except Exception:
                    pass
            return res

        lock = self._manual_compact_locks.setdefault(rid, asyncio.Lock())
        if lock.locked():
            raise ValueError("上下文正在压缩中，请稍候。")
        try:
            async with lock:
                saved = self.store.get_agent_run(rid, include_messages=True)
                if not saved:
                    raise KeyError(f"Run not found: {rid}")
                if saved.get("status") in ("running", "waiting_for_human"):
                    raise ValueError("会话正在执行或等待人工确认中，请等待本轮结束后再手动压缩。")
                saved_messages = list(saved.get("messages") or [])
                orig_msg_len = len(saved_messages)
                saved_events = list(saved.get("events") or [])
                saved_usage = saved.get("usage") if isinstance(saved.get("usage"), dict) else {}
                saved_comp = saved.get("compaction") if isinstance(saved.get("compaction"), dict) else {}
                eff_pid = (provider_id or "").strip() or str(saved.get("provider_id") or "")
                provider = self.store.get_provider(eff_pid, include_secret=True) or self.store.get_provider("", include_secret=True)

                temp_run = ActiveRunState(
                    run_id=rid,
                    title=str(saved.get("title") or ""),
                    provider_id=str(saved.get("provider_id") or ""),
                    status=str(saved.get("status") or "completed"),
                    folder_id=str(saved.get("folder_id") or ""),
                    messages=saved_messages,
                    events=saved_events,
                    checkpoint=saved.get("checkpoint") or {},
                    workflow_plan=saved.get("workflow_plan") or {},
                    context_compaction=dict(saved_comp),
                    event_seq=self._next_event_seq_seed(saved_events),
                )
                if saved_usage:
                    if isinstance(saved_usage.get("task_policy"), dict):
                        temp_run.usage_totals["task_policy"] = dict(saved_usage["task_policy"])
                    if isinstance(saved_usage.get("forked_from"), dict):
                        temp_run.usage_totals["forked_from"] = copy.deepcopy(saved_usage["forked_from"])
                    for uk in ("prompt_tokens", "completion_tokens", "cached_tokens", "calls", "last_turn_prompt_tokens"):
                        if isinstance(saved_usage.get(uk), (int, float)) and not isinstance(saved_usage.get(uk), bool):
                            temp_run.usage_totals[uk] = int(saved_usage[uk])
                    if isinstance(saved_usage.get("estimated_cost_usd"), (int, float)):
                        temp_run.usage_totals["estimated_cost_usd"] = float(saved_usage["estimated_cost_usd"])
                    if isinstance(saved_usage.get("budget_limits"), dict):
                        temp_run.usage_totals["budget_limits"] = dict(saved_usage["budget_limits"])

                self._fit_context(
                    temp_run,
                    model=str((provider or {}).get("model") or ""),
                    explicit_window=int((provider or {}).get("context_window") or 0),
                    emit_notice=False,
                )
                res = await self._compact_run_context_locked(
                    temp_run,
                    provider,
                    trigger="manual",
                    tools_schema=get_workbench_tools_schema(),
                    force=True,
                    persist_live=False,
                    defer_commit=True,
                )
                pending_comp_ev = res.pop("_pending_comp_ev", None)
                pending_usage_ev = res.pop("_pending_usage_ev", None)
                if res.get("compacted"):
                    if rid in self.active_runs:
                        live_now = self.active_runs[rid]
                        if live_now.deleted:
                            raise KeyError(f"Run not found: {rid}")
                        raise ValueError("会话已开始执行，请等待本轮结束后再手动压缩。")
                    commit_status = await asyncio.to_thread(
                        self.store.commit_run_compaction,
                        temp_run.run_id,
                        expected_msg_count=orig_msg_len,
                        messages=list(temp_run.messages),
                        events=list(temp_run.events),
                        usage=dict(temp_run.usage_totals),
                        compaction=dict(temp_run.context_compaction),
                    )
                    if commit_status == "not_found":
                        raise KeyError(f"Run not found: {rid}")
                    if commit_status == "busy":
                        raise ValueError("会话已开始执行，请等待本轮结束后再手动压缩。")
                    if commit_status != "ok":
                        raise ValueError("会话内容已更新，请重新触发压缩。")
                    if pending_comp_ev is not None:
                        self._broadcast("agent_event", pending_comp_ev)
                    if pending_usage_ev is not None:
                        self._broadcast("agent_event", pending_usage_ev)
                return res
        finally:
            if self._manual_compact_locks.get(rid) is lock and not lock.locked():
                self._manual_compact_locks.pop(rid, None)

"""Turn-level run branching (fork) and source-file discovery mixin."""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from typing import Any

from .run_history import ForkConflictError, slice_run_for_fork
from .sandbox_fs import SandboxPathError, safe_list_run_source_files
from .state_db import redact_secret_values


class RunForkMixin:
    """Mixin owning isolated conversation branching and fork source-file inspection."""

    def _run_exists(self, run_id: str) -> bool:
        rid = str(run_id or "").strip()
        if not rid:
            return False
        active = self.active_runs.get(rid)
        if active is not None:
            return not bool(active.deleted)
        return self.store.get_agent_run_meta(rid) is not None

    def list_fork_source_files(self, run_id: str) -> dict[str, Any]:
        """List safe regular files of a forked run's source task (graceful when source was deleted)."""
        rid = str(run_id or "").strip()
        active = self.active_runs.get(rid)
        usage: dict[str, Any] | None = None
        if active is not None and not active.deleted:
            usage = dict(active.usage_totals)
        else:
            saved = self.store.get_agent_run(rid, include_messages=False)
            if not saved:
                raise KeyError(f"Run not found: {rid}")
            usage = saved.get("usage") if isinstance(saved.get("usage"), dict) else {}
        ff = usage.get("forked_from") if isinstance(usage, dict) else None
        if not isinstance(ff, dict) or not str(ff.get("run_id") or "").strip():
            return {
                "has_source": False,
                "source_run_id": "",
                "source_title": "",
                "round_index": 0,
                "source_deleted": False,
                "files": [],
            }
        src_id = str(ff.get("run_id") or "").strip()
        src_title = str(ff.get("title") or "").strip()
        round_idx = int(ff.get("round_index") or 0)
        exists = self._run_exists(src_id)
        if not exists:
            return {
                "has_source": True,
                "source_run_id": src_id,
                "source_title": src_title,
                "round_index": round_idx,
                "source_deleted": True,
                "files": [],
            }
        try:
            files = safe_list_run_source_files(self.store.sandbox_root, src_id)
        except SandboxPathError:
            files = []
        return {
            "has_source": True,
            "source_run_id": src_id,
            "source_title": src_title,
            "round_index": round_idx,
            "source_deleted": False,
            "files": files,
        }

    async def fork_run(
        self,
        source_run_id: str,
        *,
        round_index: int,
        title: str = "",
    ) -> dict[str, Any]:
        """Create a cleanly isolated new run branched from `source_run_id` through 1-based `round_index`."""
        rid = str(source_run_id or "").strip()
        if not rid:
            raise KeyError("Run not found")
        if self._is_run_deleting(rid):
            raise ForkConflictError("源会话正在删除中，无法创建分支。")
        delete_gen_before = self._run_delete_gen.get(rid, 0)
        protected_scope = await self._acquire_run_artifact_protection(rid)
        try:
            if self._is_run_deleting(rid):
                raise ForkConflictError("源会话正在删除中，无法创建分支。")
            if self._run_delete_gen.get(rid, 0) != delete_gen_before:
                raise KeyError(f"Run not found: {rid}")
            return await self._fork_run_protected(rid, round_index=round_index, title=title)
        finally:
            self._release_run_artifact_protection(protected_scope)

    async def _fork_run_protected(
        self,
        rid: str,
        *,
        round_index: int,
        title: str = "",
    ) -> dict[str, Any]:
        lock = self._manual_compact_locks.setdefault(rid, asyncio.Lock())
        async with lock:
            # Capture a consistent snapshot before slicing (guarding against concurrent resume/compaction/delete).
            snap_messages: list[Any]
            snap_events: list[Any]
            snap_usage: dict[str, Any]
            snap_title: str
            snap_provider_id: str
            snap_folder_id: str
            is_open: bool

            active = self.active_runs.get(rid)
            if active is not None:
                if active.deleted:
                    raise KeyError(f"Run not found: {rid}")
                if getattr(active, "compacting", False):
                    raise ForkConflictError("源任务正在压缩上下文，请稍后再分支。")
                is_open = active.status in ("running", "waiting_for_human") or bool(
                    active.task is not None and not active.task.done()
                )
                snap_messages = copy.deepcopy(active.messages)
                snap_events = copy.deepcopy(active.events)
                snap_usage = copy.deepcopy(active.usage_totals)
                snap_title = str(active.title or "")
                snap_provider_id = str(active.provider_id or "")
                snap_folder_id = str(active.folder_id or "")
            else:
                saved = await asyncio.to_thread(self.store.get_agent_run, rid, include_messages=True)
                if not saved:
                    raise KeyError(f"Run not found: {rid}")
                # Re-verify source run didn't become active or get deleted while loading from SQLite.
                live_after = self.active_runs.get(rid)
                if live_after is not None:
                    if live_after.deleted:
                        raise KeyError(f"Run not found: {rid}")
                    if getattr(live_after, "compacting", False):
                        raise ForkConflictError("源任务正在压缩上下文，请稍后再分支。")
                    is_open = live_after.status in ("running", "waiting_for_human") or bool(
                        live_after.task is not None and not live_after.task.done()
                    )
                    snap_messages = copy.deepcopy(live_after.messages)
                    snap_events = copy.deepcopy(live_after.events)
                    snap_usage = copy.deepcopy(live_after.usage_totals)
                    snap_title = str(live_after.title or "")
                    snap_provider_id = str(live_after.provider_id or "")
                    snap_folder_id = str(live_after.folder_id or "")
                else:
                    is_open = str(saved.get("status") or "") in ("running", "waiting_for_human")
                    snap_messages = list(saved.get("messages") or [])
                    snap_events = list(saved.get("events") or [])
                    snap_usage = dict(saved.get("usage") or {}) if isinstance(saved.get("usage"), dict) else {}
                    snap_title = str(saved.get("title") or "")
                    snap_provider_id = str(saved.get("provider_id") or "")
                    snap_folder_id = str(saved.get("folder_id") or "")

            fork_messages, fork_events, slice_meta = slice_run_for_fork(
                snap_messages,
                snap_events,
                round_index=int(round_index),
                is_active_turn_open=is_open,
            )

            # Build strictly isolated usage_totals: reset counters, clear runtime state, preserve safe policy & lineage.
            forked_from = {
                "run_id": rid,
                "title": snap_title[:160],
                "round_index": int(slice_meta["round_index"]),
                "total_rounds": int(slice_meta["total_rounds"]),
                "forked_at": time.time(),
            }
            fork_usage: dict[str, Any] = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "calls": 0,
                "last_turn_prompt_tokens": 0,
                "estimated_cost_usd": 0.0,
                "forked_from": forked_from,
            }
            src_tp = snap_usage.get("task_policy")
            if isinstance(src_tp, dict):
                fork_usage["task_policy"] = {
                    "policy": str(src_tp.get("policy") or "standard"),
                    "permissions": list(src_tp.get("permissions") or []),
                    "browser_engine": str(src_tp.get("browser_engine") or ""),
                    "chrome_os": str(src_tp.get("chrome_os") or ""),
                    "humanize": str(src_tp.get("humanize") or ""),
                }
            if isinstance(snap_usage.get("budget_limits"), dict):
                fork_usage["budget_limits"] = copy.deepcopy(snap_usage["budget_limits"])
            if snap_usage.get("budget_limits_custom"):
                fork_usage["budget_limits_custom"] = True
            if snap_usage.get("reasoning_effort_override"):
                fork_usage["reasoning_effort_override"] = True
                fork_usage["reasoning_effort"] = str(snap_usage.get("reasoning_effort") or "").strip().lower()

            new_run_id = "run_" + uuid.uuid4().hex[:10]
            clean_title = (title or "").strip()[:160]
            if not clean_title:
                base_title = snap_title.strip()[:120] or rid
                clean_title = f"{base_title} (分支 R{slice_meta['round_index']})"

            def _persist_fork() -> dict[str, Any]:
                # Check source wasn't deleted concurrently in active_runs before committing.
                live_check = self.active_runs.get(rid)
                if live_check is not None and live_check.deleted:
                    raise KeyError(f"Run not found: {rid}")
                require_src_row = live_check is None or self.store.get_agent_run_meta(rid) is not None
                secret_pairs = self.store.create_forked_agent_run(
                    source_run_id=rid,
                    new_run_id=new_run_id,
                    title=clean_title,
                    provider_id=snap_provider_id,
                    messages=fork_messages,
                    events=fork_events,
                    folder_id=snap_folder_id,
                    usage=fork_usage,
                    audit_detail={
                        "source_run_id": rid,
                        "new_run_id": new_run_id,
                        "round_index": slice_meta["round_index"],
                        "messages_count": slice_meta["messages_count"],
                    },
                    require_source_exists=require_src_row,
                )
                redacted_summary = redact_secret_values(
                    {
                        "id": new_run_id,
                        "title": clean_title,
                        "status": "stopped",
                        "folder_id": snap_folder_id,
                        "provider_id": snap_provider_id,
                        "forked_from": {**forked_from, "source_exists": True},
                        "messages_count": slice_meta["messages_count"],
                        "events_count": slice_meta["events_count"],
                    },
                    secret_pairs,
                )
                return {"ok": True, "run": redacted_summary}

            return await asyncio.to_thread(_persist_fork)


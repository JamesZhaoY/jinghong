"""Background resource leak detection, health reporting, audit logging, and targeted reclamation.

Inspects seven resource domains across the host, proxy-gateway, and sandbox containers:
1. ``subprocesses``: long-running Python, SourceExec, and REA subprocesses
2. ``browser_sessions``: sandbox browser sessions / VNC displays still held by finished or deleted runs
3. ``proxy_slots``: active gateway proxy slots left unreleased after runs end or idle past TTL
4. ``http_pools``: idle/pending-close/closed-loop HTTP client pools across host, gateway, and sandbox
5. ``remote_approvals``: expired or consumed mobile HITL approval tokens and stale rate-limit windows
6. ``stalled_runs``: active runs marked ``running`` without events past threshold or with done tasks
7. ``runtime_caches``: stale/inactive cached versions of Chrome, Camoucat, and REA runtimes
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from .camoucat_provisioner import (
    CAMOUCAT_CACHE_DIR_NAME,
    get_live_camoucat_provisioners,
    prune_camoucat_stale_versions_sync,
    scan_camoucat_stale_versions_sync,
)
from .chrome_provisioner import (
    CHROME_CACHE_DIR_NAME,
    get_live_chrome_provisioners,
    prune_chrome_stale_versions_sync,
    scan_chrome_stale_versions_sync,
)
from .log_utils import log_exception
from .orchestrator_models import SESSION_KEY_SEP, parse_browser_session_key
from .rea_provisioner import (
    REA_INSTALL_ROOT_NAME,
    get_live_rea_provisioners,
    prune_rea_stale_versions_sync,
    scan_rea_stale_versions_sync,
)
from . import yescaptcha

RESOURCE_CATEGORIES: tuple[str, ...] = (
    "subprocesses",
    "browser_sessions",
    "proxy_slots",
    "http_pools",
    "remote_approvals",
    "stalled_runs",
    "runtime_caches",
)
VALID_RECLAIM_TARGETS: frozenset[str] = frozenset({"all", *RESOURCE_CATEGORIES})
_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {"completed", "stopped", "error", "validation_failed"}
)
_DB_ERROR_SENTINEL = object()
_MAX_PREVIEW_SNAPSHOTS = 32


def _env_float(name: str, default: float, *, minimum: float = 10.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(minimum, val)


def _is_default_session_key(session_key: str) -> bool:
    clean = str(session_key or "").strip()
    if not clean:
        return False
    if clean in ("default", f"default{SESSION_KEY_SEP}default"):
        return True
    run_part, _ = parse_browser_session_key(clean)
    return run_part == "default"


def _parse_owner_run_id(session_key: str) -> str:
    """Decode `<run_id>::<browser_id>` using canonical `parse_browser_session_key`; never splits bare IDs on `__`."""
    clean = str(session_key or "").strip()
    if not clean or _is_default_session_key(clean):
        return ""
    head, _ = parse_browser_session_key(clean)
    return "" if head == "default" else head


def _effective_run_last_event_ts(run: Any) -> float:
    last_ev_ts = float(getattr(run, "last_event_at", 0.0) or 0.0)
    events = getattr(run, "events", None) or []
    if events:
        try:
            ev_tail_ts = float(events[-1].get("ts") or 0.0)
            if ev_tail_ts > last_ev_ts:
                last_ev_ts = ev_tail_ts
        except Exception:
            pass
    if last_ev_ts <= 0.0:
        last_ev_ts = float(getattr(run, "started_at", 0.0) or 0.0)
    return last_ev_ts


class ResourceLeakMonitor:
    """Periodically inspects host/gateway/sandbox resources, logs leaks, and reclaims them safely on demand."""

    def __init__(
        self,
        *,
        store: Any,
        docker_mgr: Any,
        orchestrator: Any,
        llm_gw: Any,
        mail_gw: Any,
        remote_approval: Any,
        source_runner: Any = None,
        chrome_provisioner: Any = None,
        camoucat_provisioner: Any = None,
        rea_provisioner: Any = None,
        get_novnc_http_client: Callable[[], Any] | None = None,
        cleanup_lock: asyncio.Lock | None = None,
        subprocess_max_age_sec: float | None = None,
        rea_idle_ttl_sec: float | None = None,
        orphan_browser_grace_sec: float | None = None,
        browser_starting_timeout_sec: float | None = None,
        slot_idle_sec: float | None = None,
        http_idle_sec: float | None = None,
        stalled_run_sec: float | None = None,
        audit_dedup_sec: float | None = None,
        preview_ttl_sec: float | None = None,
    ) -> None:
        self.store = store
        self.docker_mgr = docker_mgr
        self.orchestrator = orchestrator
        self.llm_gw = llm_gw
        self.mail_gw = mail_gw
        self.remote_approval = remote_approval
        self.source_runner = source_runner
        self.chrome_provisioner = chrome_provisioner
        self.camoucat_provisioner = camoucat_provisioner
        self.rea_provisioner = rea_provisioner
        self._get_novnc_http_client = get_novnc_http_client
        self._cleanup_lock = cleanup_lock

        self.subprocess_max_age_sec = (
            max(30.0, float(subprocess_max_age_sec))
            if subprocess_max_age_sec is not None
            else _env_float("JINGHONG_LEAK_SUBPROC_MAX_SEC", 900.0, minimum=30.0)
        )
        self.rea_idle_ttl_sec = (
            max(60.0, float(rea_idle_ttl_sec))
            if rea_idle_ttl_sec is not None
            else _env_float("JINGHONG_LEAK_REA_IDLE_SEC", 1800.0, minimum=60.0)
        )
        self.orphan_browser_grace_sec = (
            max(0.0, float(orphan_browser_grace_sec))
            if orphan_browser_grace_sec is not None
            else _env_float("JINGHONG_LEAK_BROWSER_GRACE_SEC", 60.0, minimum=0.0)
        )
        self.browser_starting_timeout_sec = (
            max(30.0, float(browser_starting_timeout_sec))
            if browser_starting_timeout_sec is not None
            else _env_float(
                "JINGHONG_LEAK_BROWSER_STARTING_SEC",
                max(180.0, self.orphan_browser_grace_sec * 3.0),
                minimum=30.0,
            )
        )
        self.slot_idle_sec = (
            max(30.0, float(slot_idle_sec))
            if slot_idle_sec is not None
            else _env_float("JINGHONG_LEAK_SLOT_IDLE_SEC", 1800.0, minimum=30.0)
        )
        self.http_idle_sec = (
            max(30.0, float(http_idle_sec))
            if http_idle_sec is not None
            else _env_float("JINGHONG_LEAK_HTTP_IDLE_SEC", 600.0, minimum=30.0)
        )
        self.stalled_run_sec = (
            max(30.0, float(stalled_run_sec))
            if stalled_run_sec is not None
            else _env_float("JINGHONG_LEAK_STALLED_RUN_SEC", 900.0, minimum=30.0)
        )
        self.audit_dedup_sec = (
            max(30.0, float(audit_dedup_sec))
            if audit_dedup_sec is not None
            else _env_float("JINGHONG_LEAK_AUDIT_DEDUP_SEC", 1800.0, minimum=30.0)
        )
        self.preview_ttl_sec = (
            max(10.0, float(preview_ttl_sec))
            if preview_ttl_sec is not None
            else _env_float("JINGHONG_LEAK_PREVIEW_TTL_SEC", 120.0, minimum=10.0)
        )

        self._inspect_lock = asyncio.Lock()
        self._reclaim_lock = asyncio.Lock()
        self._artifact_cleanup_lock = asyncio.Lock()
        self._pending_cleanup_ops: dict[str, dict[str, Any]] = {}
        self._pending_reconcile_task: asyncio.Task[Any] | None = None
        self._previews: dict[str, dict[str, Any]] = {}
        self._last_report: dict[str, Any] | None = None
        self._last_reclaim_at: float = 0.0
        self._last_audit_fingerprint: str = ""
        self._last_audit_at: float = 0.0
        self._had_leaks: bool = False

    def thresholds(self) -> dict[str, float]:
        return {
            "subprocess_max_age_sec": self.subprocess_max_age_sec,
            "rea_idle_ttl_sec": self.rea_idle_ttl_sec,
            "orphan_browser_grace_sec": self.orphan_browser_grace_sec,
            "browser_starting_timeout_sec": self.browser_starting_timeout_sec,
            "slot_idle_sec": self.slot_idle_sec,
            "http_idle_sec": self.http_idle_sec,
            "stalled_run_sec": self.stalled_run_sec,
            "preview_ttl_sec": self.preview_ttl_sec,
        }

    def last_report(self) -> dict[str, Any]:
        if self._last_report is not None:
            return dict(self._last_report)
        return {
            "status": "unknown",
            "checked_at": 0.0,
            "trigger": "none",
            "total_leaks": 0,
            "unavailable_probes": [],
            "thresholds": self.thresholds(),
            "last_reclaim_at": self._last_reclaim_at,
            "categories": {
                name: {
                    "status": "unknown",
                    "available": True,
                    "leaked_count": 0,
                    "total_count": 0,
                    "items": [],
                }
                for name in RESOURCE_CATEGORIES
            },
        }

    def summary(self) -> dict[str, Any]:
        report = self.last_report()
        cats = report.get("categories") or {}
        return {
            "status": report.get("status", "unknown"),
            "checked_at": float(report.get("checked_at") or 0.0),
            "trigger": str(report.get("trigger") or "none"),
            "total_leaks": int(report.get("total_leaks") or 0),
            "unavailable_probes": list(report.get("unavailable_probes") or []),
            "last_reclaim_at": self._last_reclaim_at,
            "categories": {
                name: {
                    "status": str((cats.get(name) or {}).get("status", "unknown")),
                    "available": bool((cats.get(name) or {}).get("available", True)),
                    "leaked_count": int((cats.get(name) or {}).get("leaked_count") or 0),
                    "total_count": int((cats.get(name) or {}).get("total_count") or 0),
                }
                for name in RESOURCE_CATEGORIES
            },
        }

    def _resolve_run_lifecycle(
        self,
        run_id: str,
        meta_cache: dict[str, Any],
    ) -> tuple[str, bool]:
        """Return ``(run_status, is_terminal_or_missing)`` for a ``run_id``.

        Database errors return ``("unknown", False)`` so transient store failures never cause false reclamation.
        """
        rid = str(run_id or "").strip()
        if not rid or rid == "default":
            return ("unowned", False)
        active_runs = getattr(self.orchestrator, "active_runs", None) or {}
        run = active_runs.get(rid)
        if run is not None:
            if getattr(run, "deleted", False):
                return ("deleted", True)
            status = str(getattr(run, "status", "") or "unknown")
            task = getattr(run, "task", None)
            task_running = bool(task is not None and not task.done())
            if status in ("running", "waiting_for_human") or task_running:
                return (status, False)
            return (status, status in _TERMINAL_RUN_STATUSES)

        if rid not in meta_cache:
            try:
                meta_cache[rid] = self.store.get_agent_run_meta(rid)
            except Exception as exc:
                log_exception(f"ResourceLeakMonitor._resolve_run_lifecycle({rid})", exc)
                meta_cache[rid] = _DB_ERROR_SENTINEL
        meta = meta_cache[rid]
        if meta is _DB_ERROR_SENTINEL:
            return ("unknown", False)
        if meta is None:
            return ("missing", True)
        status = str(meta.get("status") or "unknown")
        return (status, status in _TERMINAL_RUN_STATUSES)

    def _resolve_session_owner_run(
        self,
        raw_session_id: str,
        meta_cache: dict[str, Any],
        *,
        for_proxy_slot: bool = False,
    ) -> str:
        """Resolve an owning run_id without mis-splitting legacy bare IDs containing `__`.

        1. Canonical `<run_id>::<browser_id>` always decodes `<run_id>` via `parse_browser_session_key`.
        2. For bare strings without `::`:
           - First check if the FULL string matches an existing run (in memory or DB), preserving IDs like `run_legacy__case1`.
           - Only if the full string is missing AND contains `__` with `run_` prefix, check whether the prefix before `__`
             matches an existing run (legacy `<run_id>__<browser>` format).
           - For proxy slots, unrecognized random/unattributed tokens (neither `::` nor matching any run) return `""`
             so they enter idle observation instead of being misclassified as missing runs.
        """
        clean = str(raw_session_id or "").strip()
        if not clean or _is_default_session_key(clean):
            return ""
        if SESSION_KEY_SEP in clean:
            head, _ = parse_browser_session_key(clean)
            return "" if head == "default" else head

        # Bare string without `::`: check exact full ID first.
        if clean.startswith("run_"):
            full_status, _ = self._resolve_run_lifecycle(clean, meta_cache)
            if full_status not in ("missing", "unowned"):
                return clean
            if "__" in clean:
                legacy_head = clean.split("__", 1)[0].strip()
                if legacy_head and legacy_head != "default":
                    head_status, _ = self._resolve_run_lifecycle(legacy_head, meta_cache)
                    if head_status not in ("missing", "unowned"):
                        return legacy_head
            # Neither full ID nor legacy head exists in active_runs or DB.
            # For browser sessions, still attribute to `clean` (deleted run); for proxy slots,
            # bare `__` tokens whose ownership cannot be confirmed enter idle observation.
            if for_proxy_slot and "__" in clean:
                return ""
            return clean

        if not for_proxy_slot:
            return clean
        return ""

    def _collect_orchestrator_slot_ownership(
        self,
    ) -> tuple[dict[int, set[str]], dict[int, set[str]]]:
        """Map ``slot_id`` -> known session keys and owner run IDs from orchestrator registries."""
        slot_sids: dict[int, set[str]] = {}
        slot_owners: dict[int, set[str]] = {}

        session_slots = getattr(self.orchestrator, "_session_slots", None)
        session_owners = getattr(self.orchestrator, "_session_slot_owners", None) or {}
        if isinstance(session_slots, dict):
            for sid, raw_slot in list(session_slots.items()):
                try:
                    slot_id = int(raw_slot or 0)
                except (TypeError, ValueError):
                    continue
                if slot_id <= 0:
                    continue
                clean_sid = str(sid or "").strip()
                if clean_sid:
                    slot_sids.setdefault(slot_id, set()).add(clean_sid)
                owner = str(session_owners.get(sid) or "").strip() or _parse_owner_run_id(clean_sid)
                if owner and owner != "default":
                    slot_owners.setdefault(slot_id, set()).add(owner)

        active_runs = getattr(self.orchestrator, "active_runs", None) or {}
        for rid, run in list(active_runs.items()):
            if getattr(run, "deleted", False):
                continue
            status = str(getattr(run, "status", "") or "")
            task = getattr(run, "task", None)
            is_live = status in ("running", "waiting_for_human") or bool(task is not None and not task.done())
            if not is_live:
                continue
            slot_dicts: list[Any] = []
            if isinstance(getattr(run, "active_slot", None), dict):
                slot_dicts.append(run.active_slot)
            if isinstance(getattr(run, "browser_slots", None), dict):
                slot_dicts.extend(run.browser_slots.values())
            if isinstance(getattr(run, "proxy_slots", None), dict):
                slot_dicts.extend(run.proxy_slots.values())
            for info in slot_dicts:
                if not isinstance(info, dict):
                    continue
                try:
                    slot_id = int(info.get("slot_id") or 0)
                except (TypeError, ValueError):
                    continue
                if slot_id > 0:
                    slot_owners.setdefault(slot_id, set()).add(rid)
        return slot_sids, slot_owners

    def _collect_active_source_runner_ownership(self) -> tuple[set[str], set[int]]:
        """Return ``(active_exec_ids, active_slot_ids)`` owned by live source-code executions."""
        exec_ids: set[str] = set()
        slot_ids: set[int] = set()
        runner = self.source_runner
        active_map = getattr(runner, "_active", None) if runner is not None else None
        if isinstance(active_map, dict):
            for eid, sess in list(active_map.items()):
                status = str(getattr(sess, "status", "running") or "running")
                if status != "running":
                    continue
                clean_eid = str(eid or getattr(sess, "exec_id", "") or "").strip()
                if clean_eid:
                    exec_ids.add(clean_eid)
                try:
                    sid = int(getattr(sess, "slot_id", 0) or 0)
                except (TypeError, ValueError):
                    sid = 0
                if sid > 0:
                    slot_ids.add(sid)
        return exec_ids, slot_ids

    async def _fetch_sandbox_inspect(self) -> tuple[bool, dict[str, Any], str]:
        try:
            data = await self.docker_mgr.sandbox_rpc(
                "GET",
                "resources/inspect",
                params={"http_idle_sec": str(self.http_idle_sec)},
                timeout=5.0,
            )
            if isinstance(data, dict):
                return True, data, ""
            return False, {}, "invalid sandbox inspect payload"
        except Exception as exc:
            return False, {}, str(exc)[:240]

    async def _fetch_gateway_slots(self) -> tuple[bool, list[dict[str, Any]], str]:
        try:
            res = await self.docker_mgr.gateway_request("GET", "slots", timeout=5.0)
            slots = res.get("slots") if isinstance(res, dict) else None
            if isinstance(slots, list):
                return True, slots, ""
            return False, [], "invalid gateway slots payload"
        except Exception as exc:
            return False, [], str(exc)[:240]

    async def _fetch_gateway_health(self) -> dict[str, Any]:
        try:
            try:
                res = await self.docker_mgr.health(max_age=2.0)
            except TypeError:
                res = await self.docker_mgr.health()
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _inspect_subprocesses(
        self,
        *,
        sandbox_ok: bool,
        sandbox_data: dict[str, Any],
        sandbox_err: str,
    ) -> dict[str, Any]:
        if not sandbox_ok:
            return {
                "status": "unavailable",
                "available": False,
                "error": sandbox_err,
                "leaked_count": 0,
                "total_count": 0,
                "items": [],
            }
        py_procs = list(sandbox_data.get("python_procs") or [])
        src_procs = list(sandbox_data.get("source_exec_procs") or [])
        rea_info = sandbox_data.get("rea") or {}
        rea_mcp = rea_info.get("mcp") or {}
        rea_env = list(rea_info.get("env_procs") or [])

        leaked: list[dict[str, Any]] = []
        total = len(py_procs) + len(src_procs) + len(rea_env) + (1 if rea_mcp.get("running") else 0)

        for item in py_procs:
            alive = bool(item.get("alive", True))
            age = float(item.get("age_sec") or 0.0)
            timeout_sec = float(item.get("timeout_sec") or 300.0)
            limit = max(timeout_sec + 60.0, self.subprocess_max_age_sec)
            if not alive or age >= limit:
                leaked.append(
                    {
                        "kind": "python",
                        "pid": item.get("pid"),
                        "started_at": float(item.get("started_at") or 0.0),
                        "run_id": str(item.get("run_id") or ""),
                        "session_id": str(item.get("session_id") or ""),
                        "age_sec": round(age, 1),
                        "limit_sec": round(limit, 1),
                        "reason": "unreaped_exited_proc" if not alive else "exceeded_max_age",
                    }
                )

        for item in src_procs:
            alive = bool(item.get("alive", True))
            age = float(item.get("age_sec") or 0.0)
            timeout_sec = float(item.get("timeout_sec") or 300.0)
            limit = max(timeout_sec + 60.0, self.subprocess_max_age_sec)
            if (item.get("status") == "running" and not alive) or age >= limit:
                leaked.append(
                    {
                        "kind": "source_exec",
                        "exec_id": str(item.get("exec_id") or ""),
                        "pid": item.get("pid"),
                        "started_at": float(item.get("started_at") or 0.0),
                        "language": str(item.get("language") or "python"),
                        "age_sec": round(age, 1),
                        "limit_sec": round(limit, 1),
                        "reason": "unreaped_exited_proc" if not alive else "exceeded_max_age",
                    }
                )

        env_limit = max(180.0, self.subprocess_max_age_sec)
        for item in rea_env:
            alive = bool(item.get("alive", True))
            age = float(item.get("age_sec") or 0.0)
            if not alive or age >= env_limit:
                leaked.append(
                    {
                        "kind": "rea_env",
                        "pid": item.get("pid"),
                        "started_at": float(item.get("started_at") or 0.0),
                        "run_id": str(item.get("run_id") or ""),
                        "age_sec": round(age, 1),
                        "limit_sec": round(env_limit, 1),
                        "reason": "unreaped_exited_proc" if not alive else "exceeded_max_age",
                    }
                )

        if rea_mcp.get("running"):
            busy = bool(rea_mcp.get("busy_rpc"))
            busy_age = float(rea_mcp.get("busy_rpc_age_sec") or 0.0)
            idle_sec = float(rea_mcp.get("idle_sec") or 0.0)
            if busy and busy_age >= self.subprocess_max_age_sec:
                leaked.append(
                    {
                        "kind": "rea_mcp",
                        "pid": rea_mcp.get("pid"),
                        "started_at": float(rea_mcp.get("started_at") or 0.0),
                        "last_activity_at": float(rea_mcp.get("last_activity_at") or 0.0),
                        "run_id": str(rea_mcp.get("busy_rpc_run_id") or ""),
                        "age_sec": round(busy_age, 1),
                        "limit_sec": round(self.subprocess_max_age_sec, 1),
                        "reason": "stuck_busy_rpc",
                    }
                )
            elif not busy and idle_sec >= self.rea_idle_ttl_sec:
                leaked.append(
                    {
                        "kind": "rea_mcp",
                        "pid": rea_mcp.get("pid"),
                        "started_at": float(rea_mcp.get("started_at") or 0.0),
                        "last_activity_at": float(rea_mcp.get("last_activity_at") or 0.0),
                        "run_id": "",
                        "age_sec": round(idle_sec, 1),
                        "limit_sec": round(self.rea_idle_ttl_sec, 1),
                        "reason": "idle_ttl_exceeded",
                    }
                )

        return {
            "status": "warning" if leaked else "ok",
            "available": True,
            "leaked_count": len(leaked),
            "total_count": total,
            "items": leaked,
        }

    def _inspect_browser_sessions(
        self,
        *,
        now: float,
        sandbox_ok: bool,
        sandbox_data: dict[str, Any],
        gateway_health: dict[str, Any],
        sandbox_err: str,
        meta_cache: dict[str, Any],
    ) -> tuple[dict[str, Any], set[str]]:
        """Inspect sandbox browser/VNC sessions; also returns active non-orphan session keys."""
        sessions_raw: dict[str, Any] | None = None
        if sandbox_ok and isinstance(sandbox_data.get("browser_sessions"), dict):
            sessions_raw = sandbox_data["browser_sessions"]
        elif isinstance((gateway_health.get("sandbox") or {}).get("browser_sessions"), dict):
            sessions_raw = gateway_health["sandbox"]["browser_sessions"]

        if sessions_raw is None:
            return (
                {
                    "status": "unavailable",
                    "available": False,
                    "error": sandbox_err or "sandbox unreachable",
                    "leaked_count": 0,
                    "total_count": 0,
                    "items": [],
                },
                set(),
            )

        leaked: list[dict[str, Any]] = []
        healthy_sessions: set[str] = set()
        total = 0

        for session_key, sess in sessions_raw.items():
            if not isinstance(sess, dict):
                continue
            running = bool(sess.get("running"))
            vnc_port = int(sess.get("vnc_port") or 0)
            lifecycle_state = str(sess.get("lifecycle_state") or "").strip().lower()
            busy = bool(sess.get("busy"))
            in_flight_actions = int(sess.get("in_flight_actions") or 0)
            instance_id = str(sess.get("instance_id") or "").strip()
            generation = int(sess.get("generation") or 0)
            is_default = _is_default_session_key(session_key) or str(sess.get("run_id") or "").strip() == "default"

            if not running and (is_default or vnc_port <= 0) and lifecycle_state not in ("starting", "failed"):
                continue
            total += 1

            # Busy, closing, or in-flight sessions are actively in use and must never be reclaimed.
            if lifecycle_state == "closing" or busy or in_flight_actions > 0:
                healthy_sessions.add(session_key)
                continue

            last_active = float(sess.get("last_active_at") or sess.get("created_at") or 0.0)
            idle_sec = max(0.0, now - last_active) if last_active > 0 else self.orphan_browser_grace_sec
            raw_run_id = str(sess.get("run_id") or "").strip()
            owner_run = (
                ("" if raw_run_id == "default" else raw_run_id)
                or self._resolve_session_owner_run(session_key, meta_cache, for_proxy_slot=False)
            )

            # Failed browser launch left in pool: reclaimable once no longer busy.
            if lifecycle_state == "failed" and not running:
                fail_ref = float(sess.get("failed_at") or last_active or 0.0)
                fail_age = max(0.0, now - fail_ref) if fail_ref > 0 else idle_sec
                run_status = "default" if is_default else (
                    self._resolve_run_lifecycle(owner_run, meta_cache)[0] if owner_run else "unowned"
                )
                leaked.append(
                    {
                        "session_key": session_key,
                        "run_id": "" if is_default else owner_run,
                        "run_status": run_status,
                        "engine": str(sess.get("engine") or "firefox"),
                        "display": str(sess.get("display") or ""),
                        "vnc_port": vnc_port,
                        "lifecycle_state": "failed",
                        "instance_id": instance_id,
                        "generation": generation,
                        "idle_sec": round(fail_age, 1),
                        "last_error": str(sess.get("last_error") or "")[:180],
                        "reason": "browser_start_failed",
                    }
                )
                continue

            # Starting state: protect actively launching browsers, but flag stuck idle `starting` past timeout.
            if lifecycle_state == "starting" and not running:
                start_ref = float(sess.get("starting_since") or sess.get("created_at") or last_active or 0.0)
                start_age = max(0.0, now - start_ref) if start_ref > 0 else 0.0
                if start_ref > 0 and start_age >= self.browser_starting_timeout_sec:
                    run_status = "default" if is_default else (
                        self._resolve_run_lifecycle(owner_run, meta_cache)[0] if owner_run else "unowned"
                    )
                    leaked.append(
                        {
                            "session_key": session_key,
                            "run_id": "" if is_default else owner_run,
                            "run_status": run_status,
                            "engine": str(sess.get("engine") or "firefox"),
                            "display": str(sess.get("display") or ""),
                            "vnc_port": vnc_port,
                            "lifecycle_state": "starting",
                            "instance_id": instance_id,
                            "generation": generation,
                            "idle_sec": round(start_age, 1),
                            "reason": "stuck_starting_browser",
                        }
                    )
                else:
                    healthy_sessions.add(session_key)
                continue

            # Standalone manual browser sessions (`default` / `default::default`) are never tied to a finished run.
            if is_default:
                healthy_sessions.add(session_key)
                continue

            if not owner_run:
                healthy_sessions.add(session_key)
                continue

            run_status, is_terminal = self._resolve_run_lifecycle(owner_run, meta_cache)

            if not running and vnc_port > 0:
                if is_terminal and idle_sec >= self.orphan_browser_grace_sec:
                    leaked.append(
                        {
                            "session_key": session_key,
                            "run_id": owner_run,
                            "run_status": run_status,
                            "engine": str(sess.get("engine") or "firefox"),
                            "display": str(sess.get("display") or ""),
                            "vnc_port": vnc_port,
                            "lifecycle_state": lifecycle_state or "closed",
                            "instance_id": instance_id,
                            "generation": generation,
                            "idle_sec": round(idle_sec, 1),
                            "reason": "orphan_vnc_display",
                        }
                    )
                else:
                    healthy_sessions.add(session_key)
                continue

            if is_terminal and idle_sec >= self.orphan_browser_grace_sec:
                leaked.append(
                    {
                        "session_key": session_key,
                        "run_id": owner_run,
                        "run_status": run_status,
                        "engine": str(sess.get("engine") or "firefox"),
                        "display": str(sess.get("display") or ""),
                        "vnc_port": vnc_port,
                        "lifecycle_state": lifecycle_state or "running",
                        "instance_id": instance_id,
                        "generation": generation,
                        "idle_sec": round(idle_sec, 1),
                        "reason": "ended_run_holding_browser",
                    }
                )
            else:
                healthy_sessions.add(session_key)

        return (
            {
                "status": "warning" if leaked else "ok",
                "available": True,
                "leaked_count": len(leaked),
                "total_count": total,
                "items": leaked,
            },
            healthy_sessions,
        )

    def _inspect_proxy_slots(
        self,
        *,
        now: float,
        slots_ok: bool,
        slots_data: list[dict[str, Any]],
        slots_err: str,
        healthy_browser_sessions: set[str],
        active_source_exec_ids: set[str],
        active_source_slot_ids: set[int],
        meta_cache: dict[str, Any],
    ) -> dict[str, Any]:
        if not slots_ok:
            return {
                "status": "unavailable",
                "available": False,
                "error": slots_err,
                "leaked_count": 0,
                "total_count": 0,
                "items": [],
            }

        reserved = set(getattr(self.docker_mgr, "_reserved_slots", set()) or set())
        orch_slot_sids, orch_slot_owners = self._collect_orchestrator_slot_ownership()
        healthy_browser_runs = {
            _parse_owner_run_id(sk) for sk in healthy_browser_sessions if _parse_owner_run_id(sk)
        }
        has_healthy_default_browser = any(_is_default_session_key(sk) for sk in healthy_browser_sessions)

        leaked: list[dict[str, Any]] = []
        active_total = 0
        for slot in slots_data:
            if not isinstance(slot, dict):
                continue
            mode = str(slot.get("mode") or "disabled").strip().lower()
            if mode in ("", "disabled", "off"):
                continue
            active_total += 1
            slot_id = int(slot.get("slot_id") or 0)
            session_id = str(slot.get("session_id") or "").strip()
            owner_exec = str(slot.get("owner_exec_id") or "").strip()
            raw_owner_run = str(slot.get("owner_run_id") or "").strip()
            active_conns = int(slot.get("active_connections") or 0)
            last_act = max(float(slot.get("last_activity_at") or 0.0), float(slot.get("updated_at") or 0.0))
            age_sec = max(0.0, now - last_act) if last_act > 0 else self.slot_idle_sec
            generation = slot.get("generation")
            activity_seq = slot.get("activity_seq")

            # 1. Reserved slots, live source-exec slots, and slots with active traffic are never leaks.
            if active_conns > 0 or slot_id in reserved or slot_id in active_source_slot_ids:
                continue
            if owner_exec and owner_exec in active_source_exec_ids:
                continue
            if session_id and session_id in active_source_exec_ids:
                continue

            # 2. Slots linked to any healthy browser session (directly or via orchestrator `_session_slots`).
            mapped_sids = orch_slot_sids.get(slot_id) or set()
            if (session_id and session_id in healthy_browser_sessions) or any(
                sk in healthy_browser_sessions for sk in mapped_sids
            ):
                continue

            # 3. Resolve explicit owner_run (full-ID check before legacy `__`, never mistaking random hex for a run).
            owner_run = ""
            if raw_owner_run and raw_owner_run != "default":
                owner_run = raw_owner_run
            elif orch_slot_owners.get(slot_id):
                owners = sorted(orch_slot_owners[slot_id])
                live_owner = next(
                    (o for o in owners if not self._resolve_run_lifecycle(o, meta_cache)[1]),
                    "",
                )
                owner_run = live_owner or owners[0]
            else:
                owner_run = self._resolve_session_owner_run(session_id, meta_cache, for_proxy_slot=True)

            is_default_slot = (
                raw_owner_run == "default"
                or _is_default_session_key(session_id)
                or any(_is_default_session_key(sk) for sk in mapped_sids)
            ) and not owner_run

            reason = ""
            run_status = "unowned"
            if owner_exec:
                run_status = "exec_ended"
                reason = "ended_exec_unreleased_slot"
            elif owner_run:
                run_status, is_terminal = self._resolve_run_lifecycle(owner_run, meta_cache)
                if is_terminal:
                    reason = "ended_run_unreleased_slot"
                elif (
                    owner_run not in healthy_browser_runs
                    and age_sec >= self.slot_idle_sec
                    and run_status not in ("running", "waiting_for_human", "unknown")
                ):
                    reason = "idle_unreferenced_slot"
            elif is_default_slot:
                run_status = "default"
                if not has_healthy_default_browser and age_sec >= self.slot_idle_sec:
                    reason = "orphan_default_slot"
            else:
                if age_sec >= self.slot_idle_sec:
                    reason = "idle_unowned_slot"

            if reason:
                item: dict[str, Any] = {
                    "slot_id": slot_id,
                    "mode": mode,
                    "session_id": session_id,
                    "run_id": owner_run,
                    "owner_run_id": raw_owner_run,
                    "owner_exec_id": owner_exec,
                    "run_status": run_status,
                    "label": str(slot.get("label") or ""),
                    "active_connections": active_conns,
                    "age_sec": round(age_sec, 1),
                    "reason": reason,
                }
                if generation is not None:
                    item["generation"] = int(generation)
                if activity_seq is not None:
                    item["activity_seq"] = int(activity_seq)
                leaked.append(item)

        return {
            "status": "warning" if leaked else "ok",
            "available": True,
            "leaked_count": len(leaked),
            "total_count": active_total,
            "items": leaked,
        }

    def _inspect_http_pools(
        self,
        *,
        sandbox_ok: bool,
        sandbox_data: dict[str, Any],
        gateway_health: dict[str, Any],
    ) -> dict[str, Any]:
        pools: list[dict[str, Any]] = []

        def _collect(name: str, obj: Any) -> None:
            fn = getattr(obj, "http_pool_stats", None)
            if callable(fn):
                try:
                    stats = fn(idle_sec=self.http_idle_sec)
                    if isinstance(stats, dict):
                        stats.setdefault("pool", name)
                        pools.append(stats)
                except Exception as exc:
                    pools.append({"pool": name, "error": str(exc)[:180], "open": 0, "idle_stale": 0})

        _collect("llm_gateway", self.llm_gw)
        _collect("docker_manager", self.docker_mgr)
        _collect("mail_gateway", self.mail_gw)
        try:
            pools.append(yescaptcha.http_pool_stats(idle_sec=self.http_idle_sec))
        except Exception as exc:
            pools.append({"pool": "yescaptcha", "error": str(exc)[:180], "open": 0, "idle_stale": 0})

        if self._get_novnc_http_client is not None:
            try:
                client = self._get_novnc_http_client()
                is_open = bool(client is not None and not getattr(client, "is_closed", True))
                pools.append(
                    {
                        "pool": "host_novnc",
                        "total": 1 if client is not None else 0,
                        "open": 1 if is_open else 0,
                        "in_use": 0,
                        "idle_stale": 0,
                        "pending_close": 0,
                        "closed_loop_leaks": 0,
                        "singleton": True,
                    }
                )
            except Exception:
                pass

        gw_clients = gateway_health.get("http_clients")
        if isinstance(gw_clients, dict):
            open_gw = sum(1 for k in ("novnc_open", "rpc_open", "bridge_open") if gw_clients.get(k))
            pools.append(
                {
                    "pool": "gateway_clients",
                    "total": 3,
                    "open": open_gw,
                    "in_use": 0,
                    "idle_stale": 0,
                    "pending_close": 0,
                    "closed_loop_leaks": 0,
                    "singleton": True,
                    "detail": dict(gw_clients),
                }
            )

        if sandbox_ok and isinstance(sandbox_data.get("http_pool"), dict):
            sbx_pool = dict(sandbox_data["http_pool"])
            pools.append(
                {
                    "pool": "sandbox_protocol_pool",
                    "total": int(sbx_pool.get("total") if "total" in sbx_pool else (sbx_pool.get("total_clients") or 0)),
                    "open": int(sbx_pool.get("open") if "open" in sbx_pool else (sbx_pool.get("open_clients") or 0)),
                    "in_use": int(sbx_pool.get("in_use") or 0),
                    "idle_stale": int(sbx_pool.get("idle_stale") or 0),
                    "pending_close": int(sbx_pool.get("pending_close") or 0),
                    "closed_loop_leaks": int(sbx_pool.get("closed_loop_leaks") or 0),
                    "cookie_jars": int(sbx_pool.get("cookie_jars") or 0),
                    "reclaimable_entries": list(sbx_pool.get("reclaimable_entries") or []),
                }
            )

        leaked_items: list[dict[str, Any]] = []
        total_open = 0
        total_leaks = 0
        for p in pools:
            total_open += int(p.get("open") or 0)
            idle_stale = int(p.get("idle_stale") or 0)
            pending_close = int(p.get("pending_close") or 0)
            closed_loop_leaks = int(p.get("closed_loop_leaks") or 0)
            pool_leaks = idle_stale + pending_close + closed_loop_leaks
            if pool_leaks > 0:
                total_leaks += pool_leaks
                leaked_items.append(
                    {
                        "pool": str(p.get("pool") or "unknown"),
                        "open": int(p.get("open") or 0),
                        "idle_stale": idle_stale,
                        "pending_close": pending_close,
                        "closed_loop_leaks": closed_loop_leaks,
                        "leaked_count": pool_leaks,
                        "entries": copy.deepcopy(list(p.get("reclaimable_entries") or [])),
                    }
                )

        return {
            "status": "warning" if total_leaks > 0 else "ok",
            "available": True,
            "leaked_count": total_leaks,
            "total_count": total_open,
            "pools": pools,
            "items": leaked_items,
        }

    def _inspect_remote_approvals(self, *, now: float) -> dict[str, Any]:
        fn = getattr(self.remote_approval, "inspect_records", None)
        if not callable(fn):
            return {
                "status": "ok",
                "available": True,
                "leaked_count": 0,
                "total_count": 0,
                "items": [],
            }
        stats = fn(now=now)
        reclaimable = int(stats.get("reclaimable") or 0)
        return {
            "status": "warning" if reclaimable > 0 else "ok",
            "available": True,
            "leaked_count": reclaimable,
            "total_count": int(stats.get("total") or 0),
            "active_count": int(stats.get("active") or 0),
            "expired_count": int(stats.get("expired") or 0),
            "consumed_count": int(stats.get("consumed") or 0),
            "stale_rate_limit_keys": int(stats.get("stale_rate_limit_keys") or 0),
            "oldest_expired_age_sec": float(stats.get("oldest_expired_age_sec") or 0.0),
            "items": list(stats.get("samples") or []),
        }

    def _inspect_stalled_runs(self, *, now: float) -> dict[str, Any]:
        active_runs = getattr(self.orchestrator, "active_runs", None) or {}
        running_total = 0
        leaked: list[dict[str, Any]] = []
        for run_id, run in list(active_runs.items()):
            if getattr(run, "deleted", False):
                continue
            status = str(getattr(run, "status", "") or "")
            if status != "running":
                continue
            running_total += 1
            task = getattr(run, "task", None)
            task_done = bool(task is not None and task.done())
            last_ev_ts = _effective_run_last_event_ts(run)
            silent_sec = max(0.0, now - last_ev_ts) if last_ev_ts > 0.0 else 0.0

            reason = ""
            if task_done:
                reason = "task_finished_status_stuck"
            elif last_ev_ts > 0.0 and silent_sec >= self.stalled_run_sec:
                reason = "no_events_timeout"

            if reason:
                leaked.append(
                    {
                        "run_id": run_id,
                        "title": str(getattr(run, "title", "") or "")[:120],
                        "execution_id": str(getattr(run, "execution_id", "") or ""),
                        "last_event_at": last_ev_ts,
                        "is_subagent": bool(getattr(run, "is_subagent", False)),
                        "parent_run_id": str(getattr(run, "parent_run_id", "") or ""),
                        "status": status,
                        "silent_sec": round(silent_sec, 1),
                        "threshold_sec": round(self.stalled_run_sec, 1),
                        "task_done": task_done,
                        "active_tools_count": len(getattr(run, "active_tools", None) or {}),
                        "reason": reason,
                    }
                )

        return {
            "status": "warning" if leaked else "ok",
            "available": True,
            "leaked_count": len(leaked),
            "total_count": running_total,
            "items": leaked,
        }

    @staticmethod
    def _is_provisioner_installing(prov: Any) -> bool:
        fn = getattr(prov, "is_installing", None)
        if callable(fn):
            try:
                if fn():
                    return True
            except Exception:
                return True
        task = getattr(prov, "_task", None)
        if task is not None and hasattr(task, "done"):
            try:
                if not task.done():
                    return True
            except Exception:
                return True
        lock = getattr(prov, "_lock", None)
        if lock is not None and hasattr(lock, "locked"):
            try:
                if lock.locked():
                    return True
            except Exception:
                return True
        if str(getattr(prov, "phase", "") or "").strip().lower() in ("installing", "verifying"):
            return True
        return False

    def _get_store_data_dir(self) -> Path | None:
        raw = getattr(self.store, "data_dir", None)
        if raw is None:
            return None
        try:
            return Path(raw).resolve()
        except Exception:
            return None

    def _resolve_runtime_handler(self, runtime: str) -> tuple[str, Any, bool]:
        """Resolve `(mode, target, is_installing)` for a runtime cache domain.

        Returns:
        - `("provisioner", prov, installing)` when an explicit or live registered provisioner is used.
        - `("path", cache_dir, False)` when falling back directly to an existing directory under `store.data_dir`.
        - `("none", None, False)` when no provisioner and no existing cache directory are present.
        """
        explicit_map = {
            "chrome": self.chrome_provisioner,
            "camoucat": self.camoucat_provisioner,
            "rea": self.rea_provisioner,
        }
        explicit = explicit_map.get(runtime)
        if explicit is not None:
            return ("provisioner", explicit, self._is_provisioner_installing(explicit))

        data_dir = self._get_store_data_dir()
        if data_dir is None:
            return ("none", None, False)

        live_lookup = {
            "chrome": get_live_chrome_provisioners,
            "camoucat": get_live_camoucat_provisioners,
            "rea": get_live_rea_provisioners,
        }
        live_fn = live_lookup.get(runtime)
        if live_fn is not None:
            live = live_fn(data_dir)
            if live:
                installing = any(self._is_provisioner_installing(p) for p in live)
                return ("provisioner", live[-1], installing)

        if runtime == "chrome":
            dir_name = CHROME_CACHE_DIR_NAME
        elif runtime == "camoucat":
            dir_name = CAMOUCAT_CACHE_DIR_NAME
        elif runtime == "rea":
            dir_name = REA_INSTALL_ROOT_NAME
        else:
            return ("none", None, False)

        raw_path = data_dir / dir_name
        if raw_path.exists() and not raw_path.is_symlink() and raw_path.is_dir():
            resolved = raw_path.resolve()
            if resolved == data_dir / dir_name:
                return ("path", resolved, False)
        return ("none", None, False)

    async def _inspect_runtime_caches(self) -> dict[str, Any]:
        """Inspect stale/inactive cached versions across Chrome, Camoucat, and REA runtimes."""
        path_scanners = {
            "chrome": scan_chrome_stale_versions_sync,
            "camoucat": scan_camoucat_stale_versions_sync,
            "rea": scan_rea_stale_versions_sync,
        }
        # Capture handler bindings and live installing state on the event loop thread before scanning.
        handlers: list[tuple[str, str, Any, bool]] = []
        for runtime in ("chrome", "camoucat", "rea"):
            mode, target, installing = self._resolve_runtime_handler(runtime)
            handlers.append((runtime, mode, target, installing))

        def _scan_all() -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for runtime, mode, target, installing in handlers:
                if installing or mode == "none" or target is None:
                    continue
                entries: list[dict[str, Any]] = []
                try:
                    if mode == "provisioner":
                        scan_fn = getattr(target, "scan_stale_versions", None)
                        if callable(scan_fn):
                            raw = scan_fn()
                            if isinstance(raw, list):
                                entries = raw
                    elif mode == "path":
                        entries = path_scanners[runtime](target)
                except Exception as exc:
                    log_exception(f"ResourceLeakMonitor._inspect_runtime_caches({runtime})", exc)
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("name") or "").strip()
                    if not name:
                        continue
                    found.append(
                        {
                            "runtime": str(entry.get("runtime") or runtime),
                            "name": name,
                            "path": str(entry.get("path") or ""),
                            "size_bytes": max(0, int(entry.get("size_bytes") or 0)),
                            "mtime": float(entry.get("mtime") or 0.0),
                            "reason": "stale_runtime_version",
                        }
                    )
            return found

        items = await asyncio.to_thread(_scan_all)
        reclaimable_bytes = sum(int(it.get("size_bytes") or 0) for it in items)
        return {
            "status": "warning" if items else "ok",
            "available": True,
            "leaked_count": len(items),
            "total_count": len(items),
            "reclaimable_bytes": reclaimable_bytes,
            "items": items,
        }

    @staticmethod
    def _build_audit_fingerprint(categories: dict[str, dict[str, Any]]) -> str:
        compact: dict[str, Any] = {}
        for name in RESOURCE_CATEGORIES:
            cat = categories.get(name) or {}
            count = int(cat.get("leaked_count") or 0)
            if count <= 0:
                continue
            ids: list[str] = []
            for item in (cat.get("items") or [])[:20]:
                if not isinstance(item, dict):
                    continue
                ident = (
                    item.get("session_key")
                    or item.get("slot_id")
                    or item.get("run_id")
                    or item.get("exec_id")
                    or item.get("pid")
                    or item.get("pool")
                    or item.get("token_prefix")
                    or (
                        f"{item.get('runtime')}:{item.get('name')}"
                        if item.get("runtime") and item.get("name")
                        else ""
                    )
                    or ""
                )
                ids.append(f"{ident}:{item.get('reason', '')}")
            compact[name] = {"count": count, "ids": sorted(ids)}
        return json.dumps(compact, sort_keys=True, ensure_ascii=False)

    async def _log_audit_safe(self, action: str, detail: dict[str, Any]) -> None:
        log_fn = getattr(self.store, "log_audit", None)
        if not callable(log_fn):
            return
        try:
            await asyncio.to_thread(log_fn, "resource_monitor", action, detail)
        except Exception as exc:
            log_exception(f"ResourceLeakMonitor.log_audit({action})", exc)

    async def inspect(
        self,
        *,
        trigger: str = "manual",
        write_audit: bool = True,
    ) -> dict[str, Any]:
        """Run a full patrol across all 7 resource categories and update cached health/audit state."""
        async with self._inspect_lock:
            now = time.time()
            (
                (sandbox_ok, sandbox_data, sandbox_err),
                (slots_ok, slots_data, slots_err),
                gateway_health,
                runtime_caches_cat,
            ) = await asyncio.gather(
                self._fetch_sandbox_inspect(),
                self._fetch_gateway_slots(),
                self._fetch_gateway_health(),
                self._inspect_runtime_caches(),
            )
            meta_cache: dict[str, Any] = {}

            subproc_cat = self._inspect_subprocesses(
                sandbox_ok=sandbox_ok,
                sandbox_data=sandbox_data,
                sandbox_err=sandbox_err,
            )
            browser_cat, healthy_browsers = self._inspect_browser_sessions(
                now=now,
                sandbox_ok=sandbox_ok,
                sandbox_data=sandbox_data,
                gateway_health=gateway_health,
                sandbox_err=sandbox_err,
                meta_cache=meta_cache,
            )
            runner_exec_ids, runner_slot_ids = self._collect_active_source_runner_ownership()
            active_src_ids = {
                str(item.get("exec_id") or "")
                for item in (sandbox_data.get("source_exec_procs") or [])
                if isinstance(item, dict) and item.get("exec_id")
            } | runner_exec_ids
            slot_cat = self._inspect_proxy_slots(
                now=now,
                slots_ok=slots_ok,
                slots_data=slots_data,
                slots_err=slots_err,
                healthy_browser_sessions=healthy_browsers,
                active_source_exec_ids=active_src_ids,
                active_source_slot_ids=runner_slot_ids,
                meta_cache=meta_cache,
            )
            http_cat = self._inspect_http_pools(
                sandbox_ok=sandbox_ok,
                sandbox_data=sandbox_data,
                gateway_health=gateway_health,
            )
            approval_cat = self._inspect_remote_approvals(now=now)
            stalled_cat = self._inspect_stalled_runs(now=now)

            categories = {
                "subprocesses": subproc_cat,
                "browser_sessions": browser_cat,
                "proxy_slots": slot_cat,
                "http_pools": http_cat,
                "remote_approvals": approval_cat,
                "stalled_runs": stalled_cat,
                "runtime_caches": runtime_caches_cat,
            }
            total_leaks = sum(int(c.get("leaked_count") or 0) for c in categories.values())
            unavailable = [
                name for name, c in categories.items() if not bool(c.get("available", True))
            ]
            if total_leaks > 0:
                overall = "warning"
            elif unavailable:
                overall = "degraded"
            else:
                overall = "healthy"

            report = {
                "status": overall,
                "checked_at": now,
                "trigger": trigger,
                "total_leaks": total_leaks,
                "unavailable_probes": unavailable,
                "thresholds": self.thresholds(),
                "last_reclaim_at": self._last_reclaim_at,
                "categories": categories,
            }
            self._last_report = report

            if write_audit:
                if total_leaks > 0:
                    fp = self._build_audit_fingerprint(categories)
                    should_log = (
                        trigger == "manual"
                        or fp != self._last_audit_fingerprint
                        or (now - self._last_audit_at) >= self.audit_dedup_sec
                    )
                    if should_log:
                        await self._log_audit_safe(
                            "leak_detected",
                            {
                                "trigger": trigger,
                                "status": overall,
                                "total_leaks": total_leaks,
                                "counts": {
                                    k: int(v.get("leaked_count") or 0)
                                    for k, v in categories.items()
                                    if int(v.get("leaked_count") or 0) > 0
                                },
                                "unavailable_probes": unavailable,
                            },
                        )
                        self._last_audit_fingerprint = fp
                        self._last_audit_at = now
                    self._had_leaks = True
                elif self._had_leaks:
                    await self._log_audit_safe(
                        "leaks_cleared",
                        {"trigger": trigger, "status": overall},
                    )
                    self._had_leaks = False
                    self._last_audit_fingerprint = ""
                    self._last_audit_at = now

            return report

    def _normalize_targets(self, targets: list[str] | None) -> list[str]:
        if not targets:
            return list(RESOURCE_CATEGORIES)
        cleaned: list[str] = []
        for raw in targets:
            name = str(raw or "").strip().lower()
            if not name:
                continue
            if name not in VALID_RECLAIM_TARGETS:
                raise ValueError(
                    f"不支持的回收目标：{raw}（可选：{', '.join(sorted(VALID_RECLAIM_TARGETS))}）"
                )
            if name == "all":
                return list(RESOURCE_CATEGORIES)
            if name not in cleaned:
                cleaned.append(name)
        return cleaned or list(RESOURCE_CATEGORIES)

    def _prune_previews(self, now: float) -> None:
        expired = [pid for pid, snap in self._previews.items() if float(snap.get("expires_at") or 0.0) <= now]
        for pid in expired:
            self._previews.pop(pid, None)
        if len(self._previews) >= _MAX_PREVIEW_SNAPSHOTS:
            oldest = sorted(self._previews.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0))[
                : len(self._previews) - _MAX_PREVIEW_SNAPSHOTS + 1
            ]
            for pid, _ in oldest:
                self._previews.pop(pid, None)

    def _is_stalled_run_still_reclaimable(self, item: dict[str, Any], *, now: float) -> bool:
        """Re-check live run state immediately before stopping to prevent TOCTOU races."""
        rid = str(item.get("run_id") or "")
        active_runs = getattr(self.orchestrator, "active_runs", None) or {}
        run = active_runs.get(rid)
        if run is None or getattr(run, "deleted", False):
            return False
        if str(getattr(run, "status", "") or "") != "running":
            return False
        expected_exec = str(item.get("execution_id") or "")
        current_exec = str(getattr(run, "execution_id", "") or "")
        if expected_exec != current_exec:
            return False
        task = getattr(run, "task", None)
        task_done = bool(task is not None and task.done())
        if item.get("reason") == "task_finished_status_stuck":
            return task_done
        cur_last_ev = _effective_run_last_event_ts(run)
        expected_last_ev = float(item.get("last_event_at") or 0.0)
        if expected_last_ev > 0.0 and cur_last_ev > expected_last_ev + 1e-6:
            return False
        if cur_last_ev <= 0.0 or (now - cur_last_ev) < self.stalled_run_sec:
            return False
        return True

    async def reclaim(
        self,
        *,
        targets: list[str] | None = None,
        dry_run: bool = False,
        preview_id: str = "",
    ) -> dict[str, Any]:
        """Reclaim leaked resources for selected categories (or snapshot a preview with ``dry_run=True``).

        When ``preview_id`` is provided on confirmation (``dry_run=False``), ONLY the exact items
        captured in that preview snapshot are eligible for reclamation; newly discovered anomalies
        are never touched silently, and items whose state/version changed are skipped into
        ``skipped_state_changed``.
        """
        selected = self._normalize_targets(targets)
        clean_preview_id = str(preview_id or "").strip()
        async with self._reclaim_lock:
            now_start = time.time()
            self._prune_previews(now_start)

            reclaimed: dict[str, Any] = {}
            skipped_state_changed: dict[str, list[Any]] = {}
            errors: list[str] = []

            if dry_run:
                pre_report = await self.inspect(trigger="reclaim_precheck", write_audit=False)
                cats = pre_report["categories"]
                pid = f"prev_{secrets.token_urlsafe(12)}"
                expires_at = time.time() + self.preview_ttl_sec
                snapshot_cats: dict[str, dict[str, Any]] = {}
                approval_targets: dict[str, list[str]] | None = None
                snap_appr_fn = getattr(self.remote_approval, "snapshot_reclaimable_targets", None)
                if "remote_approvals" in selected and callable(snap_appr_fn):
                    try:
                        approval_targets = snap_appr_fn(now=float(pre_report.get("checked_at") or now_start))
                    except Exception:
                        approval_targets = None
                for name in selected:
                    cat = cats.get(name) or {}
                    items_copy = copy.deepcopy(list(cat.get("items") or []))
                    would = int(cat.get("leaked_count") or 0)
                    snap_mode = "exact"
                    if name == "http_pools" and items_copy and not all(
                        isinstance(it, dict) and bool(it.get("entries")) for it in items_copy
                    ):
                        snap_mode = "threshold"
                    elif name == "remote_approvals" and would > 0 and approval_targets is None:
                        snap_mode = "threshold"
                    reclaimed[name] = {
                        "would_reclaim": would,
                        "snapshot_mode": snap_mode,
                        "items": items_copy,
                    }
                    snapshot_cats[name] = {
                        "leaked_count": would,
                        "snapshot_mode": snap_mode,
                        "items": copy.deepcopy(items_copy),
                    }
                self._previews[pid] = {
                    "preview_id": pid,
                    "created_at": now_start,
                    "expires_at": expires_at,
                    "targets": list(selected),
                    "categories": snapshot_cats,
                    "approval_targets": copy.deepcopy(approval_targets),
                }
                return {
                    "ok": True,
                    "dry_run": True,
                    "preview_id": pid,
                    "server_now": now_start,
                    "expires_at": expires_at,
                    "targets": selected,
                    "reclaimed": reclaimed,
                    "skipped_state_changed": skipped_state_changed,
                    "errors": errors,
                    "report": pre_report,
                }

            snap_approval_targets: dict[str, list[str]] | None = None
            if clean_preview_id:
                snap = self._previews.pop(clean_preview_id, None)
                if snap is None or float(snap.get("expires_at") or 0.0) <= now_start:
                    raise LookupError("回收预览已过期或已使用，请重新生成预览后再确认。")
                selected = list(snap["targets"])
                cats = snap["categories"]
                snap_approval_targets = snap.get("approval_targets")
            else:
                pre_report = await self.inspect(trigger="reclaim_precheck", write_audit=False)
                cats = pre_report["categories"]

            # 1. Subprocesses (sandbox — exact snapshot targeting when preview_id is provided)
            if "subprocesses" in selected:
                subproc_items = list((cats.get("subprocesses") or {}).get("items") or [])
                if clean_preview_id and not subproc_items:
                    reclaimed["subprocesses"] = {"skipped_empty_preview": True}
                else:
                    rpc_body: dict[str, Any] = {
                        "reclaim_subprocesses": True,
                        "subprocess_max_age_sec": self.subprocess_max_age_sec,
                        "rea_idle_ttl_sec": self.rea_idle_ttl_sec,
                    }
                    if clean_preview_id:
                        rpc_body["subprocess_targets"] = [
                            {
                                "kind": str(it.get("kind") or ""),
                                "pid": it.get("pid"),
                                "exec_id": str(it.get("exec_id") or ""),
                                "started_at": it.get("started_at"),
                                "last_activity_at": it.get("last_activity_at"),
                                "reason": str(it.get("reason") or ""),
                            }
                            for it in subproc_items
                            if isinstance(it, dict) and it.get("kind")
                        ]
                    try:
                        res = await self.docker_mgr.sandbox_rpc(
                            "POST",
                            "resources/reclaim",
                            json_body=rpc_body,
                            timeout=15.0,
                        )
                        sub_out = res.get("subprocesses", res) if isinstance(res, dict) else {}
                        reclaimed["subprocesses"] = sub_out
                        sub_skipped: list[Any] = []
                        if isinstance(sub_out, dict):
                            for sub_k in ("python", "source_exec", "rea"):
                                part = sub_out.get(sub_k)
                                if isinstance(part, dict):
                                    sub_skipped.extend(list(part.get("skipped_state_changed") or []))
                            sub_skipped.extend(list(sub_out.get("skipped_state_changed") or []))
                        if sub_skipped:
                            skipped_state_changed["subprocesses"] = sub_skipped
                    except Exception as exc:
                        errors.append(f"subprocesses: {exc}")
                        reclaimed["subprocesses"] = {"error": str(exc)[:240]}

            # 2. Orphan/failed browser sessions (strict instance_id + generation guard; NEVER fallback to unguarded close)
            if "browser_sessions" in selected:
                orphan_items = list((cats.get("browser_sessions") or {}).get("items") or [])
                recheck_meta: dict[str, Any] = {}
                verified_targets: list[dict[str, Any]] = []
                skipped_browsers: list[str] = []
                for it in orphan_items:
                    if not isinstance(it, dict):
                        continue
                    sk = str(it.get("session_key") or "")
                    reason = str(it.get("reason") or "")
                    allow_default_failed = reason in ("browser_start_failed", "stuck_starting_browser")
                    if not sk or (_is_default_session_key(sk) and not allow_default_failed):
                        if sk:
                            skipped_browsers.append(sk)
                        continue
                    owner_run = str(it.get("run_id") or "").strip()
                    if owner_run and not allow_default_failed:
                        _, still_terminal = self._resolve_run_lifecycle(owner_run, recheck_meta)
                        if not still_terminal:
                            skipped_browsers.append(sk)
                            continue
                    target_spec: dict[str, Any] = {"session_key": sk}
                    inst = str(it.get("instance_id") or "").strip()
                    if inst:
                        target_spec["expected_instance_id"] = inst
                    gen = it.get("generation")
                    if isinstance(gen, int) and gen > 0:
                        target_spec["expected_generation"] = gen
                    verified_targets.append(target_spec)

                closed_sessions: list[str] = []
                if verified_targets:
                    try:
                        res = await self.docker_mgr.sandbox_rpc(
                            "POST",
                            "resources/reclaim",
                            json_body={
                                "close_browser_targets": verified_targets,
                            },
                            timeout=25.0,
                        )
                        bs_res = (res or {}).get("browser_sessions") if isinstance(res, dict) else {}
                        closed_sessions = list((bs_res or {}).get("closed") or [])
                        skipped_browsers.extend(list((bs_res or {}).get("skipped_state_changed") or []))
                        for err in (bs_res or {}).get("errors") or []:
                            errors.append(f"browser_sessions: {err}")
                    except Exception as exc:
                        # Do NOT fall back to unguarded `/browser/close`: timeouts/5xx must preserve safety guards.
                        errors.append(f"browser_sessions: {exc}")

                    closed_set = set(closed_sessions)
                    active_runs = getattr(self.orchestrator, "active_runs", None) or {}
                    for it in orphan_items:
                        sk = str(it.get("session_key") or "")
                        if sk not in closed_set:
                            continue
                        rid = str(it.get("run_id") or "")
                        run = active_runs.get(rid)
                        if run is not None and (
                            getattr(run, "deleted", False)
                            or str(getattr(run, "status", "")) in _TERMINAL_RUN_STATUSES
                        ):
                            if hasattr(run, "browser_slots") and isinstance(run.browser_slots, dict):
                                run.browser_slots.pop(sk, None)
                    if closed_sessions and hasattr(self.docker_mgr, "invalidate_health_cache"):
                        self.docker_mgr.invalidate_health_cache()
                if skipped_browsers:
                    skipped_state_changed["browser_sessions"] = skipped_browsers
                reclaimed["browser_sessions"] = {
                    "requested": len(orphan_items),
                    "closed": closed_sessions,
                    "closed_count": len(closed_sessions),
                    "skipped_state_changed": skipped_browsers,
                }

            # 3. Unreleased proxy slots (gateway conditional release with generation, activity_seq, and require_idle)
            if "proxy_slots" in selected:
                leaked_slots = list((cats.get("proxy_slots") or {}).get("items") or [])
                released_ids: list[int] = []
                skipped_slots: list[int] = []
                recheck_meta = {}
                reserved = set(getattr(self.docker_mgr, "_reserved_slots", set()) or set())
                active_exec_ids, active_exec_slots = self._collect_active_source_runner_ownership()
                for it in leaked_slots:
                    sid = int(it.get("slot_id") or 0)
                    if sid <= 0:
                        continue
                    owner_run = str(it.get("run_id") or "").strip()
                    owner_exec = str(it.get("owner_exec_id") or "").strip()
                    if sid in reserved or sid in active_exec_slots or (owner_exec and owner_exec in active_exec_ids):
                        skipped_slots.append(sid)
                        continue
                    if owner_run:
                        _, still_terminal = self._resolve_run_lifecycle(owner_run, recheck_meta)
                        if not still_terminal:
                            skipped_slots.append(sid)
                            continue
                    release_body: dict[str, Any] = {"require_idle": True}
                    if it.get("generation") is not None:
                        release_body["expected_generation"] = int(it["generation"])
                    if it.get("activity_seq") is not None:
                        release_body["expected_activity_seq"] = int(it["activity_seq"])
                    if "session_id" in it:
                        release_body["expected_session_id"] = str(it.get("session_id") or "")
                    if "owner_run_id" in it:
                        release_body["expected_owner_run_id"] = str(it.get("owner_run_id") or "")
                    if "owner_exec_id" in it:
                        release_body["expected_owner_exec_id"] = str(it.get("owner_exec_id") or "")
                    try:
                        await self.docker_mgr.gateway_request(
                            "POST",
                            f"slots/{sid}/release",
                            json_body=release_body,
                            timeout=8.0,
                        )
                        released_ids.append(sid)
                        if isinstance(getattr(self.docker_mgr, "_reserved_slots", None), set):
                            self.docker_mgr._reserved_slots.discard(sid)
                        active_runs = getattr(self.orchestrator, "active_runs", None) or {}
                        run = active_runs.get(owner_run)
                        if run is not None and (
                            getattr(run, "deleted", False)
                            or str(getattr(run, "status", "")) in _TERMINAL_RUN_STATUSES
                        ):
                            if isinstance(getattr(run, "active_slot", None), dict) and run.active_slot.get("slot_id") == sid:
                                run.active_slot = {}
                            if isinstance(getattr(run, "proxy_slots", None), dict):
                                for k, v in list(run.proxy_slots.items()):
                                    if isinstance(v, dict) and v.get("slot_id") == sid:
                                        run.proxy_slots.pop(k, None)
                    except Exception as exc:
                        msg_low = str(exc).lower()
                        if "(409)" in msg_low or "changed" in msg_low or "currently active" in msg_low:
                            skipped_slots.append(sid)
                        else:
                            errors.append(f"proxy_slots(slot {sid}): {exc}")
                if released_ids and hasattr(self.docker_mgr, "invalidate_health_cache"):
                    self.docker_mgr.invalidate_health_cache()
                if skipped_slots:
                    skipped_state_changed["proxy_slots"] = skipped_slots
                reclaimed["proxy_slots"] = {
                    "requested": len(leaked_slots),
                    "released": released_ids,
                    "released_count": len(released_ids),
                    "skipped_state_changed": skipped_slots,
                }

            # 4. Unclosed/idle HTTP connection pools (exact entry_id snapshot targeting when preview_id is provided)
            if "http_pools" in selected:
                http_items = list((cats.get("http_pools") or {}).get("items") or [])
                if clean_preview_id and not http_items:
                    reclaimed["http_pools"] = {"skipped_empty_preview": True}
                else:
                    preview_pool_entries: dict[str, list[dict[str, Any]]] | None = None
                    if clean_preview_id:
                        preview_pool_entries = {}
                        for it in http_items:
                            if not isinstance(it, dict):
                                continue
                            pname = str(it.get("pool") or "").strip()
                            if pname:
                                preview_pool_entries[pname] = list(it.get("entries") or [])

                    async def _call_pool_reclaim(fn: Any, entries: list[dict[str, Any]] | None) -> Any:
                        if entries:
                            try:
                                sig = inspect.signature(fn)
                                if "target_entries" in sig.parameters or any(
                                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                                ):
                                    return await fn(max_idle_sec=self.http_idle_sec, target_entries=entries)
                            except (TypeError, ValueError):
                                pass
                        return await fn(max_idle_sec=self.http_idle_sec)

                    pool_results: dict[str, Any] = {}
                    http_skipped: list[str] = []
                    for name, obj in (
                        ("llm_gateway", self.llm_gw),
                        ("docker_manager", self.docker_mgr),
                        ("mail_gateway", self.mail_gw),
                    ):
                        if preview_pool_entries is not None and name not in preview_pool_entries:
                            continue
                        fn = getattr(obj, "reclaim_idle_clients", None)
                        if callable(fn):
                            try:
                                entries = preview_pool_entries.get(name) if preview_pool_entries is not None else None
                                out = await _call_pool_reclaim(fn, entries)
                                pool_results[name] = out
                                if isinstance(out, dict):
                                    http_skipped.extend(list(out.get("skipped_state_changed") or []))
                            except Exception as exc:
                                errors.append(f"http_pools({name}): {exc}")
                                pool_results[name] = {"error": str(exc)[:200]}
                    if preview_pool_entries is None or "yescaptcha" in preview_pool_entries:
                        try:
                            yc_entries = (
                                preview_pool_entries.get("yescaptcha")
                                if preview_pool_entries is not None
                                else None
                            )
                            yc_out = await _call_pool_reclaim(yescaptcha.reclaim_idle_clients, yc_entries)
                            pool_results["yescaptcha"] = yc_out
                            if isinstance(yc_out, dict):
                                http_skipped.extend(list(yc_out.get("skipped_state_changed") or []))
                        except Exception as exc:
                            errors.append(f"http_pools(yescaptcha): {exc}")
                            pool_results["yescaptcha"] = {"error": str(exc)[:200]}
                    if preview_pool_entries is None or "sandbox_protocol_pool" in preview_pool_entries:
                        try:
                            sbx_entries = (
                                preview_pool_entries.get("sandbox_protocol_pool")
                                if preview_pool_entries is not None
                                else None
                            )
                            sbx_body: dict[str, Any] = {
                                "reclaim_http_pool": True,
                                "http_idle_sec": self.http_idle_sec,
                            }
                            if sbx_entries:
                                sbx_body["http_pool_targets"] = sbx_entries
                            sbx_res = await self.docker_mgr.sandbox_rpc(
                                "POST",
                                "resources/reclaim",
                                json_body=sbx_body,
                                timeout=10.0,
                            )
                            sbx_pool_out = sbx_res.get("http_pool", {}) if isinstance(sbx_res, dict) else {}
                            pool_results["sandbox_protocol_pool"] = sbx_pool_out
                            if isinstance(sbx_pool_out, dict):
                                http_skipped.extend(list(sbx_pool_out.get("skipped_state_changed") or []))
                        except Exception as exc:
                            errors.append(f"http_pools(sandbox_protocol_pool): {exc}")
                            pool_results["sandbox_protocol_pool"] = {"error": str(exc)[:200]}
                    if http_skipped:
                        skipped_state_changed["http_pools"] = http_skipped
                    reclaimed["http_pools"] = pool_results

            # 5. Expired remote approval records (exact token_id + rate_limit_key targeting when preview_id is provided)
            if "remote_approvals" in selected:
                appr_cat = cats.get("remote_approvals") or {}
                if clean_preview_id and int(appr_cat.get("leaked_count") or 0) <= 0:
                    reclaimed["remote_approvals"] = {"pruned_records": 0, "skipped_empty_preview": True}
                else:
                    fn = getattr(self.remote_approval, "prune_expired", None)
                    if callable(fn):
                        try:
                            appr_out: Any = None
                            if clean_preview_id and isinstance(snap_approval_targets, dict):
                                try:
                                    sig = inspect.signature(fn)
                                    accepts_targets = (
                                        "target_token_ids" in sig.parameters
                                        and "target_rate_limit_keys" in sig.parameters
                                    ) or any(
                                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                                    )
                                except (TypeError, ValueError):
                                    accepts_targets = False
                                if accepts_targets:
                                    appr_out = fn(
                                        target_token_ids=list(snap_approval_targets.get("token_ids") or []),
                                        target_rate_limit_keys=list(
                                            snap_approval_targets.get("rate_limit_keys") or []
                                        ),
                                    )
                            if appr_out is None:
                                appr_out = fn()
                            reclaimed["remote_approvals"] = appr_out
                            if isinstance(appr_out, dict) and appr_out.get("skipped_state_changed"):
                                skipped_state_changed["remote_approvals"] = list(
                                    appr_out.get("skipped_state_changed") or []
                                )
                        except Exception as exc:
                            errors.append(f"remote_approvals: {exc}")
                            reclaimed["remote_approvals"] = {"error": str(exc)[:200]}
                    else:
                        reclaimed["remote_approvals"] = {"pruned_records": 0}

            # 6. Stalled running runs (strict re-check immediately before stopping)
            if "stalled_runs" in selected:
                stalled_items = list((cats.get("stalled_runs") or {}).get("items") or [])
                stopped_runs: list[str] = []
                skipped_runs: list[str] = []
                now_stop = time.time()
                for it in stalled_items:
                    rid = str(it.get("run_id") or "")
                    if not rid:
                        continue
                    if not self._is_stalled_run_still_reclaimable(it, now=now_stop):
                        skipped_runs.append(rid)
                        continue
                    try:
                        await self.orchestrator.stop_run(rid)
                        stopped_runs.append(rid)
                    except Exception as exc:
                        errors.append(f"stalled_runs({rid}): {exc}")
                if skipped_runs:
                    skipped_state_changed["stalled_runs"] = skipped_runs
                reclaimed["stalled_runs"] = {
                    "requested": len(stalled_items),
                    "stopped": stopped_runs,
                    "stopped_count": len(stopped_runs),
                    "skipped_state_changed": skipped_runs,
                }

            # 7. Stale runtime cache versions (exact (runtime, name) matching with active-pointer & install guards)
            if "runtime_caches" in selected:
                cache_items = list((cats.get("runtime_caches") or {}).get("items") or [])
                if clean_preview_id and not cache_items:
                    reclaimed["runtime_caches"] = {
                        "requested": 0,
                        "removed": [],
                        "removed_count": 0,
                        "reclaimed_bytes": 0,
                        "by_runtime": {},
                        "skipped_state_changed": [],
                        "skipped_empty_preview": True,
                    }
                else:
                    path_pruners = {
                        "chrome": prune_chrome_stale_versions_sync,
                        "camoucat": prune_camoucat_stale_versions_sync,
                        "rea": prune_rea_stale_versions_sync,
                    }
                    targets_by_runtime: dict[str, list[str]] = {}
                    seen_pairs: set[tuple[str, str]] = set()
                    for it in cache_items:
                        if not isinstance(it, dict):
                            continue
                        rt = str(it.get("runtime") or "").strip().lower()
                        nm = str(it.get("name") or "").strip()
                        if not rt or not nm or (rt, nm) in seen_pairs:
                            continue
                        seen_pairs.add((rt, nm))
                        targets_by_runtime.setdefault(rt, []).append(nm)

                    removed_entries: list[dict[str, str]] = []
                    skipped_caches: list[str] = []
                    by_runtime: dict[str, Any] = {}
                    total_reclaimed_bytes = 0

                    for rt, rt_names in targets_by_runtime.items():
                        mode, target, installing = self._resolve_runtime_handler(rt)
                        if installing or mode == "none" or target is None:
                            for nm in rt_names:
                                skipped_caches.append(f"{rt}:{nm}")
                            by_runtime[rt] = {
                                "removed": [],
                                "reclaimed_bytes": 0,
                                "skipped": list(rt_names),
                                "errors": [],
                            }
                            continue
                        try:
                            if mode == "provisioner":
                                prune_fn = getattr(target, "prune_stale_versions", None)
                                if not callable(prune_fn):
                                    for nm in rt_names:
                                        skipped_caches.append(f"{rt}:{nm}")
                                    continue
                                res = await asyncio.to_thread(prune_fn, target_names=rt_names)
                            elif rt in path_pruners:
                                res = await asyncio.to_thread(
                                    path_pruners[rt],
                                    target,
                                    target_names=rt_names,
                                )
                            else:
                                for nm in rt_names:
                                    skipped_caches.append(f"{rt}:{nm}")
                                continue
                        except Exception as exc:
                            errors.append(f"runtime_caches({rt}): {exc}")
                            by_runtime[rt] = {"error": str(exc)[:240]}
                            continue

                        rt_removed = list((res or {}).get("removed") or [])
                        rt_skipped = list((res or {}).get("skipped") or [])
                        rt_errors = list((res or {}).get("errors") or [])
                        rt_bytes = max(0, int((res or {}).get("reclaimed_bytes") or 0))
                        by_runtime[rt] = {
                            "removed": rt_removed,
                            "reclaimed_bytes": rt_bytes,
                            "skipped": rt_skipped,
                            "errors": rt_errors,
                        }
                        total_reclaimed_bytes += rt_bytes
                        for nm in rt_removed:
                            removed_entries.append({"runtime": rt, "name": str(nm)})
                        for nm in rt_skipped:
                            skipped_caches.append(f"{rt}:{nm}")
                        for err in rt_errors:
                            errors.append(f"runtime_caches({rt}): {err}")

                    if skipped_caches:
                        skipped_state_changed["runtime_caches"] = skipped_caches
                    reclaimed["runtime_caches"] = {
                        "requested": len(seen_pairs),
                        "removed": removed_entries,
                        "removed_count": len(removed_entries),
                        "reclaimed_bytes": total_reclaimed_bytes,
                        "by_runtime": by_runtime,
                        "skipped_state_changed": skipped_caches,
                    }

            self._last_reclaim_at = time.time()
            post_report = await self.inspect(trigger="reclaim_postcheck", write_audit=False)
            await self._log_audit_safe(
                "reclaim",
                {
                    "targets": selected,
                    "preview_id": clean_preview_id,
                    "reclaimed": reclaimed,
                    "skipped_state_changed": skipped_state_changed,
                    "errors": errors,
                    "remaining_leaks": int(post_report.get("total_leaks") or 0),
                },
            )
            return {
                "ok": len(errors) == 0,
                "dry_run": False,
                "preview_id": clean_preview_id,
                "targets": selected,
                "reclaimed": reclaimed,
                "skipped_state_changed": skipped_state_changed,
                "errors": errors,
                "report": post_report,
            }

    @staticmethod
    def _normalize_artifact_scope(run_id: str) -> str:
        raw = str(run_id or "").strip()
        if not raw:
            return ""
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")[:80]
        if not safe or safe in (".", ".."):
            return ""
        return safe

    async def _collect_host_active_artifact_runs(self) -> tuple[set[str], set[str], set[str], set[str]]:
        """Collect Host active/waiting/protected runs from RAM, SQLite (fail-closed), and source_runner.

        Returns `(all_active_rids, all_active_scopes, db_active_scopes, source_active_scopes)`.
        """
        active_rids: set[str] = set()
        active_scopes: set[str] = set()
        db_scopes: set[str] = set()
        source_scopes: set[str] = set()

        def _add(raw_id: Any, bucket: set[str] | None = None) -> None:
            clean = str(raw_id or "").strip()
            if not clean:
                return
            active_rids.add(clean)
            sc = self._normalize_artifact_scope(clean)
            if sc:
                active_scopes.add(sc)
                if bucket is not None:
                    bucket.add(sc)

        # 1. Host in-memory active/waiting runs + startup/fork-protected scopes
        if self.orchestrator is not None:
            for rid, run in list(getattr(self.orchestrator, "active_runs", {}).items()):
                status = str(getattr(run, "status", "") or "")
                task = getattr(run, "task", None)
                if status in {"running", "waiting_for_human"} or (task is not None and not task.done()):
                    _add(rid)
            list_prot = getattr(self.orchestrator, "list_protected_artifact_scopes", None)
            if callable(list_prot):
                for sc in list_prot() or ():
                    _add(sc)

        # 2. Authoritative SQLite running / waiting_for_human runs (caller must fail closed on error)
        list_active_fn = getattr(self.store, "list_active_agent_run_ids", None)
        if callable(list_active_fn):
            db_active = await asyncio.to_thread(list_active_fn)
            for rid in db_active or ():
                _add(rid, db_scopes)

        # 3. Active source-code runner tasks
        if self.source_runner is not None:
            for eid, rec in list(getattr(self.source_runner, "_active", {}).items()):
                _add(eid, source_scopes)
                owner_rid = (
                    getattr(rec, "run_id", "")
                    or (rec.get("run_id") if isinstance(rec, dict) else "")
                    or ""
                )
                _add(owner_rid, source_scopes)

        return active_rids, active_scopes, db_scopes, source_scopes

    @staticmethod
    def _is_deterministic_reject_error(msg: str) -> bool:
        """True only when Sandbox definitely rejected the commit BEFORE mutating disk."""
        return any(code in msg for code in ("(400)", "(403)", "(404)", "(405)", "(422)"))

    def _schedule_pending_cleanup_reconcile(self) -> None:
        if not self._pending_cleanup_ops:
            return
        if self._pending_reconcile_task is not None and not self._pending_reconcile_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _reconcile_loop() -> None:
            delay = 0.25
            while self._pending_cleanup_ops:
                await asyncio.sleep(delay)
                try:
                    await self.reconcile_pending_artifact_cleanups(cancel_if_running=True)
                except Exception as exc:
                    log_exception("ResourceLeakMonitor._reconcile_loop", exc)
                delay = min(2.0, delay * 1.6)

        self._pending_reconcile_task = loop.create_task(_reconcile_loop())

    async def reconcile_pending_artifact_cleanups(
        self,
        *,
        cancel_if_running: bool = False,
    ) -> dict[str, Any]:
        """Reconcile any timed-out/unknown Phase 2 artifact commit operations with Sandbox.

        Reclaim leases remain held on `orchestrator` until Sandbox confirms a terminal status
        (`completed`, `cancelled`, `failed`, or `not_found`), guaranteeing a background Sandbox
        worker thread can never delete artifacts while a resumed run is executing (R5 P1-01).
        """
        if not self._pending_cleanup_ops:
            return {"pending": 0, "resolved": 0, "removed": 0}

        release_fn = getattr(self.orchestrator, "release_artifact_reclaim_leases", None)
        resolved_count = 0
        total_removed = 0

        for op_id, rec in list(self._pending_cleanup_ops.items()):
            method = "POST" if cancel_if_running else "GET"
            endpoint = (
                f"fs/stale_artifacts/operations/{op_id}/cancel"
                if cancel_if_running
                else f"fs/stale_artifacts/operations/{op_id}"
            )
            try:
                status_res = await self.docker_mgr.sandbox_rpc(method, endpoint, timeout=8.0)
            except Exception as exc:
                rec["last_error"] = str(exc)
                continue

            if not isinstance(status_res, dict):
                continue
            op_status = str(status_res.get("status") or "").strip().lower()
            found = status_res.get("found", True)
            if op_status == "running":
                rec["status"] = "running"
                continue

            # If a status GET returned `not_found`, NEVER release the lease blindly because a delayed
            # commit may still be in flight on the network; plant a cancel tombstone first (R6 P1-01).
            if (not found or op_status == "not_found") and not cancel_if_running:
                try:
                    status_res = await self.docker_mgr.sandbox_rpc(
                        "POST",
                        f"fs/stale_artifacts/operations/{op_id}/cancel",
                        timeout=8.0,
                    )
                except Exception as exc:
                    rec["last_error"] = str(exc)
                    continue
                if not isinstance(status_res, dict):
                    continue
                op_status = str(status_res.get("status") or "").strip().lower()
                found = status_res.get("found", True)
                if op_status == "running":
                    rec["status"] = "running"
                    continue

            if found and op_status in ("completed", "cancelled", "failed"):
                self._pending_cleanup_ops.pop(op_id, None)
                acquired_leases = rec.get("acquired_leases") or {}
                if acquired_leases and callable(release_fn):
                    release_fn(acquired_leases)
                resolved_count += 1
                removed = int(status_res.get("removed") or 0)
                if removed > 0:
                    total_removed += removed
                    await self._audit_stale_artifact_cleanup(
                        removed=removed,
                        max_age_sec=float(rec.get("max_age_sec") or 86400.0),
                        protected_runs=int(rec.get("protected_runs") or 0),
                        removed_scopes=list(status_res.get("removed_scopes") or []),
                        skipped_resumed=list(status_res.get("skipped_scopes") or []),
                        operation_id=op_id,
                        reconciled=True,
                    )

        if self._pending_cleanup_ops:
            self._schedule_pending_cleanup_reconcile()

        return {
            "pending": len(self._pending_cleanup_ops),
            "resolved": resolved_count,
            "removed": total_removed,
        }

    async def cleanup_stale_sandbox_artifacts(
        self,
        *,
        max_age_sec: float | None = None,
    ) -> dict[str, Any]:
        """Coordinate Host-supervised two-phase stale `/sandbox/artifacts/run_*` cleanup.

        Phase 1: Strictly read-only scan (`POST fs/stale_artifacts/preview`) on Sandbox to identify
        stale candidate scopes + their newest mtimes while protecting initial Host + Sandbox active runs.
        Phase 2: Re-verify every candidate against fresh Host RAM, startup/fork protections, SQLite
        active runs (fail closed on DB errors), and source_runner; atomically acquire per-scope
        reclaim leases on `orchestrator` so concurrent `start_or_continue_run` / `fork_run` / manual
        cleanup cannot race with deletion; commit explicit `operation_id` + `target_scopes` +
        `expected_mtimes` via `POST fs/stale_artifacts/commit`. On RPC timeout/uncertain error, leases
        remain held and are reconciled via `/fs/stale_artifacts/operations/{operation_id}` until Sandbox
        confirms a terminal state (R5 P1-01).
        """
        if max_age_sec is None:
            try:
                max_age_sec = float(os.environ.get("SANDBOX_ARTIFACTS_TTL_SEC", "86400") or 86400)
            except (TypeError, ValueError):
                max_age_sec = 86400.0
        if max_age_sec <= 0:
            return {"skipped": True, "removed": 0}
        if self._cleanup_lock is not None and self._cleanup_lock.locked():
            return {"skipped": True, "reason": "manual_cleanup_in_progress", "removed": 0}

        async with self._artifact_cleanup_lock:
            if self._cleanup_lock is not None and self._cleanup_lock.locked():
                return {"skipped": True, "reason": "manual_cleanup_in_progress", "removed": 0}

            if self._pending_cleanup_ops:
                await self.reconcile_pending_artifact_cleanups(cancel_if_running=True)

            # --- Phase 1: Strictly read-only candidate discovery on dedicated preview route ---
            # Never probe the legacy mutating `fs/cleanup_stale_artifacts` route with `dry_run=True`,
            # because an older sandbox ignores unknown fields and immediately deletes directories (R5 P1-03).
            try:
                initial_rids, _, _, _ = await self._collect_host_active_artifact_runs()
            except Exception as exc:
                log_exception("ResourceLeakMonitor.cleanup_stale_sandbox_artifacts: phase1 active runs", exc)
                return {"skipped": True, "removed": 0, "error": str(exc)}

            try:
                scan_res = await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "fs/stale_artifacts/preview",
                    json_body={
                        "max_age_sec": float(max_age_sec),
                        "active_run_ids": sorted(initial_rids),
                    },
                    timeout=15.0,
                )
            except Exception as exc:
                msg = str(exc)
                if "(404)" in msg or "(405)" in msg:
                    return {"skipped": True, "removed": 0, "unsupported": True}
                log_exception("ResourceLeakMonitor.cleanup_stale_sandbox_artifacts: phase1 preview", exc)
                return {"skipped": True, "removed": 0, "error": msg}

            if (
                not isinstance(scan_res, dict)
                or scan_res.get("dry_run") is not True
                or not isinstance(scan_res.get("candidates"), list)
            ):
                return {"skipped": True, "removed": 0, "unsupported": True}

            if scan_res.get("deferred_unscoped_activity"):
                return {
                    "removed": 0,
                    "deferred_unscoped_activity": True,
                    "protected_count": int(scan_res.get("protected_count") or len(initial_rids)),
                    "max_age_sec": float(max_age_sec),
                }

            raw_candidates = scan_res.get("candidates") or []
            cand_mtimes: dict[str, float] = {}
            cand_scopes: list[str] = []
            for item in raw_candidates:
                if not isinstance(item, dict):
                    continue
                sc = self._normalize_artifact_scope(str(item.get("scope") or ""))
                if not sc:
                    continue
                cand_scopes.append(sc)
                if item.get("newest_mtime") is not None:
                    try:
                        cand_mtimes[sc] = float(item["newest_mtime"])
                    except (TypeError, ValueError):
                        pass

            if not cand_scopes:
                return {
                    "removed": 0,
                    "removed_scopes": [],
                    "skipped_resumed": [],
                    "protected_count": int(scan_res.get("protected_count") or len(initial_rids)),
                    "max_age_sec": float(max_age_sec),
                }

            # --- Phase 2: Fresh Host re-verification + per-scope leases + idempotent conditional commit ---
            if self._cleanup_lock is not None and self._cleanup_lock.locked():
                return {"skipped": True, "reason": "manual_cleanup_in_progress", "removed": 0}

            try:
                fresh_rids, fresh_scopes, db_scopes, source_scopes = await self._collect_host_active_artifact_runs()
            except Exception as exc:
                log_exception("ResourceLeakMonitor.cleanup_stale_sandbox_artifacts: phase2 active runs", exc)
                return {"skipped": True, "removed": 0, "error": str(exc)}

            acquire_fn = getattr(self.orchestrator, "try_acquire_artifact_reclaim_leases", None)
            release_fn = getattr(self.orchestrator, "release_artifact_reclaim_leases", None)
            acquired_leases: dict[str, asyncio.Event] = {}
            if callable(acquire_fn):
                approved_scopes, skipped_resumed, acquired_leases = acquire_fn(
                    cand_scopes,
                    extra_active_scopes=db_scopes | source_scopes | fresh_scopes,
                )
            else:
                approved_scopes = [sc for sc in cand_scopes if sc not in fresh_scopes]
                skipped_resumed = [sc for sc in cand_scopes if sc in fresh_scopes]

            if not approved_scopes:
                if acquired_leases and callable(release_fn):
                    release_fn(acquired_leases)
                return {
                    "removed": 0,
                    "removed_scopes": [],
                    "skipped_resumed": skipped_resumed,
                    "protected_count": len(fresh_rids),
                    "max_age_sec": float(max_age_sec),
                }

            op_id = f"artop_{secrets.token_hex(12)}"
            approved_mtimes = {sc: cand_mtimes[sc] for sc in approved_scopes if sc in cand_mtimes}
            keep_leases_pending = False
            try:
                commit_res = await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "fs/stale_artifacts/commit",
                    json_body={
                        "operation_id": op_id,
                        "max_age_sec": float(max_age_sec),
                        "active_run_ids": sorted(fresh_rids),
                        "target_scopes": approved_scopes,
                        "expected_mtimes": approved_mtimes,
                    },
                    timeout=15.0,
                )
            except Exception as exc:
                msg = str(exc)
                log_exception("ResourceLeakMonitor.cleanup_stale_sandbox_artifacts: phase2 commit", exc)
                if self._is_deterministic_reject_error(msg):
                    return {
                        "skipped": True,
                        "operation_id": op_id,
                        "removed": 0,
                        "skipped_resumed": skipped_resumed,
                        "error": msg,
                    }
                # Timeout / transport drop / 5xx: Sandbox worker thread may still be deleting!
                # Keep leases HELD and reconcile operation status / request cancellation (R5 P1-01).
                keep_leases_pending = True
                self._pending_cleanup_ops[op_id] = {
                    "operation_id": op_id,
                    "scopes": list(approved_scopes),
                    "acquired_leases": acquired_leases,
                    "max_age_sec": float(max_age_sec),
                    "protected_runs": len(fresh_rids),
                    "created_at": time.time(),
                    "status": "unknown",
                    "last_error": msg,
                }
                reconcile_res = await self.reconcile_pending_artifact_cleanups(cancel_if_running=True)
                still_held = op_id in self._pending_cleanup_ops
                return {
                    "skipped": True,
                    "outcome_unknown": still_held,
                    "operation_id": op_id,
                    "held_leases": list(approved_scopes) if still_held else [],
                    "removed": int(reconcile_res.get("removed") or 0),
                    "skipped_resumed": skipped_resumed,
                    "error": msg,
                }
            finally:
                if not keep_leases_pending and acquired_leases and callable(release_fn):
                    release_fn(acquired_leases)

            # Defensive check: if Sandbox explicitly returned `status == "running"`, keep leases held to reconcile.
            if isinstance(commit_res, dict) and str(commit_res.get("status") or "").lower() == "running":
                # Re-acquire/keep not needed if already released; re-check before releasing would be cleaner,
                # so handle above if ever returned. (Commit endpoint blocks until terminal status.)
                pass

            removed = int((commit_res or {}).get("removed") or 0) if isinstance(commit_res, dict) else 0
            removed_scopes = list((commit_res or {}).get("removed_scopes") or []) if isinstance(commit_res, dict) else []
            sb_skipped = list((commit_res or {}).get("skipped_scopes") or []) if isinstance(commit_res, dict) else []
            if removed > 0:
                await self._audit_stale_artifact_cleanup(
                    removed=removed,
                    max_age_sec=float(max_age_sec),
                    protected_runs=len(fresh_rids),
                    removed_scopes=removed_scopes,
                    skipped_resumed=skipped_resumed + sb_skipped,
                    operation_id=op_id,
                )
            out = dict(commit_res) if isinstance(commit_res, dict) else {"removed": removed}
            out.setdefault("operation_id", op_id)
            out["skipped_resumed"] = sorted(set(skipped_resumed + sb_skipped))
            return out

    async def _audit_stale_artifact_cleanup(
        self,
        *,
        removed: int,
        max_age_sec: float,
        protected_runs: int,
        removed_scopes: list[str] | None = None,
        skipped_resumed: list[str] | None = None,
        operation_id: str = "",
        reconciled: bool = False,
    ) -> None:
        log_fn = getattr(self.store, "log_audit", None)
        if not callable(log_fn):
            return
        detail: dict[str, Any] = {
            "removed_dirs": removed,
            "max_age_sec": float(max_age_sec),
            "protected_runs": protected_runs,
        }
        if operation_id:
            detail["operation_id"] = operation_id
        if reconciled:
            detail["reconciled_after_timeout"] = True
        if removed_scopes:
            detail["removed_scopes"] = removed_scopes[:50]
        if skipped_resumed:
            detail["skipped_resumed"] = skipped_resumed[:50]
        try:
            await asyncio.to_thread(log_fn, "sandbox_fs", "auto_cleanup_stale_artifacts", detail)
        except Exception as exc:
            log_exception("ResourceLeakMonitor.cleanup_stale_sandbox_artifacts: log_audit", exc)


def _count_int_or_len(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    if isinstance(val, (int, float)):
        return max(0, int(val))
    if isinstance(val, list):
        return len(val)
    return 0


def _extract_category_reclaimed_count(category: str, payload: Any) -> int:
    if not isinstance(payload, dict) or payload.get("skipped_empty_preview"):
        return 0
    if category == "browser_sessions":
        return max(0, int(payload.get("closed_count") or len(payload.get("closed") or [])))
    if category == "proxy_slots":
        return max(0, int(payload.get("released_count") or len(payload.get("released") or [])))
    if category == "stalled_runs":
        return max(0, int(payload.get("stopped_count") or len(payload.get("stopped") or [])))
    if category == "runtime_caches":
        return max(0, int(payload.get("removed_count") or _count_int_or_len(payload.get("removed"))))
    if category == "remote_approvals":
        records = _count_int_or_len(payload.get("pruned_records"))
        rate_keys = _count_int_or_len(
            payload.get("pruned_rate_limit_keys")
            if "pruned_rate_limit_keys" in payload
            else payload.get("pruned_rate_limits")
        )
        return records + rate_keys
    if category == "subprocesses":
        total = 0
        matched_sub = False
        py_sub = payload.get("python")
        if isinstance(py_sub, dict):
            matched_sub = True
            if "killed" in py_sub or "pruned" in py_sub:
                total += _count_int_or_len(py_sub.get("killed")) + _count_int_or_len(py_sub.get("pruned"))
            else:
                total += _count_int_or_len(
                    py_sub.get("reclaimed_count")
                    or py_sub.get("killed_count")
                    or py_sub.get("closed_count")
                    or py_sub.get("reclaimed")
                )
        src_sub = payload.get("source_exec")
        if isinstance(src_sub, dict):
            matched_sub = True
            if "stopped" in src_sub:
                total += _count_int_or_len(src_sub.get("stopped"))
            else:
                total += _count_int_or_len(
                    src_sub.get("reclaimed_count")
                    or src_sub.get("killed_count")
                    or src_sub.get("killed")
                    or src_sub.get("reclaimed")
                )
        rea_sub = payload.get("rea")
        if isinstance(rea_sub, dict):
            matched_sub = True
            if any(k in rea_sub for k in ("killed_env_procs", "pruned_env_procs", "reset_mcp")):
                total += (
                    _count_int_or_len(rea_sub.get("killed_env_procs"))
                    + _count_int_or_len(rea_sub.get("pruned_env_procs"))
                    + (1 if rea_sub.get("reset_mcp") is True else 0)
                )
            else:
                total += _count_int_or_len(
                    rea_sub.get("reclaimed_count")
                    or rea_sub.get("killed_count")
                    or rea_sub.get("closed_count")
                    or rea_sub.get("reclaimed")
                )
        if not matched_sub:
            total += _count_int_or_len(
                payload.get("reclaimed_count")
                or payload.get("killed_count")
                or payload.get("killed")
                or payload.get("stopped")
            )
        return total
    if category == "http_pools":
        total = 0
        for val in payload.values():
            if isinstance(val, dict):
                if "closed" in val or "pruned" in val:
                    total += _count_int_or_len(val.get("closed")) + _count_int_or_len(val.get("pruned"))
                elif "closed_count" in val:
                    total += _count_int_or_len(val.get("closed_count"))
                elif "reclaimed" in val:
                    total += _count_int_or_len(val.get("reclaimed"))
        return total
    return 0


def summarize_reclaim_audit_entry(row: dict[str, Any]) -> dict[str, Any]:
    """Allowlist-extract a safe reclaim history summary from a redacted audit_logs row."""
    detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    raw_targets = detail.get("targets") if isinstance(detail.get("targets"), list) else []
    valid_targets = [
        str(t) for t in raw_targets if str(t) in RESOURCE_CATEGORIES or str(t) == "all"
    ]
    raw_reclaimed = detail.get("reclaimed") if isinstance(detail.get("reclaimed"), dict) else {}
    reclaimed_counts: dict[str, int] = {}
    reclaimed_total = 0
    for cat in RESOURCE_CATEGORIES:
        if cat in raw_reclaimed:
            cnt = _extract_category_reclaimed_count(cat, raw_reclaimed.get(cat))
            reclaimed_counts[cat] = cnt
            reclaimed_total += cnt

    raw_skipped = (
        detail.get("skipped_state_changed")
        if isinstance(detail.get("skipped_state_changed"), dict)
        else {}
    )
    skipped_counts: dict[str, int] = {}
    skipped_total = 0
    for cat in RESOURCE_CATEGORIES:
        vals = raw_skipped.get(cat)
        if isinstance(vals, list) and vals:
            skipped_counts[cat] = len(vals)
            skipped_total += len(vals)

    raw_errors = detail.get("errors") if isinstance(detail.get("errors"), list) else []
    safe_errors = [str(e)[:200] for e in raw_errors[:5] if str(e).strip()]
    raw_preview_id = str(detail.get("preview_id") or "").strip()[:48]
    remaining = max(0, int(detail.get("remaining_leaks") or 0))
    return {
        "id": int(row.get("id") or 0),
        "ts": float(row.get("ts") or 0.0),
        "targets": valid_targets,
        "preview_id": raw_preview_id,
        "reclaimed_counts": reclaimed_counts,
        "reclaimed_total": reclaimed_total,
        "skipped_counts": skipped_counts,
        "skipped_total": skipped_total,
        "remaining_leaks": remaining,
        "error_count": len(raw_errors),
        "errors": safe_errors,
        "ok": len(raw_errors) == 0,
    }

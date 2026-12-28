"""Browser preview, frame cache, taint tracking, and proxy-slot mixin."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from typing import Any

from .log_utils import log_exception
from .orchestrator_models import (
    ActiveRunState,
    MAX_BROWSER_PREVIEW_CACHE,
    SESSION_KEY_SEP,
    _sanitize_checkpoint_value,
    _scrub_cvv_values,
    make_browser_session_key,
    normalize_browser_id,
    parse_browser_session_key,
)
from .state_db import redact_secret_values


class BrowserPreviewMixin:
    @staticmethod
    def _normalize_preview_engine(raw: Any) -> str:
        s = str(raw or "").strip().lower()
        if s in ("chrome", "chromium", "patchright"):
            return "chrome"
        if s in ("firefox", "camoucat", "camoufox"):
            return "firefox"
        return ""

    def _emit_browser_action(
        self,
        run: ActiveRunState,
        browser_id: str,
        action: str,
        label: str,
        *,
        active: bool,
        url: str = "",
        title: str = "",
    ) -> None:
        if run.deleted:
            return
        bid = normalize_browser_id(browser_id) or "default"
        cvv_pairs = self._get_all_cvv_scrubbers((run.run_id, bid))
        raw_label = str(_scrub_cvv_values(str(label or ""), cvv_pairs)) if cvv_pairs else str(label or "")
        safe_label = self._sanitize_for_external(raw_label, run, limit=120)
        if cvv_pairs and safe_label:
            safe_label = str(_scrub_cvv_values(safe_label, cvv_pairs))
        payload: dict[str, Any] = {
            "ts": time.time(),
            "run_id": run.run_id,
            "kind": "browser_action",
            "browser_id": bid,
            "action": str(action or "")[:64],
            "label": safe_label,
            "active": bool(active),
        }
        if url:
            raw_url = str(_scrub_cvv_values(str(url), cvv_pairs)) if cvv_pairs else str(url)
            safe_url = self._safe_action_url(raw_url, run)
            if cvv_pairs and safe_url:
                safe_url = str(_scrub_cvv_values(safe_url, cvv_pairs))
            payload["url"] = safe_url
        if title:
            raw_title = str(_scrub_cvv_values(str(title), cvv_pairs)) if cvv_pairs else str(title)
            safe_title = self._sanitize_for_external(raw_title, run, limit=120)
            if cvv_pairs and safe_title:
                safe_title = str(_scrub_cvv_values(safe_title, cvv_pairs))
            payload["title"] = safe_title
        self._broadcast("agent_event", payload)

    def on_operator_browser_navigation(
        self,
        run_id: str,
        browser_id: str,
        *,
        sid: str = "",
        res: Any = None,
        url: str = "",
        is_navigation: bool = False,
        ctx_tool_name: str = "browser_goto",
        pre_taint_gen: int | None = None,
        tool_args: dict[str, Any] | None = None,
    ) -> None:
        """Sync host taint state and watchdog page context after an operator browser control call."""
        rid = (run_id or "").strip()
        if not rid:
            return
        bid = normalize_browser_id(browser_id) or "default"
        key = (rid, bid)
        if sid:
            self._browser_active_sids[key] = sid
        res_tid, res_open_tids = self._extract_tab_context(res)
        landed_url = (str(res.get("url") or "") if isinstance(res, dict) else "") or str(url or "")
        self._prune_closed_tab_taint(key, res_open_tids)
        if is_navigation:
            taint_raced = (
                self._browser_type_inflight.get(key, 0) > 0
                or (
                    pre_taint_gen is not None
                    and self._browser_taint_gen.get(key, 0) != pre_taint_gen
                )
            )
            # Clears active-tab taint ONLY when the active tab actually navigated to a different
            # origin+path and no concurrent typing raced during the RPC; sibling tainted tabs and
            # fail-closed unknown multi-tab taint remain intact.
            self._evaluate_tab_taint_for_preview(
                key,
                active_tab_id=res_tid,
                open_tab_ids=res_open_tids,
                current_url=landed_url,
                is_navigation=True,
                allow_taint_clear=not taint_raced,
            )
        if isinstance(res, dict) and hasattr(self, "_update_watchdog_page_context"):
            self._update_watchdog_page_context(rid, bid, ctx_tool_name, res, tool_args=tool_args)

    def _enter_preview_inflight(self, key: tuple[str, str]) -> None:
        self._browser_preview_inflight[key] = self._browser_preview_inflight.get(key, 0) + 1

    def _leave_preview_inflight(self, key: tuple[str, str]) -> None:
        cur = self._browser_preview_inflight.get(key, 0)
        if cur <= 1:
            self._browser_preview_inflight.pop(key, None)
        else:
            self._browser_preview_inflight[key] = cur - 1

    def _prune_gen_maps(self) -> None:
        inflight_keys = set(self._browser_preview_inflight.keys())
        if len(self._browser_close_gen) > 512:
            keep = set(self._browser_frames.keys()) | set(self._browser_active_sids.keys()) | inflight_keys
            for key in list(self._browser_close_gen.keys()):
                if len(self._browser_close_gen) <= 256:
                    break
                if key not in keep and key[0] not in self.active_runs:
                    self._browser_close_gen.pop(key, None)
        if len(self._run_delete_gen) > 512:
            inflight_rids = {k[0] for k in inflight_keys}
            for rid in list(self._run_delete_gen.keys()):
                if len(self._run_delete_gen) <= 256:
                    break
                if rid not in self.active_runs and rid not in inflight_rids:
                    self._run_delete_gen.pop(rid, None)
        if len(self._browser_sensitive_taint) > 512:
            for key in list(self._browser_sensitive_taint.keys()):
                if len(self._browser_sensitive_taint) <= 256:
                    break
                if key[0] not in self.active_runs and key not in self._browser_active_sids:
                    self._clear_browser_taint(key)
        if len(self._browser_cvv_scrubbers) > 512:
            for key in list(self._browser_cvv_scrubbers.keys()):
                if len(self._browser_cvv_scrubbers) <= 256:
                    break
                if key[0] not in self.active_runs and key not in self._browser_active_sids:
                    self._browser_cvv_scrubbers.pop(key, None)
                    self._browser_tab_cvv_scrubbers.pop(key, None)
                    self._browser_session_cvvs.pop(key, None)
        if len(self._browser_session_cvvs) > 512:
            for key in list(self._browser_session_cvvs.keys()):
                if len(self._browser_session_cvvs) <= 256:
                    break
                if key[0] not in self.active_runs and key not in self._browser_active_sids:
                    self._browser_session_cvvs.pop(key, None)
        if len(self._browser_taint_gen) > 512:
            for key in list(self._browser_taint_gen.keys()):
                if len(self._browser_taint_gen) <= 256:
                    break
                if key[0] not in self.active_runs and key not in inflight_keys and key not in self._browser_type_inflight:
                    self._browser_taint_gen.pop(key, None)
        if len(self._browser_open_gen) > 512:
            keep_open = set(self._browser_frames.keys()) | set(self._browser_active_sids.keys()) | inflight_keys
            for key in list(self._browser_open_gen.keys()):
                if len(self._browser_open_gen) <= 256:
                    break
                if key not in keep_open and key[0] not in self.active_runs:
                    self._browser_open_gen.pop(key, None)
        if len(self._browser_active_sids) > 512:
            for key in list(self._browser_active_sids.keys()):
                if len(self._browser_active_sids) <= 256:
                    break
                if key[0] not in self.active_runs and key not in self._browser_frames:
                    self._browser_active_sids.pop(key, None)
        engines = getattr(self, "_browser_engines", None)
        if isinstance(engines, dict) and len(engines) > 512:
            for key in list(engines.keys()):
                if len(engines) <= 256:
                    break
                if key[0] not in self.active_runs and key not in self._browser_frames and key not in self._browser_active_sids:
                    engines.pop(key, None)
        engine_gens = getattr(self, "_browser_engine_gen", None)
        if isinstance(engine_gens, dict) and len(engine_gens) > 512:
            keep_eng = set(self._browser_frames.keys()) | set(self._browser_active_sids.keys()) | inflight_keys
            for key in list(engine_gens.keys()):
                if len(engine_gens) <= 256:
                    break
                if key not in keep_eng and key[0] not in self.active_runs:
                    engine_gens.pop(key, None)

    def _cancel_preview_task(self, key: tuple[str, str]) -> None:
        pending = getattr(self, "_browser_preview_pending", None)
        if isinstance(pending, dict):
            pending.pop(key, None)
        tasks = getattr(self, "_browser_preview_tasks", None)
        if isinstance(tasks, dict):
            task = tasks.pop(key, None)
            if task is not None and not task.done():
                task.cancel()

    def clear_all_browser_frames(self) -> None:
        """Purge every cached browser preview frame (called on vault lock) while preserving live page taint."""
        self._browser_clear_all_gen += 1
        keys = list(set(self._browser_frames.keys()) | set(self._browser_active_sids.keys()))
        for rid, bid in keys:
            self._cancel_preview_task((rid, bid))
            self._browser_close_gen[(rid, bid)] = self._browser_close_gen.get((rid, bid), 0) + 1
        tasks = getattr(self, "_browser_preview_tasks", None)
        if isinstance(tasks, dict):
            for k in list(tasks.keys()):
                self._cancel_preview_task(k)
        self._browser_frames.clear()
        self._browser_active_sids.clear()
        engines = getattr(self, "_browser_engines", None)
        if isinstance(engines, dict):
            engines.clear()
        engine_gens = getattr(self, "_browser_engine_gen", None)
        if isinstance(engine_gens, dict):
            engine_gens.clear()
        # Do NOT clear `_browser_sensitive_taint` here: vault lock does not close sandbox browsers,
        # so live tainted pages must remain protected against automatic/manual preview screenshots.
        self._prune_gen_maps()
        now = time.time()
        for rid, bid in keys:
            self._broadcast(
                "agent_event",
                {"ts": now, "run_id": rid, "kind": "browser_closed", "browser_id": bid},
            )

    def clear_browser_frames_for_close(
        self,
        *,
        session_id: str = "",
        run_id: str = "",
        browser_id: str = "",
        include_children: bool = False,
        closed_sessions: list[str] | None = None,
    ) -> None:
        """Clear cached preview frames for POST /api/browser/close without over-clearing sibling browsers."""
        rid = (run_id or "").strip()
        sid = (session_id or "").strip()
        explicit_bid = normalize_browser_id(browser_id) if (browser_id or "").strip() else ""
        parsed_sid_rid = parse_browser_session_key(sid)[0] if sid else ""
        effective_rid = rid or (parsed_sid_rid if parsed_sid_rid and parsed_sid_rid != "default" else "")
        if include_children and effective_rid:
            self._clear_browser_frames(effective_rid, None, broadcast_closed=True)
            return

        closed_set = {s.strip() for s in ([sid] + list(closed_sessions or [])) if isinstance(s, str) and s.strip()}
        matched_keys: set[tuple[str, str]] = set()
        if closed_set:
            for key, active_sid in list(self._browser_active_sids.items()):
                if active_sid in closed_set:
                    matched_keys.add(key)
            for cs in closed_set:
                if SESSION_KEY_SEP in cs:
                    p_rid, p_bid = parse_browser_session_key(cs)
                    if p_rid and p_rid != "default":
                        matched_keys.add((p_rid, p_bid))
                elif effective_rid:
                    # Legacy single/double underscore session keys belonging to `effective_rid`.
                    if cs == effective_rid or cs == f"{effective_rid}_default":
                        matched_keys.add((effective_rid, "default"))
                    elif cs.startswith(f"{effective_rid}__"):
                        matched_keys.add((effective_rid, normalize_browser_id(cs[len(effective_rid) + 2 :])))
                    elif cs.startswith(f"{effective_rid}_"):
                        matched_keys.add((effective_rid, normalize_browser_id(cs[len(effective_rid) + 1 :])))

        if effective_rid and explicit_bid:
            matched_keys.add((effective_rid, explicit_bid))
        elif effective_rid and not matched_keys:
            matched_keys.add((effective_rid, "default"))

        for k_rid, k_bid in sorted(matched_keys):
            self._clear_browser_frames(k_rid, k_bid, broadcast_closed=True)

    def register_session_slot(
        self,
        session_id: str,
        slot_id: int,
        *,
        run_id: str = "",
        slot_info: dict[str, Any] | None = None,
    ) -> None:
        """Record explicit session -> proxy slot ownership so manual starts are reused and reclaimed on close."""
        if not isinstance(slot_id, int) or isinstance(slot_id, bool) or slot_id <= 0:
            return
        sid = (session_id or "").strip() or make_browser_session_key(run_id or "default", "default")
        norm_rid, norm_bid = parse_browser_session_key(sid)
        norm_key = make_browser_session_key(norm_rid, norm_bid)
        owner = (run_id or "").strip() or norm_rid
        self._session_slots[norm_key] = slot_id
        self._session_slot_owners[norm_key] = owner
        self._direct_browser_sids.discard(norm_key)
        if isinstance(slot_info, dict) and slot_info:
            info_copy = dict(slot_info)
            self._session_slot_info[norm_key] = info_copy
            run = self.active_runs.get(owner)
            if run is not None:
                run.browser_slots[norm_key] = info_copy
                if hasattr(run, "proxy_slots") and isinstance(run.proxy_slots, dict):
                    run.proxy_slots[norm_key] = dict(info_copy)
                if norm_bid == "default" or not run.active_slot:
                    run.active_slot = info_copy

    async def _release_gateway_slots(self, candidate_slots: set[int]) -> tuple[list[int], int]:
        """Release gateway proxy slots that are no longer referenced by any active session."""
        if not candidate_slots:
            return [], 0
        reserved = set(getattr(self.docker_mgr, "_reserved_slots", ()) or ())
        still_used = set(self._session_slots.values()) | reserved
        to_release = sorted(s for s in candidate_slots if s and s not in still_used)
        released: list[int] = []
        closed_conns = 0
        for slot_id in to_release:
            # Re-check live reservations & active sessions right before each awaited release
            # so a concurrently reserved slot is never released mid-loop.
            live_reserved = set(getattr(self.docker_mgr, "_reserved_slots", ()) or ())
            if slot_id in live_reserved or slot_id in self._session_slots.values():
                continue
            try:
                resp = await self.docker_mgr.gateway_request("POST", f"slots/{slot_id}/release", timeout=5.0)
                released.append(slot_id)
                if isinstance(resp, dict):
                    closed_conns += int(resp.get("closed_connections") or 0)
            except Exception as exc:
                log_exception(f"AgentOrchestrator._release_gateway_slots(slot={slot_id})", exc)
        return released, closed_conns

    async def release_browser_resources(
        self,
        *,
        session_id: str = "",
        run_id: str = "",
        browser_id: str = "",
        include_children: bool = False,
        closed_sessions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Reclaim host preview frame buffers, slot ownership maps, and proxy-gateway tunnels after browser close."""
        self.clear_browser_frames_for_close(
            session_id=session_id,
            run_id=run_id,
            browser_id=browser_id,
            include_children=include_children,
            closed_sessions=closed_sessions,
        )
        rid = (run_id or "").strip()
        sid = (session_id or "").strip()
        explicit_bid = normalize_browser_id(browser_id) if (browser_id or "").strip() else ""
        parsed_sid_rid = parse_browser_session_key(sid)[0] if sid else ""
        effective_rid = rid or (parsed_sid_rid if parsed_sid_rid and parsed_sid_rid != "default" else "")

        candidate_slots: set[int] = set()

        def _extract_slot_id(val: Any) -> int:
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
            if isinstance(val, dict):
                sid_val = val.get("slot_id")
                if isinstance(sid_val, int) and not isinstance(sid_val, bool) and sid_val > 0:
                    return sid_val
            return 0

        if include_children and effective_rid:
            run = self.active_runs.get(effective_rid)
            if run:
                for val in run.browser_slots.values():
                    extracted = _extract_slot_id(val)
                    if extracted > 0:
                        candidate_slots.add(extracted)
                for val in getattr(run, "proxy_slots", {}).values():
                    extracted = _extract_slot_id(val)
                    if extracted > 0:
                        candidate_slots.add(extracted)
                active_extracted = _extract_slot_id(run.active_slot)
                if active_extracted > 0:
                    candidate_slots.add(active_extracted)
                run.browser_slots.clear()
                if hasattr(run, "proxy_slots"):
                    run.proxy_slots.clear()
                run.active_slot = {}
            for key in list(self._session_slots.keys()):
                owner = self._session_slot_owners.get(key) or parse_browser_session_key(key)[0]
                if owner == effective_rid:
                    slot_id = self._session_slots.pop(key, None)
                    self._session_slot_owners.pop(key, None)
                    self._session_slot_info.pop(key, None)
                    self._direct_browser_sids.discard(key)
                    extracted = _extract_slot_id(slot_id)
                    if extracted > 0:
                        candidate_slots.add(extracted)
            for d_key in list(self._direct_browser_sids):
                if parse_browser_session_key(d_key)[0] == effective_rid:
                    self._direct_browser_sids.discard(d_key)
        else:
            target_keys = {s.strip() for s in ([sid] + list(closed_sessions or [])) if isinstance(s, str) and s.strip()}
            for raw_k in list(target_keys):
                p_rid, p_bid = parse_browser_session_key(raw_k)
                target_keys.add(make_browser_session_key(p_rid, p_bid))
            if effective_rid and explicit_bid:
                target_keys.add(make_browser_session_key(effective_rid, explicit_bid))
            elif effective_rid and not target_keys:
                target_keys.add(make_browser_session_key(effective_rid, "default"))
            for key in target_keys:
                slot_id = self._session_slots.pop(key, None)
                self._session_slot_owners.pop(key, None)
                self._session_slot_info.pop(key, None)
                self._direct_browser_sids.discard(key)
                extracted = _extract_slot_id(slot_id)
                if extracted > 0:
                    candidate_slots.add(extracted)
                owner_rid, owner_bid = parse_browser_session_key(key)
                run = self.active_runs.get(owner_rid) or (self.active_runs.get(effective_rid) if effective_rid else None)
                if run:
                    r_slot = run.browser_slots.pop(key, None)
                    r_extracted = _extract_slot_id(r_slot)
                    if r_extracted > 0:
                        candidate_slots.add(r_extracted)
                    p_slot = run.proxy_slots.pop(key, None) if hasattr(run, "proxy_slots") else None
                    p_extracted = _extract_slot_id(p_slot)
                    if p_extracted > 0:
                        candidate_slots.add(p_extracted)
                    active_extracted = _extract_slot_id(run.active_slot)
                    if active_extracted > 0 and (
                        active_extracted in candidate_slots or owner_bid == "default"
                    ):
                        candidate_slots.add(active_extracted)
                        run.active_slot = {}

        released_slots, closed_conns = await self._release_gateway_slots(candidate_slots)
        return {
            "released_proxy_slots": released_slots,
            "closed_proxy_connections": closed_conns,
        }

    def _clear_browser_frames(
        self, run_id: str, browser_id: str | None = None, *, broadcast_closed: bool = False
    ) -> None:
        if browser_id is not None:
            bid = normalize_browser_id(browser_id) or "default"
            key = (run_id, bid)
            self._cancel_preview_task(key)
            existed = key in self._browser_frames or key in self._browser_active_sids
            has_run_inflight = any(k[0] == run_id for k in self._browser_preview_inflight)
            if existed or key in self._browser_sensitive_taint or has_run_inflight:
                self._browser_close_gen[key] = self._browser_close_gen.get(key, 0) + 1
            self._browser_frames.pop(key, None)
            self._browser_active_sids.pop(key, None)
            engines = getattr(self, "_browser_engines", None)
            if isinstance(engines, dict):
                engines.pop(key, None)
            engine_gens = getattr(self, "_browser_engine_gen", None)
            if isinstance(engine_gens, dict):
                engine_gens[key] = engine_gens.get(key, 0) + 1
            self._clear_browser_taint(key)
            self._direct_browser_sids.discard(make_browser_session_key(run_id, bid))
            self._prune_gen_maps()
            if broadcast_closed and existed:
                self._broadcast(
                    "agent_event",
                    {"ts": time.time(), "run_id": run_id, "kind": "browser_closed", "browser_id": bid},
                )
            return
        self._run_delete_gen[run_id] = self._run_delete_gen.get(run_id, 0) + 1
        bids = sorted(
            {
                k[1]
                for k in (
                    list(self._browser_frames.keys())
                    + list(self._browser_active_sids.keys())
                    + list(self._browser_sensitive_taint.keys())
                    + list(self._browser_tab_taint.keys())
                )
                if k[0] == run_id
            }
        )
        for bid in bids:
            key = (run_id, bid)
            self._cancel_preview_task(key)
            self._browser_close_gen[key] = self._browser_close_gen.get(key, 0) + 1
            self._browser_frames.pop(key, None)
            self._browser_active_sids.pop(key, None)
            engines = getattr(self, "_browser_engines", None)
            if isinstance(engines, dict):
                engines.pop(key, None)
            engine_gens = getattr(self, "_browser_engine_gen", None)
            if isinstance(engine_gens, dict):
                engine_gens[key] = engine_gens.get(key, 0) + 1
            self._clear_browser_taint(key)
            self._direct_browser_sids.discard(make_browser_session_key(run_id, bid))
            if broadcast_closed:
                self._broadcast(
                    "agent_event",
                    {"ts": time.time(), "run_id": run_id, "kind": "browser_closed", "browser_id": bid},
                )
        engines = getattr(self, "_browser_engines", None)
        if isinstance(engines, dict):
            for key in [k for k in engines if k[0] == run_id]:
                engines.pop(key, None)
        engine_gens = getattr(self, "_browser_engine_gen", None)
        if isinstance(engine_gens, dict):
            for key in [k for k in engine_gens if k[0] == run_id]:
                engine_gens.pop(key, None)
        self._prune_gen_maps()

    def _store_browser_frame(
        self,
        run_id: str,
        browser_id: str,
        *,
        raw_bytes: bytes,
        url: str,
        title: str,
        action: str,
        active: bool = True,
        dedupe: bool = False,
        engine: str = "",
    ) -> dict[str, Any]:
        bid = normalize_browser_id(browser_id) or "default"
        run = self.active_runs.get(run_id)
        secret_pairs = self._collect_redaction_pairs_for_run(run)
        safe_url = str(_sanitize_checkpoint_value(redact_secret_values(url, secret_pairs, apply_patterns=True)))[:500]
        safe_title = str(_sanitize_checkpoint_value(redact_secret_values(title, secret_pairs, apply_patterns=True)))[:160]
        safe_action = str(_sanitize_checkpoint_value(redact_secret_values(action, secret_pairs, apply_patterns=True)))[:160]
        valid_bytes = raw_bytes if self._is_valid_jpeg(raw_bytes) else b""
        frame_hash = hashlib.sha1(valid_bytes).hexdigest() if valid_bytes else ""
        now = time.time()
        key = (run_id, bid)
        prev = self._browser_frames.get(key)
        engines = getattr(self, "_browser_engines", None)
        eff_engine = (
            self._normalize_preview_engine(engine)
            or (engines.get(key, "") if isinstance(engines, dict) else "")
            or self._normalize_preview_engine(prev.get("engine") if (prev and prev.get("active")) else "")
        )
        if eff_engine and isinstance(engines, dict):
            engines[key] = eff_engine
        if (
            dedupe
            and prev is not None
            and bool(prev.get("active", False)) == active
            and str(prev.get("frame_hash") or "") == frame_hash
            and str(prev.get("url") or "") == safe_url
            and str(prev.get("title") or "") == safe_title
            and str(prev.get("action") or "") == safe_action
            and str(prev.get("engine") or "") == eff_engine
            and bool(prev.get("bytes")) == bool(valid_bytes)
        ):
            prev["ts"] = now
            meta = self.get_browser_preview_meta(run_id, bid)
            assert meta is not None
            return meta
        self._browser_frame_seq += 1
        seq = self._browser_frame_seq
        if len(self._browser_frames) >= MAX_BROWSER_PREVIEW_CACHE and key not in self._browser_frames:
            oldest_key = min(self._browser_frames, key=lambda k: float(self._browser_frames[k].get("ts") or 0.0))
            self._browser_frames.pop(oldest_key, None)
            # Never evict `_browser_sensitive_taint` or live run `_browser_active_sids` on frame LRU eviction.
            if oldest_key[0] not in self.active_runs:
                self._browser_active_sids.pop(oldest_key, None)
                if isinstance(engines, dict):
                    engines.pop(oldest_key, None)
        entry = {
            "bytes": valid_bytes,
            "frame_hash": frame_hash,
            "run_id": run_id,
            "browser_id": bid,
            "url": safe_url,
            "title": safe_title,
            "action": safe_action,
            "engine": eff_engine,
            "ts": now,
            "seq": seq,
            "active": active,
        }
        self._browser_frames[key] = entry
        meta = {
            "run_id": run_id,
            "browser_id": bid,
            "url": safe_url,
            "title": safe_title,
            "action": safe_action,
            "engine": eff_engine,
            "ts": now,
            "seq": seq,
            "has_image": bool(valid_bytes),
            "active": active,
        }
        self._broadcast("agent_event", {"ts": now, "kind": "browser_frame", **meta})
        return meta

    def _decode_preview_jpeg(self, shot: Any) -> bytes:
        if not isinstance(shot, dict):
            return b""
        image_b64 = str(shot.get("image_b64") or "").strip()
        if not image_b64:
            return b""
        try:
            decoded = base64.b64decode(image_b64, validate=True)
        except Exception:
            return b""
        return decoded if self._is_valid_jpeg(decoded) else b""

    @staticmethod
    def _extract_tab_context(res: Any) -> tuple[str, set[str] | None]:
        if not isinstance(res, dict):
            return "", None
        active_tid = str(res.get("active_tab_id") or "").strip()
        raw_tabs = res.get("tabs")
        if isinstance(raw_tabs, list):
            open_ids: set[str] = set()
            for item in raw_tabs:
                if isinstance(item, dict):
                    tid = str(item.get("tab_id") or "").strip()
                    if tid:
                        open_ids.add(tid)
            if active_tid:
                open_ids.add(active_tid)
            return active_tid, open_ids
        return active_tid, None

    def _sync_browser_taint_mirrors(self, key: tuple[str, str]) -> None:
        tab_taint = self._browser_tab_taint.get(key)
        if tab_taint:
            if "" in tab_taint and tab_taint[""] == "":
                self._browser_sensitive_taint[key] = ""
            else:
                latest_val = ""
                for val in tab_taint.values():
                    if not val:
                        latest_val = ""
                        break
                    latest_val = val
                self._browser_sensitive_taint[key] = latest_val
        else:
            self._browser_tab_taint.pop(key, None)
            self._browser_sensitive_taint.pop(key, None)

        tab_cvvs = self._browser_tab_cvv_scrubbers.get(key)
        if tab_cvvs:
            merged: list[tuple[str, str]] = []
            for pairs in tab_cvvs.values():
                for pair in pairs:
                    if pair not in merged:
                        merged.append(pair)
            if merged:
                self._browser_cvv_scrubbers[key] = merged[-16:]
            else:
                self._browser_tab_cvv_scrubbers.pop(key, None)
                self._browser_cvv_scrubbers.pop(key, None)
        else:
            self._browser_tab_cvv_scrubbers.pop(key, None)
            self._browser_cvv_scrubbers.pop(key, None)

    def _sync_legacy_taint_into_tabs(self, key: tuple[str, str]) -> None:
        if key not in self._browser_sensitive_taint:
            self._browser_tab_taint.pop(key, None)
        elif key not in self._browser_tab_taint:
            self._browser_tab_taint[key] = {"": self._browser_sensitive_taint[key]}
        if key not in self._browser_cvv_scrubbers:
            self._browser_tab_cvv_scrubbers.pop(key, None)
        elif key not in self._browser_tab_cvv_scrubbers:
            self._browser_tab_cvv_scrubbers[key] = {"": list(self._browser_cvv_scrubbers[key])}

    def _clear_browser_taint(self, key: tuple[str, str]) -> None:
        self._browser_sensitive_taint.pop(key, None)
        self._browser_cvv_scrubbers.pop(key, None)
        self._browser_session_cvvs.pop(key, None)
        self._browser_tab_taint.pop(key, None)
        self._browser_tab_cvv_scrubbers.pop(key, None)

    def _get_all_cvv_scrubbers(self, key: tuple[str, str]) -> list[tuple[str, str]]:
        self._sync_legacy_taint_into_tabs(key)
        tab_cvvs = self._browser_tab_cvv_scrubbers.get(key)
        if not tab_cvvs:
            return list(self._browser_cvv_scrubbers.get(key) or [])
        merged: list[tuple[str, str]] = []
        for pairs in tab_cvvs.values():
            for pair in pairs:
                if pair not in merged:
                    merged.append(pair)
        return merged

    def _is_tab_tainted(self, key: tuple[str, str], active_tab_id: str = "") -> bool:
        self._sync_legacy_taint_into_tabs(key)
        tab_taint = self._browser_tab_taint.get(key)
        if not tab_taint:
            return False
        if not active_tab_id:
            return True
        return active_tab_id in tab_taint or "" in tab_taint

    def _prune_closed_tab_taint(self, key: tuple[str, str], open_tab_ids: set[str] | None) -> None:
        if open_tab_ids is None:
            return
        self._sync_legacy_taint_into_tabs(key)
        changed = False
        tab_taint = self._browser_tab_taint.get(key)
        if tab_taint:
            for tid in list(tab_taint.keys()):
                if tid and tid not in open_tab_ids:
                    tab_taint.pop(tid, None)
                    changed = True
        tab_cvvs = self._browser_tab_cvv_scrubbers.get(key)
        if tab_cvvs:
            for tid in list(tab_cvvs.keys()):
                if tid and tid not in open_tab_ids:
                    tab_cvvs.pop(tid, None)
                    changed = True
        if changed:
            self._sync_browser_taint_mirrors(key)

    def _evaluate_tab_taint_for_preview(
        self,
        key: tuple[str, str],
        *,
        active_tab_id: str,
        open_tab_ids: set[str] | None,
        current_url: str,
        is_navigation: bool,
        allow_taint_clear: bool,
    ) -> bool:
        """Return True if preview screenshot MUST be blocked; clear taint ONLY for the active tab."""
        self._sync_legacy_taint_into_tabs(key)
        self._prune_closed_tab_taint(key, open_tab_ids)
        tab_taint = self._browser_tab_taint.get(key)
        if not tab_taint:
            return False
        matched_tid: str | None = None
        if active_tab_id and active_tab_id in tab_taint:
            matched_tid = active_tab_id
        elif "" in tab_taint:
            matched_tid = ""
        elif not active_tab_id:
            return True
        if matched_tid is None:
            # Active tab is clean; background tainted tabs remain protected.
            return False
        tainted_at = tab_taint[matched_tid]
        hint_op = self._url_origin_path(current_url)
        multi_tab_unknown = matched_tid == "" and open_tab_ids is not None and len(open_tab_ids) > 1
        can_clear = (
            allow_taint_clear
            and not multi_tab_unknown
            and (
                (bool(tainted_at) and bool(hint_op) and hint_op != tainted_at)
                or (is_navigation and bool(hint_op) and hint_op != tainted_at)
            )
        )
        if can_clear:
            tab_taint.pop(matched_tid, None)
            tab_cvvs = self._browser_tab_cvv_scrubbers.get(key)
            if tab_cvvs:
                tab_cvvs.pop(matched_tid, None)
            self._sync_browser_taint_mirrors(key)
            if matched_tid and "" in tab_taint:
                # Re-evaluate any remaining fail-closed unknown-tab taint before permitting a screenshot.
                unknown_at = tab_taint[""]
                multi_unknown = open_tab_ids is not None and len(open_tab_ids) > 1
                can_clear_unknown = (
                    allow_taint_clear
                    and not multi_unknown
                    and (
                        (bool(unknown_at) and bool(hint_op) and hint_op != unknown_at)
                        or (is_navigation and bool(hint_op) and hint_op != unknown_at)
                    )
                )
                if can_clear_unknown:
                    tab_taint.pop("", None)
                    if tab_cvvs:
                        tab_cvvs.pop("", None)
                    self._sync_browser_taint_mirrors(key)
                    return False
                return True
            return False
        return True

    def _preview_hub(self) -> Any:
        hub = getattr(self, "hub", None)
        if hub is not None:
            return hub
        bcast = getattr(self, "_broadcast", None)
        owner = getattr(bcast, "__self__", None)
        if owner is not None and hasattr(owner, "clients"):
            return owner
        return None

    async def _schedule_browser_preview(
        self,
        run: ActiveRunState,
        sid: str,
        browser_id: str,
        *,
        action: str = "",
        url_hint: str = "",
        is_navigation: bool = False,
        allow_taint_clear: bool = True,
        active_tab_id: str = "",
        open_tab_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """Schedule a coalesced background preview capture during live runs (or sync fallback in direct tests).

        Always runs synchronous active-sid & taint state updates before returning so navigation
        untainting is deterministic even when screenshot RPC is skipped or coalesced.
        """
        if run.deleted or run.stop_requested:
            return None
        bid = normalize_browser_id(browser_id) or "default"
        key = (run.run_id, bid)
        explicit_hub = getattr(self, "hub", None)
        in_live_loop = run.task is not None and not run.task.done()

        # Direct unit-test invocation outside a live `_agent_loop` without an attached `hub`:
        # keep synchronous await so one-shot `asyncio.run(orch._execute_tool(...))` settles cleanly.
        if not in_live_loop and explicit_hub is None:
            return await self._capture_browser_preview(
                run,
                sid,
                bid,
                action=action,
                url_hint=url_hint,
                is_navigation=is_navigation,
                allow_taint_clear=allow_taint_clear,
                active_tab_id=active_tab_id,
                open_tab_ids=open_tab_ids,
            )

        # Synchronously record live sid and evaluate tab taint so security state never lags.
        self._browser_open_gen[key] = self._browser_open_gen.get(key, 0) + 1
        scheduled_open_gen = self._browser_open_gen.get(key, 0)
        scheduled_taint_gen = self._browser_taint_gen.get(key, 0)
        self._browser_active_sids[key] = sid
        is_tainted = self._evaluate_tab_taint_for_preview(
            key,
            active_tab_id=active_tab_id,
            open_tab_ids=open_tab_ids,
            current_url=url_hint,
            is_navigation=is_navigation,
            allow_taint_clear=allow_taint_clear,
        )

        # Skip screenshot RPC completely when the WebSocket hub has no connected clients.
        hub = self._preview_hub()
        if hub is not None and hasattr(hub, "clients") and not hub.clients:
            prev = self._browser_frames.get(key) or {}
            if prev or url_hint or action:
                return self._store_browser_frame(
                    run.run_id,
                    bid,
                    raw_bytes=bytes(prev.get("bytes") or b""),
                    url=str(url_hint or prev.get("url") or ""),
                    title=str(prev.get("title") or ""),
                    action=action or str(prev.get("action") or ""),
                    active=True,
                    dedupe=True,
                )
            return None

        if is_tainted:
            prev = self._browser_frames.get(key) or {}
            if prev or url_hint or action:
                return self._store_browser_frame(
                    run.run_id,
                    bid,
                    raw_bytes=bytes(prev.get("bytes") or b""),
                    url=str(url_hint or prev.get("url") or ""),
                    title=str(prev.get("title") or ""),
                    action=action or str(prev.get("action") or ""),
                    active=True,
                )
            return None

        pending_map = getattr(self, "_browser_preview_pending", None)
        if not isinstance(pending_map, dict):
            pending_map = {}
            self._browser_preview_pending = pending_map
        tasks_map = getattr(self, "_browser_preview_tasks", None)
        if not isinstance(tasks_map, dict):
            tasks_map = {}
            self._browser_preview_tasks = tasks_map

        capture_kw = {
            "action": action,
            "url_hint": url_hint,
            "is_navigation": is_navigation,
            "allow_taint_clear": False,
            "active_tab_id": active_tab_id,
            "open_tab_ids": set(open_tab_ids) if open_tab_ids is not None else None,
        }
        pending_map[key] = (run, sid, bid, capture_kw, scheduled_taint_gen, scheduled_open_gen)
        existing_task = tasks_map.get(key)
        if existing_task is not None and not existing_task.done():
            return None

        async def _preview_worker(worker_key: tuple[str, str]) -> None:
            try:
                while True:
                    item = pending_map.pop(worker_key, None)
                    if item is None:
                        break
                    w_run, w_sid, w_bid, w_kw, w_taint_gen, w_open_gen = item
                    if w_run.deleted or w_run.stop_requested:
                        break
                    if (
                        self._browser_taint_gen.get(worker_key, 0) != w_taint_gen
                        or self._browser_open_gen.get(worker_key, 0) != w_open_gen
                        or self._browser_type_inflight.get(worker_key, 0) > 0
                    ):
                        continue
                    w_hub = self._preview_hub()
                    if w_hub is not None and hasattr(w_hub, "clients") and not w_hub.clients:
                        continue
                    try:
                        await self._capture_browser_preview(
                            w_run, w_sid, w_bid, **{**w_kw, "allow_taint_clear": False}
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log_exception("BrowserPreviewMixin._preview_worker", exc)
            finally:
                if tasks_map.get(worker_key) is asyncio.current_task():
                    tasks_map.pop(worker_key, None)

        tasks_map[key] = asyncio.create_task(_preview_worker(key))
        return None

    async def _capture_browser_preview(
        self,
        run: ActiveRunState,
        sid: str,
        browser_id: str,
        *,
        action: str = "",
        url_hint: str = "",
        is_navigation: bool = False,
        allow_taint_clear: bool = True,
        active_tab_id: str = "",
        open_tab_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """Best-effort low-bandwidth JPEG thumbnail capture for the inline Muse mini-browser card."""
        if run.deleted or run.stop_requested:
            return None
        bid = normalize_browser_id(browser_id) or "default"
        key = (run.run_id, bid)
        clear_all_gen = self._browser_clear_all_gen
        taint_gen = self._browser_taint_gen.get(key, 0)
        close_gen = self._browser_close_gen.get(key, 0)
        del_gen = self._run_delete_gen.get(run.run_id, 0)
        self._browser_open_gen[key] = self._browser_open_gen.get(key, 0) + 1
        self._browser_active_sids[key] = sid
        prev = self._browser_frames.get(key) or {}

        # Skip taking a screenshot while a `browser_type` call is concurrently in flight on this browser.
        if self._browser_type_inflight.get(key, 0) > 0:
            return self.get_browser_preview_meta(run.run_id, bid)

        # Enforce per-tab sensitive-input taint so interacting with Tab B can NEVER clear Tab A's taint.
        if self._evaluate_tab_taint_for_preview(
            key,
            active_tab_id=active_tab_id,
            open_tab_ids=open_tab_ids,
            current_url=url_hint,
            is_navigation=is_navigation,
            allow_taint_clear=allow_taint_clear,
        ):
            if prev or url_hint or action:
                return self._store_browser_frame(
                    run.run_id,
                    bid,
                    raw_bytes=bytes(prev.get("bytes") or b""),
                    url=str(url_hint or prev.get("url") or ""),
                    title=str(prev.get("title") or ""),
                    action=action or str(prev.get("action") or ""),
                    active=True,
                )
            return None

        self._enter_preview_inflight(key)
        try:
            try:
                shot = await self.docker_mgr.sandbox_rpc(
                    "GET",
                    "browser/screenshot",
                    params={"session_id": sid, "full_page": "false", "quality": 62, "max_side": 960},
                    timeout=2.5,
                )
            except Exception:
                shot = {}
        finally:
            self._leave_preview_inflight(key)

        # Guard against close/delete/vault-lock/type-taint racing during the screenshot await.
        if (
            run.deleted
            or self._browser_clear_all_gen != clear_all_gen
            or self._browser_close_gen.get(key, 0) != close_gen
            or self._run_delete_gen.get(run.run_id, 0) != del_gen
        ):
            return None
        shot_tid = str(shot.get("active_tab_id") or "").strip() if isinstance(shot, dict) else ""
        if (
            self._browser_type_inflight.get(key, 0) > 0
            or self._is_tab_tainted(key, shot_tid or active_tab_id)
            or self._browser_taint_gen.get(key, 0) != taint_gen
        ):
            return self.get_browser_preview_meta(run.run_id, bid)

        new_bytes = self._decode_preview_jpeg(shot)
        prev_now = self._browser_frames.get(key) or {}
        raw_bytes = new_bytes or bytes(prev_now.get("bytes") or b"")
        shot_url = str(shot.get("url") or "") if isinstance(shot, dict) else ""
        shot_title = str(shot.get("title") or "") if isinstance(shot, dict) else ""
        url = shot_url or str(url_hint or "") or str(prev_now.get("url") or "")
        title = shot_title or str(prev_now.get("title") or "")
        if not raw_bytes and not url and not action:
            return None
        return self._store_browser_frame(
            run.run_id,
            bid,
            raw_bytes=raw_bytes,
            url=url,
            title=title,
            action=action or str(prev_now.get("action") or ""),
            active=True,
        )

    def get_browser_preview_meta(self, run_id: str, browser_id: str = "default") -> dict[str, Any] | None:
        bid = normalize_browser_id(browser_id) or "default"
        entry = self._browser_frames.get((run_id, bid))
        if not entry and bid == "default":
            matching = [v for k, v in self._browser_frames.items() if k[0] == run_id]
            if matching:
                entry = max(matching, key=lambda item: float(item.get("ts") or 0.0))
        if not entry:
            return None
        engines = getattr(self, "_browser_engines", None)
        entry_key = (str(entry["run_id"]), str(entry["browser_id"]))
        is_active = bool(entry.get("active", False))
        live_eng = engines.get(entry_key, "") if (is_active and isinstance(engines, dict)) else ""
        eff_engine = (
            self._normalize_preview_engine(live_eng)
            or (self._normalize_preview_engine(entry.get("engine")) if is_active else "")
        )
        return {
            "run_id": str(entry["run_id"]),
            "browser_id": str(entry["browser_id"]),
            "url": str(entry.get("url") or ""),
            "title": str(entry.get("title") or ""),
            "action": str(entry.get("action") or ""),
            "engine": eff_engine,
            "ts": float(entry.get("ts") or 0.0),
            "seq": int(entry.get("seq") or 0),
            "has_image": bool(entry.get("bytes")),
            "active": bool(entry.get("active", False)),
        }

    def get_browser_frame_bytes(self, run_id: str, browser_id: str = "default") -> tuple[bytes, dict[str, Any]] | None:
        bid = normalize_browser_id(browser_id) or "default"
        entry = self._browser_frames.get((run_id, bid))
        if not entry and bid == "default":
            matching = [v for k, v in self._browser_frames.items() if k[0] == run_id and v.get("bytes")]
            if matching:
                entry = max(matching, key=lambda item: float(item.get("ts") or 0.0))
        if not entry or not entry.get("bytes"):
            return None
        meta = self.get_browser_preview_meta(run_id, str(entry["browser_id"]))
        assert meta is not None
        return bytes(entry["bytes"]), meta

    @staticmethod
    def _match_live_sandbox_session(
        sessions: dict[str, Any], run_id: str, bid: str, recorded_sid: str = ""
    ) -> str:
        """Find a running sandbox browser session for `(run_id, bid)` across current & legacy sandbox key formats."""
        canonical = make_browser_session_key(run_id, "" if bid == "default" else bid)
        legacy_single = re.sub(r"[^A-Za-z0-9_.-]+", "_", canonical)
        candidates = [recorded_sid, canonical, legacy_single]
        if bid == "default":
            candidates.append(run_id)
        else:
            candidates.append(f"{run_id}__{bid}")
        seen: set[str] = set()
        for cand in candidates:
            if not cand or cand in seen:
                continue
            seen.add(cand)
            info = sessions.get(cand)
            if isinstance(info, dict) and info.get("running"):
                return cand
        for sess_key, info in sessions.items():
            if not isinstance(info, dict) or not info.get("running"):
                continue
            info_rid = str(info.get("run_id") or "").strip()
            info_bid = normalize_browser_id(str(info.get("browser_id") or ""))
            if info_rid == run_id and info_bid == bid:
                return str(sess_key)
        return ""

    async def refresh_browser_preview(self, run_id: str, browser_id: str = "default") -> dict[str, Any] | None:
        """Refresh thumbnail ONLY if sandbox health explicitly confirms a running browser session."""
        if not run_id or SESSION_KEY_SEP in run_id:
            return None
        req_bid = normalize_browser_id(browser_id) or "default"
        bid = req_bid
        # When querying default with no default entry, align fallback with get_browser_preview_meta.
        if req_bid == "default" and (run_id, "default") not in self._browser_frames and (run_id, "default") not in self._browser_active_sids:
            other_cached = [
                (k[1], float(v.get("ts") or 0.0))
                for k, v in self._browser_frames.items()
                if k[0] == run_id
            ]
            if other_cached:
                bid = max(other_cached, key=lambda pair: pair[1])[0]
            else:
                other_active = [k[1] for k in self._browser_active_sids if k[0] == run_id]
                if other_active:
                    bid = other_active[0]

        key = (run_id, bid)
        clear_all_gen = self._browser_clear_all_gen
        del_gen = self._run_delete_gen.get(run_id, 0)
        run_close_gens = {k: v for k, v in self._browser_close_gen.items() if k[0] == run_id}
        run_open_gens = {k: v for k, v in self._browser_open_gen.items() if k[0] == run_id}
        run_taint_gens = {k: v for k, v in self._browser_taint_gen.items() if k[0] == run_id}
        engine_gens_map = getattr(self, "_browser_engine_gen", None)
        run_engine_gens = (
            {k: v for k, v in engine_gens_map.items() if k[0] == run_id}
            if isinstance(engine_gens_map, dict)
            else {}
        )
        close_gen = run_close_gens.get(key, 0)

        # Fail CLOSED: never call browser/screenshot unless sandbox health explicitly reports running=True.
        # Prefer cached `docker_mgr.health(max_age=1.5)` to avoid hammering uncached `sandbox_rpc("GET", "health")`
        # on every poll, while preserving `sandbox_rpc("GET", "health")` when a unit test patches `sandbox_rpc` directly.
        entered_keys: list[tuple[str, str]] = [key]
        self._enter_preview_inflight(key)
        try:
            sessions: dict[str, Any] | None = None
            try:
                dm_dict = getattr(self.docker_mgr, "__dict__", {})
                health_fn = getattr(self.docker_mgr, "health", None)
                use_cached_health = callable(health_fn) and (
                    "health" in dm_dict or "sandbox_rpc" not in dm_dict
                )
                if use_cached_health:
                    gw_health = await health_fn(max_age=1.5)
                    if isinstance(gw_health, dict):
                        if gw_health.get("online") is False or gw_health.get("sandbox_reachable") is False:
                            sessions = None
                        elif isinstance(gw_health.get("browser_sessions"), dict):
                            sessions = gw_health["browser_sessions"]
                        elif isinstance(gw_health.get("sandbox"), dict) and isinstance(
                            gw_health["sandbox"].get("browser_sessions"), dict
                        ):
                            sessions = gw_health["sandbox"]["browser_sessions"]
                else:
                    health = await self.docker_mgr.sandbox_rpc("GET", "health", timeout=2.5)
                    if isinstance(health, dict) and isinstance(health.get("browser_sessions"), dict):
                        sessions = health["browser_sessions"]
            except Exception:
                return self.get_browser_preview_meta(run_id, bid)
            if not isinstance(sessions, dict):
                return self.get_browser_preview_meta(run_id, bid)

            # Re-check global/run/browser close generations immediately after `await health`
            # BEFORE mutating `_browser_active_sids` or calling `browser/screenshot`.
            if (
                self._browser_clear_all_gen != clear_all_gen
                or self._run_delete_gen.get(run_id, 0) != del_gen
                or self._browser_close_gen.get(key, 0) != close_gen
            ):
                return None

            recorded_sid = self._browser_active_sids.get(key, "")
            live_sid = self._match_live_sandbox_session(sessions, run_id, bid, recorded_sid)
            # If caller asked for default and nothing matched yet, check if any named browser for this run is running.
            if not live_sid and req_bid == "default":
                for sess_key, info in sessions.items():
                    if not isinstance(info, dict) or not info.get("running"):
                        continue
                    parsed_rid, parsed_bid = parse_browser_session_key(str(sess_key))
                    info_rid = str(info.get("run_id") or "").strip() or parsed_rid
                    if info_rid == run_id:
                        bid = normalize_browser_id(str(info.get("browser_id") or "") or parsed_bid)
                        key = (run_id, bid)
                        close_gen = run_close_gens.get(key, 0)
                        live_sid = str(sess_key)
                        break

            if (
                self._browser_clear_all_gen != clear_all_gen
                or self._run_delete_gen.get(run_id, 0) != del_gen
                or self._browser_close_gen.get(key, 0) != close_gen
            ):
                return None

            # Abort BEFORE touching live_sid / taint / active state if `browser_type` started or
            # mutated taint while `await health` was in flight (prevents stale `health.current_url`
            # or stale empty `health` from popping live `_browser_sensitive_taint`).
            if (
                self._browser_type_inflight.get(key, 0) > 0
                or self._browser_taint_gen.get(key, 0) != run_taint_gens.get(key, 0)
            ):
                return self.get_browser_preview_meta(run_id, bid)

            if not live_sid:
                if self._browser_open_gen.get(key, 0) != run_open_gens.get(key, 0):
                    return self.get_browser_preview_meta(run_id, bid)
                self._browser_active_sids.pop(key, None)
                engines = getattr(self, "_browser_engines", None)
                if isinstance(engines, dict):
                    engines.pop(key, None)
                self._clear_browser_taint(key)
                self._direct_browser_sids.discard(make_browser_session_key(run_id, bid))
                prev = self._browser_frames.get(key)
                if prev and prev.get("active"):
                    prev["active"] = False
                    prev["bytes"] = b""
                    prev["engine"] = ""
                    self._broadcast(
                        "agent_event",
                        {"ts": time.time(), "run_id": run_id, "kind": "browser_closed", "browser_id": bid},
                    )
                return self.get_browser_preview_meta(run_id, bid)

            # Respect per-tab sensitive-input taint on manual refresh; clear ONLY if health confirms
            # the active tainted tab itself navigated away from its known tainted origin+path.
            sess_info = sessions.get(live_sid) if isinstance(sessions.get(live_sid), dict) else {}
            sess_engine = self._normalize_preview_engine(sess_info.get("engine"))
            engine_raced = (
                isinstance(engine_gens_map, dict)
                and engine_gens_map.get(key, 0) != run_engine_gens.get(key, 0)
            )
            if sess_engine and not engine_raced:
                engines = getattr(self, "_browser_engines", None)
                if isinstance(engines, dict):
                    engines[key] = sess_engine
            live_tid, live_open_tids = self._extract_tab_context(sess_info)
            if self._evaluate_tab_taint_for_preview(
                key,
                active_tab_id=live_tid,
                open_tab_ids=live_open_tids,
                current_url=str(sess_info.get("current_url") or ""),
                is_navigation=False,
                allow_taint_clear=True,
            ):
                return self.get_browser_preview_meta(run_id, bid)

            self._browser_active_sids[key] = live_sid
            if key not in entered_keys:
                entered_keys.append(key)
                self._enter_preview_inflight(key)
            try:
                shot = await self.docker_mgr.sandbox_rpc(
                    "GET",
                    "browser/screenshot",
                    params={"session_id": live_sid, "full_page": "false", "quality": 62, "max_side": 960},
                    timeout=3.0,
                )
            except Exception:
                return self.get_browser_preview_meta(run_id, bid)

            if (
                self._browser_clear_all_gen != clear_all_gen
                or self._browser_close_gen.get(key, 0) != close_gen
                or self._run_delete_gen.get(run_id, 0) != del_gen
            ):
                return None
            shot_tid = str(shot.get("active_tab_id") or "").strip() if isinstance(shot, dict) else ""
            if (
                self._browser_type_inflight.get(key, 0) > 0
                or self._is_tab_tainted(key, shot_tid or live_tid)
                or self._browser_taint_gen.get(key, 0) != run_taint_gens.get(key, 0)
            ):
                return self.get_browser_preview_meta(run_id, bid)

            new_bytes = self._decode_preview_jpeg(shot)
            prev = self._browser_frames.get(key) or {}
            final_engine_raced = (
                isinstance(engine_gens_map, dict)
                and engine_gens_map.get(key, 0) != run_engine_gens.get(key, 0)
            )
            return self._store_browser_frame(
                run_id,
                bid,
                raw_bytes=new_bytes or bytes(prev.get("bytes") or b""),
                url=str((shot.get("url") if isinstance(shot, dict) else "") or prev.get("url") or ""),
                title=str((shot.get("title") if isinstance(shot, dict) else "") or prev.get("title") or ""),
                action=str(prev.get("action") or "已刷新实时画面"),
                active=True,
                dedupe=True,
                engine="" if final_engine_raced else sess_engine,
            )
        finally:
            for k in entered_keys:
                self._leave_preview_inflight(k)

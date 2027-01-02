"""Proxy, protocol HTTP, and interactive browser tool handlers."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..log_utils import log_exception
from ..orchestrator_models import (
    ActiveRunState,
    _find_vault_handles,
    _mask_typed_snapshot_target,
    _scrub_cvv_values,
)
from ..state_db import redact_secret_values

if TYPE_CHECKING:
    from ..agent_orchestrator import AgentOrchestrator
    from . import ToolExecContext, ToolHandler


_STATIC_DOWNLOAD_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".js",
        ".mjs",
        ".cjs",
        ".css",
        ".wasm",
        ".map",
        ".apk",
        ".ipa",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".xz",
        ".7z",
        ".rar",
        ".bin",
        ".exe",
        ".dmg",
        ".msi",
        ".pkg",
        ".deb",
        ".rpm",
        ".so",
        ".dll",
        ".dylib",
        ".jar",
        ".whl",
        ".pdf",
        ".mp4",
        ".webm",
        ".mp3",
        ".wav",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".svg",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
    }
)


def _should_route_protocol_direct(args: dict[str, Any], settings: dict[str, Any]) -> tuple[bool, str]:
    """Decide whether `protocol_http_request` should route via host direct egress (0 paid proxy bytes)."""
    if "use_active_proxy" in args and args["use_active_proxy"] is not None:
        if bool(args["use_active_proxy"]):
            return False, "explicit_proxy"
        return True, "explicit_direct"
    if bool(settings.get("proxy_direct_downloads", True)):
        if str(args.get("save_to_path") or "").strip():
            return True, "file_download"
        method = str(args.get("method") or "GET").strip().upper()
        if method in ("GET", "HEAD"):
            raw_headers = args.get("headers") if isinstance(args.get("headers"), dict) else {}
            has_auth_hdr = any(
                str(k or "").strip().lower() in ("authorization", "cookie")
                and str(v or "").strip() != ""
                for k, v in raw_headers.items()
            )
            raw_cookies = args.get("cookies") if isinstance(args.get("cookies"), dict) else {}
            has_body = bool(args.get("body")) or args.get("json_body") is not None
            if not has_auth_hdr and not raw_cookies and not has_body:
                url_path = (urlsplit(str(args.get("url") or "")).path or "").strip().lower()
                basename = url_path.rsplit("/", 1)[-1]
                if "." in basename:
                    ext = "." + basename.rsplit(".", 1)[-1]
                    if ext in _STATIC_DOWNLOAD_EXTENSIONS:
                        return True, "static_asset"
    return False, "default_proxy"


async def _handle_proxy_allocate_slot(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    slot_id = orch.get_slot_id_for_session(sid, run_id=run.run_id)
    res = await orch.docker_mgr.allocate_working_slot(
        slot_id=slot_id,
        region=str(args.get("region") or ""),
        sticky_session=str(args.get("sticky_session") or ""),
        owner_run_id=run.run_id,
        session_key=sid,
    )
    slot_info = res.get("slot") or {}
    run.proxy_slots[sid] = slot_info
    if slot_info:
        orch._direct_browser_sids.discard(sid)
        if (run.run_id, bid) in orch._browser_active_sids or sid in run.browser_slots:
            run.browser_slots[sid] = slot_info
            orch._session_slot_info[sid] = dict(slot_info)
    if bid == "default" or not run.active_slot:
        run.active_slot = slot_info
    return {**res, "browser_id": bid, "session_id": sid}


async def _handle_protocol_http_request(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    name = ctx.name
    had_vault_handle = ctx.had_vault_handle
    cvv_used_pairs = ctx.cvv_used_pairs

    settings = orch.store.get_settings()
    route_direct, egress_reason = _should_route_protocol_direct(args, settings)
    req_timeout = min(max(float(args.get("timeout_sec") or 25.0) + 15.0, 20.0), 140.0)

    def _build_protocol_body(px_url: str) -> dict[str, Any]:
        return {
            "session_id": sid,
            "run_id": run.run_id,
            "browser_id": "" if bid == "default" else bid,
            "method": str(args.get("method") or "GET"),
            "url": str(args["url"]),
            "headers": args.get("headers") if isinstance(args.get("headers"), dict) else {},
            "params": args.get("params") if isinstance(args.get("params"), dict) else {},
            "json_body": args.get("json_body"),
            "body": args.get("body"),
            "cookies": args.get("cookies") if isinstance(args.get("cookies"), dict) else {},
            "reset_cookies": bool(args.get("reset_cookies", False)),
            "proxy_url": px_url,
            "follow_redirects": bool(args.get("follow_redirects", True)),
            "save_to_path": str(args.get("save_to_path") or ""),
            "timeout_sec": float(args.get("timeout_sec") or 25.0),
        }

    def _existing_session_slot() -> dict[str, Any]:
        cand = (
            run.proxy_slots.get(sid)
            or run.browser_slots.get(sid)
            or orch._session_slot_info.get(sid)
            or (run.active_slot if bid == "default" else {})
        )
        return cand if isinstance(cand, dict) else {}

    def _has_usable_proxy() -> bool:
        ex = _existing_session_slot()
        if ex and ex.get("mode") != "direct_egress" and (ex.get("proxy_url") or ex.get("slot_id")):
            return True
        try:
            proxies_list = orch.store.list_proxies()
        except Exception:
            return False
        return any(
            str(p.get("status") or "unchecked").strip().lower() not in ("error", "failed", "disabled")
            for p in proxies_list
        )

    async def _ensure_protocol_proxy_slot() -> dict[str, Any]:
        slot_id = orch.get_slot_id_for_session(sid, run_id=run.run_id)
        slot = _existing_session_slot()
        if (
            slot
            and slot_id > 0
            and slot.get("slot_id")
            and int(slot.get("slot_id") or 0) != slot_id
        ):
            slot = {}
        if slot and sid not in run.proxy_slots:
            run.proxy_slots[sid] = dict(slot)
        if not slot:
            slot_res = await orch._allocate_slot_compat(
                slot_id=slot_id,
                probe_geoip=False,
                owner_run_id=run.run_id,
                session_key=sid,
            )
            slot = slot_res.get("slot") or {}
            run.proxy_slots[sid] = slot
            if slot and ((run.run_id, bid) in orch._browser_active_sids or sid in run.browser_slots):
                run.browser_slots[sid] = slot
                orch._session_slot_info[sid] = dict(slot)
            if bid == "default" or not run.active_slot:
                run.active_slot = slot
        return slot

    cur_slot: dict[str, Any] = {}
    used_proxy = False
    egress_tag = "proxy"
    egress_reason_out = egress_reason
    res: Any = None

    if route_direct:
        direct_proxy = orch._get_direct_egress_url()
        direct_exc: Exception | None = None
        try:
            res = await orch.docker_mgr.sandbox_rpc(
                "POST",
                "protocol/request",
                json_body=_build_protocol_body(direct_proxy),
                timeout=req_timeout,
            )
        except Exception as exc:
            if run.stop_requested:
                raise asyncio.CancelledError() from exc
            direct_exc = exc

        needs_fallback = False
        if egress_reason in ("file_download", "static_asset"):
            if direct_exc is not None:
                needs_fallback = True
            elif isinstance(res, dict):
                st_code = int(res.get("status_code") or res.get("status") or 0)
                if st_code in (401, 403, 407, 451) or bool(res.get("protocol_blocked_reason")):
                    needs_fallback = True

        if needs_fallback and _has_usable_proxy():
            try:
                cur_slot = await _ensure_protocol_proxy_slot()
                fallback_proxy = cur_slot.get("proxy_url", "")
                res = await orch.docker_mgr.sandbox_rpc(
                    "POST",
                    "protocol/request",
                    json_body=_build_protocol_body(fallback_proxy),
                    timeout=req_timeout,
                )
                direct_exc = None
                used_proxy = True
                egress_tag = "proxy_fallback"
                egress_reason_out = f"{egress_reason}_fallback"
            except Exception as fb_exc:
                if run.stop_requested:
                    raise asyncio.CancelledError() from fb_exc
                if res is None:
                    direct_exc = fb_exc

        if direct_exc is not None:
            if not cvv_used_pairs and not had_vault_handle:
                raise direct_exc
            err_out = orch._classify_tool_error(name, direct_exc)
            if cvv_used_pairs:
                err_out = _scrub_cvv_values(err_out, cvv_used_pairs)
            red_pairs = orch._collect_redaction_pairs(run)
            if red_pairs:
                err_out = redact_secret_values(err_out, red_pairs)
            return err_out

        if not used_proxy:
            egress_tag = "direct_host"
    else:
        cur_slot = await _ensure_protocol_proxy_slot()
        proxy_url = cur_slot.get("proxy_url", "")
        used_proxy = True
        egress_tag = "proxy"
        try:
            res = await orch.docker_mgr.sandbox_rpc(
                "POST",
                "protocol/request",
                json_body=_build_protocol_body(proxy_url),
                timeout=req_timeout,
            )
        except Exception as exc:
            if run.stop_requested:
                raise asyncio.CancelledError() from exc
            if not cvv_used_pairs and not had_vault_handle:
                raise
            err_out = orch._classify_tool_error(name, exc)
            if cvv_used_pairs:
                err_out = _scrub_cvv_values(err_out, cvv_used_pairs)
            red_pairs = orch._collect_redaction_pairs(run)
            if red_pairs:
                err_out = redact_secret_values(err_out, red_pairs)
            return err_out

    out = {**(res if isinstance(res, dict) else {}), "browser_id": bid, "egress": egress_tag}
    if egress_tag != "proxy":
        out["egress_reason"] = egress_reason_out
    if used_proxy and isinstance(cur_slot, dict) and cur_slot.get("key_id"):
        try:
            req_host = (urlsplit(str(args.get("url") or "")).hostname or "").strip().lower()
            st_code = int(res.get("status_code") or res.get("status") or 0) if isinstance(res, dict) else 0
            if req_host and st_code > 0:
                if 200 <= st_code < 400 and not bool(res.get("challenge_detected")):
                    orch.store.record_site_resource_outcome("proxy", str(cur_slot["key_id"]), req_host, ok=True)
                elif st_code in (403, 429, 503) and (bool(res.get("challenge_detected")) or st_code == 429):
                    orch.store.record_site_resource_outcome(
                        "proxy", str(cur_slot["key_id"]), req_host, ok=False, reason=f"http_{st_code}"
                    )
        except Exception:
            pass
    if cvv_used_pairs:
        if "json" in out:
            out["json"] = _scrub_cvv_values(out["json"], cvv_used_pairs, scrub_ints=True)
        out = _scrub_cvv_values(out, cvv_used_pairs, scrub_ints=False)
    return out


async def _handle_browser_open_session(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    reset = bool(args.get("reset", False))
    raw_engine = str(args.get("browser_engine") or "").strip().lower()
    if not raw_engine:
        task_pol = (getattr(run, "usage_totals", {}) or {}).get("task_policy") or {}
        raw_engine = str(task_pol.get("browser_engine") or "").strip().lower()
    if raw_engine not in ("chrome", "firefox"):
        raw_engine = str(orch.store.get_settings().get("default_browser_engine") or "firefox").strip().lower()
    if raw_engine not in ("chrome", "firefox"):
        raw_engine = "firefox"

    task_pol = (getattr(run, "usage_totals", {}) or {}).get("task_policy") or {}
    req_profile_id = str(args.get("profile_id") or "").strip() or str(task_pol.get("browser_profile_id") or "").strip()
    loaded_profile: dict[str, Any] | None = None
    if req_profile_id:
        loaded_profile = orch.store.get_browser_profile(req_profile_id, include_state=True)
        if not loaded_profile:
            return {"ok": False, "error": f"未找到浏览器环境档案：{req_profile_id}"}
        try:
            from ..browser_profiles_service import mark_profile_used

            mark_profile_used(orch.store, req_profile_id)
        except Exception:
            pass
        if not str(args.get("browser_engine") or "").strip() and not str(task_pol.get("browser_engine") or "").strip():
            prof_engine = str(loaded_profile.get("engine") or "").strip().lower()
            if prof_engine in ("chrome", "firefox"):
                raw_engine = prof_engine
            elif prof_engine == "camoucat":
                raw_engine = "firefox"
    if "use_active_proxy" in args:
        use_proxy = bool(args.get("use_active_proxy"))
    elif sid in orch._direct_browser_sids and not reset:
        # Preserve an explicitly started direct (no-proxy) browser unless caller enables proxy or resets.
        use_proxy = False
    else:
        use_proxy = True
    cur_slot: dict[str, Any] = {}
    reused_existing_slot = False
    if use_proxy:
        slot_id = orch.get_slot_id_for_session(sid, run_id=run.run_id)
        orch._direct_browser_sids.discard(sid)
        cur_slot = (
            run.browser_slots.get(sid)
            or run.proxy_slots.get(sid)
            or orch._session_slot_info.get(sid)
            or (run.active_slot if bid == "default" else {})
        )
        if (
            isinstance(cur_slot, dict)
            and slot_id > 0
            and cur_slot.get("slot_id")
            and int(cur_slot.get("slot_id") or 0) != slot_id
        ):
            cur_slot = {}
        if cur_slot:
            reused_existing_slot = True
        if cur_slot and sid not in run.browser_slots:
            run.browser_slots[sid] = dict(cur_slot)
        if cur_slot:
            run.proxy_slots[sid] = dict(cur_slot)
            orch._session_slot_info[sid] = dict(cur_slot)
        if not cur_slot:
            prof_reg = str((loaded_profile or {}).get("proxy_region") or "").strip()
            alloc_kw: dict[str, Any] = {
                "slot_id": slot_id,
                "owner_run_id": run.run_id,
                "session_key": sid,
            }
            if prof_reg and prof_reg != "any":
                alloc_kw["region"] = prof_reg
            slot_res = await orch.docker_mgr.allocate_working_slot(**alloc_kw)
            cur_slot = slot_res.get("slot") or {}
            run.browser_slots[sid] = cur_slot
            run.proxy_slots[sid] = cur_slot
            if cur_slot:
                orch._session_slot_info[sid] = dict(cur_slot)
            if bid == "default" or not run.active_slot:
                run.active_slot = cur_slot
        elif isinstance(cur_slot, dict) and reused_existing_slot:
            probe_sid = int(cur_slot.get("slot_id") or 0)
            cur_geo = cur_slot.get("geo_profile") if isinstance(cur_slot.get("geo_profile"), dict) else {}
            if (
                probe_sid > 0
                and not str(cur_geo.get("ip") or "").strip()
                and not cur_slot.get("_geo_probed")
            ):
                try:
                    probe_res = await orch.docker_mgr.gateway_request(
                        "POST", f"slots/{probe_sid}/probe", timeout=20.0
                    )
                    probed_geo: dict[str, Any] = {}
                    if isinstance(probe_res, dict):
                        if isinstance(probe_res.get("geo_profile"), dict) and probe_res.get("geo_profile"):
                            probed_geo = dict(probe_res["geo_profile"])
                        elif isinstance((probe_res.get("slot") or {}).get("geo_profile"), dict):
                            probed_geo = dict(probe_res["slot"]["geo_profile"])
                    cur_slot = {**cur_slot, "_geo_probed": True}
                    if probed_geo:
                        cur_slot["geo_profile"] = probed_geo
                    run.browser_slots[sid] = cur_slot
                    run.proxy_slots[sid] = cur_slot
                    orch._session_slot_info[sid] = dict(cur_slot)
                    if bid == "default" or (
                        isinstance(run.active_slot, dict)
                        and int(run.active_slot.get("slot_id") or 0) == probe_sid
                    ):
                        run.active_slot = cur_slot
                except Exception as exc:
                    log_exception("browser_open_session: lazy geoip probe", exc)
    else:
        orch.register_direct_browser(sid, run_id=run.run_id, browser_id=bid)
    proxy_url = cur_slot.get("proxy_url", "") if use_proxy else ""
    geo_profile = dict(cur_slot.get("geo_profile") or {}) if use_proxy else {}
    if loaded_profile:
        profile_filled_geo = False
        if loaded_profile.get("locale") and not geo_profile.get("locale"):
            geo_profile["locale"] = loaded_profile["locale"]
            profile_filled_geo = True
        if loaded_profile.get("timezone") and not geo_profile.get("timezone"):
            geo_profile["timezone"] = loaded_profile["timezone"]
            profile_filled_geo = True
        if profile_filled_geo and not str(geo_profile.get("ip") or "").strip():
            geo_profile.setdefault("source", "profile")
    orch.mark_browser_opened(run.run_id, bid)
    settings = orch.store.get_settings()
    block_trackers_val = (
        args.get("block_trackers")
        if args.get("block_trackers") is not None
        else settings.get("proxy_block_trackers", False)
    )
    start_body: dict[str, Any] = {
        "session_id": sid,
        "run_id": run.run_id,
        "browser_id": "" if bid == "default" else bid,
        "proxy_url": proxy_url,
        "geo_profile": geo_profile,
        "capture_id": str(args.get("capture_id") or f"{run.run_id}_{bid}"),
        "block_heavy_media": bool(
            args.get("block_heavy_media", settings.get("block_heavy_media_default", False))
        ),
        "block_trackers": bool(block_trackers_val),
        "reset": reset,
        "browser_engine": raw_engine,
    }
    if use_proxy and bool(settings.get("proxy_direct_downloads", True)):
        direct_egress_url = orch._get_direct_egress_url()
        if direct_egress_url:
            start_body["direct_egress_url"] = direct_egress_url
    if "chromeless" in args and args.get("chromeless") is not None:
        start_body["chromeless"] = bool(args.get("chromeless"))
    if loaded_profile:
        start_body["profile_id"] = loaded_profile["id"]
        start_body["storage_state"] = loaded_profile.get("storage_state") or {"cookies": [], "origins": []}
    raw_ff_prefs = args.get("firefox_user_prefs")
    if raw_ff_prefs is not None:
        if not isinstance(raw_ff_prefs, dict):
            return {"error": "firefox_user_prefs 必须是 JSON 对象"}
        if raw_ff_prefs:
            start_body["firefox_user_prefs"] = dict(raw_ff_prefs)
    raw_camou_cfg = args.get("camou_config")
    if raw_camou_cfg is None and "config" in args:
        raw_camou_cfg = args.get("config")
    if raw_camou_cfg is not None:
        if not isinstance(raw_camou_cfg, dict):
            return {"error": "camou_config 必须是 JSON 对象"}
        if raw_camou_cfg:
            start_body["camou_config"] = dict(raw_camou_cfg)
    raw_fp = args.get("fingerprint")
    if raw_fp is not None:
        if not isinstance(raw_fp, dict):
            return {"error": "fingerprint 必须是 JSON 对象"}
    pinned_fp = (
        loaded_profile.get("fingerprint")
        if (loaded_profile and isinstance(loaded_profile.get("fingerprint"), dict))
        else {}
    )
    merged_fp: dict[str, Any] = dict(pinned_fp)
    if isinstance(raw_fp, dict) and raw_fp:
        merged_fp.update(raw_fp)
    if raw_engine == "chrome" and not str(merged_fp.get("os") or "").strip():
        task_pol = (getattr(run, "usage_totals", {}) or {}).get("task_policy") or {}
        eff_chrome_os = (
            str(task_pol.get("chrome_os") or "").strip().lower()
            or str(settings.get("default_chrome_os") or "windows").strip().lower()
        )
        if eff_chrome_os not in ("windows", "linux", "macos"):
            eff_chrome_os = "windows"
        merged_fp["os"] = eff_chrome_os
    if merged_fp:
        start_body["fingerprint"] = merged_fp
    def _coerce_humanize(raw: Any) -> str | None:
        if isinstance(raw, bool):
            return "balanced" if raw else "off"
        if isinstance(raw, str):
            val = raw.strip().lower()
            if val in ("off", "balanced", "strict"):
                return val
        return None

    # Resolve final effective humanize level (explicit arg > task policy > profile fp >
    # system default > product default 'balanced') and ALWAYS forward it explicitly to
    # the sandbox so clearing a prior task override resets reused sessions back to default.
    task_pol_hz = ((getattr(run, "usage_totals", {}) or {}).get("task_policy") or {}).get("humanize")
    merged_hz = merged_fp.get("humanize") if isinstance(merged_fp, dict) else None
    humanize_val = (
        _coerce_humanize(args.get("humanize"))
        or _coerce_humanize(task_pol_hz)
        or _coerce_humanize(merged_hz)
        or _coerce_humanize(settings.get("humanize_default"))
        or "balanced"
    )
    start_body["humanize"] = humanize_val
    initial_url = str(args.get("initial_url") or "").strip()
    open_label = "正在打开页面" if initial_url else "正在启动浏览器"
    orch._emit_browser_action(run, bid, "browser_open_session", open_label, active=True, url=initial_url)
    final_open_url = initial_url
    final_open_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc(
            "POST",
            "browser/start",
            json_body=start_body,
        )
        reused = bool(isinstance(res, dict) and res.get("reused"))
        actual_sid = str(res.get("session_id") or sid) if isinstance(res, dict) else sid
        actual_engine = str(res.get("engine") or raw_engine) if isinstance(res, dict) else raw_engine
        orch.mark_browser_opened(run.run_id, bid, session_id=actual_sid, engine=actual_engine)
        if not reused:
            orch._clear_browser_taint((run.run_id, bid))
        if initial_url:
            goto_res = await orch.docker_mgr.sandbox_rpc(
                "POST",
                "browser/goto",
                json_body={"session_id": actual_sid, "url": initial_url},
            )
            if bool(args.get("auto_solve_captcha", False)) and isinstance(goto_res, dict) and goto_res.get("human_verification_required"):
                goto_res = await orch._auto_resolve_page_challenge(run, actual_sid, bid, goto_res)
            landed_url = (str(goto_res.get("url") or "") if isinstance(goto_res, dict) else "") or initial_url
            final_open_url = landed_url
            final_open_title = str(goto_res.get("title") or "") if isinstance(goto_res, dict) else ""
            g_tid, g_open_tids = orch._extract_tab_context(goto_res)
            await orch._schedule_browser_preview(
                run,
                actual_sid,
                bid,
                action=f"启动浏览器并打开 {orch._safe_action_url(landed_url, run)}",
                url_hint=landed_url,
                is_navigation=True,
                allow_taint_clear=True,
                active_tab_id=g_tid,
                open_tab_ids=g_open_tids,
            )
            page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
            merged_open = {
                "engine": actual_engine,
                **(res if isinstance(res, dict) else {}),
                **(goto_res if isinstance(goto_res, dict) else {}),
                "browser_id": bid,
                "reused": reused,
            }
            return _scrub_cvv_values(merged_open, page_cvvs) if page_cvvs else merged_open

        res_tid, res_open_tids = orch._extract_tab_context(res)
        final_open_url = str(res.get("current_url") or "") if isinstance(res, dict) else ""
        await orch._schedule_browser_preview(
            run,
            actual_sid,
            bid,
            action="已复用运行中的浏览器" if reused else "已启动受控浏览器",
            url_hint=final_open_url,
            allow_taint_clear=not reused,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
        out = {"engine": actual_engine, **(res if isinstance(res, dict) else {}), "browser_id": bid}
        return _scrub_cvv_values(out, page_cvvs) if page_cvvs else out
    finally:
        orch._emit_browser_action(
            run,
            bid,
            "browser_open_session",
            open_label,
            active=False,
            url=final_open_url,
            title=final_open_title,
        )


async def _handle_browser_close_session(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    res = await orch.docker_mgr.sandbox_rpc(
        "POST",
        "browser/close",
        json_body={"session_id": sid, "run_id": run.run_id, "include_children": False},
    )
    closed_sessions = (
        res.get("closed_sessions")
        if isinstance(res, dict) and isinstance(res.get("closed_sessions"), list)
        else [sid]
    )
    host_reclaimed = await orch.release_browser_resources(
        session_id=sid,
        run_id=run.run_id,
        browser_id=bid,
        include_children=False,
        closed_sessions=closed_sessions,
    )
    merged_reclaimed = dict(res.get("reclaimed") or {}) if isinstance(res, dict) else {}
    merged_reclaimed.update(host_reclaimed)
    return {**(res if isinstance(res, dict) else {}), "reclaimed": merged_reclaimed, "browser_id": bid}


async def _handle_browser_goto(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    new_tab = bool(args.get("new_tab", False))
    tab_id = str(args.get("tab_id") or "").strip()
    goto_body: dict[str, Any] = {"session_id": sid, "url": args["url"]}
    if new_tab:
        goto_body["new_tab"] = True
    if tab_id:
        goto_body["tab_id"] = tab_id
    req_url = str(args.get("url") or "")
    orch._emit_browser_action(run, bid, "browser_goto", "正在打开页面", active=True, url=req_url)
    landed_url = req_url
    landed_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc("POST", "browser/goto", json_body=goto_body)
        if bool(args.get("auto_solve_captcha", False)) and isinstance(res, dict) and res.get("human_verification_required"):
            res = await orch._auto_resolve_page_challenge(run, sid, bid, res)
        landed_url = (str(res.get("url") or "") if isinstance(res, dict) else "") or req_url
        landed_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        can_clear_goto = (not new_tab) and (not tab_id or bool(res_tid))
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action=(
                f"新标签页打开 {orch._safe_action_url(landed_url, run)}"
                if new_tab
                else f"打开页面 {orch._safe_action_url(landed_url, run)}"
            ),
            url_hint=landed_url,
            is_navigation=can_clear_goto,
            allow_taint_clear=can_clear_goto,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res
    finally:
        orch._emit_browser_action(
            run, bid, "browser_goto", "正在打开页面", active=False, url=landed_url, title=landed_title
        )


async def _handle_browser_new_tab(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    tab_url = str(args.get("url") or "").strip()
    switch = bool(args.get("switch", True))
    res = await orch.docker_mgr.sandbox_rpc(
        "POST",
        "browser/tabs/new",
        json_body={"session_id": sid, "url": tab_url, "switch": switch},
    )
    landed_url = (str(res.get("url") or "") if isinstance(res, dict) else "") or tab_url
    res_tid, res_open_tids = orch._extract_tab_context(res)
    if switch:
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action=f"新标签页打开 {orch._safe_action_url(landed_url, run)}" if landed_url else "新建浏览器标签页",
            url_hint=landed_url,
            is_navigation=False,
            allow_taint_clear=False,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
    else:
        orch._prune_closed_tab_taint((run.run_id, bid), res_open_tids)
    out = {**(res if isinstance(res, dict) else {}), "browser_id": bid}
    return _scrub_cvv_values(out, page_cvvs) if page_cvvs else out


async def _handle_browser_list_tabs(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    res = await orch.docker_mgr.sandbox_rpc("GET", "browser/tabs", params={"session_id": sid})
    _, res_open_tids = orch._extract_tab_context(res)
    orch._prune_closed_tab_taint((run.run_id, bid), res_open_tids)
    out = {**(res if isinstance(res, dict) else {}), "browser_id": bid}
    return _scrub_cvv_values(out, page_cvvs) if page_cvvs else out


async def _handle_browser_switch_tab(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    target_tid = str(args.get("tab_id") or "").strip()
    res = await orch.docker_mgr.sandbox_rpc(
        "POST",
        "browser/tabs/switch",
        json_body={"session_id": sid, "tab_id": target_tid},
    )
    landed_url = str(res.get("url") or "") if isinstance(res, dict) else ""
    res_tid, res_open_tids = orch._extract_tab_context(res)
    await orch._schedule_browser_preview(
        run,
        sid,
        bid,
        action=f"切换标签页 {target_tid or ''}".strip(),
        url_hint=landed_url,
        is_navigation=False,
        allow_taint_clear=False,
        active_tab_id=res_tid,
        open_tab_ids=res_open_tids,
    )
    out = {**(res if isinstance(res, dict) else {}), "browser_id": bid}
    return _scrub_cvv_values(out, page_cvvs) if page_cvvs else out


async def _handle_browser_close_tab(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    target_tid = str(args.get("tab_id") or "").strip()
    res = await orch.docker_mgr.sandbox_rpc(
        "POST",
        "browser/tabs/close",
        json_body={"session_id": sid, "tab_id": target_tid},
    )
    landed_url = str(res.get("url") or "") if isinstance(res, dict) else ""
    res_tid, res_open_tids = orch._extract_tab_context(res)
    if isinstance(res, dict) and res.get("closed"):
        if res.get("running", True) and res_tid:
            await orch._schedule_browser_preview(
                run,
                sid,
                bid,
                action=f"关闭标签页 {str(res.get('closed_tab_id') or target_tid)}".strip(),
                url_hint=landed_url,
                is_navigation=False,
                allow_taint_clear=False,
                active_tab_id=res_tid,
                open_tab_ids=res_open_tids,
            )
        else:
            orch._prune_closed_tab_taint((run.run_id, bid), res_open_tids)
    out = {**(res if isinstance(res, dict) else {}), "browser_id": bid}
    return _scrub_cvv_values(out, page_cvvs) if page_cvvs else out


async def _handle_browser_snapshot(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    res = await orch.docker_mgr.sandbox_rpc("GET", "browser/snapshot", params={"session_id": sid})
    res_tid, res_open_tids = orch._extract_tab_context(res)
    await orch._schedule_browser_preview(
        run,
        sid,
        bid,
        action="抓取页面快照",
        url_hint=str(res.get("url") or "") if isinstance(res, dict) else "",
        active_tab_id=res_tid,
        open_tab_ids=res_open_tids,
    )
    return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res


async def _handle_browser_click(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    orch._emit_browser_action(run, bid, "browser_click", "正在点击元素", active=True)
    click_url = ""
    click_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc(
            "POST", "browser/click", json_body={"session_id": sid, "target": args["target"]}
        )
        click_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        click_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action=f"点击页面元素 {str(args.get('target') or '')[:48]}",
            url_hint=click_url,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res
    finally:
        orch._emit_browser_action(
            run, bid, "browser_click", "正在点击元素", active=False, url=click_url, title=click_title
        )


async def _handle_browser_drag(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    raw_dur = args.get("duration_ms")
    raw_steps = args.get("steps")
    if isinstance(raw_dur, bool) or isinstance(raw_steps, bool):
        return {"ok": False, "error": "duration_ms / steps 不能是布尔值", "error_kind": "fatal", "retryable": False}
    try:
        dur_val = 600 if raw_dur is None else int(float(raw_dur))
        steps_val = 24 if raw_steps is None else int(float(raw_steps))
        if not math.isfinite(float(dur_val)) or not math.isfinite(float(steps_val)):
            raise ValueError("non-finite")
    except (TypeError, ValueError, OverflowError):
        return {"ok": False, "error": "duration_ms / steps 必须是有效数字", "error_kind": "fatal", "retryable": False}
    body: dict[str, Any] = {
        "session_id": sid,
        "target": str(args.get("target") or ""),
        "end_target": str(args.get("end_target") or ""),
        "duration_ms": dur_val or 600,
        "steps": steps_val or 24,
    }
    for key in ("start_x", "start_y", "end_x", "end_y", "delta_x", "delta_y"):
        raw_v = args.get(key)
        if raw_v is None:
            continue
        if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
            return {"ok": False, "error": f"{key} 必须是数字，不能是布尔值或非数值", "error_kind": "fatal", "retryable": False}
        fval = float(raw_v)
        if not math.isfinite(fval):
            return {"ok": False, "error": f"{key} 不能是 NaN 或 Infinity", "error_kind": "fatal", "retryable": False}
        body[key] = fval
    orch._emit_browser_action(run, bid, "browser_drag", "正在拖拽滑块", active=True)
    drag_url = ""
    drag_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc("POST", "browser/drag", json_body=body)
        drag_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        drag_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action="拖拽页面元素",
            url_hint=drag_url,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res
    finally:
        orch._emit_browser_action(
            run, bid, "browser_drag", "正在拖拽滑块", active=False, url=drag_url, title=drag_title
        )


async def _handle_browser_type(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    name = ctx.name
    had_vault_handle = ctx.had_vault_handle
    cvv_used_pairs = ctx.cvv_used_pairs
    target_ctx = ctx.target_ctx

    type_key = (run.run_id, bid)
    orch._cancel_preview_task(type_key)
    target_str = str(args.get("target") or "")
    typed_text = str(args.get("text") or "")
    prev_frame = orch._browser_frames.get(type_key)
    orch._sync_legacy_taint_into_tabs(type_key)
    # Block concurrent `?refresh=1` screenshots for the entire duration of `browser/type`,
    # and pre-taint fail-closed (`""`) immediately when handle or target is sensitive so a
    # failed/timed-out RPC after a client-side redirect can never untaint via stale prev URL.
    orch._browser_type_inflight[type_key] = orch._browser_type_inflight.get(type_key, 0) + 1
    orch._browser_taint_gen[type_key] = orch._browser_taint_gen.get(type_key, 0) + 1
    had_unknown_taint_before = "" in (orch._browser_tab_taint.get(type_key) or {})
    is_sensitive_input = (
        had_vault_handle
        or orch._is_sensitive_type_target(target_str, None)
        or orch._is_sensitive_target_ctx(target_ctx)
        or orch._is_sensitive_typed_value(run, typed_text)
    )
    pre_tainted = is_sensitive_input
    if pre_tainted:
        orch._browser_tab_taint.setdefault(type_key, {})[""] = ""
    if cvv_used_pairs:
        cur_tmp_cvvs = list(orch._browser_tab_cvv_scrubbers.setdefault(type_key, {}).get("") or [])
        cur_sess_cvvs = list(orch._browser_session_cvvs.get(type_key) or [])
        for pair in cvv_used_pairs:
            if pair not in cur_tmp_cvvs:
                cur_tmp_cvvs.append(pair)
            if pair not in cur_sess_cvvs:
                cur_sess_cvvs.append(pair)
        orch._browser_tab_cvv_scrubbers[type_key][""] = cur_tmp_cvvs[-8:]
        orch._browser_session_cvvs[type_key] = cur_sess_cvvs[-16:]
    if pre_tainted or cvv_used_pairs:
        orch._sync_browser_taint_mirrors(type_key)
    active_cvvs = orch._get_all_cvv_scrubbers(type_key)
    orch._emit_browser_action(run, bid, "browser_type", "正在输入内容", active=True)
    type_res_url = ""
    type_res_title = ""
    try:
        try:
            res = await orch.docker_mgr.sandbox_rpc(
                "POST",
                "browser/type",
                json_body={
                    "session_id": sid,
                    "target": args["target"],
                    "text": args["text"],
                    "clear": bool(args.get("clear", True)),
                    "sequential": True,
                    "press_enter": bool(args.get("press_enter", False)),
                    "skip_overlay": is_sensitive_input,
                },
            )
        except Exception as exc:
            if run.stop_requested:
                raise asyncio.CancelledError() from exc
            if not active_cvvs and not had_vault_handle:
                raise
            err_out = orch._classify_tool_error(name, exc)
            if active_cvvs:
                err_out = _scrub_cvv_values(err_out, active_cvvs)
            red_pairs = orch._collect_redaction_pairs(run)
            if red_pairs:
                err_out = redact_secret_values(err_out, red_pairs)
            return err_out
        # Never screenshot immediately after typing (protects passwords/OTPs/tokens in visible inputs);
        # refine per-tab taint origin+path from `res["url"]` and detect snapshot-ref password fields too.
        prev_frame = orch._browser_frames.get(type_key)
        is_sensitive_target = orch._is_sensitive_type_target(target_str, res)
        res_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        type_res_url = res_url
        type_res_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        cur_url = res_url or str((prev_frame or {}).get("url") or "")
        orch._prune_closed_tab_taint(type_key, res_open_tids)
        if cvv_used_pairs and res_tid:
            tab_cvv_map = orch._browser_tab_cvv_scrubbers.setdefault(type_key, {})
            tmp_list = tab_cvv_map.get("") or []
            rem_tmp = [p for p in tmp_list if p not in cvv_used_pairs]
            if rem_tmp:
                tab_cvv_map[""] = rem_tmp
            else:
                tab_cvv_map.pop("", None)
            dst_list = list(tab_cvv_map.get(res_tid) or [])
            for pair in cvv_used_pairs:
                if pair not in dst_list:
                    dst_list.append(pair)
            tab_cvv_map[res_tid] = dst_list[-8:]
        if is_sensitive_input or is_sensitive_target:
            orch._browser_taint_gen[type_key] = orch._browser_taint_gen.get(type_key, 0) + 1
            tab_taint_map = orch._browser_tab_taint.setdefault(type_key, {})
            if res_tid and pre_tainted and not had_unknown_taint_before:
                tab_taint_map.pop("", None)
            # Refine taint only from `res["url"]`; never downgrade fail-closed `""` to stale `prev_frame["url"]`.
            tab_taint_map[res_tid or ""] = orch._url_origin_path(res_url)
        if is_sensitive_input or is_sensitive_target or cvv_used_pairs:
            orch._sync_browser_taint_mirrors(type_key)
        active_cvvs = orch._get_all_cvv_scrubbers(type_key)
        if prev_frame is not None:
            orch._store_browser_frame(
                run.run_id,
                bid,
                raw_bytes=bytes(prev_frame.get("bytes") or b""),
                url=cur_url or str(prev_frame.get("url") or ""),
                title=str(prev_frame.get("title") or ""),
                action=f"在 {target_str[:48]} 输入内容",
                active=True,
            )
        if had_vault_handle:
            res = _mask_typed_snapshot_target(res, target_str)
        if active_cvvs:
            res = _scrub_cvv_values(res, active_cvvs)
        return res
    finally:
        cur_cnt = orch._browser_type_inflight.get(type_key, 0)
        if cur_cnt <= 1:
            orch._browser_type_inflight.pop(type_key, None)
        else:
            orch._browser_type_inflight[type_key] = cur_cnt - 1
        orch._emit_browser_action(
            run, bid, "browser_type", "正在输入内容", active=False, url=type_res_url, title=type_res_title
        )


async def _handle_browser_press_key(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    orch._emit_browser_action(run, bid, "browser_press_key", "正在发送按键", active=True)
    press_url = ""
    press_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc(
            "POST", "browser/press", json_body={"session_id": sid, "key": args["key"]}
        )
        press_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        press_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action=f"发送按键 {str(args.get('key') or '')[:24]}",
            url_hint=press_url,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res
    finally:
        orch._emit_browser_action(
            run, bid, "browser_press_key", "正在发送按键", active=False, url=press_url, title=press_title
        )


async def _handle_browser_scroll(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    page_cvvs = orch._get_all_cvv_scrubbers((run.run_id, bid))
    orch._emit_browser_action(run, bid, "browser_scroll", "正在滚动页面", active=True)
    scroll_url = ""
    scroll_title = ""
    try:
        res = await orch.docker_mgr.sandbox_rpc(
            "POST", "browser/scroll", json_body={"session_id": sid, "delta_y": int(args.get("delta_y", 500))}
        )
        scroll_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        scroll_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        res_tid, res_open_tids = orch._extract_tab_context(res)
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action="滚动浏览页面",
            url_hint=scroll_url,
            active_tab_id=res_tid,
            open_tab_ids=res_open_tids,
        )
        return _scrub_cvv_values(res, page_cvvs) if page_cvvs else res
    finally:
        orch._emit_browser_action(
            run, bid, "browser_scroll", "正在滚动页面", active=False, url=scroll_url, title=scroll_title
        )


async def _handle_browser_act_batch(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    name = ctx.name
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return {
            "ok": False,
            "error": "steps 必须是包含 1~10 个操作步骤的非空数组",
            "error_kind": "fatal",
            "retryable": False,
        }
    if len(raw_steps) > 10:
        return {
            "ok": False,
            "error": "browser_act_batch 单次最多执行 10 个步骤，请拆分批次",
            "error_kind": "fatal",
            "retryable": False,
        }
    valid_actions = {"click", "type", "press_key", "scroll", "wait"}
    handle_use_counts: dict[str, int] = {}
    for idx, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            return {
                "ok": False,
                "error": f"第 {idx + 1} 步必须是 JSON 对象",
                "error_kind": "fatal",
                "retryable": False,
            }
        act = str(raw_step.get("action") or "").strip().lower()
        if act not in valid_actions:
            return {
                "ok": False,
                "error": f"第 {idx + 1} 步的 action `{act}` 不受支持（仅支持 click/type/press_key/scroll/wait）",
                "error_kind": "fatal",
                "retryable": False,
            }
        if act != "type":
            if _find_vault_handles(raw_step):
                return {
                    "ok": False,
                    "error": f"安全策略禁止在 browser_act_batch 第 {idx + 1} 步（{act}）中使用保险库密钥句柄，仅 type 步骤的 text 允许使用。",
                    "error_kind": "vault_field_not_allowed",
                    "retryable": False,
                }
        else:
            for k, v in raw_step.items():
                if k != "text" and _find_vault_handles(v):
                    return {
                        "ok": False,
                        "error": f"安全策略禁止在 browser_act_batch 第 {idx + 1} 步的参数 {k} 中使用保险库密钥句柄，仅允许在 text 中使用。",
                        "error_kind": "vault_field_not_allowed",
                        "retryable": False,
                    }
            for h in _find_vault_handles(raw_step.get("text")):
                handle_use_counts[h] = handle_use_counts.get(h, 0) + 1
        if act in ("click", "type") and not str(raw_step.get("target") or "").strip():
            return {
                "ok": False,
                "error": f"第 {idx + 1} 步（{act}）缺少 target",
                "error_kind": "fatal",
                "retryable": False,
            }
        if act == "type" and raw_step.get("text") is None:
            return {
                "ok": False,
                "error": f"第 {idx + 1} 步（type）缺少 text",
                "error_kind": "fatal",
                "retryable": False,
            }
        if act == "press_key" and not str(raw_step.get("key") or "").strip():
            return {
                "ok": False,
                "error": f"第 {idx + 1} 步（press_key）缺少 key",
                "error_kind": "fatal",
                "retryable": False,
            }
        if act == "scroll" and raw_step.get("delta_y") is not None:
            dy = raw_step.get("delta_y")
            if isinstance(dy, bool):
                return {"ok": False, "error": f"第 {idx + 1} 步 delta_y 不能是布尔值", "error_kind": "fatal", "retryable": False}
            try:
                int(dy)
            except (TypeError, ValueError, OverflowError):
                return {"ok": False, "error": f"第 {idx + 1} 步 delta_y 必须是整数", "error_kind": "fatal", "retryable": False}
        if act == "wait" and raw_step.get("ms") is not None:
            ms_raw = raw_step.get("ms")
            if isinstance(ms_raw, bool):
                return {"ok": False, "error": f"第 {idx + 1} 步 ms 不能是布尔值", "error_kind": "fatal", "retryable": False}
            try:
                int(ms_raw)
            except (TypeError, ValueError, OverflowError):
                return {"ok": False, "error": f"第 {idx + 1} 步 ms 必须是整数", "error_kind": "fatal", "retryable": False}

    # Verify all vault handles in the batch BEFORE consuming any single-use grant.
    for handle, needed in handle_use_counts.items():
        grant = run.vault_handles.get(handle)
        expired = (
            grant is None
            or (grant.scope != "session" and grant.turn_id != run.turn_seq)
            or (grant.remaining_uses is not None and grant.remaining_uses < needed)
        )
        if expired:
            if grant is not None and (
                (grant.scope != "session" and grant.turn_id != run.turn_seq)
                or (grant.remaining_uses is not None and grant.remaining_uses <= 0)
            ):
                run.vault_handles.pop(handle, None)
            renew_tool = "vault_card_cvv" if handle.endswith(".cvv}}") else "vault_reference"
            return {
                "ok": False,
                "error": f"密钥句柄 {handle} 未授权、剩余次数不足或已跨轮失效，请重新调用 {renew_tool} 申请审批授权。",
                "error_kind": "vault_handle_expired",
                "retryable": False,
            }

    resolved_steps: list[dict[str, Any]] = []
    skip_overlay_steps: set[int] = set()
    batch_cvv_pairs: list[tuple[str, str]] = []
    batch_had_vault_handle = False
    batch_has_type_step = False
    batch_pre_tainted = False
    vault_typed_targets: list[str] = []
    all_typed_targets: list[str] = []

    for idx, raw_step in enumerate(raw_steps):
        act = str(raw_step.get("action") or "").strip().lower()
        if act == "click":
            resolved_steps.append({"action": "click", "target": str(raw_step["target"])})
        elif act == "press_key":
            resolved_steps.append({"action": "press_key", "key": str(raw_step["key"])})
        elif act == "scroll":
            dy_raw = raw_step.get("delta_y")
            resolved_steps.append(
                {"action": "scroll", "delta_y": int(dy_raw) if dy_raw is not None else 500}
            )
        elif act == "wait":
            ms_raw = raw_step.get("ms")
            ms_val = max(50, min(int(ms_raw) if ms_raw is not None else 500, 5000))
            resolved_steps.append({"action": "wait", "ms": ms_val})
        elif act == "type":
            batch_has_type_step = True
            st_target = str(raw_step["target"])
            raw_text = str(raw_step["text"])
            all_typed_targets.append(st_target)
            step_had_vault = bool(_find_vault_handles(raw_text))
            step_args: dict[str, Any] = {"target": st_target, "text": raw_text}
            if step_had_vault:
                step_args, step_vault_err, step_cvvs = orch._resolve_vault_handles_for_tool(
                    run, "browser_type", step_args
                )
                if step_vault_err is not None:
                    return step_vault_err
                batch_had_vault_handle = True
                vault_typed_targets.append(st_target)
                for pair in step_cvvs:
                    if pair not in batch_cvv_pairs:
                        batch_cvv_pairs.append(pair)
            step_target_ctx = orch._get_watchdog_page_context(run.run_id, bid, target=st_target)
            pre_restore_text = str(step_args["text"])
            step_args = orch.watchdog.restore_tool_args(
                "browser_type",
                step_args,
                scope=run.watchdog_scope,
                run_id=run.run_id,
                target_context=step_target_ctx,
            )
            final_text = str(step_args["text"])
            step_is_sensitive = (
                step_had_vault
                or orch._is_sensitive_type_target(st_target, None)
                or orch._is_sensitive_target_ctx(step_target_ctx)
                or orch._is_sensitive_typed_value(run, final_text)
                or (final_text != pre_restore_text and "[OTP_" in pre_restore_text)
            )
            if step_is_sensitive:
                skip_overlay_steps.add(idx)
                batch_pre_tainted = True
            resolved_steps.append(
                {
                    "action": "type",
                    "target": st_target,
                    "text": final_text,
                    "clear": bool(raw_step.get("clear", True)),
                    "press_enter": bool(raw_step.get("press_enter", False)),
                }
            )

    batch_key = (run.run_id, bid)
    taint_tracked = batch_has_type_step or batch_pre_tainted or bool(batch_cvv_pairs)
    had_unknown_taint_before = False
    if taint_tracked:
        orch._cancel_preview_task(batch_key)
        orch._sync_legacy_taint_into_tabs(batch_key)
        orch._browser_type_inflight[batch_key] = orch._browser_type_inflight.get(batch_key, 0) + 1
        orch._browser_taint_gen[batch_key] = orch._browser_taint_gen.get(batch_key, 0) + 1
        had_unknown_taint_before = "" in (orch._browser_tab_taint.get(batch_key) or {})
        if batch_pre_tainted:
            orch._browser_tab_taint.setdefault(batch_key, {})[""] = ""
        if batch_cvv_pairs:
            cur_tmp_cvvs = list(orch._browser_tab_cvv_scrubbers.setdefault(batch_key, {}).get("") or [])
            cur_sess_cvvs = list(orch._browser_session_cvvs.get(batch_key) or [])
            for pair in batch_cvv_pairs:
                if pair not in cur_tmp_cvvs:
                    cur_tmp_cvvs.append(pair)
                if pair not in cur_sess_cvvs:
                    cur_sess_cvvs.append(pair)
            orch._browser_tab_cvv_scrubbers[batch_key][""] = cur_tmp_cvvs[-8:]
            orch._browser_session_cvvs[batch_key] = cur_sess_cvvs[-16:]
        if batch_pre_tainted or batch_cvv_pairs:
            orch._sync_browser_taint_mirrors(batch_key)

    active_cvvs = orch._get_all_cvv_scrubbers(batch_key)
    orch._emit_browser_action(run, bid, "browser_act_batch", "正在批量操作页面", active=True)
    batch_res_url = ""
    batch_res_title = ""
    batch_res_tid = ""
    batch_res_open_tids: set[str] | None = None
    is_any_sensitive = batch_had_vault_handle or batch_pre_tainted
    res: Any = None
    try:
        try:
            res = await orch.docker_mgr.sandbox_rpc(
                "POST",
                "browser/act-batch",
                json_body={
                    "session_id": sid,
                    "steps": resolved_steps,
                    "skip_overlay_steps": sorted(skip_overlay_steps),
                },
            )
        except Exception as exc:
            if run.stop_requested:
                raise asyncio.CancelledError() from exc
            if not active_cvvs and not batch_had_vault_handle and not batch_pre_tainted:
                raise
            err_out = orch._classify_tool_error(name, exc)
            if active_cvvs:
                err_out = _scrub_cvv_values(err_out, active_cvvs)
            red_pairs = orch._collect_redaction_pairs(run)
            if red_pairs:
                err_out = redact_secret_values(err_out, red_pairs)
            return err_out

        prev_frame = orch._browser_frames.get(batch_key)
        post_sensitive_target = any(
            orch._is_sensitive_type_target(t, res) for t in all_typed_targets
        )
        is_any_sensitive = is_any_sensitive or post_sensitive_target
        batch_res_url = str(res.get("url") or "") if isinstance(res, dict) else ""
        batch_res_title = str(res.get("title") or "") if isinstance(res, dict) else ""
        batch_res_tid, batch_res_open_tids = orch._extract_tab_context(res)
        cur_url = batch_res_url or str((prev_frame or {}).get("url") or "")
        orch._prune_closed_tab_taint(batch_key, batch_res_open_tids)
        if batch_cvv_pairs and batch_res_tid:
            tab_cvv_map = orch._browser_tab_cvv_scrubbers.setdefault(batch_key, {})
            tmp_list = tab_cvv_map.get("") or []
            rem_tmp = [p for p in tmp_list if p not in batch_cvv_pairs]
            if rem_tmp:
                tab_cvv_map[""] = rem_tmp
            else:
                tab_cvv_map.pop("", None)
            dst_list = list(tab_cvv_map.get(batch_res_tid) or [])
            for pair in batch_cvv_pairs:
                if pair not in dst_list:
                    dst_list.append(pair)
            tab_cvv_map[batch_res_tid] = dst_list[-8:]
        if is_any_sensitive:
            orch._browser_taint_gen[batch_key] = orch._browser_taint_gen.get(batch_key, 0) + 1
            tab_taint_map = orch._browser_tab_taint.setdefault(batch_key, {})
            if batch_res_tid and batch_pre_tainted and not had_unknown_taint_before:
                tab_taint_map.pop("", None)
            tab_taint_map[batch_res_tid or ""] = orch._url_origin_path(batch_res_url)
        if is_any_sensitive or batch_cvv_pairs:
            orch._sync_browser_taint_mirrors(batch_key)
        active_cvvs = orch._get_all_cvv_scrubbers(batch_key)
        if is_any_sensitive and prev_frame is not None:
            orch._store_browser_frame(
                run.run_id,
                bid,
                raw_bytes=bytes(prev_frame.get("bytes") or b""),
                url=cur_url or str(prev_frame.get("url") or ""),
                title=str(prev_frame.get("title") or ""),
                action=f"批量操作页面（{len(resolved_steps)} 步）",
                active=True,
            )
        for vt in vault_typed_targets:
            res = _mask_typed_snapshot_target(res, vt)
        if active_cvvs:
            res = _scrub_cvv_values(res, active_cvvs)
        if is_any_sensitive:
            red_pairs = orch._collect_redaction_pairs(run)
            if red_pairs:
                res = redact_secret_values(res, red_pairs)
    finally:
        if taint_tracked:
            cur_cnt = orch._browser_type_inflight.get(batch_key, 0)
            if cur_cnt <= 1:
                orch._browser_type_inflight.pop(batch_key, None)
            else:
                orch._browser_type_inflight[batch_key] = cur_cnt - 1
        orch._emit_browser_action(
            run,
            bid,
            "browser_act_batch",
            "正在批量操作页面",
            active=False,
            url=batch_res_url,
            title=batch_res_title,
        )

    if not is_any_sensitive:
        await orch._schedule_browser_preview(
            run,
            sid,
            bid,
            action=f"批量操作页面（{len(resolved_steps)} 步）",
            url_hint=batch_res_url,
            is_navigation=bool(isinstance(res, dict) and res.get("stopped_reason") == "navigated"),
            active_tab_id=batch_res_tid,
            open_tab_ids=batch_res_open_tids,
        )
    return res


async def _handle_browser_export_artifacts(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    return await orch.docker_mgr.sandbox_rpc(
        "POST", "browser/export-artifacts", json_body={"session_id": ctx.sid}
    )


async def _handle_browser_save_profile(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid = ctx.sid
    prof_name = str(args.get("name") or "").strip()
    if not prof_name:
        return {"ok": False, "error": "环境档案名称 name 不能为空"}
    exported = await orch.docker_mgr.sandbox_rpc(
        "POST", "browser/storage-state", json_body={"session_id": sid}
    )
    cur_url = str(exported.get("current_url") or "")
    auto_site = (urlsplit(cur_url).hostname or "").strip().lower() if cur_url else ""
    cur_slot = run.browser_slots.get(sid) or run.proxy_slots.get(sid) or orch._session_slot_info.get(sid) or {}
    saved_prof = orch.store.upsert_browser_profile(
        profile_id=str(args.get("profile_id") or ""),
        name=prof_name,
        site=str(args.get("site") or auto_site),
        proxy_region=str(cur_slot.get("region") or "any"),
        locale=str(exported.get("locale") or "en-US"),
        timezone=str(exported.get("timezone_id") or "UTC"),
        notes=str(args.get("notes") or ""),
        storage_state=exported.get("storage_state") if isinstance(exported.get("storage_state"), dict) else {"cookies": [], "origins": []},
        fingerprint=(
            exported.get("fingerprint")
            if isinstance(exported.get("fingerprint"), dict) and exported.get("fingerprint")
            else None
        ),
    )
    return {"ok": True, "profile": saved_prof}


async def _handle_browser_search_network(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    sid, bid = ctx.sid, ctx.bid
    res = await orch.docker_mgr.sandbox_rpc(
        "POST",
        "browser/network-search",
        json_body={
            "session_id": sid,
            "url_keyword": str(args.get("url_keyword") or ""),
            "method": str(args.get("method") or ""),
            "status_code": int(args.get("status_code") or 0),
            "body_keyword": str(args.get("body_keyword") or ""),
            "skip_static": bool(args.get("skip_static", True)),
            "limit": int(args.get("limit") or 15),
            "entry_index": int(args.get("entry_index") if args.get("entry_index") is not None else -1),
        },
    )
    net_key = (run.run_id, bid)
    merged_cvvs: list[tuple[str, str]] = list(orch._browser_session_cvvs.get(net_key) or [])
    for pair in orch._get_all_cvv_scrubbers(net_key):
        if pair not in merged_cvvs:
            merged_cvvs.append(pair)
    return _scrub_cvv_values(res, merged_cvvs, scrub_ints=True) if merged_cvvs else res


async def _handle_browser_wait_for_human(
    orch: AgentOrchestrator, run: ActiveRunState, args: dict[str, Any], ctx: ToolExecContext
) -> Any:
    bid = ctx.bid
    # Only refresh an already-running browser preview; never spawn an unproxied Camoucat
    # on protocol-only runs or runs that only opened a different named browser.
    has_explicit_bid = bool(str(args.get("browser_id") or "").strip())
    target_bid = bid
    if not has_explicit_bid and (run.run_id, "default") not in orch._browser_active_sids:
        active_bids = [k[1] for k in orch._browser_active_sids if k[0] == run.run_id]
        if active_bids:
            target_bid = active_bids[0]
    has_active_browser = (run.run_id, target_bid) in orch._browser_active_sids
    eff_bid = target_bid if has_active_browser else (bid if has_explicit_bid else "")
    hitl_spec = orch._normalize_hitl_spec(
        args,
        has_active_browser=has_active_browser,
        browser_id=eff_bid,
    )
    if has_active_browser and hitl_spec.get("show_browser"):
        await orch.refresh_browser_preview(run.run_id, browser_id=target_bid)
        prev_hitl = orch._browser_frames.get((run.run_id, target_bid))
        if prev_hitl and prev_hitl.get("active"):
            orch._store_browser_frame(
                run.run_id,
                target_bid,
                raw_bytes=bytes(prev_hitl.get("bytes") or b""),
                url=str(prev_hitl.get("url") or ""),
                title=str(prev_hitl.get("title") or ""),
                action="等待人工接管确认",
                active=True,
            )
    return await orch._pause_for_human(
        run,
        hitl_spec["reason"],
        browser_id=eff_bid,
        hitl_spec=hitl_spec,
    )


HANDLERS: dict[str, ToolHandler] = {
    "proxy_allocate_slot": _handle_proxy_allocate_slot,
    "protocol_http_request": _handle_protocol_http_request,
    "browser_open_session": _handle_browser_open_session,
    "browser_close_session": _handle_browser_close_session,
    "browser_goto": _handle_browser_goto,
    "browser_new_tab": _handle_browser_new_tab,
    "browser_list_tabs": _handle_browser_list_tabs,
    "browser_switch_tab": _handle_browser_switch_tab,
    "browser_close_tab": _handle_browser_close_tab,
    "browser_snapshot": _handle_browser_snapshot,
    "browser_click": _handle_browser_click,
    "browser_drag": _handle_browser_drag,
    "browser_type": _handle_browser_type,
    "browser_press_key": _handle_browser_press_key,
    "browser_scroll": _handle_browser_scroll,
    "browser_act_batch": _handle_browser_act_batch,
    "browser_export_artifacts": _handle_browser_export_artifacts,
    "browser_save_profile": _handle_browser_save_profile,
    "browser_search_network": _handle_browser_search_network,
    "browser_wait_for_human": _handle_browser_wait_for_human,
}

"""Live browser power-on, sandbox filesystem/archive, and AI agent core routes."""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import json
import mimetypes
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel

from ..agent_orchestrator import (
    RunDeletedError,
    RunLifecycleConflictError,
    make_browser_session_key,
    normalize_browser_id,
    parse_browser_session_key,
)
from ..orchestrator_models import _scrub_cvv_values
from ..chat_uploads import (
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_UPLOAD_BYTES,
    delete_unbound_chat_upload,
    detect_raster_image,
    load_chat_upload,
    purge_stale_unbound_chat_uploads,
    sanitize_upload_filename,
    save_chat_upload,
)
from ..state_db import redact_secret_values
from ..skill_library import SkillValidationError
from ..sandbox_fs import (
    SandboxPathError,
    parse_sandbox_rel_parts,
    safe_delete_nofollow,
    safe_list_sandbox,
    safe_open_read_fd,
    safe_stat_nofollow,
)


from ..api_models import (
    WorkspaceCleanupPayload,
    AgentStartPayload,
    AgentSteerPayload,
    AgentResumePayload,
    AgentReferenceApprovalPayload,
    AgentRunPatchPayload,
    AgentPlanActionPayload,
    AgentAutoTitlePayload,
    AgentRunBudgetPayload,
    AgentRunForkPayload,
    AgentFolderPayload,
    BrowserStartPayload,
    BrowserProfileUpsertPayload,
    BrowserSessionPayload,
)
from ..run_history import (
    ForkConflictError,
    _slice_run_history,
)

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
from ._ctx import AppContext


_FORBIDDEN_BROWSER_SCHEMES = frozenset(
    {
        "javascript",
        "data",
        "file",
        "about",
        "vbscript",
        "blob",
        "chrome",
        "chrome-extension",
        "moz-extension",
        "resource",
        "view-source",
        "ftp",
        "ftps",
        "mailto",
        "tel",
        "ws",
        "wss",
    }
)
_FORBIDDEN_OPERATOR_HOSTS = frozenset(
    {
        "proxy-gateway",
        "sandbox",
        "workbench",
        "169.254.169.254",
    }
)
_URL_SCHEME_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):(.*)$")
_HOST_PORT_REST_RE = re.compile(r"^\d{1,5}(?:[/?#]|$)")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_forbidden_operator_host(host: str) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    if not clean:
        return True
    if clean in _FORBIDDEN_OPERATOR_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(clean)
        if str(ip) == "169.254.169.254":
            return True
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None and str(mapped) == "169.254.169.254":
            return True
    except ValueError:
        pass
    return False


def _normalize_operator_browser_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """Validate and normalize an operator-supplied browser URL (strictly http(s) or about:blank)."""
    raw = str(raw_url or "").strip()
    if _CTRL_CHAR_RE.search(raw):
        raise ValueError("URL 包含非法控制字符")
    if not raw:
        if allow_empty:
            return ""
        raise ValueError("URL 不能为空")
    if raw.lower() == "about:blank":
        return "about:blank"
    if raw.startswith(("/", "\\")):
        raise ValueError("不支持的相对或本地路径，请输入 http(s):// URL 或域名")
    if any(ch.isspace() for ch in raw):
        raise ValueError("URL 不能包含空格")

    explicit_http_scheme = False
    m = _URL_SCHEME_PREFIX_RE.match(raw)
    if m:
        prefix = m.group(1).lower()
        rest = m.group(2)
        if prefix in ("http", "https"):
            if not rest.startswith("//"):
                raise ValueError("URL 格式无效，请使用完整的 http:// 或 https:// 地址")
            explicit_http_scheme = True
            candidate = raw
        elif prefix == "about":
            raise ValueError("仅允许访问 about:blank，禁止访问其他 about: 内部页面")
        else:
            # Distinguish `host:port` (e.g. `localhost:3000`, `example.com:8080/path`) from schemes like `javascript:`.
            is_host_port = (
                prefix not in _FORBIDDEN_BROWSER_SCHEMES
                and bool(_HOST_PORT_REST_RE.match(rest))
                and (prefix == "localhost" or "." in prefix)
            )
            if not is_host_port:
                raise ValueError(f"禁止使用不安全的 URL 协议：{prefix}:")
            scheme = "http" if (prefix == "localhost" or prefix.startswith("127.")) else "https"
            candidate = f"{scheme}://{raw}"
    else:
        host_head = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].lower()
        scheme = "http" if (host_head == "localhost" or host_head.startswith("127.")) else "https"
        candidate = f"{scheme}://{raw}"

    parts = urlsplit(candidate)
    host = (parts.hostname or "").strip().lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise ValueError("URL 缺少有效主机名")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL 端口号无效（有效范围 1~65535）") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("URL 端口号超出有效范围（1~65535）")
    if _is_forbidden_operator_host(host):
        raise ValueError(f"禁止访问内部控制面或元数据地址：{host}")
    if not explicit_http_scheme and "." not in host and host != "localhost" and ":" not in host:
        raise ValueError("请输入有效的域名或完整 http(s):// 地址")
    return candidate


class _BrowserStartRequest(BrowserStartPayload):
    chromeless: bool | None = None


class _BrowserNavSessionPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""


class _BrowserNavigatePayload(_BrowserNavSessionPayload):
    url: str


class _BrowserReloadPayload(_BrowserNavSessionPayload):
    wait_until: str = ""


class _BrowserNewTabPayload(_BrowserNavSessionPayload):
    url: str = ""
    switch: bool = True


class _BrowserTabIdPayload(_BrowserNavSessionPayload):
    tab_id: str = ""


class _AgentTakeoverPayload(BaseModel):
    browser_id: str = "default"
    reason: str = ""


def _delivery_summary(store: Any, run_id: str) -> dict:
    with store._connect() as conn:
        rows = conn.execute("""SELECT turn.status, turn.summary_json, review.approved FROM task_executions turn
            LEFT JOIN task_execution_signoffs review ON review.execution_id=turn.execution_id
            WHERE turn.run_id=? ORDER BY turn.rowid""", (run_id,)).fetchall()
    turns = []
    report = ["# jinghong · 执行摘要 / Execution summary", "",
              "| # | Status | Checks passed / total | Tools | Failures | Review |",
              "|---|---|---|---|---|---|"]
    for index, row in enumerate(rows, 1):
        summary = json.loads(row["summary_json"])
        status = row["status"] if row["status"] in {
            "completed", "validation_failed", "stopped", "error", "running", "waiting_for_human"
        } else "unknown"
        metrics = {key: int(summary.get(key, 0)) for key in ("checks", "passed", "tools", "failures", "duration_ms")}
        review = {1: "accepted", 0: "rejected"}.get(row["approved"], "—")
        turns.append({"turn": index, "status": status, "review": review, **metrics})
        report.append(f"| {index} | {status} | {metrics['passed']}/{metrics['checks']} | "
                      f"{metrics['tools']} | {metrics['failures']} | {review} |")
    if not rows:
        report.extend(["", "暂无已索引的轮次。No indexed turns available."])
    return {
        "manifest.json": {"schema": 1, "scope": "indexed_turns", "turns": turns},
        "report.md": "\n".join(report) + "\n",
        "README.md": ("# jinghong\n\nreport.md 与 manifest.json 为已落盘的轮次摘要，0/0 表示未验收。"
                      "导出不包含关键帧或原始证据库。分享前请检查工作区、产物和归档告警。\n\n"
                      "Summaries cover indexed turns only. 0/0 means unchecked. Frames and raw evidence storage "
                      "are excluded. Inspect workspace files, artifacts and archive warnings before sharing.\n"),
    }


def build_agent_sandbox_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    store = ctx.store
    cleanup_lock = ctx.cleanup_lock
    docker_mgr = ctx.docker_mgr
    orchestrator = ctx.orchestrator
    _IMAGE_EXTS = ctx.image_exts
    _spawn_bg_task = ctx.spawn_bg_task
    _resolve_sandbox_host_path = ctx.resolve_sandbox_host_path
    _format_hex_preview = ctx.format_hex_preview
    _clear_workspace = ctx.clear_workspace
    _build_zip_archive_bytes = ctx.build_zip_archive_bytes
    _safe_archive_filename = ctx.safe_archive_filename

    # --- Live Browser Power-On & Sandbox Workspace Explorer ---
    @router.get("/api/browser-profiles")
    async def browser_profiles_list(site: str = "") -> dict[str, Any]:
        return {"profiles": await asyncio.to_thread(store.list_browser_profiles, site=site)}

    @router.post("/api/browser-profiles")
    async def browser_profiles_upsert(payload: BrowserProfileUpsertPayload) -> dict[str, Any]:
        storage_state: dict[str, Any] | None = None
        fingerprint: dict[str, Any] | None = dict(payload.fingerprint) if isinstance(payload.fingerprint, dict) else None
        locale = payload.locale
        timezone = payload.timezone
        site = payload.site
        if payload.capture_from_session:
            rid = (payload.run_id or "").strip()
            bid = normalize_browser_id(payload.browser_id) if (payload.browser_id or "").strip() else "default"
            sid = (payload.session_id or "").strip() or (make_browser_session_key(rid, bid) if rid else "default")
            try:
                exported = await docker_mgr.sandbox_rpc("POST", "browser/storage-state", json_body={"session_id": sid})
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"导出当前浏览器会话状态失败：{exc}") from exc
            storage_state = exported.get("storage_state") if isinstance(exported.get("storage_state"), dict) else {"cookies": [], "origins": []}
            if isinstance(exported.get("fingerprint"), dict) and exported.get("fingerprint"):
                fingerprint = dict(exported["fingerprint"])
            if exported.get("locale"):
                locale = str(exported["locale"])
            if exported.get("timezone_id"):
                timezone = str(exported["timezone_id"])
            if not site.strip() and exported.get("current_url"):
                try:
                    from urllib.parse import urlsplit as _us
                    site = (_us(str(exported["current_url"])).hostname or "").strip().lower()
                except Exception:
                    pass
        try:
            prof = await asyncio.to_thread(
                store.upsert_browser_profile,
                profile_id=payload.id,
                name=payload.name,
                site=site,
                proxy_region=payload.proxy_region,
                locale=locale,
                timezone=timezone,
                notes=payload.notes,
                storage_state=storage_state,
                fingerprint=fingerprint,
            )
            return {"profile": prof}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/browser-profiles/{profile_id}")
    async def browser_profiles_delete(profile_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(store.delete_browser_profile, profile_id):
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"deleted": True, "id": profile_id}

    @router.post("/api/browser/start")
    async def browser_start(payload: _BrowserStartRequest) -> dict[str, Any]:
        try:
            rid = (payload.run_id or "").strip()
            bid = (payload.browser_id or "").strip()
            sid = (payload.session_id or "").strip() or (f"{rid}::{bid or 'default'}" if rid else "")
            parsed_rid, parsed_bid = parse_browser_session_key(sid) if sid else ("", "default")
            eff_rid = rid or (parsed_rid if parsed_rid and parsed_rid != "default" else "")
            eff_bid = normalize_browser_id(bid) if bid else parsed_bid
            loaded_prof: dict[str, Any] | None = None
            if (payload.profile_id or "").strip():
                loaded_prof = store.get_browser_profile(payload.profile_id.strip(), include_state=True)
                if not loaded_prof:
                    raise ValueError(f"未找到浏览器环境档案：{payload.profile_id}")
            slot_id = payload.use_slot_id or orchestrator.get_slot_id_for_session(sid, run_id=eff_rid)
            proxy_url = ""
            geo_profile: dict[str, Any] = {}
            if payload.use_proxy:
                slots_res = await docker_mgr.gateway_request("GET", "slots", timeout=5.0)
                slot = next(
                    (s for s in slots_res.get("slots", []) if s["slot_id"] == slot_id),
                    None,
                )
                if not slot or slot["mode"] == "disabled":
                    target_sid = sid or make_browser_session_key(eff_rid or "default", eff_bid)
                    alloc_kw: dict[str, Any] = {
                        "slot_id": slot_id,
                        "owner_run_id": eff_rid,
                        "session_key": target_sid,
                    }
                    if loaded_prof and loaded_prof.get("proxy_region") and loaded_prof["proxy_region"] != "any":
                        alloc_kw["region"] = loaded_prof["proxy_region"]
                    alloc = await docker_mgr.allocate_working_slot(**alloc_kw)
                    slot = alloc["slot"]
                proxy_url = slot.get("proxy_url", "")
                geo_profile = dict(slot.get("geo_profile") or {})
                if slot_id > 0:
                    orchestrator.register_session_slot(
                        sid or make_browser_session_key(eff_rid or "default", eff_bid),
                        slot_id,
                        run_id=eff_rid,
                        slot_info=slot,
                    )
            else:
                orchestrator.register_direct_browser(
                    sid or make_browser_session_key(eff_rid or "default", eff_bid),
                    run_id=eff_rid,
                    browser_id=eff_bid,
                )
            if loaded_prof:
                profile_filled_geo = False
                if loaded_prof.get("locale") and not geo_profile.get("locale"):
                    geo_profile["locale"] = loaded_prof["locale"]
                    profile_filled_geo = True
                if loaded_prof.get("timezone") and not geo_profile.get("timezone"):
                    geo_profile["timezone"] = loaded_prof["timezone"]
                    profile_filled_geo = True
                if profile_filled_geo and not str(geo_profile.get("ip") or "").strip():
                    geo_profile.setdefault("source", "profile")
            if eff_rid:
                orchestrator.mark_browser_opened(eff_rid, eff_bid)
            sys_settings = store.get_settings()
            eff_block_heavy_media = (
                bool(payload.block_heavy_media)
                if payload.block_heavy_media is not None
                else bool(sys_settings.get("block_heavy_media_default", False))
            )
            eff_block_trackers = (
                bool(payload.block_trackers)
                if payload.block_trackers is not None
                else bool(sys_settings.get("proxy_block_trackers", False))
            )
            start_body: dict[str, Any] = {
                "session_id": sid,
                "run_id": rid,
                "browser_id": bid,
                "proxy_url": proxy_url,
                "geo_profile": geo_profile,
                "capture_id": payload.capture_id or (f"{rid}_{bid or 'default'}" if rid else sid),
                "block_heavy_media": eff_block_heavy_media,
                "block_trackers": eff_block_trackers,
                "reset": payload.reset,
            }
            if payload.chromeless is not None:
                start_body["chromeless"] = payload.chromeless
            eff_engine = (
                (payload.browser_engine or "").strip().lower()
                or str(sys_settings.get("default_browser_engine") or "firefox").strip().lower()
                or "firefox"
            )
            start_body["browser_engine"] = eff_engine
            if loaded_prof:
                start_body["profile_id"] = loaded_prof["id"]
                start_body["storage_state"] = loaded_prof.get("storage_state") or {"cookies": [], "origins": []}
            if payload.firefox_user_prefs:
                start_body["firefox_user_prefs"] = dict(payload.firefox_user_prefs)
            if payload.camou_config:
                start_body["camou_config"] = dict(payload.camou_config)
            pinned_fp = (
                loaded_prof.get("fingerprint")
                if (loaded_prof and isinstance(loaded_prof.get("fingerprint"), dict))
                else {}
            )
            merged_fp: dict[str, Any] = dict(pinned_fp)
            if payload.fingerprint:
                merged_fp.update(payload.fingerprint)
            if eff_engine == "chrome" and not str(merged_fp.get("os") or "").strip():
                eff_chrome_os = str(sys_settings.get("default_chrome_os") or "windows").strip().lower()
                merged_fp["os"] = eff_chrome_os if eff_chrome_os in ("windows", "linux", "macos") else "windows"
            if merged_fp:
                start_body["fingerprint"] = merged_fp
            # Explicit request > browser profile fingerprint.humanize > system default.
            # Profile-pinned values may be bool/str, so normalise before comparing.
            eff_humanize = payload.humanize
            if eff_humanize is None:
                prof_humanize = merged_fp.get("humanize")
                if isinstance(prof_humanize, str) and prof_humanize.strip().lower() in ("off", "balanced", "strict"):
                    eff_humanize = prof_humanize.strip().lower()
                elif isinstance(prof_humanize, bool):
                    eff_humanize = "balanced" if prof_humanize else "off"
                else:
                    eff_humanize = str(sys_settings.get("humanize_default") or "").strip().lower() or None
                    if eff_humanize not in ("off", "balanced", "strict"):
                        eff_humanize = None
            if eff_humanize is not None:
                start_body["humanize"] = eff_humanize
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/start",
                json_body=start_body,
            )
            if eff_rid:
                actual_sid = str(res.get("session_id") or sid) if isinstance(res, dict) else sid
                actual_engine = str(res.get("engine") or eff_engine) if isinstance(res, dict) else eff_engine
                orchestrator.mark_browser_opened(eff_rid, eff_bid, session_id=actual_sid, engine=actual_engine)
                has_known_run = eff_rid in orchestrator.active_runs or store.get_agent_run_meta(eff_rid) is not None
                if has_known_run and isinstance(res, dict) and res.get("running"):
                    async def _capture_initial_preview(rid_val: str = eff_rid, bid_val: str = eff_bid) -> None:
                        try:
                            await orchestrator.refresh_browser_preview(rid_val, browser_id=bid_val)
                        except Exception:
                            pass

                    _spawn_bg_task(_capture_initial_preview())
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/close")
    async def browser_close(payload: BrowserSessionPayload) -> dict[str, Any]:
        try:
            rid = (payload.run_id or "").strip()
            bid = normalize_browser_id(payload.browser_id) if (payload.browser_id or "").strip() else ""
            sid = (payload.session_id or "").strip() or (
                make_browser_session_key(rid, bid or "default") if rid else ""
            )
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/close",
                json_body={"session_id": sid, "run_id": rid, "include_children": payload.include_children},
            )
            closed_sessions = res.get("closed_sessions") if isinstance(res, dict) and isinstance(res.get("closed_sessions"), list) else None
            host_reclaimed = await orchestrator.release_browser_resources(
                session_id=sid,
                run_id=rid,
                browser_id=bid,
                include_children=payload.include_children,
                closed_sessions=closed_sessions,
            )
            if isinstance(res, dict):
                merged = dict(res.get("reclaimed") or {})
                merged.update(host_reclaimed)
                res = {**res, "reclaimed": merged}
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _resolve_browser_sid(
        session_id: str = "", run_id: str = "", browser_id: str = ""
    ) -> tuple[str, str, str]:
        sid = (session_id or "").strip()
        rid = (run_id or "").strip()
        bid = (browser_id or "").strip()
        if sid and "::" in sid:
            parsed_rid, parsed_bid = parse_browser_session_key(sid)
            if rid and rid != parsed_rid:
                raise HTTPException(status_code=400, detail="session_id 与 run_id/browser_id 不一致")
            if bid and normalize_browser_id(bid) != parsed_bid:
                raise HTTPException(status_code=400, detail="session_id 与 run_id/browser_id 不一致")
        if not sid and rid:
            sid = make_browser_session_key(rid, bid or "default")
        if not sid:
            sid = "default"
        parsed_rid, parsed_bid = parse_browser_session_key(sid)
        eff_rid = rid or (parsed_rid if parsed_rid and parsed_rid != "default" else "")
        eff_bid = normalize_browser_id(bid) if bid else parsed_bid
        return sid, eff_rid, eff_bid

    def _ensure_operator_can_mutate_browser(eff_rid: str) -> None:
        if not eff_rid:
            return
        active_run = orchestrator.active_runs.get(eff_rid)
        if active_run is not None and active_run.status == "running":
            raise HTTPException(
                status_code=409,
                detail="Agent 正在控制浏览器，请先点击「接管」暂停后再操作",
            )

    _operator_preview_tasks: dict[tuple[str, str], asyncio.Task[Any]] = {}

    def _schedule_operator_preview_refresh(rid_val: str, bid_val: str) -> None:
        key = (rid_val, bid_val)
        prev = _operator_preview_tasks.get(key)
        if prev is not None and not prev.done():
            prev.cancel()

        async def _debounced_refresh() -> None:
            try:
                await asyncio.sleep(0.45)
                await orchestrator.refresh_browser_preview(rid_val, browser_id=bid_val)
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        task = asyncio.create_task(_debounced_refresh())
        _operator_preview_tasks[key] = task

        def _cleanup(t: asyncio.Task[Any]) -> None:
            if _operator_preview_tasks.get(key) is t:
                _operator_preview_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    def _sync_operator_browser_state(
        eff_rid: str,
        eff_bid: str,
        *,
        sid: str,
        res: Any,
        url: str = "",
        is_navigation: bool = False,
        ctx_tool_name: str = "browser_goto",
        pre_taint_gen: int | None = None,
        tool_args: dict[str, Any] | None = None,
    ) -> Any:
        if eff_rid:
            orchestrator.on_operator_browser_navigation(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                url=url,
                is_navigation=is_navigation,
                ctx_tool_name=ctx_tool_name,
                pre_taint_gen=pre_taint_gen,
                tool_args=tool_args,
            )
            has_known_run = eff_rid in orchestrator.active_runs or store.get_agent_run_meta(eff_rid) is not None
            if has_known_run:
                _schedule_operator_preview_refresh(eff_rid, eff_bid)
            page_cvvs = orchestrator._get_all_cvv_scrubbers((eff_rid, eff_bid))
            if page_cvvs:
                res = _scrub_cvv_values(res, page_cvvs)
        return res

    @router.get("/api/browser/tabs")
    async def browser_tabs_list(session_id: str = "", run_id: str = "", browser_id: str = "") -> dict[str, Any]:
        sid, eff_rid, eff_bid = _resolve_browser_sid(session_id, run_id, browser_id)
        try:
            res = await docker_mgr.sandbox_rpc("GET", "browser/tabs", params={"session_id": sid})
            if eff_rid:
                _, open_tids = orchestrator._extract_tab_context(res)
                orchestrator._prune_closed_tab_taint((eff_rid, eff_bid), open_tids)
                page_cvvs = orchestrator._get_all_cvv_scrubbers((eff_rid, eff_bid))
                if page_cvvs:
                    res = _scrub_cvv_values(res, page_cvvs)
            return res
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/navigate")
    async def browser_navigate(payload: _BrowserNavigatePayload) -> dict[str, Any]:
        try:
            clean_url = _normalize_operator_browser_url(payload.url, allow_empty=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/goto",
                json_body={
                    "session_id": sid,
                    "url": clean_url,
                    "require_running": True,
                    "lightweight": True,
                },
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                url=clean_url,
                is_navigation=True,
                ctx_tool_name="browser_goto",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/back")
    async def browser_back(payload: _BrowserNavSessionPayload) -> dict[str, Any]:
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/back",
                json_body={"session_id": sid, "lightweight": True},
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                is_navigation=bool(isinstance(res, dict) and res.get("navigated")),
                ctx_tool_name="browser_goto",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/forward")
    async def browser_forward(payload: _BrowserNavSessionPayload) -> dict[str, Any]:
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/forward",
                json_body={"session_id": sid, "lightweight": True},
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                is_navigation=bool(isinstance(res, dict) and res.get("navigated")),
                ctx_tool_name="browser_goto",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/reload")
    async def browser_reload(payload: _BrowserReloadPayload) -> dict[str, Any]:
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        body: dict[str, Any] = {"session_id": sid, "lightweight": True}
        if (payload.wait_until or "").strip():
            body["wait_until"] = payload.wait_until.strip()
        try:
            res = await docker_mgr.sandbox_rpc("POST", "browser/reload", json_body=body)
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                is_navigation=False,
                ctx_tool_name="browser_snapshot",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/tabs/new")
    async def browser_tabs_new(payload: _BrowserNewTabPayload) -> dict[str, Any]:
        try:
            clean_url = _normalize_operator_browser_url(payload.url, allow_empty=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        switch_flag = bool(payload.switch)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/tabs/new",
                json_body={"session_id": sid, "url": clean_url, "switch": switch_flag, "lightweight": True},
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                url=clean_url,
                is_navigation=False,
                ctx_tool_name="browser_new_tab",
                pre_taint_gen=pre_taint_gen,
                tool_args={"switch": switch_flag},
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/tabs/switch")
    async def browser_tabs_switch(payload: _BrowserTabIdPayload) -> dict[str, Any]:
        tab_id = (payload.tab_id or "").strip()
        if not tab_id:
            raise HTTPException(status_code=400, detail="tab_id 不能为空")
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/tabs/switch",
                json_body={"session_id": sid, "tab_id": tab_id, "lightweight": True},
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                is_navigation=False,
                ctx_tool_name="browser_switch_tab",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/browser/tabs/close")
    async def browser_tabs_close(payload: _BrowserTabIdPayload) -> dict[str, Any]:
        tab_id = (payload.tab_id or "").strip()
        sid, eff_rid, eff_bid = _resolve_browser_sid(payload.session_id, payload.run_id, payload.browser_id)
        _ensure_operator_can_mutate_browser(eff_rid)
        pre_taint_gen = orchestrator._browser_taint_gen.get((eff_rid, eff_bid), 0)
        try:
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/tabs/close",
                json_body={"session_id": sid, "tab_id": tab_id, "lightweight": True},
            )
            return _sync_operator_browser_state(
                eff_rid,
                eff_bid,
                sid=sid,
                res=res,
                is_navigation=False,
                ctx_tool_name="browser_close_tab",
                pre_taint_gen=pre_taint_gen,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/sandbox/fs/list")
    async def sandbox_fs_list(path: str = "") -> dict[str, Any]:
        try:
            parts = parse_sandbox_rel_parts(path, allow_root=True)
            return await asyncio.to_thread(safe_list_sandbox, store.sandbox_root, parts)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise HTTPException(status_code=404, detail=f"目录不存在: {path}") from exc

    @router.get("/api/sandbox/fs/read")
    async def sandbox_fs_read(path: str, max_bytes: int = 262144) -> dict[str, Any]:
        try:
            parts = parse_sandbox_rel_parts(path, allow_root=False)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        rel_path = "/".join(parts)
        name = parts[-1]
        ext = Path(name).suffix.lower()

        def _read_target() -> dict[str, Any]:
            fd, st = safe_open_read_fd(store.sandbox_root, parts)
            with os.fdopen(fd, "rb") as f:
                size = st.st_size
                sb_path = f"/sandbox/{rel_path}"

                if ext in _IMAGE_EXTS and size <= 8 * 1024 * 1024:
                    mime = mimetypes.guess_type(name)[0] or "image/png"
                    b64 = base64.b64encode(f.read()).decode("ascii")
                    return {
                        "kind": "image",
                        "path": sb_path,
                        "rel_path": rel_path,
                        "name": name,
                        "ext": ext,
                        "size": size,
                        "truncated": False,
                        "mime_type": mime,
                        "data_url": f"data:{mime};base64,{b64}",
                        "content": "",
                    }

                chunk = f.read(max(1024, min(max_bytes, 1048576)))

            if b"\x00" in chunk[:4096]:
                return {
                    "kind": "binary",
                    "path": sb_path,
                    "rel_path": rel_path,
                    "name": name,
                    "ext": ext,
                    "size": size,
                    "truncated": size > 1024,
                    "content": _format_hex_preview(chunk, max_len=1024),
                }

            return {
                "kind": "text",
                "path": sb_path,
                "rel_path": rel_path,
                "name": name,
                "ext": ext,
                "size": size,
                "truncated": size > len(chunk),
                "content": chunk.decode("utf-8", errors="replace"),
            }

        try:
            return await asyncio.to_thread(_read_target)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}") from exc

    @router.get("/api/sandbox/fs/download")
    async def sandbox_fs_download(path: str) -> StreamingResponse:
        """Stream a file inside `/sandbox` via an O_NOFOLLOW-pinned fd (eliminating TOCTOU)."""
        try:
            parts = parse_sandbox_rel_parts(path, allow_root=False)
            fd, st = await asyncio.to_thread(safe_open_read_fd, store.sandbox_root, parts)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}") from exc
        name = parts[-1]
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        clean_name = re.sub(r"[\x00-\x1f\x7f]+", "_", name).replace("\\", "_").replace('"', "_").strip() or "download"
        stem, dot, ext = clean_name.rpartition(".")
        if dot and stem:
            ascii_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "download"
            ascii_ext = re.sub(r"[^A-Za-z0-9]+", "", ext)[:16]
            ascii_fallback = f"{ascii_stem}.{ascii_ext}" if ascii_ext else ascii_stem
        else:
            ascii_fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_name).strip("._-") or "download"
        encoded_name = quote(clean_name, safe="")
        disposition = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_name}"

        fh = os.fdopen(fd, "rb")
        try:
            def _iter_fh():
                try:
                    while True:
                        block = fh.read(65536)
                        if not block:
                            break
                        yield block
                finally:
                    fh.close()

            return StreamingResponse(
                _iter_fh(),
                media_type=mime,
                headers={
                    "Content-Length": str(st.st_size),
                    "Content-Disposition": disposition,
                },
                background=BackgroundTask(fh.close),
            )
        except BaseException:
            fh.close()
            raise

    @router.get("/api/sandbox/fs/archive")
    async def sandbox_fs_archive(path: str) -> StreamingResponse:
        """Package a sandbox folder or file into a bounded ZIP download (dir_fd + O_NOFOLLOW)."""
        try:
            parts = parse_sandbox_rel_parts(path, allow_root=False)
            await asyncio.to_thread(safe_stat_nofollow, store.sandbox_root, parts)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise HTTPException(status_code=404, detail=f"路径不存在: {path}") from exc
        target = store.sandbox_root.joinpath(*parts)
        zip_bytes, archive_meta = await asyncio.to_thread(
            _build_zip_archive_bytes,
            store.sandbox_root,
            [(target, parts[-1])],
        )
        fname = f"{_safe_archive_filename(parts[-1], 'sandbox')}.zip"
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "X-Archive-Truncated": "1" if archive_meta["truncated"] else "0",
                "X-Archive-Included-Count": str(archive_meta["included_files"]),
                "X-Archive-Skipped-Count": str(archive_meta["skipped_count"]),
                "X-Archive-Max-Files": str(archive_meta["max_files"]),
                "X-Archive-Max-Bytes": str(archive_meta["max_bytes"]),
            },
        )

    @router.get("/api/agent/runs/{run_id}/bundle")
    async def agent_run_bundle(run_id: str) -> StreamingResponse:
        """Package a run's sandbox artifacts, workspace deliverables, evidence index, and diagnostics as ZIP."""
        rid = (run_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,80}", rid):
            raise HTTPException(status_code=400, detail="无效的任务 ID")
        run_meta = store.get_agent_run_meta(rid)
        if run_meta is None and rid not in orchestrator.active_runs:
            raise HTTPException(status_code=404, detail="任务不存在")
        entries: list[tuple[Path, str]] = []
        run_dir_names = [rid]
        if not rid.startswith("run_"):
            run_dir_names.append(f"run_{rid}")
        for sub in ("workspace", "artifacts"):
            for dname in run_dir_names:
                raw_candidate = store.sandbox_root / sub / dname
                if raw_candidate.exists() and not raw_candidate.is_symlink():
                    entries.append((raw_candidate, f"{sub}/{dname}"))
                    break
        extra: dict[str, Any] = {}
        extra_warnings: list[dict[str, Any]] = []

        for filename, read_items, id_field in (
            ("diagnostics.json", orchestrator.diagnostics.list_traces, "id"),
            ("evidence_index.json", orchestrator.evidence_center.list, "evidence_id"),
        ):
            try:
                snapshot = await asyncio.to_thread(read_items, rid, limit=10000, for_archive=True)
                items = snapshot["items"]
                total = snapshot["total"]
                if len({item[id_field] for item in items}) != len(items) or len(items) > total:
                    raise ValueError("inconsistent snapshot")
                truncated = len(items) < total
                extra[filename] = {**snapshot, "exported": len(items), "truncated": truncated}
                if truncated:
                    extra_warnings.append({
                        "path": filename, "reason": f"record_limit ({len(items)}/{total})", "size": 0,
                    })
            except Exception as exc:
                extra_warnings.append({"path": filename, "reason": f"read_error: {type(exc).__name__}", "size": 0})
        try:
            extra.update(await asyncio.to_thread(_delivery_summary, store, rid))
        except Exception as exc:
            extra_warnings.append({"path": "report.md", "reason": f"read_error: {type(exc).__name__}", "size": 0})
        zip_bytes, archive_meta = await asyncio.to_thread(
            _build_zip_archive_bytes,
            store.sandbox_root,
            entries,
            extra,
            extra_warnings=extra_warnings,
        )
        fname = f"{_safe_archive_filename(rid, 'run')}-bundle.zip"
        return StreamingResponse(
            io.BytesIO(zip_bytes),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "X-Archive-Truncated": "1" if archive_meta["truncated"] else "0",
                "X-Archive-Included-Count": str(archive_meta["included_files"]),
                "X-Archive-Skipped-Count": str(archive_meta["skipped_count"]),
                "X-Archive-Max-Files": str(archive_meta["max_files"]),
                "X-Archive-Max-Bytes": str(archive_meta["max_bytes"]),
            },
        )

    @router.post("/api/sandbox/fs/cleanup")
    async def sandbox_fs_cleanup(payload: WorkspaceCleanupPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中")
        async with cleanup_lock:
            has_ram_active = any(
                run.status in {"running", "waiting_for_human"} or (run.task and not run.task.done())
                for run in orchestrator.active_runs.values()
            )
            protected_scopes = getattr(orchestrator, "list_protected_artifact_scopes", lambda: set())()
            reclaim_leases = getattr(orchestrator, "_artifact_reclaim_leases", {})
            if has_ram_active or protected_scopes:
                raise HTTPException(status_code=409, detail="仍有任务在执行或等待人工处理，请结束任务后再清理")
            if reclaim_leases:
                raise HTTPException(status_code=409, detail="后台产物回收正在进行中，请稍候重试")
            list_db_active = getattr(store, "list_active_agent_run_ids", None)
            if callable(list_db_active):
                try:
                    db_active = await asyncio.to_thread(list_db_active)
                except Exception as exc:
                    raise HTTPException(status_code=500, detail="无法核验活跃任务状态，已暂停清理") from exc
                if db_active:
                    raise HTTPException(status_code=409, detail="仍有任务在执行或等待人工处理，请结束任务后再清理")
            try:
                removed = await asyncio.to_thread(_clear_workspace, store, payload.scope)
            except ValueError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except OSError as exc:
                store.log_audit("sandbox_fs", "cleanup_failed", {"scope": payload.scope, "errno": exc.errno})
                raise HTTPException(status_code=500, detail="清理未全部完成，请刷新检查文件及权限") from exc
            result = {"scope": payload.scope, "removed": removed}
            store.log_audit("sandbox_fs", "cleanup", result)
            return result

    @router.delete("/api/sandbox/fs/delete")
    async def sandbox_fs_delete(path: str) -> dict[str, Any]:
        """Delete a file or non-root subdirectory inside `/sandbox` strictly via `dir_fd + O_NOFOLLOW`."""
        try:
            parts = parse_sandbox_rel_parts(path, allow_root=False)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        rel_path = "/".join(parts)
        if rel_path in ("", ".", "workspace", "tmp", "artifacts"):
            raise HTTPException(status_code=400, detail="不允许删除沙盒核心根目录")
        try:
            is_dir = await asyncio.to_thread(safe_delete_nofollow, store.sandbox_root, parts)
        except SandboxPathError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise HTTPException(status_code=404, detail=f"路径不存在: {path}") from exc

        sb_path = f"/sandbox/{rel_path}"
        store.log_audit("sandbox_fs", "delete", {"path": sb_path, "was_dir": is_dir})
        return {"deleted": True, "path": sb_path, "rel_path": rel_path, "was_dir": is_dir}

    # --- AI Agent Core Endpoints ---
    @router.get("/api/agent/folders")
    async def agent_list_folders() -> dict[str, Any]:
        return {"folders": await asyncio.to_thread(store.list_run_folders)}

    @router.post("/api/agent/folders")
    async def agent_create_folder(payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            return {"folder": await asyncio.to_thread(store.create_run_folder, payload.name)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/api/agent/folders/{folder_id}")
    async def agent_rename_folder(folder_id: str, payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            updated = store.rename_run_folder(folder_id, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"folder": updated}

    @router.delete("/api/agent/folders/{folder_id}")
    async def agent_delete_folder(folder_id: str) -> dict[str, Any]:
        if not await asyncio.to_thread(store.delete_run_folder, folder_id):
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"deleted": True, "id": folder_id}

    @router.get("/api/agent/runs")
    async def agent_runs(archived: bool = False, search: str = "", limit: int = 60) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 200))

        def _load_runs() -> dict[str, Any]:
            return {
                "runs": store.list_agent_runs(archived=archived, search=search, limit=safe_limit),
                "counts": store.count_agent_runs(),
                "folders": store.list_run_folders(),
            }

        return await asyncio.to_thread(_load_runs)

    def _enrich_fork_and_attachments(
        usage_obj: dict[str, Any] | None,
        msgs: list[Any],
        evs: list[Any],
    ) -> tuple[dict[str, Any], list[Any], list[Any]]:
        usage_out = dict(usage_obj) if isinstance(usage_obj, dict) else {}
        ff = usage_out.get("forked_from")
        if isinstance(ff, dict) and str(ff.get("run_id") or "").strip():
            src_id = str(ff["run_id"]).strip()
            ff_copy = dict(ff)
            ff_copy["source_exists"] = orchestrator._run_exists(src_id)
            usage_out["forked_from"] = ff_copy

        upload_ok_cache: dict[str, bool] = {}

        def _annotate_list(items: list[Any]) -> list[Any]:
            out: list[Any] = []
            for entry in items:
                if not isinstance(entry, dict) or not isinstance(entry.get("attachments"), list):
                    out.append(entry)
                    continue
                new_atts: list[Any] = []
                changed = False
                for att in entry["attachments"]:
                    if not isinstance(att, dict):
                        new_atts.append(att)
                        continue
                    uid = str(att.get("id") or "").strip()
                    if uid:
                        if uid not in upload_ok_cache:
                            upload_ok_cache[uid] = load_chat_upload(store.sandbox_root, uid) is not None
                        if not upload_ok_cache[uid]:
                            att_copy = dict(att)
                            att_copy["unavailable"] = True
                            new_atts.append(att_copy)
                            changed = True
                            continue
                    new_atts.append(att)
                if changed:
                    entry_copy = dict(entry)
                    entry_copy["attachments"] = new_atts
                    out.append(entry_copy)
                else:
                    out.append(entry)
            return out

        return usage_out, _annotate_list(msgs), _annotate_list(evs)

    @router.get("/api/agent/runs/{run_id}")
    async def agent_get_run(
        run_id: str,
        include_messages: bool = True,
        tail_rounds: int | None = None,
        before_msg_index: int | None = None,
        limit_rounds: int = 2,
    ) -> dict[str, Any]:
        active = orchestrator.active_runs.get(run_id)
        if active:
            # Snapshot shallow copies on the event loop, then slice & redact off-loop.
            active_snap = {
                "id": active.run_id,
                "title": active.title,
                "provider_id": active.provider_id,
                "status": active.status,
                "folder_id": active.folder_id,
                "events": [dict(e) if isinstance(e, dict) else e for e in active.events],
                "messages": [dict(m) if isinstance(m, dict) else m for m in active.messages] if include_messages else [],
                "usage": dict(active.usage_totals),
                "checkpoint": dict(active.checkpoint) if isinstance(active.checkpoint, dict) else active.checkpoint,
                "workflow_plan": dict(active.workflow_plan) if isinstance(active.workflow_plan, dict) else active.workflow_plan,
                "compaction": dict(active.context_compaction) if isinstance(active.context_compaction, dict) else {},
            }

            def _build_active() -> dict[str, Any]:
                saved_meta = store.get_agent_run_meta(run_id)
                secret_pairs = store.require_redaction_pairs()
                raw_msgs = active_snap["messages"]
                raw_evs = active_snap["events"]
                sliced_msgs, sliced_evs, history_window = _slice_run_history(
                    raw_msgs,
                    raw_evs,
                    tail_rounds=tail_rounds if include_messages else None,
                    before_msg_index=before_msg_index if include_messages else None,
                    limit_rounds=limit_rounds,
                )
                usage_out, ann_msgs, ann_evs = _enrich_fork_and_attachments(
                    active_snap["usage"], sliced_msgs, sliced_evs
                )
                bundle = redact_secret_values(
                    {
                        "events": ann_evs,
                        "checkpoint": active_snap["checkpoint"],
                        "workflow_plan": active_snap["workflow_plan"],
                        "compaction": active_snap["compaction"],
                        "messages": ann_msgs if include_messages else [],
                    },
                    secret_pairs,
                )
                result = {
                    "id": active_snap["id"],
                    "title": active_snap["title"],
                    "provider_id": active_snap["provider_id"],
                    "status": active_snap["status"],
                    "is_pinned": bool(saved_meta.get("is_pinned", False)) if saved_meta else False,
                    "is_archived": bool(saved_meta.get("is_archived", False)) if saved_meta else False,
                    "folder_id": str(saved_meta.get("folder_id") or active_snap["folder_id"]) if saved_meta else active_snap["folder_id"],
                    "events": bundle["events"],
                    "usage": usage_out,
                    "checkpoint": bundle["checkpoint"],
                    "workflow_plan": bundle["workflow_plan"],
                    "compaction": bundle["compaction"],
                    "history_window": history_window,
                }
                if include_messages:
                    result["messages"] = bundle["messages"]
                return result

            return await asyncio.to_thread(_build_active)

        def _build_saved() -> dict[str, Any] | None:
            saved = store.get_agent_run(run_id, include_messages=include_messages)
            if not saved:
                return None
            secret_pairs = store.require_redaction_pairs()
            raw_msgs = saved.get("messages") or [] if include_messages else []
            raw_evs = saved.get("events") or []
            sliced_msgs, sliced_evs, history_window = _slice_run_history(
                raw_msgs,
                raw_evs,
                tail_rounds=tail_rounds if include_messages else None,
                before_msg_index=before_msg_index if include_messages else None,
                limit_rounds=limit_rounds,
            )
            usage_out, ann_msgs, ann_evs = _enrich_fork_and_attachments(
                saved.get("usage") if isinstance(saved.get("usage"), dict) else {},
                sliced_msgs,
                sliced_evs,
            )
            bundle = redact_secret_values(
                {
                    "events": ann_evs,
                    "checkpoint": saved.get("checkpoint") or {},
                    "workflow_plan": saved.get("workflow_plan") or {},
                    "compaction": saved.get("compaction") or {},
                    "messages": ann_msgs if include_messages else [],
                },
                secret_pairs,
            )
            saved["usage"] = usage_out
            saved["events"] = bundle["events"]
            saved["checkpoint"] = bundle["checkpoint"]
            saved["workflow_plan"] = bundle["workflow_plan"]
            saved["compaction"] = bundle["compaction"]
            saved["history_window"] = history_window
            if include_messages and "messages" in saved:
                saved["messages"] = bundle["messages"]
            return saved

        saved_res = await asyncio.to_thread(_build_saved)
        if not saved_res:
            raise HTTPException(status_code=404, detail="Run not found")
        return saved_res

    @router.post("/api/agent/runs/{run_id}/fork")
    async def agent_fork_run(run_id: str, payload: AgentRunForkPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中，请稍后重试")
        try:
            return await orchestrator.fork_run(
                run_id,
                round_index=payload.round_index,
                title=payload.title,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ForkConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/agent/runs/{run_id}/source-files")
    async def agent_run_source_files(run_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(orchestrator.list_fork_source_files, run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc

    @router.patch("/api/agent/runs/{run_id}")
    async def agent_patch_run(run_id: str, payload: AgentRunPatchPayload) -> dict[str, Any]:
        try:
            updated = orchestrator.update_run_meta(
                run_id,
                title=payload.title,
                is_pinned=payload.is_pinned,
                is_archived=payload.is_archived,
                folder_id=payload.folder_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": updated}

    @router.post("/api/agent/runs/{run_id}/auto-title")
    async def agent_auto_title_run(run_id: str, payload: AgentAutoTitlePayload | None = None) -> dict[str, Any]:
        try:
            return await orchestrator.auto_title_run(
                run_id,
                provider_id=(payload.provider_id if payload else ""),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/api/agent/runs/{run_id}/budget")
    async def agent_update_run_budget(run_id: str, payload: AgentRunBudgetPayload) -> dict[str, Any]:
        try:
            return orchestrator.update_run_budget(
                run_id,
                max_steps=payload.max_steps,
                max_tokens=payload.max_tokens,
                max_cost_usd=payload.max_cost_usd,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    _last_upload_gc: list[float] = [0.0]

    @router.post("/api/agent/uploads")
    async def agent_upload_attachment(request: Request, filename: str = "") -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中，请稍后重试")
        now_ts = time.time()
        if now_ts - _last_upload_gc[0] > 600.0:
            _last_upload_gc[0] = now_ts
            try:
                purge_stale_unbound_chat_uploads(store.sandbox_root)
            except Exception:
                pass
        cl_raw = (request.headers.get("content-length") or "").strip()
        if cl_raw.isdigit() and int(cl_raw) > MAX_CHAT_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"单文件体积超过上限（最大 {MAX_CHAT_UPLOAD_BYTES // (1024 * 1024)} MB）",
            )
        buf = bytearray()
        async for chunk in request.stream():
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > MAX_CHAT_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"单文件体积超过上限（最大 {MAX_CHAT_UPLOAD_BYTES // (1024 * 1024)} MB）",
                )
        raw_name = unquote(request.headers.get("x-upload-filename") or filename or "")
        ctype_hint = request.headers.get("content-type") or ""
        try:
            meta = save_chat_upload(
                store.sandbox_root,
                bytes(buf),
                filename=raw_name,
                content_type_hint=ctype_hint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store.log_audit(
            "chat_upload",
            "upload",
            {"id": meta["id"], "kind": meta["kind"], "name": meta["name"], "size": meta["size"]},
        )
        return {"attachment": meta}

    @router.get("/api/agent/uploads/{upload_id}")
    async def agent_get_upload(upload_id: str, download: bool = False) -> Response:
        loaded = load_chat_upload(store.sandbox_root, upload_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="上传附件不存在或已被清理")
        meta, fpath = loaded
        sec_headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        if meta.get("kind") == "image" and not download:
            try:
                if fpath.stat().st_size <= MAX_CHAT_IMAGE_BYTES:
                    raw_img = fpath.read_bytes()
                    detected = detect_raster_image(raw_img)
                    if detected is not None:
                        return Response(
                            content=raw_img,
                            media_type=detected[0],
                            headers={**sec_headers, "Cache-Control": "private, max-age=3600"},
                        )
            except OSError:
                raise HTTPException(status_code=404, detail="上传附件不存在或已被清理")
        return FileResponse(
            path=str(fpath),
            filename=sanitize_upload_filename(str(meta.get("name") or fpath.name)),
            media_type="application/octet-stream",
            headers=sec_headers,
        )

    @router.delete("/api/agent/uploads/{upload_id}")
    async def agent_delete_upload(upload_id: str) -> dict[str, Any]:
        deleted = delete_unbound_chat_upload(store.sandbox_root, upload_id)
        return {"deleted": deleted, "id": upload_id}

    @router.post("/api/agent/start")
    async def agent_start(payload: AgentStartPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中，请稍后重试")
        try:
            return await orchestrator.start_or_continue_run(
                prompt=payload.prompt,
                provider_id=payload.provider_id,
                reasoning_effort=payload.reasoning_effort,
                task_options=payload.task_options,
                run_id=payload.run_id,
                folder_id=payload.folder_id,
                max_steps=payload.max_steps,
                max_tokens=payload.max_tokens,
                max_cost_usd=payload.max_cost_usd,
                reference_targets=payload.reference_targets,
                attachment_ids=payload.attachment_ids,
            )
        except SkillValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RunDeletedError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RunLifecycleConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/agent/runs/{run_id}/browser-preview")
    async def agent_browser_preview(
        run_id: str, browser_id: str = "default", refresh: bool = False
    ) -> dict[str, Any]:
        try:
            rid = orchestrator.validate_preview_run_id(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="会话不存在") from exc
        if refresh:
            meta = await orchestrator.refresh_browser_preview(rid, browser_id=browser_id)
        else:
            meta = orchestrator.get_browser_preview_meta(rid, browser_id=browser_id)
        return {"preview": meta}

    @router.get("/api/agent/runs/{run_id}/browser-frame")
    async def agent_browser_frame(run_id: str, browser_id: str = "default") -> Response:
        try:
            rid = orchestrator.validate_preview_run_id(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="会话不存在") from exc
        frame = orchestrator.get_browser_frame_bytes(rid, browser_id=browser_id)
        if not frame:
            raise HTTPException(status_code=404, detail="No browser preview frame available")
        raw_bytes, meta = frame
        return Response(
            content=raw_bytes,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "X-Browser-Id": str(meta.get("browser_id") or "default"),
                "X-Frame-Seq": str(meta.get("seq") or 0),
            },
        )

    @router.post("/api/agent/runs/{run_id}/plan/action")
    async def agent_plan_action(run_id: str, payload: AgentPlanActionPayload) -> dict[str, Any]:
        try:
            return await orchestrator.apply_plan_step_action(
                run_id,
                step_id=payload.step_id,
                action=payload.action,
                note=payload.note,
                continue_run=payload.continue_run,
                provider_id=payload.provider_id,
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/agent/runs/{run_id}/steer")
    async def agent_steer(run_id: str, payload: AgentSteerPayload) -> dict[str, Any]:
        try:
            return orchestrator.steer_run(
                run_id,
                content=payload.content,
                reference_targets=payload.reference_targets,
                attachment_ids=payload.attachment_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            msg = str(exc)
            status_code = 409 if ("未在执行中" in msg or "正在结束" in msg or "队列已满" in msg) else 400
            raise HTTPException(status_code=status_code, detail=msg) from exc

    @router.delete("/api/agent/runs/{run_id}/steer/{steer_id}")
    async def agent_cancel_steer(run_id: str, steer_id: str) -> dict[str, Any]:
        try:
            return orchestrator.cancel_steer(run_id, steer_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            msg = str(exc)
            status_code = 409 if ("已生效" in msg or "已取消" in msg or "正在结束" in msg) else 400
            raise HTTPException(status_code=status_code, detail=msg) from exc

    @router.post("/api/agent/runs/{run_id}/compact")
    async def agent_compact_context(
        run_id: str, payload: AgentAutoTitlePayload | None = None
    ) -> dict[str, Any]:
        try:
            res = await orchestrator.compact_run_context(
                run_id, provider_id=payload.provider_id if payload else ""
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        secret_pairs = store.require_redaction_pairs()
        return redact_secret_values(res, secret_pairs)

    @router.post("/api/agent/runs/{run_id}/resume")
    async def agent_resume(run_id: str, payload: AgentResumePayload) -> dict[str, Any]:
        try:
            return orchestrator.resume_from_human(
                run_id,
                note=payload.note,
                action=payload.action,
                selected=payload.selected,
                custom_text=payload.custom_text,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc

    @router.post("/api/agent/runs/{run_id}/takeover")
    async def agent_takeover(
        run_id: str, payload: _AgentTakeoverPayload | None = None
    ) -> dict[str, Any]:
        try:
            return orchestrator.request_manual_takeover(
                run_id,
                browser_id=(payload.browser_id if payload else "default"),
                reason=(payload.reason if payload else ""),
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/agent/runs/{run_id}/reference-approval")
    async def agent_reference_approval(run_id: str, payload: AgentReferenceApprovalPayload) -> dict[str, Any]:
        decision = payload.decision if payload.decision in ("approve", "deny") else "deny"
        scope = payload.scope if payload.scope in ("once", "session") else "once"
        try:
            return orchestrator.resolve_reference_approval(
                run_id,
                decision=decision,
                scope=scope,
                request_id=payload.request_id,
            )
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/api/agent/runs/{run_id}/stop")
    async def agent_stop(run_id: str) -> dict[str, Any]:
        try:
            return await orchestrator.stop_run(run_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc

    @router.delete("/api/agent/runs/{run_id}")
    async def agent_delete_run(run_id: str) -> dict[str, Any]:
        try:
            deleted = await orchestrator.delete_run(run_id)
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise
            raise HTTPException(503, "数据库完整性异常，请暂停写入并检查备份。Database integrity error.") from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True, "run_id": run_id}

    return router

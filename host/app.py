"""jinghong Host Supervisor & Web Console Server (listens on 127.0.0.1:10000)."""

from __future__ import annotations

import asyncio
import base64
import bisect
import hmac
import inspect
import json
import mimetypes
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, unquote

import httpx
import websockets
from fastapi import FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent_orchestrator import (
    AgentOrchestrator,
    make_browser_session_key,
    normalize_browser_id,
    parse_browser_session_key,
)
from .analysis_api import analysis_router
from .app_updater import AppReleaseChecker, read_app_version
from .auth import AuthManager, FAILURE_DELAY, auth_disabled, client_key, request_ip
from .backup_manager import BackupRestoreError, export_encrypted_backup, import_encrypted_backup
from .camoucat_provisioner import CamoucatProvisioner
from .cf_temp_email import CfTempEmailError
from .changelog import read_changelog
from .chat_uploads import (
    MAX_CHAT_IMAGE_BYTES,
    MAX_CHAT_UPLOAD_BYTES,
    delete_unbound_chat_upload,
    detect_raster_image,
    load_chat_upload,
    purge_stale_unbound_chat_uploads,
    sanitize_upload_filename,
    save_chat_upload,
)
from .docker_manager import DockerSandboxManager
from .document_parser import parse_builtin_document
from .feishu_app import FeishuCallbackService, FeishuLongConnectionManager
from .llm_gateway import UnifiedLLMGateway, _scrub_keys_from_text
from .log_utils import log_exception
from .maildesk_bridge import MaildeskScopedGateway
from .mail_site_usage import MailSiteUsageConflictError
from .notifications import NotificationError
from .watchdog import SystemWatchdog
from .rea_provisioner import ReaProvisioner
from .remote_approval import RemoteApprovalManager, render_mobile_approval_html
from .source_params import inspect_source_parameters
from .source_runner import SourceExecutionRunner
from .state_db import PROJECT_ROOT, HostStateStore, parse_api_keys, redact_secret_values
from .tls_policy import allow_domain
from .totp import generate_totp
from .yescaptcha import DEFAULT_API_BASE, YesCaptchaClient, YesCaptchaError, normalize_api_base

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
WEB_DIR = (Path(os.environ.get("JINGHONG_CODE_ROOT") or PROJECT_ROOT) / "web").resolve()
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
_INTERNAL_USER_MSG_RE = re.compile(r"^\[(?:熔断|恢复信息|系统|内部|提示)")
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


def _resolve_sandbox_host_path(
    store: HostStateStore, raw_path: str, *, allow_root: bool = True
) -> tuple[Path, str]:
    """Strictly resolve a relative or `/sandbox/...` path inside `store.sandbox_root` without symlink escape."""
    root = store.sandbox_root.resolve()
    raw = (raw_path or "").strip()
    if raw in ("", ".", "/", "/sandbox"):
        sub = ""
    elif raw.startswith("/sandbox/"):
        sub = raw[len("/sandbox/") :]
    elif raw.startswith("/"):
        raise ValueError(f"禁止访问沙盒外部路径: {raw}")
    else:
        sub = raw

    cur = root
    clean_parts: list[str] = []
    for seg in sub.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise ValueError("禁止上级目录越界访问 (..)")
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"禁止访问沙盒软链接: {seg}")
        clean_parts.append(seg)

    resolved = cur.resolve()
    if resolved != root and not str(resolved).startswith(str(root) + os.sep):
        raise ValueError("沙盒目录边界校验失败")
    if not allow_root and resolved == root:
        raise ValueError("请选择具体文件而非根目录")
    return resolved, "/".join(clean_parts)


def _format_hex_preview(data: bytes, max_len: int = 1024) -> str:
    sample = data[:max_len]
    lines: list[str] = []
    for offset in range(0, len(sample), 16):
        chunk = sample[offset : offset + 16]
        hex_cols = " ".join(f"{b:02x}" for b in chunk)
        ascii_cols = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        lines.append(f"{offset:08x}  {hex_cols:<47}  |{ascii_cols}|")
    return "\n".join(lines)


# --- Module-Level Request Models (required for FastAPI + postponed annotations) ---
class ProviderPayload(BaseModel):
    id: str = ""
    name: str
    protocol: str  # openai_chat | openai_responses | anthropic_messages | gemini_native
    base_url: str
    model: str
    api_key: str = ""
    api_keys: list[str] = Field(default_factory=list)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""
    # 0 = 未指定：编辑同一模型时保留原配置，否则使用默认值。
    max_tokens: int = 0
    context_window: int = Field(default=0, ge=0)
    input_price_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    output_price_per_1m: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    is_default: bool = False
    is_vision: bool = False
    is_utility: bool | None = None
    reasoning_effort: str = ""
    reasoning_efforts: list[str] = Field(default_factory=list)


class ProviderFetchModelsPayload(BaseModel):
    id: str = ""
    protocol: str = "openai_chat"
    base_url: str
    api_key: str = ""
    api_keys: list[str] = Field(default_factory=list)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""


class ProxyImportPayload(BaseModel):
    raw_text: str
    region_default: str = "any"
    default_protocol: str = "socks5h"


class ProxyClearPayload(BaseModel):
    only_failed: bool = True


class ProxyAllocatePayload(BaseModel):
    slot_id: int = 1
    proxy_id: str = ""
    region: str = "any"
    sticky_session: str = ""
    allow_direct_fallback: bool | None = None


class MailImportPayload(BaseModel):
    raw_text: str
    default_kind: str = "auto"
    icloud_master_email: str = ""


class ICloudMasterPayload(BaseModel):
    email: str
    app_password: str = ""
    imap_host: str = "imap.mail.me.com"
    imap_port: int = 993


class MailLeasePayload(BaseModel):
    target_scope: str = "manual"
    strategy: str = "cursor"
    specific_email: str = ""
    provider: str = "any"
    domain: str = ""
    site_key: str = ""
    purpose: str = "register"
    include_tag_ids: list[str] = Field(default_factory=list)
    exclude_tag_ids: list[str] = Field(default_factory=list)
    run_id: str = ""
    browser_id: str = ""


class MailTagCreatePayload(BaseModel):
    name: str
    color: str = "slate"
    sort_order: int = 0


class MailTagUpdatePayload(BaseModel):
    name: str | None = None
    color: str | None = None
    sort_order: int | None = None


class MailAccountTagsSetPayload(BaseModel):
    tag_ids: list[str] = Field(default_factory=list)


class MailAccountTagsBatchPayload(BaseModel):
    emails: list[str] = Field(default_factory=list)
    add_tag_ids: list[str] = Field(default_factory=list)
    remove_tag_ids: list[str] = Field(default_factory=list)


class MailSiteUsageReportPayload(BaseModel):
    status: str
    run_id: str = ""
    evidence: str = ""
    note: str = ""


class MailQueryPayload(BaseModel):
    email: str
    top: int = 10
    subject_keyword: str = ""
    sender_keyword: str = ""
    include_sanitized_body: bool = True


class ICloudAliasPayload(BaseModel):
    account_id: str
    label: str = "jinghong"


class DomainMailProviderPayload(BaseModel):
    id: str = ""
    name: str = ""
    base_url: str
    admin_password: str = ""
    clear_admin_password: bool = False
    site_password: str = ""
    clear_site_password: bool = False
    default_domain: str = ""
    domains: list[str] | None = None
    random_subdomain_domains: list[str] | None = None
    enable_prefix: bool = True
    enable_random_subdomain: bool = False
    name_prefix: str = ""
    name_length: int = 10
    auto_create_on_lease: bool = True
    enabled: bool = True
    disable_admin_password_check: bool | None = None
    server_version: str | None = None


class DomainMailProviderTestPayload(BaseModel):
    provider_id: str = ""
    base_url: str
    admin_password: str = ""
    clear_admin_password: bool = False
    site_password: str = ""
    clear_site_password: bool = False


class DomainMailCreatePayload(BaseModel):
    provider_id: str
    name: str = ""
    domain: str = ""
    label: str = ""
    enable_prefix: bool | None = None
    enable_random_subdomain: bool | None = None


class DomainMailSyncPayload(BaseModel):
    provider_id: str
    max_count: int = 200


class WorkspaceCleanupPayload(BaseModel):
    scope: Literal["tmp", "workspace", "both"]
    confirm: Literal[True]


class VaultEntryPayload(BaseModel):
    site: str
    kind: Literal["account", "api_key", "token", "cookie", "totp", "bank_card"] = "account"
    label: str
    account: str = ""
    secret: str = ""
    card_number: str = ""
    card_expiry: str = ""
    card_cvv: str = ""
    note: str = ""
    status: Literal["active", "review", "expired"] = "active"


class VaultEntryPatchPayload(BaseModel):
    site: str | None = None
    kind: Literal["account", "api_key", "token", "cookie", "totp", "bank_card"] | None = None
    label: str | None = None
    account: str | None = None
    secret: str | None = None
    card_number: str | None = None
    card_expiry: str | None = None
    card_cvv: str | None = None
    note: str | None = None
    status: Literal["active", "review", "expired"] | None = None


class VaultRevealPayload(BaseModel):
    confirm: bool = False
    purpose: Literal["reveal", "copy"] = "reveal"
    field: Literal["all", "card_number", "cvv"] = "all"


class VaultTotpPayload(BaseModel):
    confirm: bool = False
    purpose: Literal["view", "copy"] = "view"


class DocumentPayload(BaseModel):
    site: str = ""
    title: str
    summary: str = ""
    body_md: str = ""
    tags: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"
    source_run_id: str = ""
    evidence: list[Any] = Field(default_factory=list)


class DocumentPatchPayload(BaseModel):
    site: str | None = None
    title: str | None = None
    summary: str | None = None
    body_md: str | None = None
    tags: list[str] | None = None
    confidence: Literal["low", "medium", "high"] | None = None
    source_run_id: str | None = None
    evidence: list[Any] | None = None


class DocumentUploadPayload(BaseModel):
    filename: str = ""
    content: str = ""


class ProposalPatchPayload(BaseModel):
    payload: dict[str, Any]
    summary: str | None = None
    expected_hash: str | None = None


class ProposalApprovePayload(BaseModel):
    expected_hash: str
    note: str = ""


class ProposalRejectPayload(BaseModel):
    note: str = ""
    expected_hash: str | None = None


def _clear_workspace(store: HostStateStore, scope: str) -> int:
    names = ("tmp", "workspace") if scope == "both" else (scope,)
    roots = []
    for name in names:
        if name not in {"tmp", "workspace"}:
            raise ValueError("无效的清理范围")
        root, _ = _resolve_sandbox_host_path(store, name, allow_root=False)
        root.mkdir(exist_ok=True)
        roots.append(root)
    removed = 0
    for root in roots:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.name, dir_fd=directory)
                    else:
                        os.unlink(entry.name, dir_fd=directory)
                    removed += 1
        finally:
            os.close(directory)
    return removed


class AgentStartPayload(BaseModel):
    prompt: str = ""
    provider_id: str = ""
    run_id: str = ""
    folder_id: str = ""
    max_steps: int = Field(default=0, ge=0)
    max_tokens: int = Field(default=0, ge=0)
    max_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    # Targets the operator picked by hand before sending (document/vault ids).
    # A hand-picked target is pre-authorized; autonomous calls still pause for approval.
    reference_targets: list[dict[str, str]] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)


class AgentSteerPayload(BaseModel):
    content: str = ""
    reference_targets: list[dict[str, str]] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)


class AgentResumePayload(BaseModel):
    note: str = ""
    action: Literal["submit", "confirm", "cancel", "skip"] = "submit"
    selected: list[str] = Field(default_factory=list)
    custom_text: str = ""


class AgentReferenceApprovalPayload(BaseModel):
    decision: str = "approve"
    scope: str = "once"
    request_id: str = ""


class AgentRunPatchPayload(BaseModel):
    title: str | None = None
    is_pinned: bool | None = None
    is_archived: bool | None = None
    folder_id: str | None = None


class AgentPlanActionPayload(BaseModel):
    step_id: str
    action: str  # focus | skip | retry
    note: str = ""
    continue_run: bool = False
    provider_id: str = ""


class AgentAutoTitlePayload(BaseModel):
    provider_id: str = ""


class AgentRunBudgetPayload(BaseModel):
    max_steps: int = Field(default=0, ge=0)
    max_tokens: int = Field(default=0, ge=0)
    max_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class AgentFolderPayload(BaseModel):
    name: str


class RuntimeInstallPayload(BaseModel):
    version: str = ""
    mode: str = "install"


class AppUpdatePayload(BaseModel):
    tag: str = ""
    force: bool = False


class AppRollbackPayload(BaseModel):
    force: bool = False


class YesCaptchaTestPayload(BaseModel):
    api_base: str | None = None
    client_key: str | None = None


class BrowserStartPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    use_slot_id: int = 0
    use_proxy: bool = True
    capture_id: str = ""
    block_heavy_media: bool = False
    reset: bool = False
    profile_id: str = ""


class BrowserProfileUpsertPayload(BaseModel):
    id: str = ""
    name: str
    site: str = ""
    proxy_region: str = "any"
    locale: str = "en-US"
    timezone: str = "America/New_York"
    notes: str = ""
    capture_from_session: bool = False
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""


class BackupExportPayload(BaseModel):
    password: str


class BackupImportPayload(BaseModel):
    bundle: str
    password: str
    mode: Literal["merge", "replace"] = "merge"


class BrowserSessionPayload(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    include_children: bool = False


class LoginPayload(BaseModel):
    username: str = ""
    password: str = ""
    remember: bool = False


class SetupPayload(BaseModel):
    username: str = "admin"
    password: str = ""


class PasswordChangePayload(BaseModel):
    old_password: str = ""
    new_password: str = ""


class SessionRevokePayload(BaseModel):
    session_id: str = ""


class SourceScriptPayload(BaseModel):
    site: str = ""
    title: str
    filename: str = ""
    language: str = "python"
    description: str = ""
    code: str
    tags: list[str] = Field(default_factory=list)
    default_use_proxy: bool = True
    default_proxy_region: str = "any"
    default_use_mail: bool = True
    default_mail_provider: str = "any"
    default_mail_domain: str = ""
    source_run_id: str = ""


class SourceScriptPatchPayload(BaseModel):
    site: str | None = None
    title: str | None = None
    filename: str | None = None
    language: str | None = None
    description: str | None = None
    code: str | None = None
    tags: list[str] | None = None
    default_use_proxy: bool | None = None
    default_proxy_region: str | None = None
    default_use_mail: bool | None = None
    default_mail_provider: str | None = None
    default_mail_domain: str | None = None
    schedule_enabled: bool | None = None
    schedule_interval_min: int | None = None
    schedule_params: dict[str, Any] | None = None


class SourceInspectPayload(BaseModel):
    code: str = ""
    language: str = "python"


class SourceRunPayload(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)
    extra_args: list[str] | str = Field(default_factory=list)
    extra_env: dict[str, str] = Field(default_factory=dict)
    use_proxy: bool | None = None
    proxy_region: str | None = None
    use_mail: bool | None = None
    mail_provider: str | None = None
    mail_domain: str | None = None
    timeout_sec: float = 300.0
    vault_ids: list[str] = Field(default_factory=list)
    auto_save_vault: bool = False


class EventHub:
    """Broadcasts live agent and system events to connected Web Console tabs."""

    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        if not self.clients or self._loop is None:
            return
        msg = json.dumps({"event": event_type, "data": data}, ensure_ascii=False)
        for ws in list(self.clients):
            self._loop.create_task(self._safe_send(ws, msg))

    async def _safe_send(self, ws: WebSocket, msg: str) -> None:
        try:
            await ws.send_text(msg)
        except Exception as exc:
            self.clients.discard(ws)
            log_exception("EventHub._safe_send: ws.send_text", exc)


def create_workbench_app(data_dir: Path | None = None) -> FastAPI:
    store = HostStateStore(data_dir=data_dir)
    cleanup_lock = asyncio.Lock()
    hub = EventHub()
    docker_mgr = DockerSandboxManager(store=store)
    mail_gw = MaildeskScopedGateway(store=store)
    watchdog = SystemWatchdog(store=store)
    llm_gw = UnifiedLLMGateway(watchdog=watchdog)
    remote_approval = RemoteApprovalManager(signing_key=store._vault_master_key)
    orchestrator = AgentOrchestrator(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        llm_gw=llm_gw,
        event_broadcaster=hub.emit,
        watchdog=watchdog,
    )
    remote_approval.bind_orchestrator(orchestrator)
    orchestrator.notifier._action_url_builder = remote_approval.build_action_url
    orchestrator.notifier._card_context_builder = remote_approval.build_card_context
    feishu_callback = FeishuCallbackService(
        remote_approval=remote_approval,
        store=store,
        orchestrator=orchestrator,
    )
    feishu_ws = FeishuLongConnectionManager(
        config_loader=lambda: store.get_notification_settings(include_secrets=True),
        callback_service=feishu_callback,
    )
    source_runner = SourceExecutionRunner(
        store=store,
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        event_broadcaster=hub.emit,
        notifier=orchestrator.notifier,
    )
    rea_provisioner = ReaProvisioner(store.data_dir)
    camoucat_provisioner = CamoucatProvisioner(store.data_dir, docker_mgr=docker_mgr)
    app_updater = AppReleaseChecker(
        PROJECT_ROOT,
        data_dir=store.data_dir,
        docker_mgr=docker_mgr,
        orchestrator=orchestrator,
    )
    auth = AuthManager(store)
    novnc_http_client: httpx.AsyncClient | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal novnc_http_client
        novnc_http_client = httpx.AsyncClient(timeout=15.0, trust_env=False)
        hub.bind_loop(asyncio.get_running_loop())
        store.scrub_vault_secrets_from_runs()
        store.mark_stale_source_executions_stopped()
        orchestrator.recover_interrupted_runs()
        for cleanup in (orchestrator.diagnostics.recover_stale_running, orchestrator.evidence_center.purge_expired):
            try:
                await asyncio.to_thread(cleanup)
            except Exception as exc:
                log_exception("analysis startup maintenance", exc)
        source_runner.start_scheduler()
        await feishu_ws.reconcile()
        try:
            yield
        finally:
            await feishu_ws.stop()
            await source_runner.shutdown()
            await orchestrator.notifier.aclose()
            if novnc_http_client is not None:
                await novnc_http_client.aclose()
                novnc_http_client = None

    app = FastAPI(title="jinghong Web Console", lifespan=lifespan)
    app.include_router(analysis_router(orchestrator))
    app.state.store = store
    app.state.docker_mgr = docker_mgr
    app.state.mail_gw = mail_gw
    app.state.watchdog = watchdog
    app.state.llm_gw = llm_gw
    app.state.orchestrator = orchestrator
    app.state.source_runner = source_runner
    app.state.rea_provisioner = rea_provisioner
    app.state.camoucat_provisioner = camoucat_provisioner
    app.state.app_updater = app_updater
    bg_tasks: set[asyncio.Task[Any]] = set()
    app.state._bg_tasks = bg_tasks

    def _spawn_bg_task(coro: Any) -> asyncio.Task[Any]:
        t = asyncio.create_task(coro)
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)
        return t
    app.state.auth = auth
    app.state.remote_approval = remote_approval
    app.state.feishu_callback = feishu_callback
    app.state.feishu_ws = feishu_ws

    # --- Authentication (session cookie issued by /api/auth/login) ---
    def _secure(request: Request) -> bool:
        return AuthManager.is_secure_request(
            request.url.scheme, request.headers.get("x-forwarded-proto", "")
        )

    def _set_session_cookie(response: Response, sid: str, remember: bool, secure: bool) -> None:
        max_age = 30 * 24 * 3600 if remember else 7 * 24 * 3600
        response.headers.append(
            "Set-Cookie", auth.build_cookie(sid, max_age=max_age, secure=secure)
        )

    @app.get("/api/auth/session")
    async def auth_session(request: Request) -> dict[str, Any]:
        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if auth_disabled():
            return {"authenticated": True, "auth_disabled": True, "username": auth.username()}
        return {
            "authenticated": bool(sid) and auth.validate_session(sid),
            "auth_disabled": False,
            "needs_setup": not auth.has_account(),
            "username": auth.username(),
        }

    @app.post("/api/auth/setup")
    async def auth_setup(payload: SetupPayload, request: Request) -> dict[str, Any]:
        if auth.has_account():
            raise HTTPException(status_code=409, detail="管理员账号已存在")
        try:
            auth.set_account(payload.username, payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sid = auth.create_session(ua=request.headers.get("user-agent", ""), ip=request_ip(request))
        resp = JSONResponse({"authenticated": True, "username": auth.username()})
        _set_session_cookie(resp, sid, False, _secure(request))
        return resp

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginPayload, request: Request) -> Response:
        if not auth.has_account():
            return JSONResponse(
                {"detail": "尚未设置管理员密码", "needs_setup": True}, status_code=428
            )
        key = client_key(request)
        try:
            ok = auth.check_login(
                payload.username or auth.username(), payload.password, key
            )
        except PermissionError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        if not ok:
            # Constant-ish delay so a failure costs the same regardless of which
            # field was wrong; the check itself runs in the threadpool.
            await asyncio.sleep(FAILURE_DELAY)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        sid = auth.create_session(
            ua=request.headers.get("user-agent", ""),
            ip=request_ip(request),
            remember=payload.remember,
        )
        resp = JSONResponse({"authenticated": True, "username": auth.username()})
        _set_session_cookie(resp, sid, payload.remember, _secure(request))
        return resp

    @app.get("/api/tls/allow")
    async def tls_allow(domain: str = "") -> Response:
        """Caddy's `ask` hook for on-demand TLS: 2xx approves, 4xx rejects."""
        ok, host = allow_domain(domain)
        if not ok:
            return JSONResponse(
                {"allow": False, "domain": host, "reason": "仅允许私有地址或 *.local 主机名"},
                status_code=403,
            )
        return JSONResponse({"allow": True, "domain": host})

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request) -> Response:
        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if sid:
            auth.revoke_session(sid)
        resp = JSONResponse({"ok": True})
        resp.headers.append("Set-Cookie", auth.clear_cookie(secure=_secure(request)))
        return resp

    @app.get("/api/auth/sessions")
    async def auth_sessions(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        current_id = ""
        if current:
            import hashlib as _hl

            current_id = _hl.sha256(current.encode("utf-8")).hexdigest()[:12]
        return {"sessions": auth.list_sessions(), "current_id": current_id}

    @app.post("/api/auth/sessions/revoke")
    async def auth_revoke_session(payload: SessionRevokePayload, request: Request) -> dict[str, Any]:
        if not payload.session_id:
            raise HTTPException(status_code=400, detail="缺少会话标识")
        try:
            removed = auth.revoke_by_prefix(payload.session_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"revoked": removed}

    @app.post("/api/auth/sessions/revoke-others")
    async def auth_revoke_others(request: Request) -> dict[str, Any]:
        current = auth.sid_from_cookie(request.headers.get("cookie", ""))
        return {"revoked": auth.revoke_others(current)}

    @app.post("/api/auth/password")
    async def auth_change_password(payload: PasswordChangePayload) -> dict[str, Any]:
        try:
            auth.change_password(payload.old_password, payload.new_password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    # --- System & Docker Lifecycle ---
    @app.get("/api/system/status")
    async def system_status() -> dict[str, Any]:
        docker_st = await docker_mgr.health()
        mail_counts = mail_gw.count_by_kind()
        cf_st, rea_st = await asyncio.gather(
            camoucat_provisioner.status_async(),
            rea_provisioner.status_async(),
        )
        return {
            "workbench": "jinghong",
            "app": app_updater.status(),
            "docker": docker_st,
            "mail_counts": mail_counts,
            "maildesk_cached_accounts": mail_counts["total"],
            "providers_count": len(store.list_providers()),
            "proxies_count": len(store.list_proxies()),
            "runtimes": {
                "camoucat_installed": bool(cf_st.get("installed")),
                "camoucat_update_available": bool(cf_st.get("update_available")),
                "rea_installed": bool(rea_st.get("installed")),
                "rea_update_available": bool(rea_st.get("update_available")),
                "ready_count": int(bool(cf_st.get("installed"))) + int(bool(rea_st.get("installed"))),
                "total_count": 2,
                "updates_count": int(bool(cf_st.get("update_available"))) + int(bool(rea_st.get("update_available"))),
            },
            "settings": store.get_settings(),
        }

    @app.put("/api/system/settings")
    async def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            if not isinstance(patch, dict):
                raise ValueError("配置参数须为 JSON 对象")
            wd_keys = {k: v for k, v in patch.items() if str(k).startswith("watchdog_")}
            other_keys = {k: v for k, v in patch.items() if not str(k).startswith("watchdog_")}
            if wd_keys:
                from .watchdog.policy import validate_config_patch

                validate_config_patch(wd_keys, actor="host_api")
            if other_keys:
                store.update_settings(other_keys)
            if wd_keys:
                await asyncio.to_thread(watchdog.update_config, wd_keys, actor="host_api")
            return {"settings": store.get_settings()}
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, YesCaptchaError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/system/backup/export")
    async def system_backup_export(payload: BackupExportPayload) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(export_encrypted_backup, store, password=payload.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    backup_import_lock = asyncio.Lock()

    @app.post("/api/system/backup/import")
    async def system_backup_import(payload: BackupImportPayload) -> dict[str, Any]:
        if backup_import_lock.locked():
            raise HTTPException(status_code=409, detail="备份恢复正在执行中，请勿重复提交")
        async with backup_import_lock:
            if any(
                run.status in {"running", "waiting_for_human"}
                or (run.task and not run.task.done())
                or bool(getattr(run, "persist_inflight", False))
                for run in orchestrator.active_runs.values()
            ) or bool(source_runner.list_active_executions()):
                raise HTTPException(status_code=409, detail="仍有任务或源码脚本正在执行中，请等待结束或停止后再导入备份")
            try:
                res = await asyncio.to_thread(
                    import_encrypted_backup,
                    store,
                    bundle=payload.bundle,
                    password=payload.password,
                    mode=payload.mode,
                )
                llm_gw.key_pool.clear_all() if hasattr(llm_gw.key_pool, "clear_all") else None
                for rid, rstate in list(orchestrator.active_runs.items()):
                    if (
                        rstate.status not in {"running", "waiting_for_human"}
                        and not (rstate.task and not rstate.task.done())
                        and not getattr(rstate, "persist_inflight", False)
                    ):
                        orchestrator.active_runs.pop(rid, None)
                return res
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except BackupRestoreError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/site-health")
    async def site_health_list(site: str = "", kind: str = "", limit: int = 100) -> dict[str, Any]:
        return {"stats": store.list_site_resource_stats(site=site, kind=kind, limit=limit)}

    @app.get("/remote-action/{token}")
    async def remote_action_page(token: str) -> Response:
        state = remote_approval.inspect_pending_state(token, orchestrator)
        page_html = render_mobile_approval_html(token, state)
        return Response(
            content=page_html,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            },
        )

    @app.post("/api/public/remote-action/{token}")
    async def remote_action_submit(
        token: str,
        request: Request,
        x_remote_confirm: str = Header(default=""),
    ) -> dict[str, Any]:
        ip = request_ip(request)
        if not remote_approval.check_rate_limit(ip):
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
        if x_remote_confirm.strip() != "1":
            remote_approval.record_failure(ip)
            raise HTTPException(status_code=400, detail="缺少交互确认请求头")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {}
        try:
            return await remote_approval.submit_action(
                token,
                body,
                orchestrator=orchestrator,
                store=store,
                client_ip=ip,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/public/feishu/callback")
    async def feishu_card_callback(request: Request) -> JSONResponse:
        ip = request_ip(request)
        if not remote_approval.check_rate_limit(ip, bucket="feishu"):
            return JSONResponse({"detail": "请求过于频繁，请稍后再试"}, status_code=429)
        content_len = request.headers.get("content-length") or ""
        if content_len.isdigit() and int(content_len) > 1024 * 1024:
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
        raw_body = await request.body()
        if len(raw_body) > 1024 * 1024:
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
        cfg = store.get_notification_settings(include_secrets=True)
        status_code, resp_body = await feishu_callback.handle_http_callback(
            raw_body,
            dict(request.headers),
            cfg,
            client_ip=ip,
        )
        return JSONResponse(resp_body, status_code=status_code)

    @app.post("/api/system/yescaptcha/test")
    async def yescaptcha_test(payload: YesCaptchaTestPayload | None = None) -> dict[str, Any]:
        settings = store.get_settings()
        try:
            # Explicit `api_base` (including `""`) follows the exact same normalization rule as `PUT /api/system/settings`
            # (`""` -> DEFAULT_API_BASE). Omitting `api_base` tests the currently stored endpoint.
            if payload is not None and payload.api_base is not None:
                target_base = normalize_api_base(payload.api_base)
            else:
                target_base = normalize_api_base(str(settings.get("yescaptcha_api_base") or DEFAULT_API_BASE))

            supplied_key = (payload.client_key or "").strip() if payload and payload.client_key is not None else ""
            if supplied_key:
                raw_key = supplied_key
            else:
                stored_key = store.get_yescaptcha_client_key()
                if not stored_key:
                    if settings.get("yescaptcha_key_status") == "corrupted":
                        raise YesCaptchaError(
                            "已保存的 YesCaptcha 密钥无法解密（主密钥可能已变更），请先清除或重新填写 clientKey"
                        )
                    raise YesCaptchaError("尚未配置 YesCaptcha clientKey")
                bound_base = store.get_yescaptcha_key_api_base()
                if bound_base and target_base != bound_base:
                    raise YesCaptchaError(
                        "已保存的 clientKey 仅绑定原服务地址；测试其他 API Base 时请单独输入 clientKey"
                    )
                raw_key = stored_key

            client = YesCaptchaClient(
                client_key=raw_key,
                api_base=target_base,
            )
            return await client.get_balance()
        except (ValueError, YesCaptchaError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/system/notifications")
    async def get_notifications() -> dict[str, Any]:
        return {
            "notifications": store.get_notification_settings(include_secrets=False),
            "feishu_ws_status": feishu_ws.status(),
        }

    @app.put("/api/system/notifications")
    async def update_notifications(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            updated = store.update_notification_settings(patch)
        except (ValueError, NotificationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await feishu_ws.reconcile()
        return {"notifications": updated, "feishu_ws_status": feishu_ws.status()}

    @app.post("/api/system/notifications/feishu/reconnect")
    async def reconnect_feishu_ws() -> dict[str, Any]:
        await feishu_ws.stop()
        await feishu_ws.reconcile()
        return {"ok": True, "feishu_ws_status": feishu_ws.status()}

    @app.post("/api/system/notifications/test")
    async def test_notifications(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await orchestrator.notifier.send_test(payload or None)
        except (ValueError, NotificationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/system/audit-logs")
    async def get_audit_logs(
        category: str = "",
        action: str = "",
        q: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.list_audit_logs,
            category=category,
            action=action,
            query=q,
            limit=limit,
            offset=offset,
        )

    # --- System Watchdog Policy & Redacted Ledger (Auth-protected; never exposed to model tools) ---
    @app.get("/api/system/watchdog/status")
    async def get_watchdog_status() -> dict[str, Any]:
        return await asyncio.to_thread(watchdog.status)

    @app.put("/api/system/watchdog/config")
    async def update_watchdog_config(patch: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(watchdog.update_config, patch, actor="host_api")
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/system/watchdog/ledger")
    async def get_watchdog_ledger(
        direction: str = "",
        action: str = "",
        rule_id: str = "",
        run_id: str = "",
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            watchdog.list_ledger,
            direction=direction,
            action=action,
            rule_id=rule_id,
            run_id=run_id,
            query=q,
            limit=limit,
            offset=offset,
        )

    @app.post("/api/system/docker/up")
    async def docker_up(build: bool = False) -> dict[str, Any]:
        return await docker_mgr.compose_up(build=build)

    # --- On-Demand Runtimes (Camoucat Browser + REA, persisted in data/ volumes, never baked into images) ---
    @app.get("/api/system/camoucat/status")
    async def camoucat_status() -> dict[str, Any]:
        return await camoucat_provisioner.status_async()

    @app.post("/api/system/camoucat/install")
    async def camoucat_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return camoucat_provisioner.start_install(version_tag=ver, mode=mode)

    @app.post("/api/system/camoucat/repair")
    async def camoucat_repair() -> dict[str, Any]:
        return await camoucat_provisioner.repair_async()

    @app.get("/api/system/rea/status")
    async def rea_status() -> dict[str, Any]:
        return await rea_provisioner.status_async()

    @app.post("/api/system/rea/install")
    async def rea_install(payload: RuntimeInstallPayload | None = None) -> dict[str, Any]:
        ver = payload.version if payload else ""
        mode = payload.mode if payload else "install"
        return rea_provisioner.start_install(target_version=ver, mode=mode)

    @app.post("/api/system/rea/repair")
    async def rea_repair() -> dict[str, Any]:
        return await rea_provisioner.repair_async()

    @app.get("/api/system/app/version")
    async def app_version() -> dict[str, Any]:
        return app_updater.status()

    @app.get("/api/system/changelog")
    async def system_changelog() -> dict[str, Any]:
        st = app_updater.status()
        # Prefer the active code root so a hot-updated release ships its own changelog.
        root = Path(st.get("active_code_root") or PROJECT_ROOT)
        data = read_changelog(root)
        if not data["available"] and root != PROJECT_ROOT:
            data = read_changelog(PROJECT_ROOT)
        data["current"] = st.get("current_version", "")
        return data

    @app.post("/api/system/app/check-update")
    async def app_check_update() -> dict[str, Any]:
        return await app_updater.check_update_async()

    @app.post("/api/system/app/update")
    async def app_apply_update(payload: AppUpdatePayload | None = None) -> dict[str, Any]:
        tag = payload.tag if payload else ""
        force = payload.force if payload else False
        try:
            return app_updater.start_update(tag=tag, force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/system/app/rollback")
    async def app_rollback(payload: AppRollbackPayload | None = None) -> dict[str, Any]:
        force = payload.force if payload else False
        try:
            return app_updater.start_rollback(force=force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/system/runtimes/check-updates")
    async def runtimes_check_updates() -> dict[str, Any]:
        app_st, cf, rea = await asyncio.gather(
            app_updater.check_update_async(),
            camoucat_provisioner.check_update_async(),
            rea_provisioner.check_update_async(),
        )
        return {"app": app_st, "camoucat": cf, "rea": rea}

    @app.get("/api/system/rea/log")
    async def rea_log() -> dict[str, Any]:
        st = await rea_provisioner.status_async()
        return {
            "phase": st["phase"],
            "running": st["running"],
            "message": st["message"],
            "installed": st["installed"],
            "version": st["version"],
            "log": st["log"],
        }

    # --- Overview (首页统计) ---
    @app.get("/api/overview")
    async def overview() -> dict[str, Any]:
        return {
            **store.overview_counts(),
            "app_version": read_app_version(),
            "generated_at": time.time(),
        }

    # --- Vault (凭据保险库：列表永不返回密文/明文) ---
    @app.get("/api/vault/entries")
    async def vault_list_entries(site: str = "", kind: str = "", q: str = "") -> dict[str, Any]:
        return {"entries": store.list_vault_entries(site=site, kind=kind, query=q)}

    @app.get("/api/vault/entries/{entry_id}")
    async def vault_get_entry(entry_id: str) -> dict[str, Any]:
        entry = store.get_vault_entry(entry_id, reveal=False)
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"entry": entry}

    @app.get("/api/vault/sites")
    async def vault_list_sites() -> dict[str, Any]:
        return {"sites": store.list_vault_sites()}

    @app.post("/api/vault/entries")
    async def vault_create_entry(payload: VaultEntryPayload) -> dict[str, Any]:
        try:
            entry = store.create_vault_entry(
                site=payload.site,
                kind=payload.kind,
                label=payload.label,
                account=payload.account,
                secret=payload.secret,
                card_number=payload.card_number,
                card_expiry=payload.card_expiry,
                card_cvv=payload.card_cvv,
                note=payload.note,
                status=payload.status,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"entry": entry}

    @app.patch("/api/vault/entries/{entry_id}")
    async def vault_update_entry(entry_id: str, payload: VaultEntryPatchPayload) -> dict[str, Any]:
        try:
            entry = store.update_vault_entry(entry_id, payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"entry": entry}

    @app.delete("/api/vault/entries/{entry_id}")
    async def vault_delete_entry(entry_id: str) -> dict[str, Any]:
        if not store.delete_vault_entry(entry_id):
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        return {"deleted": True, "id": entry_id}

    @app.post("/api/vault/entries/{entry_id}/reveal")
    async def vault_reveal_entry(entry_id: str, payload: VaultRevealPayload) -> dict[str, Any]:
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要二次确认才能显示敏感值")
        try:
            entry = store.get_vault_entry(entry_id, reveal=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        action = "copy" if payload.purpose == "copy" else "reveal"
        audit_detail: dict[str, Any] = {
            "entry_id": entry_id,
            "site": entry.get("site", ""),
            "label": entry.get("label", ""),
        }
        resp: dict[str, Any] = {"entry": entry, "revealed_at": time.time()}
        if str(entry.get("kind") or "") == "bank_card":
            if not isinstance(entry.get("card_secret"), dict):
                raise HTTPException(status_code=400, detail="银行卡密文数据损坏，无法解析指定字段")
            card_sec = dict(entry["card_secret"])
            audit_detail["field"] = payload.field
            if payload.field == "card_number":
                entry_out = dict(entry)
                entry_out.pop("secret", None)
                entry_out["card_secret"] = {
                    "card_number": card_sec.get("card_number", ""),
                    "card_number_formatted": card_sec.get("card_number_formatted", ""),
                    "expiry": card_sec.get("expiry", ""),
                }
                resp["entry"] = entry_out
                resp["secret"] = card_sec.get("card_number", "")
            elif payload.field == "cvv":
                entry_out = dict(entry)
                entry_out.pop("secret", None)
                entry_out["card_secret"] = {"cvv": card_sec.get("cvv", "")}
                resp["entry"] = entry_out
                resp["secret"] = card_sec.get("cvv", "")
            else:
                entry_out = dict(entry)
                entry_out["secret"] = (
                    f"{card_sec.get('card_number_formatted') or card_sec.get('card_number', '')} "
                    f"· {card_sec.get('expiry', '')} · CVV {card_sec.get('cvv') or '—'}"
                )
                resp["entry"] = entry_out
                resp["card_secret"] = card_sec
        store.log_audit("vault", action, audit_detail)
        return resp

    @app.post("/api/vault/entries/{entry_id}/totp")
    async def vault_totp_entry(entry_id: str, payload: VaultTotpPayload) -> dict[str, Any]:
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要确认才能生成动态验证码")
        # Validate metadata BEFORE calling reveal=True so wrong-kind / expired requests
        # never decrypt the secret or mutate `last_used_at`.
        meta = store.get_vault_entry(entry_id, reveal=False)
        if not meta:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        if str(meta.get("kind") or "") != "totp":
            raise HTTPException(status_code=400, detail="该条目不是 2FA/TOTP 令牌类型")
        if str(meta.get("status") or "") == "expired":
            raise HTTPException(status_code=400, detail="该 2FA 令牌已标记为过期，请先更新或重新启用")
        try:
            entry = store.get_vault_entry(entry_id, reveal=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not entry:
            raise HTTPException(status_code=404, detail="凭据条目不存在")
        raw_secret = str(entry.get("secret") or "").strip()
        if not raw_secret:
            raise HTTPException(status_code=400, detail="该条目未保存 TOTP 密钥")
        try:
            totp_data = generate_totp(raw_secret)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        store.log_audit(
            "vault",
            "totp_code",
            {"entry_id": entry_id, "site": entry.get("site", ""), "purpose": payload.purpose},
        )
        return totp_data

    @app.post("/api/vault/lock")
    async def vault_lock() -> dict[str, Any]:
        locked_at = time.time()
        orchestrator.clear_all_browser_frames()
        store.log_audit("vault", "lock", {"locked_at": locked_at})
        return {"ok": True, "locked_at": locked_at}

    # --- Research Documents (列表不含 body_md 全文) ---
    @app.get("/api/documents")
    async def documents_list(site: str = "", q: str = "") -> dict[str, Any]:
        return {
            "documents": store.list_documents(site=site, query=q),
            "sites": store.list_document_sites(),
        }

    # 必须注册在 /api/documents/{doc_id} 之前，否则 "template" / "upload" 会被当成 doc_id 吞掉。
    @app.get("/api/documents/template")
    async def documents_template(lang: str = "") -> dict[str, Any]:
        return {"template": store.document_template(lang=lang)}

    @app.post("/api/documents/upload")
    async def documents_upload(payload: DocumentUploadPayload) -> dict[str, Any]:
        try:
            parsed = parse_builtin_document(payload.content, filename=payload.filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing_sites = {
            str(row.get("site") or "").strip().lower(): str(row.get("site") or "").strip()
            for row in store.list_document_sites()
            if str(row.get("site") or "").strip()
        }
        parsed_site = parsed["site"]
        matched_site = existing_sites.get(parsed_site.lower(), "")
        target_site = matched_site or parsed_site
        site_created = not bool(matched_site)

        try:
            doc = store.create_document(
                site=target_site,
                title=parsed["title"],
                summary=parsed["summary"],
                body_md=parsed["body_md"],
                tags=parsed["tags"],
                confidence=parsed["confidence"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        store.log_audit(
            "document",
            "upload",
            {
                "doc_id": doc["id"],
                "site": target_site,
                "site_created": site_created,
                "filename": (payload.filename or "")[:120],
            },
        )
        return {
            "document": doc,
            "site": target_site,
            "site_created": site_created,
            "parsed": {
                "site": target_site,
                "title": parsed["title"],
                "summary": parsed["summary"],
                "confidence": parsed["confidence"],
                "tags": parsed["tags"],
                "sections": parsed["sections"],
            },
        }

    @app.get("/api/documents/{doc_id}")
    async def documents_get(doc_id: str) -> dict[str, Any]:
        doc = store.get_document(doc_id)
        if not doc:
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"document": doc}

    @app.post("/api/documents")
    async def documents_create(payload: DocumentPayload) -> dict[str, Any]:
        try:
            doc = store.create_document(
                site=payload.site,
                title=payload.title,
                summary=payload.summary,
                body_md=payload.body_md,
                tags=payload.tags,
                confidence=payload.confidence,
                source_run_id=payload.source_run_id,
                evidence=payload.evidence,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"document": doc}

    @app.patch("/api/documents/{doc_id}")
    async def documents_update(doc_id: str, payload: DocumentPatchPayload) -> dict[str, Any]:
        try:
            doc = store.update_document(doc_id, payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not doc:
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"document": doc}

    @app.delete("/api/documents/{doc_id}")
    async def documents_delete(doc_id: str) -> dict[str, Any]:
        if not store.delete_document(doc_id):
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"deleted": True, "id": doc_id}

    # --- Source Code Management (源码管理 & 动态参数一键执行) ---
    @app.get("/api/sources")
    async def sources_list(site: str = "", q: str = "", language: str = "") -> dict[str, Any]:
        return {
            "sources": store.list_source_scripts(site=site, query=q, language=language),
            "sites": store.list_source_sites(),
            "active_executions": source_runner.list_active_executions(),
        }

    @app.post("/api/sources")
    async def sources_create(payload: SourceScriptPayload) -> dict[str, Any]:
        try:
            src = store.create_source_script(
                site=payload.site,
                title=payload.title,
                filename=payload.filename,
                language=payload.language,
                description=payload.description,
                code=payload.code,
                tags=payload.tags,
                default_use_proxy=payload.default_use_proxy,
                default_proxy_region=payload.default_proxy_region,
                default_use_mail=payload.default_use_mail,
                default_mail_provider=payload.default_mail_provider,
                default_mail_domain=payload.default_mail_domain,
                source_run_id=payload.source_run_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"source": src}

    @app.post("/api/sources/inspect-params")
    async def sources_inspect_params(payload: SourceInspectPayload) -> dict[str, Any]:
        return inspect_source_parameters(payload.code, language=payload.language)

    @app.get("/api/sources/executions/{exec_id}")
    async def sources_execution_get(exec_id: str) -> dict[str, Any]:
        live = source_runner.get_live_execution(exec_id)
        if live is not None:
            rec = store.get_source_execution(exec_id) or {}
            merged = {**rec, **live}
            return {"execution": merged}
        rec = store.get_source_execution(exec_id)
        if not rec:
            raise HTTPException(status_code=404, detail="执行记录不存在")
        return {"execution": rec}

    @app.post("/api/sources/executions/{exec_id}/stop")
    async def sources_execution_stop(exec_id: str) -> dict[str, Any]:
        try:
            rec = await source_runner.stop_execution(exec_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="执行记录不存在") from exc
        return {"execution": rec}

    @app.get("/api/sources/{source_id}")
    async def sources_get(source_id: str) -> dict[str, Any]:
        src = store.get_source_script(source_id)
        if not src:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {
            "source": src,
            "executions": store.list_source_executions(source_id, limit=25),
            "active_executions": source_runner.list_active_executions(source_id),
        }

    @app.patch("/api/sources/{source_id}")
    async def sources_update(source_id: str, payload: SourceScriptPatchPayload) -> dict[str, Any]:
        try:
            src = store.update_source_script(source_id, payload.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not src:
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"source": src}

    @app.delete("/api/sources/{source_id}")
    async def sources_delete(source_id: str) -> dict[str, Any]:
        for active in source_runner.list_active_executions(source_id):
            try:
                await source_runner.stop_execution(str(active["id"]))
            except Exception:
                pass
        if not store.delete_source_script(source_id):
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"deleted": True, "id": source_id}

    @app.get("/api/sources/{source_id}/executions")
    async def sources_executions_list(source_id: str, limit: int = 25) -> dict[str, Any]:
        if not store.get_source_script(source_id):
            raise HTTPException(status_code=404, detail="源码不存在")
        return {
            "executions": store.list_source_executions(source_id, limit=limit),
            "active_executions": source_runner.list_active_executions(source_id),
        }

    @app.post("/api/sources/{source_id}/run")
    async def sources_run(source_id: str, payload: SourceRunPayload | None = None) -> dict[str, Any]:
        req = payload or SourceRunPayload()
        try:
            execution = await source_runner.start_execution(
                source_id,
                params=req.params,
                extra_args=req.extra_args,
                extra_env=req.extra_env,
                use_proxy=req.use_proxy,
                proxy_region=req.proxy_region,
                use_mail=req.use_mail,
                mail_provider=req.mail_provider,
                mail_domain=req.mail_domain,
                timeout_sec=req.timeout_sec,
                vault_ids=req.vault_ids,
                auto_save_vault=req.auto_save_vault,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="源码不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"execution": execution}

    @app.get("/api/sources/{source_id}/revisions")
    async def sources_revisions_list(source_id: str, limit: int = 25) -> dict[str, Any]:
        if not store.get_source_script(source_id):
            raise HTTPException(status_code=404, detail="源码不存在")
        return {"revisions": store.list_source_revisions(source_id, limit=limit)}

    @app.get("/api/sources/{source_id}/revisions/{rev_id}")
    async def sources_revision_get(source_id: str, rev_id: str) -> dict[str, Any]:
        rev = store.get_source_revision(source_id, rev_id)
        if not rev:
            raise HTTPException(status_code=404, detail="历史版本不存在")
        return {"revision": rev}

    @app.post("/api/sources/{source_id}/revisions/{rev_id}/restore")
    async def sources_revision_restore(source_id: str, rev_id: str) -> dict[str, Any]:
        try:
            restored = store.restore_source_revision(source_id, rev_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not restored:
            raise HTTPException(status_code=404, detail="源码或历史版本不存在")
        return {"source": restored}

    @app.post("/internal/exec-bridge/{action:path}")
    async def internal_exec_bridge(
        action: str,
        request: Request,
        x_workbench_token: str = Header(default=""),
        x_exec_token: str = Header(default=""),
    ) -> dict[str, Any]:
        """Least-privilege internal runtime bridge called via proxy-gateway from sandbox scripts."""
        if not x_workbench_token or not hmac.compare_digest(x_workbench_token, docker_mgr.internal_token):
            raise HTTPException(status_code=401, detail="Unauthorized internal bridge call")
        try:
            body_bytes = await request.body()
            payload = json.loads(body_bytes.decode("utf-8")) if body_bytes.strip() else {}
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"无效请求体：{exc}") from exc
        try:
            return await source_runner.handle_bridge_action(action, payload, exec_token=x_exec_token)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Approval Proposals (Agent 提案 → 用户批准后才落库) ---
    @app.get("/api/search")
    async def global_search_api(q: str = "", limit: int = 6) -> dict[str, Any]:
        return await asyncio.to_thread(store.global_search, q, limit=limit)

    @app.get("/api/proposals")
    async def proposals_list(status: str = "pending") -> dict[str, Any]:
        try:
            proposals = store.list_proposals(status=status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"proposals": proposals, "count": len(proposals)}

    @app.get("/api/proposals/count")
    async def proposals_count() -> dict[str, Any]:
        return {"pending": store.count_pending_proposals()}

    @app.get("/api/proposals/{proposal_id}")
    async def proposals_get(proposal_id: str) -> dict[str, Any]:
        proposal = store.get_proposal(proposal_id)
        if not proposal:
            raise HTTPException(status_code=404, detail="提案不存在")
        return {"proposal": proposal}

    @app.get("/api/proposals/{proposal_id}/baseline")
    async def proposals_baseline(proposal_id: str) -> dict[str, Any]:
        try:
            baseline = await asyncio.to_thread(store.get_proposal_baseline, proposal_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        return {"baseline": baseline}

    @app.patch("/api/proposals/{proposal_id}")
    async def proposals_update(proposal_id: str, payload: ProposalPatchPayload) -> dict[str, Any]:
        try:
            proposal = store.update_proposal(
                proposal_id,
                payload.payload,
                summary=payload.summary,
                expected_hash=payload.expected_hash,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        return {"proposal": proposal}

    @app.post("/api/proposals/{proposal_id}/approve")
    async def proposals_approve(proposal_id: str, payload: ProposalApprovePayload) -> dict[str, Any]:
        try:
            proposal = store.approve_proposal(
                proposal_id, expected_hash=payload.expected_hash, note=payload.note
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            # 内容变更 → 409；其余（重复批准、字段非法）→ 400
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        hub.emit(
            "agent_event",
            {
                "ts": time.time(),
                "run_id": str(proposal.get("run_id") or "").strip(),
                "kind": "proposal_resolved",
                "proposal_id": str(proposal.get("id") or proposal_id),
                "status": str(proposal.get("status") or "approved"),
            },
        )
        return {"proposal": proposal}

    @app.post("/api/proposals/{proposal_id}/reveal")
    async def proposals_reveal_secret(proposal_id: str, payload: VaultRevealPayload) -> dict[str, Any]:
        """人工核对凭据提案：明文只在本次响应返回，调用方负责隐藏与超时。"""
        if not payload.confirm:
            raise HTTPException(status_code=400, detail="需要二次确认后才能查看密钥值")
        try:
            data = store.reveal_proposal_secret(proposal_id, field=payload.field)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        action = "copy" if payload.purpose == "copy" else "reveal"
        audit_detail: dict[str, Any] = {"proposal_id": proposal_id, "site": data.get("site", "")}
        if data.pop("cred_kind", None) == "bank_card":
            audit_detail["field"] = payload.field
        store.log_audit("approval", action, audit_detail)
        data["revealed_at"] = time.time()
        return data

    @app.post("/api/proposals/{proposal_id}/reject")
    async def proposals_reject(proposal_id: str, payload: ProposalRejectPayload | None = None) -> dict[str, Any]:
        try:
            proposal = store.reject_proposal(
                proposal_id,
                note=(payload.note if payload else ""),
                expected_hash=(payload.expected_hash if payload else None),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="提案不存在") from exc
        except ValueError as exc:
            status_code = 409 if "内容已变更" in str(exc) else 400
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        hub.emit(
            "agent_event",
            {
                "ts": time.time(),
                "run_id": str(proposal.get("run_id") or "").strip(),
                "kind": "proposal_resolved",
                "proposal_id": str(proposal.get("id") or proposal_id),
                "status": str(proposal.get("status") or "rejected"),
            },
        )
        return {"proposal": proposal}

    # --- Custom AI Providers ---
    @app.get("/api/providers")
    async def list_providers() -> dict[str, Any]:
        items = store.list_providers(include_key_list=True)
        for item in items:
            keys = item.pop("_keys_internal", [])
            if len(keys) > 1:
                item["key_pool_health"] = llm_gw.key_pool.pool_health(str(item.get("id") or ""), keys)
        return {"providers": items}

    @app.post("/api/providers")
    async def save_provider(payload: ProviderPayload) -> dict[str, Any]:
        try:
            item = store.upsert_provider(
                provider_id=payload.id,
                name=payload.name,
                protocol=payload.protocol,
                base_url=payload.base_url,
                model=payload.model,
                api_key=payload.api_key,
                api_keys=payload.api_keys,
                extra_headers=payload.extra_headers,
                proxy_url=payload.proxy_url,
                max_tokens=payload.max_tokens,
                context_window=payload.context_window,
                input_price_per_1m=payload.input_price_per_1m,
                output_price_per_1m=payload.output_price_per_1m,
                is_default=payload.is_default,
                is_vision=payload.is_vision,
                is_utility=payload.is_utility,
                reasoning_effort=payload.reasoning_effort,
                reasoning_efforts=payload.reasoning_efforts,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if parse_api_keys([*(payload.api_keys or []), payload.api_key]):
            llm_gw.key_pool.clear_provider(str(item.get("id") or ""))
        return {"provider": item}

    @app.post("/api/providers/fetch-models")
    async def fetch_provider_models(payload: ProviderFetchModelsPayload) -> dict[str, Any]:
        draft_keys = parse_api_keys([*(payload.api_keys or []), payload.api_key])
        using_draft = bool(draft_keys)
        resolved_keys = list(draft_keys)
        resolved_key = resolved_keys[0] if resolved_keys else ""
        effective_proxy = (payload.proxy_url or "").strip()
        effective_headers = dict(payload.extra_headers or {})
        if not using_draft and payload.id:
            saved = store.get_provider(payload.id, include_secret=True)
            if saved:
                req_base = (payload.base_url or "").strip().rstrip("/")
                saved_base = str(saved.get("base_url") or "").strip().rstrip("/")
                req_proto = (payload.protocol or "").strip().lower()
                saved_proto = str(saved.get("protocol") or "").strip().lower()
                saved_proxy = str(saved.get("proxy_url") or "").strip()
                saved_headers = dict(saved.get("extra_headers") or {})
                proxy_changed = bool(effective_proxy) and effective_proxy != saved_proxy
                headers_changed = bool(effective_headers) and effective_headers != saved_headers
                if req_base != saved_base or req_proto != saved_proto or proxy_changed or headers_changed:
                    raise HTTPException(
                        status_code=400,
                        detail="已修改 Base URL、协议类型、代理地址或自定义请求头，请重新输入 API Key 后再拉取模型，以防密钥发送至新地址。",
                    )
                resolved_key = str(saved.get("api_key") or "")
                resolved_keys = list(saved.get("api_keys") or [])
                effective_proxy = saved_proxy
                effective_headers = saved_headers
        try:
            models = await llm_gw.fetch_models(
                {
                    "id": "" if using_draft else payload.id,
                    "protocol": payload.protocol,
                    "base_url": payload.base_url,
                    "api_key": resolved_key,
                    "api_keys": resolved_keys,
                    "extra_headers": effective_headers,
                    "proxy_url": effective_proxy,
                },
                mutate_pool=not using_draft,
            )
            return {"count": len(models), "models": models}
        except Exception as exc:
            safe_detail = _scrub_keys_from_text(str(exc), resolved_keys)
            raise HTTPException(status_code=502, detail=safe_detail) from exc

    @app.post("/api/providers/{provider_id}/test")
    async def test_provider(provider_id: str) -> dict[str, Any]:
        prov = store.get_provider(provider_id, include_secret=True)
        if not prov:
            raise HTTPException(status_code=404, detail="Provider not found")
        try:
            res = await llm_gw.test_provider(prov)
        except Exception as exc:
            safe_detail = _scrub_keys_from_text(str(exc), list(prov.get("api_keys") or []))
            raise HTTPException(status_code=502, detail=safe_detail) from exc
        # Best-effort auto-backfill of `context_window` from upstream `/models` when currently 0 (auto)
        if int(prov.get("context_window") or 0) <= 0:
            try:
                catalog = await llm_gw.fetch_models(prov, timeout=8.0, mutate_pool=False)
                target_mid = str(prov.get("model") or "").strip()
                matched_m = next((m for m in catalog if m.get("id") == target_mid), None)
                if matched_m and int(matched_m.get("context_window") or 0) >= 1024:
                    store.update_provider_context_window(
                        provider_id, int(matched_m["context_window"]), only_if_unset=True
                    )
            except Exception:
                pass
        updated_prov = store.get_provider(provider_id, include_secret=False)
        return {**res, "provider": updated_prov}

    @app.post("/api/providers/{provider_id}/default")
    async def set_default_provider(provider_id: str) -> dict[str, Any]:
        if not store.set_default_provider(provider_id):
            raise HTTPException(status_code=404, detail="Provider not found")
        return {"ok": True}

    @app.delete("/api/providers/{provider_id}")
    async def remove_provider(provider_id: str) -> dict[str, Any]:
        llm_gw.key_pool.clear_provider(provider_id)
        return {"deleted": store.delete_provider(provider_id)}

    # --- Multi-Protocol Custom Proxy Pool ---
    @app.get("/api/proxies")
    async def list_proxies() -> dict[str, Any]:
        slots: list[dict[str, Any]] = []
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            slots = s_res.get("slots", [])
        except Exception as exc:
            log_exception("list_proxies: gateway slots", exc)
            slots = []
        return {"proxies": store.list_proxies(), "slots": slots, "settings": store.get_settings()}

    @app.post("/api/proxies/import")
    async def import_proxies(payload: ProxyImportPayload) -> dict[str, Any]:
        return store.add_proxy_entries_bulk(
            payload.raw_text,
            region_default=payload.region_default,
            default_protocol=payload.default_protocol,
        )

    @app.post("/api/proxies/check-batch")
    async def check_proxies_batch(
        limit: int = 0,
        concurrency: int = 6,
        only_untested: bool = False,
    ) -> dict[str, Any]:
        """Kick off a background sweep over the pool (`limit=0` means every node)."""
        try:
            return await docker_mgr.start_proxy_batch(
                limit=max(0, limit),
                concurrency=max(1, min(concurrency, 16)),
                only_untested=only_untested,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/proxies/check-batch/status")
    async def check_proxies_batch_status() -> dict[str, Any]:
        return docker_mgr.proxy_batch_status()

    @app.post("/api/proxies/clear")
    async def clear_proxies(payload: ProxyClearPayload) -> dict[str, Any]:
        removed = store.clear_proxies(only_failed=payload.only_failed)
        return {"removed": removed}

    @app.post("/api/proxies/dedupe-exit-ip")
    async def dedupe_proxies_by_exit_ip(dry_run: bool = False) -> dict[str, Any]:
        if not dry_run and docker_mgr.proxy_batch_status().get("running"):
            raise HTTPException(status_code=409, detail="正在全量测活中，请待测活完成后再执行出口 IP 去重。")
        protected_ids: set[str] = set()
        try:
            s_res = await docker_mgr.gateway_request("GET", "slots", timeout=4.0)
            for slot in s_res.get("slots", []) if isinstance(s_res, dict) else []:
                if isinstance(slot, dict):
                    kid = str(slot.get("key_id") or "").strip()
                    if kid:
                        protected_ids.add(kid)
        except Exception as exc:
            log_exception("dedupe_proxies_by_exit_ip: gateway slots", exc)
        return await asyncio.to_thread(
            store.dedupe_proxies_by_exit_ip,
            protected_ids=protected_ids,
            dry_run=dry_run,
        )

    @app.post("/api/proxies/{proxy_id}/check")
    async def check_proxy(proxy_id: str) -> dict[str, Any]:
        try:
            return await docker_mgr.check_proxy_entry(proxy_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/proxies/allocate")
    async def allocate_proxy_slot(payload: ProxyAllocatePayload) -> dict[str, Any]:
        try:
            return await docker_mgr.allocate_working_slot(
                slot_id=payload.slot_id,
                proxy_id=payload.proxy_id,
                region=payload.region,
                sticky_session=payload.sticky_session,
                allow_direct_fallback=payload.allow_direct_fallback,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/proxies/{proxy_id}")
    async def remove_proxy(proxy_id: str) -> dict[str, Any]:
        return {"deleted": store.delete_proxy(proxy_id)}

    # --- Built-in Dual-Mailbox Manager (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
    @app.get("/api/mail/accounts")
    async def mail_list_accounts(
        search: str = "",
        source: str = "",
        limit: int = 100,
        offset: int = 0,
        tag_id: str = "",
        tag_ids: str = "",
        exclude_tag_ids: str = "",
    ) -> dict[str, Any]:
        inc_list = [x.strip() for x in f"{tag_id},{tag_ids}".split(",") if x.strip()]
        exc_list = [x.strip() for x in exclude_tag_ids.split(",") if x.strip()]
        try:
            return mail_gw.list_cached_accounts(
                search=search,
                source=source,
                limit=limit,
                offset=offset,
                tag_ids=inc_list or None,
                exclude_tag_ids=exc_list or None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/mail/tags")
    async def mail_list_tags() -> dict[str, Any]:
        return {"tags": store.list_mail_tags()}

    @app.post("/api/mail/tags")
    async def mail_create_tag(payload: MailTagCreatePayload) -> dict[str, Any]:
        try:
            return {"tag": store.create_mail_tag(payload.name, color=payload.color, sort_order=payload.sort_order)}
        except ValueError as exc:
            msg = str(exc)
            code = 409 if "已存在" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc

    @app.put("/api/mail/tags/{tag_id}")
    async def mail_update_tag(tag_id: str, payload: MailTagUpdatePayload) -> dict[str, Any]:
        try:
            return {
                "tag": store.update_mail_tag(
                    tag_id,
                    name=payload.name,
                    color=payload.color,
                    sort_order=payload.sort_order,
                )
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            msg = str(exc)
            code = 409 if "已存在" in msg else 400
            raise HTTPException(status_code=code, detail=msg) from exc

    @app.delete("/api/mail/tags/{tag_id}")
    async def mail_delete_tag(tag_id: str) -> dict[str, Any]:
        try:
            return store.delete_mail_tag(tag_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/accounts/tags/batch")
    async def mail_batch_update_account_tags(payload: MailAccountTagsBatchPayload) -> dict[str, Any]:
        try:
            return store.batch_update_mail_account_tags(
                emails=payload.emails,
                add_tag_ids=payload.add_tag_ids,
                remove_tag_ids=payload.remove_tag_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/mail/accounts/{email:path}/tags")
    async def mail_set_account_tags(email: str, payload: MailAccountTagsSetPayload) -> dict[str, Any]:
        try:
            tags = store.set_mail_account_tags(email, payload.tag_ids)
            return {"email": email.strip().lower(), "tags": tags}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/mail/site-usages")
    async def mail_list_site_usages(
        email: str = "",
        site_key: str = "",
        purpose: str = "",
        status: str = "",
        run_id: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        try:
            return store.list_mail_site_usages(
                email=email,
                site_key=site_key,
                purpose=purpose,
                status=status,
                run_id=run_id,
                limit=limit,
                offset=offset,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/mail/accounts/{email:path}/site-usages")
    async def mail_get_account_site_usages(email: str, limit: int = 60, offset: int = 0) -> dict[str, Any]:
        addr = email.strip().lower()
        listing = store.list_mail_site_usages(email=addr, limit=limit, offset=offset)
        return {**listing, "email": addr, "counts": store.count_mail_site_usages(addr)}

    @app.post("/api/mail/site-usages/{usage_id}/report")
    async def mail_report_site_usage(usage_id: str, payload: MailSiteUsageReportPayload) -> dict[str, Any]:
        try:
            return store.report_mail_site_usage(
                usage_id=usage_id,
                status=payload.status,
                run_id=payload.run_id,
                actor="operator",
                evidence=payload.evidence,
                note=payload.note,
                allow_manual_override=True,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except MailSiteUsageConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/leases/{lease_id}/release")
    async def mail_release_temp_lease(lease_id: str) -> dict[str, Any]:
        try:
            return store.release_mail_lease(lease_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/import")
    async def mail_import_accounts(payload: MailImportPayload) -> dict[str, Any]:
        return store.import_mailboxes_bulk(
            payload.raw_text,
            default_kind=payload.default_kind,
            icloud_master_email=payload.icloud_master_email,
        )

    @app.delete("/api/mail/accounts/{email:path}")
    async def mail_delete_account(email: str, delete_remote: bool = False) -> dict[str, Any]:
        try:
            return await mail_gw.delete_mailbox(email, delete_remote=delete_remote)
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in ("INVALID_URL", "SSRF_BLOCKED", "INVALID_ADDRESS_ID", "INVALID_CREDENTIAL", "ADMIN_AUTH_REQUIRED")
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/mail/domain/providers")
    async def mail_list_domain_providers() -> dict[str, Any]:
        return {"providers": store.list_cf_temp_email_providers()}

    @app.post("/api/mail/domain/providers")
    async def mail_save_domain_provider(payload: DomainMailProviderPayload) -> dict[str, Any]:
        try:
            provider = store.upsert_cf_temp_email_provider(
                provider_id=payload.id,
                name=payload.name,
                base_url=payload.base_url,
                admin_password=payload.admin_password,
                clear_admin_password=payload.clear_admin_password,
                site_password=payload.site_password,
                clear_site_password=payload.clear_site_password,
                default_domain=payload.default_domain,
                domains=payload.domains,
                random_subdomain_domains=payload.random_subdomain_domains,
                enable_prefix=payload.enable_prefix,
                enable_random_subdomain=payload.enable_random_subdomain,
                name_prefix=payload.name_prefix,
                name_length=payload.name_length,
                auto_create_on_lease=payload.auto_create_on_lease,
                enabled=payload.enabled,
                disable_admin_password_check=payload.disable_admin_password_check,
                server_version=payload.server_version,
            )
            return {"provider": provider}
        except (ValueError, CfTempEmailError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/mail/domain/providers/{provider_id}")
    async def mail_delete_domain_provider(provider_id: str) -> dict[str, Any]:
        return {"deleted": store.delete_cf_temp_email_provider(provider_id)}

    @app.post("/api/mail/domain/providers/test")
    async def mail_test_domain_provider(payload: DomainMailProviderTestPayload) -> dict[str, Any]:
        try:
            return await mail_gw.test_cf_email_provider(
                base_url=payload.base_url,
                provider_id=payload.provider_id,
                admin_password=payload.admin_password,
                clear_admin_password=payload.clear_admin_password,
                site_password=payload.site_password,
                clear_site_password=payload.clear_site_password,
            )
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in (
                    "INVALID_URL",
                    "INVALID_SCHEME",
                    "INVALID_PORT",
                    "INVALID_HOST",
                    "SSRF_BLOCKED",
                    "INVALID_CREDENTIAL",
                    "ADMIN_AUTH_REQUIRED",
                )
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/domain/create")
    async def mail_create_domain_address(payload: DomainMailCreatePayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_cf_email_address(
                payload.provider_id,
                name=payload.name,
                domain=payload.domain,
                label=payload.label,
                enable_prefix=payload.enable_prefix,
                enable_random_subdomain=payload.enable_random_subdomain,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code
                in (
                    "ADDRESS_EXISTS",
                    "INVALID_DOMAIN",
                    "RANDOM_SUBDOMAIN_NOT_ALLOWED",
                    "INVALID_URL",
                    "SSRF_BLOCKED",
                    "INVALID_CREDENTIAL",
                )
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/domain/sync")
    async def mail_sync_domain_addresses(payload: DomainMailSyncPayload) -> dict[str, Any]:
        try:
            return await mail_gw.sync_cf_email_addresses(
                payload.provider_id,
                max_count=payload.max_count,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except CfTempEmailError as exc:
            status = (
                400
                if exc.code in ("INVALID_URL", "SSRF_BLOCKED", "INVALID_CREDENTIAL", "ADMIN_AUTH_REQUIRED")
                else 502
            )
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/mail/icloud/masters")
    async def mail_list_icloud_masters() -> dict[str, Any]:
        return {"masters": store.list_icloud_masters()}

    @app.post("/api/mail/icloud/masters")
    async def mail_save_icloud_master(payload: ICloudMasterPayload) -> dict[str, Any]:
        try:
            master = store.upsert_icloud_master(
                email=payload.email,
                app_password=payload.app_password,
                imap_host=payload.imap_host,
                imap_port=payload.imap_port,
            )
            return {"master": master}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/mail/icloud/masters/{email:path}")
    async def mail_delete_icloud_master(email: str) -> dict[str, Any]:
        return {"deleted": store.delete_icloud_master(email)}

    @app.get("/api/mail/icloud/prime/accounts")
    async def mail_icloud_prime_accounts() -> dict[str, Any]:
        try:
            return {"accounts": await mail_gw.list_icloud_prime_accounts()}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/icloud/prime/sync")
    async def mail_icloud_prime_sync(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.sync_icloud_prime_aliases(payload.account_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/icloud/prime/create")
    async def mail_icloud_create_alias(payload: ICloudAliasPayload) -> dict[str, Any]:
        try:
            return await mail_gw.create_icloud_alias(payload.account_id, label=payload.label)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/mail/lease")
    async def mail_lease(payload: MailLeasePayload) -> dict[str, Any]:
        try:
            return await mail_gw.lease_address(
                target_scope=payload.target_scope,
                strategy=payload.strategy,
                specific_email=payload.specific_email,
                provider=payload.provider,
                domain=payload.domain,
                site_key=payload.site_key,
                purpose=payload.purpose,
                include_tag_ids=payload.include_tag_ids or None,
                exclude_tag_ids=payload.exclude_tag_ids or None,
                run_id=payload.run_id,
                browser_id=payload.browser_id,
            )
        except MailSiteUsageConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mail/messages")
    async def mail_messages(payload: MailQueryPayload) -> dict[str, Any]:
        try:
            msgs = await mail_gw.fetch_messages(
                payload.email,
                top=min(max(payload.top, 1), 30),
                subject_keyword=payload.subject_keyword,
                sender_keyword=payload.sender_keyword,
                include_sanitized_body=payload.include_sanitized_body,
            )
            return {"email": payload.email, "messages": msgs}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # --- Live Browser Power-On & Sandbox Workspace Explorer ---
    @app.get("/api/browser-profiles")
    async def browser_profiles_list(site: str = "") -> dict[str, Any]:
        return {"profiles": store.list_browser_profiles(site=site)}

    @app.post("/api/browser-profiles")
    async def browser_profiles_upsert(payload: BrowserProfileUpsertPayload) -> dict[str, Any]:
        storage_state: dict[str, Any] | None = None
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
            prof = store.upsert_browser_profile(
                profile_id=payload.id,
                name=payload.name,
                site=site,
                proxy_region=payload.proxy_region,
                locale=locale,
                timezone=timezone,
                notes=payload.notes,
                storage_state=storage_state,
            )
            return {"profile": prof}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/browser-profiles/{profile_id}")
    async def browser_profiles_delete(profile_id: str) -> dict[str, Any]:
        if not store.delete_browser_profile(profile_id):
            raise HTTPException(status_code=404, detail="环境档案不存在")
        return {"deleted": True, "id": profile_id}

    @app.post("/api/browser/start")
    async def browser_start(payload: BrowserStartPayload) -> dict[str, Any]:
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
                    alloc_kw: dict[str, Any] = {"slot_id": slot_id}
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
                if loaded_prof.get("locale") and not geo_profile.get("locale"):
                    geo_profile["locale"] = loaded_prof["locale"]
                if loaded_prof.get("timezone") and not geo_profile.get("timezone"):
                    geo_profile["timezone"] = loaded_prof["timezone"]
            if eff_rid:
                orchestrator.mark_browser_opened(eff_rid, eff_bid)
            start_body: dict[str, Any] = {
                "session_id": sid,
                "run_id": rid,
                "browser_id": bid,
                "proxy_url": proxy_url,
                "geo_profile": geo_profile,
                "capture_id": payload.capture_id or (f"{rid}_{bid or 'default'}" if rid else sid),
                "block_heavy_media": payload.block_heavy_media,
                "reset": payload.reset,
            }
            if loaded_prof:
                start_body["profile_id"] = loaded_prof["id"]
                start_body["storage_state"] = loaded_prof.get("storage_state") or {"cookies": [], "origins": []}
            res = await docker_mgr.sandbox_rpc(
                "POST",
                "browser/start",
                json_body=start_body,
            )
            if eff_rid:
                actual_sid = str(res.get("session_id") or sid) if isinstance(res, dict) else sid
                orchestrator.mark_browser_opened(eff_rid, eff_bid, session_id=actual_sid)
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

    @app.post("/api/browser/close")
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

    @app.get("/api/sandbox/fs/list")
    async def sandbox_fs_list(path: str = "") -> dict[str, Any]:
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=True)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"目录不存在: {path}")
        if target.is_file():
            st = target.stat()
            sb_path = f"/sandbox/{rel_path}"
            return {
                "path": sb_path,
                "rel_path": rel_path,
                "parent_rel_path": "/".join(rel_path.split("/")[:-1]),
                "is_dir": False,
                "entries": [
                    {
                        "name": target.name,
                        "path": sb_path,
                        "rel_path": rel_path,
                        "is_dir": False,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    }
                ],
            }

        def directory_size(directory: Path) -> int:
            total = 0
            stack = [directory]
            while stack:
                current = stack.pop()
                try:
                    children = list(os.scandir(current))
                except OSError:
                    continue
                for child in children:
                    try:
                        if child.is_symlink():
                            continue
                        if child.is_dir(follow_symlinks=False):
                            stack.append(Path(child.path))
                        elif child.is_file(follow_symlinks=False):
                            total += child.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
            return total

        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if child.name == ".DS_Store" or child.is_symlink():
                continue
            try:
                st = child.stat()
                c_rel = f"{rel_path}/{child.name}" if rel_path else child.name
                entries.append(
                    {
                        "name": child.name,
                        "path": f"/sandbox/{c_rel}",
                        "rel_path": c_rel,
                        "is_dir": child.is_dir(),
                        "size": directory_size(child) if child.is_dir() else st.st_size,
                        "mtime": st.st_mtime,
                    }
                )
            except OSError:
                continue

        parent_rel = None if not rel_path else ("/".join(rel_path.split("/")[:-1]) if "/" in rel_path else "")
        return {
            "path": f"/sandbox/{rel_path}" if rel_path else "/sandbox",
            "rel_path": rel_path,
            "parent_rel_path": parent_rel,
            "is_dir": True,
            "entries": entries,
        }

    @app.get("/api/sandbox/fs/read")
    async def sandbox_fs_read(path: str, max_bytes: int = 262144) -> dict[str, Any]:
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}")

        size = target.stat().st_size
        ext = target.suffix.lower()
        sb_path = f"/sandbox/{rel_path}"

        if ext in _IMAGE_EXTS and size <= 8 * 1024 * 1024:
            mime = mimetypes.guess_type(target.name)[0] or "image/png"
            b64 = base64.b64encode(target.read_bytes()).decode("ascii")
            return {
                "kind": "image",
                "path": sb_path,
                "rel_path": rel_path,
                "name": target.name,
                "ext": ext,
                "size": size,
                "truncated": False,
                "mime_type": mime,
                "data_url": f"data:{mime};base64,{b64}",
                "content": "",
            }

        with target.open("rb") as f:
            chunk = f.read(max(1024, min(max_bytes, 1048576)))

        if b"\x00" in chunk[:4096]:
            return {
                "kind": "binary",
                "path": sb_path,
                "rel_path": rel_path,
                "name": target.name,
                "ext": ext,
                "size": size,
                "truncated": size > 1024,
                "content": _format_hex_preview(chunk, max_len=1024),
            }

        return {
            "kind": "text",
            "path": sb_path,
            "rel_path": rel_path,
            "name": target.name,
            "ext": ext,
            "size": size,
            "truncated": size > len(chunk),
            "content": chunk.decode("utf-8", errors="replace"),
        }

    @app.get("/api/sandbox/fs/download")
    async def sandbox_fs_download(path: str) -> FileResponse:
        """Stream a file inside `/sandbox` as an attachment download (strictly sandboxed)."""
        try:
            target, _ = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"文件不存在: {path}")
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(path=str(target), filename=target.name, media_type=mime)

    @app.post("/api/sandbox/fs/cleanup")
    async def sandbox_fs_cleanup(payload: WorkspaceCleanupPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中")
        async with cleanup_lock:
            if any(
                run.status in {"running", "waiting_for_human"} or (run.task and not run.task.done())
                for run in orchestrator.active_runs.values()
            ):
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

    @app.delete("/api/sandbox/fs/delete")
    async def sandbox_fs_delete(path: str) -> dict[str, Any]:
        """Delete a file or non-root subdirectory inside `/sandbox` (strictly sandboxed)."""
        try:
            target, rel_path = _resolve_sandbox_host_path(store, path, allow_root=False)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if rel_path in ("", ".", "workspace", "tmp", "artifacts"):
            raise HTTPException(status_code=400, detail="不允许删除沙盒核心根目录")
        if not target.exists() and not target.is_symlink():
            raise HTTPException(status_code=404, detail=f"路径不存在: {path}")

        is_dir = target.is_dir() and not target.is_symlink()
        if is_dir:
            shutil.rmtree(target)
        else:
            target.unlink()

        sb_path = f"/sandbox/{rel_path}"
        store.log_audit("sandbox_fs", "delete", {"path": sb_path, "was_dir": is_dir})
        return {"deleted": True, "path": sb_path, "rel_path": rel_path, "was_dir": is_dir}

    # --- AI Agent Core Endpoints ---
    @app.get("/api/agent/folders")
    async def agent_list_folders() -> dict[str, Any]:
        return {"folders": store.list_run_folders()}

    @app.post("/api/agent/folders")
    async def agent_create_folder(payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            return {"folder": store.create_run_folder(payload.name)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/agent/folders/{folder_id}")
    async def agent_rename_folder(folder_id: str, payload: AgentFolderPayload) -> dict[str, Any]:
        try:
            updated = store.rename_run_folder(folder_id, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"folder": updated}

    @app.delete("/api/agent/folders/{folder_id}")
    async def agent_delete_folder(folder_id: str) -> dict[str, Any]:
        if not store.delete_run_folder(folder_id):
            raise HTTPException(status_code=404, detail="Folder not found")
        return {"deleted": True, "id": folder_id}

    @app.get("/api/agent/runs")
    async def agent_runs(archived: bool = False, search: str = "", limit: int = 60) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 200))
        return {
            "runs": store.list_agent_runs(archived=archived, search=search, limit=safe_limit),
            "counts": store.count_agent_runs(),
            "folders": store.list_run_folders(),
        }

    @app.get("/api/agent/runs/{run_id}")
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
                secret_pairs = store.get_vault_secret_pairs() + store.get_provider_secret_pairs()
                raw_msgs = active_snap["messages"]
                raw_evs = active_snap["events"]
                sliced_msgs, sliced_evs, history_window = _slice_run_history(
                    raw_msgs,
                    raw_evs,
                    tail_rounds=tail_rounds if include_messages else None,
                    before_msg_index=before_msg_index if include_messages else None,
                    limit_rounds=limit_rounds,
                )
                bundle = redact_secret_values(
                    {
                        "events": sliced_evs,
                        "checkpoint": active_snap["checkpoint"],
                        "workflow_plan": active_snap["workflow_plan"],
                        "compaction": active_snap["compaction"],
                        "messages": sliced_msgs if include_messages else [],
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
                    "usage": active_snap["usage"],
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
            secret_pairs = store.get_vault_secret_pairs() + store.get_provider_secret_pairs()
            raw_msgs = saved.get("messages") or [] if include_messages else []
            raw_evs = saved.get("events") or []
            sliced_msgs, sliced_evs, history_window = _slice_run_history(
                raw_msgs,
                raw_evs,
                tail_rounds=tail_rounds if include_messages else None,
                before_msg_index=before_msg_index if include_messages else None,
                limit_rounds=limit_rounds,
            )
            bundle = redact_secret_values(
                {
                    "events": sliced_evs,
                    "checkpoint": saved.get("checkpoint") or {},
                    "workflow_plan": saved.get("workflow_plan") or {},
                    "compaction": saved.get("compaction") or {},
                    "messages": sliced_msgs if include_messages else [],
                },
                secret_pairs,
            )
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

    @app.patch("/api/agent/runs/{run_id}")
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

    @app.post("/api/agent/runs/{run_id}/auto-title")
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

    @app.patch("/api/agent/runs/{run_id}/budget")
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

    @app.post("/api/agent/uploads")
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

    @app.get("/api/agent/uploads/{upload_id}")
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

    @app.delete("/api/agent/uploads/{upload_id}")
    async def agent_delete_upload(upload_id: str) -> dict[str, Any]:
        deleted = delete_unbound_chat_upload(store.sandbox_root, upload_id)
        return {"deleted": deleted, "id": upload_id}

    @app.post("/api/agent/start")
    async def agent_start(payload: AgentStartPayload) -> dict[str, Any]:
        if cleanup_lock.locked():
            raise HTTPException(status_code=409, detail="工作空间正在清理中，请稍后重试")
        try:
            return await orchestrator.start_or_continue_run(
                prompt=payload.prompt,
                provider_id=payload.provider_id,
                run_id=payload.run_id,
                folder_id=payload.folder_id,
                max_steps=payload.max_steps,
                max_tokens=payload.max_tokens,
                max_cost_usd=payload.max_cost_usd,
                reference_targets=payload.reference_targets,
                attachment_ids=payload.attachment_ids,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/agent/runs/{run_id}/browser-preview")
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

    @app.get("/api/agent/runs/{run_id}/browser-frame")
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

    @app.post("/api/agent/runs/{run_id}/plan/action")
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

    @app.post("/api/agent/runs/{run_id}/steer")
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

    @app.delete("/api/agent/runs/{run_id}/steer/{steer_id}")
    async def agent_cancel_steer(run_id: str, steer_id: str) -> dict[str, Any]:
        try:
            return orchestrator.cancel_steer(run_id, steer_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Run not found") from exc
        except ValueError as exc:
            msg = str(exc)
            status_code = 409 if ("已生效" in msg or "已取消" in msg or "正在结束" in msg) else 400
            raise HTTPException(status_code=status_code, detail=msg) from exc

    @app.post("/api/agent/runs/{run_id}/compact")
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
        secret_pairs = store.get_vault_secret_pairs() + store.get_provider_secret_pairs()
        return redact_secret_values(res, secret_pairs)

    @app.post("/api/agent/runs/{run_id}/resume")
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

    @app.post("/api/agent/runs/{run_id}/reference-approval")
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

    @app.post("/api/agent/runs/{run_id}/stop")
    async def agent_stop(run_id: str) -> dict[str, Any]:
        try:
            return await orchestrator.stop_run(run_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else "Not found"
            raise HTTPException(status_code=404, detail=detail) from exc

    @app.delete("/api/agent/runs/{run_id}")
    async def agent_delete_run(run_id: str) -> dict[str, Any]:
        if not await orchestrator.delete_run(run_id):
            raise HTTPException(status_code=404, detail="Run not found")
        return {"deleted": True, "run_id": run_id}

    # --- Live Event Bus WebSocket ---
    @app.websocket("/ws/events")
    async def ws_events(ws: WebSocket) -> None:
        sid = auth.sid_from_cookie(ws.headers.get("cookie", ""))
        if not (sid and auth.validate_session(sid)):
            await ws.close(code=4401)
            return
        await ws.accept()
        hub.clients.add(ws)
        try:
            while True:
                _ = await ws.receive_text()
        except WebSocketDisconnect:
            hub.clients.discard(ws)
        except Exception as exc:
            hub.clients.discard(ws)
            log_exception("ws_events: receive loop", exc)

    # --- Embedded noVNC HTTP + WebSocket Reverse Proxy on Single Port (:10000) ---
    @app.websocket("/novnc/websockify")
    @app.websocket("/websockify")
    async def proxy_novnc_websocket(ws: WebSocket) -> None:
        sid = auth.sid_from_cookie(ws.headers.get("cookie", ""))
        if not (sid and auth.validate_session(sid)):
            await ws.close(code=4401)
            return
        subprotocols = ws.headers.get("sec-websocket-protocol", "")
        offered = [p.strip() for p in subprotocols.split(",") if p.strip()]
        chosen = "binary" if "binary" in offered else (offered[0] if offered else None)
        await ws.accept(subprotocol=chosen)

        gw_ws_url = docker_mgr.gateway_url.replace("http://", "ws://").replace("https://", "wss://")
        session_id = ws.query_params.get("session_id", "").strip()
        sid_qs = f"&session_id={quote(session_id, safe='')}" if session_id else ""
        target_ws = f"{gw_ws_url}/novnc-ws?token={docker_mgr.internal_token}{sid_qs}"
        # VNC Tight/JPEG frames are already compressed; disabling permessage-deflate avoids redundant zlib CPU cost.
        ws_kwargs: dict[str, Any] = {"max_size": None, "compression": None, "max_queue": 64}
        if "proxy" in inspect.signature(websockets.connect).parameters:
            ws_kwargs["proxy"] = None
        if chosen:
            ws_kwargs["subprotocols"] = [chosen]

        try:
            async with websockets.connect(target_ws, **ws_kwargs) as upstream:
                async def c2u() -> None:
                    try:
                        while True:
                            msg = await ws.receive()
                            if msg.get("type") == "websocket.disconnect":
                                break
                            if msg.get("bytes") is not None:
                                await upstream.send(msg["bytes"])
                            elif msg.get("text") is not None:
                                await upstream.send(msg["text"])
                    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                        pass
                    except Exception as exc:
                        log_exception("proxy_novnc_websocket: client->upstream relay", exc)

                async def u2c() -> None:
                    try:
                        async for data in upstream:
                            if isinstance(data, bytes):
                                await ws.send_bytes(data)
                            else:
                                await ws.send_text(data)
                    except (WebSocketDisconnect, websockets.exceptions.ConnectionClosed):
                        pass
                    except Exception as exc:
                        log_exception("proxy_novnc_websocket: upstream->client relay", exc)

                done, pending = await asyncio.wait(
                    [asyncio.create_task(c2u()), asyncio.create_task(u2c())],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                for task in done:
                    _ = task.exception() if not task.cancelled() else None
        except Exception as exc:
            log_exception("proxy_novnc_websocket: upstream connect/relay", exc)
            try:
                await ws.close()
            except Exception as close_exc:
                log_exception("proxy_novnc_websocket: ws.close", close_exc)

    @app.get("/novnc/viewer.html")
    async def serve_clean_novnc_viewer() -> Response:
        html_doc = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Camoucat Live Stage</title>
  <style>
    html, body {
      margin: 0; padding: 0; width: 100%; height: 100%;
      background: #0f0f12; overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "PingFang SC", sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    #screen {
      width: 100%; height: 100%;
      display: flex; align-items: center; justify-content: center;
      overflow: hidden; background: #0f0f12;
    }
    #screen.native-mode {
      display: block;
      overflow: auto;
    }
    #screen canvas {
      outline: none;
      image-rendering: auto;
    }
    #banner {
      position: fixed; top: 12px; left: 50%; transform: translateX(-50%);
      background: rgba(21, 21, 25, 0.94); border: 1px solid #2a2a35; color: #c4c4d0;
      padding: 6px 14px; border-radius: 99px; font-size: 12px;
      display: flex; align-items: center; gap: 10px;
      z-index: 20; backdrop-filter: blur(8px);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
      transition: opacity 0.22s ease;
    }
    #banner.hidden { opacity: 0; pointer-events: none; }
    #retryBtn {
      background: #f4f4f6; color: #09090b; border: none; border-radius: 6px;
      padding: 3px 10px; font-size: 11.5px; font-weight: 500; cursor: pointer; display: none;
    }
    #retryBtn:hover { background: #dcdce2; }
  </style>
  <script type="module">
    import RFB from './core/rfb.js';
    const QUALITY_PRESETS = Object.assign(Object.create(null), {
      smooth: { qualityLevel: 4, compressionLevel: 1 },
      balanced: { qualityLevel: 6, compressionLevel: 1 },
      hd: { qualityLevel: 8, compressionLevel: 2 },
    });
    function resolveQuality(mode) {
      return (typeof mode === 'string' && Object.prototype.hasOwnProperty.call(QUALITY_PRESETS, mode))
        ? mode
        : 'balanced';
    }
    const initParams = new URLSearchParams(location.search);
    let rfb = null;
    let scaleMode = 'fit';
    let qualityMode = resolveQuality(initParams.get('quality'));
    let autoRetryTimer = null;
    let retryAttempt = 0;
    let connState = 'disconnected';
    let lastDisconnectClean = false;
    const MAX_AUTO_RETRIES = 8;
    const RETRY_DELAYS_MS = [500, 1000, 1500, 2200, 3500, 5000];
    const screenEl = document.getElementById('screen');
    const banner = document.getElementById('banner');
    const msgEl = document.getElementById('msg');
    const retryBtn = document.getElementById('retryBtn');

    function applyScaleMode(mode) {
      scaleMode = mode === 'native' ? 'native' : 'fit';
      screenEl.classList.toggle('native-mode', scaleMode === 'native');
      if (rfb) {
        rfb.scaleViewport = scaleMode === 'fit';
        rfb.clipViewport = false;
      }
    }

    function applyQuality(mode) {
      qualityMode = resolveQuality(mode);
      if (rfb) {
        const preset = QUALITY_PRESETS[qualityMode];
        try {
          rfb.qualityLevel = preset.qualityLevel;
          rfb.compressionLevel = preset.compressionLevel;
        } catch (_) {}
      }
    }

    function notifyParent(payload) {
      try {
        if (window.parent && window.parent !== window && location.origin && location.origin !== 'null') {
          window.parent.postMessage({ source: 'autowb_novnc', ...payload }, location.origin);
        }
      } catch (_) {}
    }

    function connect(resetBackoff = false) {
      clearTimeout(autoRetryTimer);
      autoRetryTimer = null;
      if (resetBackoff) retryAttempt = 0;
      if (rfb) {
        try { rfb.disconnect(); } catch (_) {}
        rfb = null;
      }
      connState = 'connecting';
      lastDisconnectClean = false;
      banner.classList.remove('hidden');
      retryBtn.style.display = 'none';
      msgEl.textContent = '正在连接实时画面...';
      notifyParent({ type: 'novnc_state', state: 'connecting', scaleMode, qualityMode });
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const sid = new URLSearchParams(location.search).get('session_id') || '';
      const wsQs = sid ? `?session_id=${encodeURIComponent(sid)}` : '';
      const wsUrl = `${proto}://${location.host}/novnc/websockify${wsQs}`;
      const preset = QUALITY_PRESETS[resolveQuality(qualityMode)];
      const curRfb = new RFB(screenEl, wsUrl, { wsProtocols: ['binary'] });
      rfb = curRfb;
      try {
        curRfb.qualityLevel = preset.qualityLevel;
        curRfb.compressionLevel = preset.compressionLevel;
      } catch (_) {}
      curRfb.scaleViewport = scaleMode === 'fit';
      curRfb.clipViewport = false;
      curRfb.background = '#0f0f12';
      curRfb.focusOnClick = true;

      curRfb.addEventListener('connect', () => {
        if (rfb !== curRfb) return;
        retryAttempt = 0;
        connState = 'connected';
        banner.classList.add('hidden');
        notifyParent({ type: 'novnc_state', state: 'connected', scaleMode, qualityMode });
      });

      curRfb.addEventListener('disconnect', (e) => {
        if (rfb !== curRfb) return;
        connState = 'disconnected';
        lastDisconnectClean = Boolean(e.detail && e.detail.clean);
        banner.classList.remove('hidden');
        notifyParent({ type: 'novnc_state', state: 'disconnected', clean: lastDisconnectClean });
        if (lastDisconnectClean) {
          msgEl.textContent = '实时画面连接已关闭';
          retryBtn.style.display = 'inline-block';
        } else if (retryAttempt >= MAX_AUTO_RETRIES) {
          msgEl.textContent = '连接已断开，请确认浏览器仍在运行后点击重连';
          retryBtn.style.display = 'inline-block';
        } else {
          retryBtn.style.display = 'inline-block';
          if (!document.hidden) {
            const delay = RETRY_DELAYS_MS[Math.min(retryAttempt, RETRY_DELAYS_MS.length - 1)];
            retryAttempt += 1;
            msgEl.textContent = `连接中断，正在尝试自动重连（${retryAttempt}/${MAX_AUTO_RETRIES}）...`;
            autoRetryTimer = setTimeout(() => connect(false), delay);
          } else {
            msgEl.textContent = '连接中断，切回页面后将自动重连';
          }
        }
      });
    }

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && connState === 'disconnected' && !lastDisconnectClean) {
        connect(true);
      }
    });

    window.addEventListener('message', (ev) => {
      if (!location.origin || location.origin === 'null' || ev.origin !== location.origin || ev.source !== window.parent) return;
      const d = ev.data || {};
      if (d.type === 'setScaleMode') {
        applyScaleMode(d.mode);
      } else if (d.type === 'setQuality') {
        applyQuality(d.quality);
        notifyParent({ type: 'novnc_quality', qualityMode });
      } else if (d.type === 'reconnect') {
        connect(true);
      } else if (d.type === 'focus' && rfb) {
        rfb.focus();
      }
    });

    retryBtn.addEventListener('click', () => connect(true));
    connect(true);
  </script>
</head>
<body>
  <div id="banner"><span id="msg">正在连接实时画面...</span><button id="retryBtn">立即重连</button></div>
  <div id="screen"></div>
</body>
</html>"""
        return Response(content=html_doc, media_type="text/html; charset=utf-8")

    @app.get("/novnc/{subpath:path}")
    async def proxy_novnc_assets(subpath: str, request: Request) -> Response:
        target_path = subpath or "vnc.html"
        url = f"{docker_mgr.gateway_url}/novnc/{target_path}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        try:
            if novnc_http_client is not None and not novnc_http_client.is_closed:
                resp = await novnc_http_client.get(url, headers=docker_mgr.auth_headers)
            else:
                async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                    resp = await client.get(url, headers=docker_mgr.auth_headers)
            headers: dict[str, str] = {}
            if resp.status_code == 200 and not target_path.lower().endswith(".html"):
                headers["Cache-Control"] = "private, max-age=3600"
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type"),
                headers=headers,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sandbox noVNC not running yet: {exc}") from exc

    # --- Session gate: everything except PUBLIC paths requires a valid cookie ---
    @app.middleware("http")
    async def require_session(request: Request, call_next):
        path = request.url.path
        if path.startswith("/internal/exec-bridge/"):
            wb_tok = request.headers.get("x-workbench-token", "")
            exec_tok = request.headers.get("x-exec-token", "")
            if (
                wb_tok
                and exec_tok
                and hmac.compare_digest(wb_tok, docker_mgr.internal_token)
                and source_runner.resolve_active_by_token(exec_tok) is not None
            ):
                return await call_next(request)
            return JSONResponse({"detail": "Unauthorized internal exec-bridge"}, status_code=401)
        if auth.is_public(path):
            return await call_next(request)
        if path.startswith("/remote-action/") and request.method in ("GET", "HEAD"):
            return await call_next(request)
        if path.startswith("/api/public/remote-action/") and request.method == "POST":
            return await call_next(request)
        if path == "/api/public/feishu/callback" and request.method == "POST":
            return await call_next(request)

        sid = auth.sid_from_cookie(request.headers.get("cookie", ""))
        if sid and auth.validate_session(sid):
            return await call_next(request)

        wants_html = "text/html" in (request.headers.get("accept") or "")
        # Page routes redirect to /login; API and asset routes answer 401 JSON so the
        # SPA's fetch() handler can react. Unknown non-API GETs count as page loads.
        is_api = path.startswith("/api/") or path.startswith("/ws/")
        is_asset = path.startswith("/static/") or path.startswith("/novnc/")
        unauthorized = JSONResponse(
            {"detail": "未登录", "authenticated": False, "login_url": "/login"},
            status_code=401,
        )
        if is_api or is_asset:
            return unauthorized
        if wants_html or request.method in ("GET", "HEAD"):
            nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            target = "/login" + (f"?next={quote(nxt, safe='')}" if nxt and nxt != "/" else "")
            return RedirectResponse(url=target, status_code=302)
        return unauthorized

    @app.get("/login")
    async def serve_login() -> Response:
        login_path = WEB_DIR / "login.html"
        if not login_path.exists():
            return Response(content="login.html missing", media_type="text/plain", status_code=500)
        # Stamp the real version at serve time so the login page never shows a stale hardcoded one.
        html = login_path.read_text(encoding="utf-8").replace("__APP_VERSION__", f"v{read_app_version()}")
        return Response(
            content=html,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    # --- Static Web Console SPA (with automatic cache-busting & no-store headers) ---
    @app.middleware("http")
    async def disable_spa_stale_cache(request: Request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p == "/" or p.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp

    if WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/manifest.webmanifest")
    async def serve_manifest() -> Response:
        mf = WEB_DIR / "manifest.webmanifest"
        if not mf.exists():
            raise HTTPException(status_code=404, detail="manifest missing")
        return Response(
            content=mf.read_text(encoding="utf-8"),
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/")
    async def serve_index() -> Response:
        index_path = WEB_DIR / "index.html"
        raw_html = index_path.read_text(encoding="utf-8")
        ver_parts = []
        for fname in ("styles.css", "app.js"):
            fp = WEB_DIR / fname
            if fp.exists():
                ver_parts.append(str(fp.stat().st_mtime_ns))
        ver = str(abs(hash("-".join(ver_parts))))[:10] if ver_parts else "1"
        versioned = raw_html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={ver}"').replace(
            'src="/static/app.js"', f'src="/static/app.js?v={ver}"'
        )
        # Stamp the real version into the shell so no view renders a hardcoded release number.
        versioned = versioned.replace("__APP_VERSION__", f"v{read_app_version()}")
        return Response(
            content=versioned,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    return app


app = create_workbench_app()

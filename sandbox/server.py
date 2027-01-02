"""Air-gapped Sandbox RPC Server (listens on container port 9500 over internal sandbox_net)."""

from __future__ import annotations

import asyncio
import ctypes
import hmac
import json
import os
import signal
import socket
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from .camoucat_driver import get_camoucat_runtime_info, normalize_session_id, session_matches_scope
from .chrome_driver import BrowserSessionPool, get_chrome_runtime_info, normalize_browser_engine
from . import captcha_frame_driver, clipboard
from .code_runner import (
    abort_active_python_procs,
    abort_overdue_python_procs,
    list_active_python_subprocesses,
    run_python_script,
    source_exec_manager,
)
from .desktop import configure_browser_desktop
from .human_input import normalize_humanize_level
from .log_utils import log_exception
from .path_guard import (
    SANDBOX_ROOT,
    SESSION_KEY_SEP,
    SandboxBoundaryError,
    cleanup_intermediate_dirs,
    cleanup_stale_artifact_dirs_detailed,
    normalize_session_key,
    parse_session_key,
    purge_task_dirs,
    resolve_output_path,
    resolve_sandbox_path,
    resolve_task_path,
    run_scope_name,
    safe_list_sandbox_dir,
    safe_open_sandbox_read,
    safe_write_sandbox_bytes,
    scan_stale_artifact_candidates,
)
from .protocol_client import ProtocolHttpSessionPool
from .rea_client import ReaMcpClient, resolve_rea_bin
from .rpc_auth import check_sandbox_rpc_peer, normalize_peer_ip

def _harden_server_process() -> None:
    """Prevent child script processes from reading /proc/<server_pid>/environ or /mem on Linux."""
    if sys.platform == "linux":
        try:
            ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 0
        except Exception:
            pass


def _consume_rpc_token_fd() -> str:
    raw_fd = os.environ.pop("SANDBOX_RPC_TOKEN_FD", "").strip()
    if not raw_fd:
        return ""
    try:
        fd = int(raw_fd)
    except ValueError:
        return ""
    if fd <= 2:
        return ""
    chunks: list[bytes] = []
    try:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


_harden_server_process()
_raw_fd_tok = _consume_rpc_token_fd()
_raw_sbx_tok = os.environ.pop("SANDBOX_RPC_TOKEN", "").strip()
_raw_wb_tok = os.environ.pop("WORKBENCH_INTERNAL_TOKEN", "").strip()
SANDBOX_RPC_TOKEN = _raw_fd_tok or _raw_sbx_tok or _raw_wb_tok or "autowb-local-dev-token"
# Keep legacy module symbol alias for tests while unconditionally scrubbing BOTH tokens from process env.
INTERNAL_TOKEN = SANDBOX_RPC_TOKEN
_SANDBOX_IN_DOCKER = os.environ.get("SANDBOX_IN_DOCKER", "").strip() == "1"
_PROXY_BROKER_HOST = os.environ.get("PROXY_BROKER_HOST", "proxy-gateway").strip()


def _collect_self_ips() -> frozenset[str]:
    ips = {"127.0.0.1", "::1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addr = info[4][0]
            if addr:
                ips.add(normalize_peer_ip(addr))
    except Exception:
        pass
    return frozenset(ips)


_GATEWAY_IPS_CACHE: tuple[float, frozenset[str]] = (0.0, frozenset())
_GATEWAY_DNS_TTL = 30.0


def _allowed_gateway_ips(*, force_refresh: bool = False) -> frozenset[str]:
    global _GATEWAY_IPS_CACHE
    now = time.monotonic()
    cached_at, cached_ips = _GATEWAY_IPS_CACHE
    if not force_refresh and cached_at > 0 and (now - cached_at) < _GATEWAY_DNS_TTL:
        return cached_ips
    if not _PROXY_BROKER_HOST:
        _GATEWAY_IPS_CACHE = (now, frozenset())
        return frozenset()
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(_PROXY_BROKER_HOST, None):
            addr = info[4][0]
            if addr:
                norm = normalize_peer_ip(addr)
                if norm not in _SELF_IPS:
                    ips.add(norm)
    except Exception:
        pass
    frozen = frozenset(ips)
    if frozen:
        _GATEWAY_IPS_CACHE = (now, frozen)
    else:
        _GATEWAY_IPS_CACHE = (0.0, frozenset())
    return frozen


_SELF_IPS = _collect_self_ips()

camoucat_pool = BrowserSessionPool()
protocol_pool = ProtocolHttpSessionPool()
rea_client = ReaMcpClient()
_active_action_tasks: dict[asyncio.Task[Any], tuple[str, str]] = {}


def _live_in_flight_for_session(session_key: str) -> int:
    norm = normalize_session_key(session_key)
    count = 0
    for task, (task_sid, _task_run) in list(_active_action_tasks.items()):
        if not task.done() and task_sid == norm:
            count += 1
    return count


camoucat_pool.set_in_flight_check(_live_in_flight_for_session)


async def _run_cancellable(coro: Any, *, session_id: str = "", run_id: str = "") -> Any:
    """Track an in-flight sandbox action task tagged by `(session_key, exact_run_id)` for scoped cancellation."""
    norm_sid = normalize_session_key(session_id) if (session_id or "").strip() else ""
    owner_run = (
        normalize_session_id(run_id)
        if (run_id or "").strip()
        else (parse_session_key(norm_sid)[0] if norm_sid else "")
    )
    task = asyncio.create_task(coro)
    _active_action_tasks[task] = (norm_sid, owner_run)
    try:
        return await task
    except asyncio.CancelledError as exc:
        raise HTTPException(status_code=499, detail="Sandbox action aborted by user") from exc
    finally:
        _active_action_tasks.pop(task, None)


async def _run_with_browser_session(
    sid: str,
    action: Any,
    *,
    run_id: str = "",
    browser_id: str = "",
    browser_engine: str = "",
    create: bool = True,
    require_running: bool = False,
    missing_detail: str = "",
    missing_result: Any = None,
    missing_runtime_error: str = "",
) -> Any:
    """Register the action in `_active_action_tasks` BEFORE acquiring a leased session from `camoucat_pool`.

    Closes the race window where resource reclamation or the idle reaper could detach/close a
    manager between `get_or_create()` / `get_existing()` and `_run_cancellable()` registration.
    """
    async def _leased_body() -> Any:
        async with camoucat_pool.acquire_session(
            sid,
            run_id=run_id,
            browser_id=browser_id,
            browser_engine=browser_engine,
            create=create,
            require_running=require_running,
        ) as mgr:
            if mgr is None:
                if missing_detail:
                    raise HTTPException(status_code=400, detail=missing_detail)
                if missing_runtime_error:
                    raise RuntimeError(missing_runtime_error)
                return missing_result
            return await action(mgr)

    return await _run_cancellable(_leased_body(), session_id=sid, run_id=run_id)


async def _allowed_gateway_ips_async(*, force_refresh: bool = False) -> frozenset[str]:
    cached_at, cached_ips = _GATEWAY_IPS_CACHE
    if not force_refresh and cached_at > 0 and (time.monotonic() - cached_at) < _GATEWAY_DNS_TTL:
        return cached_ips
    return await asyncio.to_thread(_allowed_gateway_ips, force_refresh=force_refresh)


async def verify_token(request: Request, x_workbench_token: str = Header(default="")) -> None:
    if _SANDBOX_IN_DOCKER:
        raw_peer = (request.client.host if request.client else "").strip()
        ok, detail = check_sandbox_rpc_peer(
            raw_peer,
            in_docker=_SANDBOX_IN_DOCKER,
            self_ips=_SELF_IPS,
            allowed_gateway_ips=await _allowed_gateway_ips_async(),
        )
        if not ok:
            # Refresh DNS once on miss so gateway container restarts recover immediately.
            ok, detail = check_sandbox_rpc_peer(
                raw_peer,
                in_docker=_SANDBOX_IN_DOCKER,
                self_ips=_SELF_IPS,
                allowed_gateway_ips=await _allowed_gateway_ips_async(force_refresh=True),
            )
        if not ok:
            raise HTTPException(status_code=403, detail=detail)
    if not x_workbench_token or not hmac.compare_digest(x_workbench_token, SANDBOX_RPC_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized sandbox RPC call")


def _collect_sandbox_active_run_ids() -> tuple[set[str], bool]:
    """Collect every run ID currently active inside the sandbox runtime.

    Returns `(active_run_ids, has_unscoped_activity)`. When `has_unscoped_activity` is True
    (e.g. an unscoped REA RPC or unscoped in-flight action), callers must fail closed and
    skip automatic artifact reclamation.
    """
    active_rids: set[str] = set()
    has_unscoped = False

    def _add_run(raw_rid: str | None, raw_sid: str | None = None) -> bool:
        added = False
        rid = str(raw_rid or "").strip()
        if rid:
            active_rids.add(rid)
            added = True
        sid = str(raw_sid or "").strip()
        if sid:
            parsed_run, _ = parse_session_key(sid)
            if parsed_run:
                active_rids.add(parsed_run)
                added = True
        return added

    # 1. Live browser sessions
    for sk, mgr in list(camoucat_pool.sessions.items()):
        _add_run(getattr(mgr, "run_id", ""), sk)

    # 2. In-flight cancellable sandbox action tasks (browser, protocol, python, rea, etc.)
    for task, (task_sid, task_run) in list(_active_action_tasks.items()):
        if task.done():
            continue
        if not _add_run(task_run, task_sid):
            has_unscoped = True

    # 3. Active Python script subprocesses
    for item in list_active_python_subprocesses():
        if not item.get("alive", True):
            continue
        if not _add_run(item.get("run_id"), item.get("session_id")):
            has_unscoped = True

    # 4. Active source-code runner subprocesses
    for item in source_exec_manager.list_running_subprocesses():
        if not item.get("alive", True) and item.get("status") != "running":
            continue
        _add_run(item.get("run_id") or item.get("exec_id"))

    # 5. Active REA MCP call and environment-build subprocesses
    rea_stat = rea_client.subprocess_status()
    mcp_stat = rea_stat.get("mcp") if isinstance(rea_stat, dict) else None
    if isinstance(mcp_stat, dict) and mcp_stat.get("busy_rpc"):
        if not _add_run(mcp_stat.get("busy_rpc_run_id")):
            has_unscoped = True
    for env_item in (rea_stat.get("env_procs") or []) if isinstance(rea_stat, dict) else []:
        if not env_item.get("alive", True):
            continue
        if not _add_run(env_item.get("run_id")):
            has_unscoped = True

    return active_rids, has_unscoped


def _scan_stale_artifacts_sync(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    now: float | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Read-only Phase 1 scan returning stale managed artifact candidates without deleting."""
    if max_age_sec <= 0:
        return [], 0, False
    caller_scopes: set[str] = set()
    for raw_rid in active_run_ids or ():
        try:
            sc = run_scope_name(str(raw_rid))
            if sc:
                caller_scopes.add(sc)
        except Exception:
            continue

    initial_sb_rids, initial_unscoped = _collect_sandbox_active_run_ids()
    if initial_unscoped:
        return [], len(caller_scopes | initial_sb_rids), True

    def _is_active_scope(scope_name: str) -> bool:
        if scope_name in caller_scopes:
            return True
        live_rids, live_unscoped = _collect_sandbox_active_run_ids()
        if live_unscoped:
            return True
        for rid in live_rids:
            try:
                if run_scope_name(rid) == scope_name:
                    return True
            except Exception:
                continue
        return False

    combined_rids = set(active_run_ids or ()) | initial_sb_rids
    candidates = scan_stale_artifact_candidates(
        max_age_sec=max_age_sec,
        active_run_ids=combined_rids,
        is_active_scope=_is_active_scope,
        now=now,
    )
    return candidates, len(combined_rids), False


def _cleanup_stale_artifacts_detailed_sync(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    now: float | None = None,
    target_scopes: set[str] | None = None,
    expected_mtimes: dict[str, float] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run fail-closed stale artifact reclamation protecting caller + live sandbox active runs."""
    if max_age_sec <= 0:
        return {
            "removed": 0,
            "removed_scopes": [],
            "skipped_scopes": [],
            "protected_count": 0,
            "deferred": False,
            "cancelled": False,
        }
    caller_scopes: set[str] = set()
    for raw_rid in active_run_ids or ():
        try:
            sc = run_scope_name(str(raw_rid))
            if sc:
                caller_scopes.add(sc)
        except Exception:
            continue

    initial_sb_rids, initial_unscoped = _collect_sandbox_active_run_ids()
    if initial_unscoped:
        return {
            "removed": 0,
            "removed_scopes": [],
            "skipped_scopes": sorted(target_scopes) if target_scopes else [],
            "protected_count": len(caller_scopes | initial_sb_rids),
            "deferred": True,
            "cancelled": False,
        }

    def _is_active_scope(scope_name: str) -> bool:
        if scope_name in caller_scopes:
            return True
        live_rids, live_unscoped = _collect_sandbox_active_run_ids()
        if live_unscoped:
            return True
        for rid in live_rids:
            try:
                if run_scope_name(rid) == scope_name:
                    return True
            except Exception:
                continue
        return False

    combined_rids = set(active_run_ids or ()) | initial_sb_rids
    detail = cleanup_stale_artifact_dirs_detailed(
        max_age_sec=max_age_sec,
        active_run_ids=combined_rids,
        is_active_scope=_is_active_scope,
        now=now,
        target_scopes=target_scopes,
        expected_mtimes=expected_mtimes,
        cancel_check=cancel_check,
    )
    return {
        "removed": int(detail["removed"]),
        "removed_scopes": list(detail["removed_scopes"]),
        "skipped_scopes": list(detail["skipped_scopes"]),
        "protected_count": len(combined_rids),
        "deferred": False,
        "cancelled": bool(detail.get("cancelled", False)),
    }


def _cleanup_stale_artifacts_sync(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    now: float | None = None,
    target_scopes: set[str] | None = None,
    expected_mtimes: dict[str, float] | None = None,
) -> tuple[int, int, bool]:
    """Backwards-compatible wrapper returning `(removed, protected_count, deferred)`."""
    detail = _cleanup_stale_artifacts_detailed_sync(
        max_age_sec=max_age_sec,
        active_run_ids=active_run_ids,
        now=now,
        target_scopes=target_scopes,
        expected_mtimes=expected_mtimes,
    )
    return int(detail["removed"]), int(detail["protected_count"]), bool(detail["deferred"])


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_browser_desktop()
    for sub in ("workspace", "tmp", "artifacts"):
        (SANDBOX_ROOT / sub).mkdir(parents=True, exist_ok=True)
    idle_ttl = float(os.environ.get("SANDBOX_BROWSER_IDLE_TTL_SEC", "1800") or 1800)
    reaper_task: asyncio.Task[Any] | None = None

    async def _idle_reaper() -> None:
        while True:
            await asyncio.sleep(60.0)
            try:
                reaped = await camoucat_pool.reap_idle_sessions(
                    idle_ttl_sec=idle_ttl,
                    in_flight_check=lambda sk: _count_in_flight_actions_by_session().get(sk, 0),
                )
                for sid in reaped:
                    protocol_pool.clear_session(sid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_exception("sandbox._idle_reaper", exc)

    if idle_ttl > 0:
        reaper_task = asyncio.create_task(_idle_reaper())
    try:
        yield
    finally:
        if reaper_task is not None and not reaper_task.done():
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass
        await camoucat_pool.close_all()
        await protocol_pool.aclose_all()
        await source_exec_manager.stop_all()
        await rea_client.stop()


app = FastAPI(title="jinghong Air-Gapped Sandbox Runtime", lifespan=lifespan)


class BrowserStartRequest(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    proxy_url: str = ""
    geo_profile: dict[str, Any] = Field(default_factory=dict)
    capture_id: str = ""
    block_heavy_media: bool = False
    block_trackers: bool = False
    direct_egress_url: str = ""
    reset: bool = False
    profile_id: str = ""
    storage_state: dict[str, Any] | None = None
    firefox_user_prefs: dict[str, Any] = Field(default_factory=dict)
    camou_config: dict[str, Any] = Field(default_factory=dict)
    fingerprint: dict[str, Any] = Field(default_factory=dict)
    chromeless: bool | None = None
    browser_engine: str = ""
    humanize: Literal["off", "balanced", "strict", ""] = ""


class BrowserNetworkSearchRequest(BaseModel):
    session_id: str = ""
    url_keyword: str = ""
    method: str = ""
    status_code: int = 0
    body_keyword: str = ""
    skip_static: bool = True
    limit: int = 15
    entry_index: int = -1


class BrowserSessionRequest(BaseModel):
    session_id: str = ""
    run_id: str = ""
    include_children: bool = False
    lightweight: bool = False


class BrowserGotoRequest(BaseModel):
    session_id: str = ""
    url: str
    wait_until: str = "domcontentloaded"
    new_tab: bool = False
    tab_id: str = ""
    require_running: bool = False
    lightweight: bool = False


class BrowserReloadRequest(BaseModel):
    session_id: str = ""
    wait_until: Literal["load", "domcontentloaded", "networkidle", "commit"] = "domcontentloaded"
    lightweight: bool = False


class BrowserActBatchRequest(BaseModel):
    session_id: str = ""
    steps: list[dict[str, Any]]
    skip_overlay_steps: list[int] = Field(default_factory=list)


class BrowserTabNewRequest(BaseModel):
    session_id: str = ""
    url: str = ""
    wait_until: str = "domcontentloaded"
    switch: bool = True
    lightweight: bool = False


class BrowserTabSwitchRequest(BaseModel):
    session_id: str = ""
    tab_id: str
    lightweight: bool = False


class BrowserTabCloseRequest(BaseModel):
    session_id: str = ""
    tab_id: str = ""
    lightweight: bool = False


class BrowserClickRequest(BaseModel):
    session_id: str = ""
    target: str


class BrowserDragRequest(BaseModel):
    session_id: str = ""
    target: str = ""
    end_target: str = ""
    start_x: float | None = None
    start_y: float | None = None
    end_x: float | None = None
    end_y: float | None = None
    delta_x: float | None = None
    delta_y: float | None = None
    duration_ms: int = 600
    steps: int = 24


class BrowserCaptchaDriverRequest(BaseModel):
    session_id: str = ""
    action: str = "probe"  # probe | apply | read_commands
    commands: list[dict[str, Any]] = Field(default_factory=list)
    level: int = 1
    # Pointer humanization for captcha clicks. `level` above is the challenge round
    # (screenshot numbering), NOT the humanization level. None = session default.
    humanize: Literal["off", "balanced", "strict", ""] = ""
    allow_token_injection: bool = False
    include_shot: bool = True
    force_shot: bool = False


class CaptchaProbeRequest(BaseModel):
    session_id: str = ""
    level: int = 1
    humanize: Literal["off", "balanced", "strict", ""] = ""
    include_shot: bool = True
    force_shot: bool = False


class CaptchaApplyRequest(BaseModel):
    session_id: str = ""
    commands: list[dict[str, Any]] = Field(default_factory=list)
    level: int = 1
    humanize: Literal["off", "balanced", "strict", ""] = ""
    allow_token_injection: bool = False
    include_shot: bool = True
    force_shot: bool = False


class BrowserTypeRequest(BaseModel):
    session_id: str = ""
    target: str
    text: str
    clear: bool = True
    sequential: bool = True
    press_enter: bool = False
    skip_overlay: bool = False


class BrowserKeyRequest(BaseModel):
    session_id: str = ""
    key: str


class BrowserScrollRequest(BaseModel):
    session_id: str = ""
    delta_y: int = 500


class AbortRequest(BaseModel):
    session_id: str = ""
    run_id: str = ""


class ReaCallRequest(BaseModel):
    session_id: str = ""
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ReaEnvBuildRequest(BaseModel):
    session_id: str = ""
    har_path: str
    output_dir: str


class FsWriteRequest(BaseModel):
    path: str
    content: str
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    persist: bool = False
    append: bool = False


class SourceExecStartRequest(BaseModel):
    exec_id: str
    filename: str = "script.py"
    code: str
    language: str = "python"
    args: list[str] = Field(default_factory=list)
    env_vars: dict[str, str] = Field(default_factory=dict)
    proxy_url: str = ""
    direct_proxy_url: str = ""
    proxy_geo_json: str = ""
    bridge_url: str = ""
    exec_token: str = ""
    runtime_helper_source: str = ""
    timeout_sec: float = 300.0


class ExecPythonRequest(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    code: str = ""
    script_path: str = ""
    args: list[str] = Field(default_factory=list)
    proxy_url: str = ""
    direct_proxy_url: str = ""
    timeout_sec: float = 60.0


class ProtocolHttpRequest(BaseModel):
    session_id: str = ""
    run_id: str = ""
    browser_id: str = ""
    method: str = "GET"
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    json_body: Any = None
    body: str | None = None
    cookies: dict[str, str] = Field(default_factory=dict)
    reset_cookies: bool = False
    proxy_url: str = ""
    follow_redirects: bool = True
    save_to_path: str = ""
    timeout_sec: float = 25.0


_SANDBOX_RUNTIME_CACHE: tuple[tuple[str, str], dict[str, Any]] | None = None


def _sandbox_runtime_info() -> dict[str, Any]:
    global _SANDBOX_RUNTIME_CACHE
    env_key = (
        os.environ.get("JINGHONG_CODE_ROOT", ""),
        os.environ.get("JINGHONG_RELOAD_FLAG", ""),
    )
    cached = _SANDBOX_RUNTIME_CACHE
    if cached is not None and cached[0] == env_key:
        return dict(cached[1])
    code_root = Path(env_key[0] or Path(__file__).resolve().parent.parent)
    ver_file = code_root / "VERSION"
    version = ver_file.read_text(encoding="utf-8").strip().lstrip("v") if ver_file.is_file() else ""
    release_id = ""
    meta_file = code_root / ".update-meta.json"
    if meta_file.is_file():
        try:
            meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(meta_obj, dict):
                release_id = str(meta_obj.get("release_id") or "").strip()
        except Exception:
            pass
    info = {
        "version": version,
        "release_id": release_id,
        "code_root": str(code_root),
        "reload_supported": bool(env_key[1].strip()),
    }
    _SANDBOX_RUNTIME_CACHE = (env_key, info)
    return dict(info)


_HEALTH_RUNTIME_CACHE: tuple[float, dict[str, Any], bool] | None = None
_HEALTH_RUNTIME_TTL_SEC = 5.0


def invalidate_health_runtime_cache() -> None:
    """Drop cached /health runtime disk checks (call after camoucat/REA install or pin changes)."""
    global _HEALTH_RUNTIME_CACHE
    _HEALTH_RUNTIME_CACHE = None


def _get_cached_health_runtime() -> tuple[dict[str, Any], bool]:
    global _HEALTH_RUNTIME_CACHE
    now = time.monotonic()
    cached = _HEALTH_RUNTIME_CACHE
    if cached is not None and (now - cached[0]) < _HEALTH_RUNTIME_TTL_SEC:
        return dict(cached[1]), cached[2]
    cf_info = get_camoucat_runtime_info()
    rea_installed = bool(resolve_rea_bin())
    _HEALTH_RUNTIME_CACHE = (now, dict(cf_info), rea_installed)
    return cf_info, rea_installed


@app.get("/health", dependencies=[Depends(verify_token)])
async def health() -> dict[str, Any]:
    cf_info, rea_installed = _get_cached_health_runtime()
    chrome_rt = get_chrome_runtime_info()
    rt = _sandbox_runtime_info()
    py_procs = list_active_python_subprocesses()
    src_procs = source_exec_manager.list_running_subprocesses()
    rea_procs = rea_client.subprocess_status()
    return {
        "status": "ok",
        "version": rt["version"],
        "release_id": rt["release_id"],
        "code_root": rt["code_root"],
        "reload_supported": rt["reload_supported"],
        "sandbox_root": str(SANDBOX_ROOT),
        "browser": camoucat_pool.summary_status(),
        "browser_sessions": camoucat_pool.all_sessions_status(),
        "subprocesses": {
            "python_active": len(py_procs),
            "source_exec_active": len(src_procs),
            "rea_mcp_running": bool((rea_procs.get("mcp") or {}).get("running")),
            "rea_env_active": len(rea_procs.get("env_procs") or []),
        },
        "http_pool": protocol_pool.pool_stats(),
        "camoucat_installed": cf_info["installed"],
        "camoucat_pin": cf_info["pin"],
        "chrome_installed": chrome_rt["installed"],
        "chrome_version": chrome_rt["version"],
        "chrome_kernel": "google-chrome",
        "rea_evidence_count": len(rea_client.evidence_ledger),
        "rea_installed": rea_installed,
        "capabilities": {
            "stale_artifacts_two_phase": True,
        },
    }


class SandboxBrowserCloseTarget(BaseModel):
    session_key: str
    expected_instance_id: str | None = None
    expected_generation: int | None = None


class SandboxSubprocessTarget(BaseModel):
    kind: str
    pid: int | None = None
    exec_id: str = ""
    started_at: float | None = None
    last_activity_at: float | None = None
    reason: str = ""


class SandboxResourceReclaimRequest(BaseModel):
    reclaim_subprocesses: bool = False
    subprocess_targets: list[SandboxSubprocessTarget] | None = None
    subprocess_max_age_sec: float = Field(default=900.0, ge=30.0, le=86400.0)
    rea_idle_ttl_sec: float = Field(default=1800.0, ge=60.0, le=86400.0)
    reclaim_http_pool: bool = False
    http_pool_targets: list[dict[str, Any]] | None = None
    http_idle_sec: float = Field(default=600.0, ge=30.0, le=86400.0)
    close_browser_sessions: list[str] = Field(default_factory=list)
    close_browser_targets: list[SandboxBrowserCloseTarget] = Field(default_factory=list)


def _count_in_flight_actions_by_session() -> dict[str, int]:
    counts: dict[str, int] = {}
    for task, (task_sid, _task_run) in list(_active_action_tasks.items()):
        if task.done() or not task_sid:
            continue
        counts[task_sid] = counts.get(task_sid, 0) + 1
    return counts


@app.get("/resources/inspect", dependencies=[Depends(verify_token)])
async def inspect_sandbox_resources(http_idle_sec: float = 600.0) -> dict[str, Any]:
    """Return a point-in-time inventory of sandbox subprocesses, browser sessions, and HTTP pools."""
    now = time.time()
    in_flight = _count_in_flight_actions_by_session()
    sessions = camoucat_pool.all_sessions_status()
    for sk, st in sessions.items():
        if isinstance(st, dict):
            st["in_flight_actions"] = in_flight.get(sk, 0)
    return {
        "ts": now,
        "python_procs": list_active_python_subprocesses(now),
        "source_exec_procs": source_exec_manager.list_running_subprocesses(now),
        "rea": rea_client.subprocess_status(now),
        "browser_sessions": sessions,
        "http_pool": protocol_pool.pool_stats(idle_sec=max(30.0, float(http_idle_sec or 600.0))),
        "active_action_tasks": len(_active_action_tasks),
    }


@app.post("/resources/reclaim", dependencies=[Depends(verify_token)])
async def reclaim_sandbox_resources(req: SandboxResourceReclaimRequest) -> dict[str, Any]:
    """Reclaim overdue sandbox subprocesses, idle protocol HTTP clients, and specified orphan browser sessions."""
    result: dict[str, Any] = {
        "ok": True,
        "subprocesses": {},
        "http_pool": {},
        "browser_sessions": {"closed": [], "skipped_state_changed": [], "errors": []},
    }
    if req.subprocess_targets is not None:
        py_targets: list[dict[str, Any]] = []
        src_targets: list[dict[str, Any]] = []
        rea_env_targets: list[dict[str, Any]] = []
        rea_mcp_target: dict[str, Any] | None = None
        for t in req.subprocess_targets[:256]:
            spec = t.model_dump()
            kind = str(t.kind or "").strip().lower()
            if kind == "python":
                py_targets.append(spec)
            elif kind == "source_exec":
                src_targets.append(spec)
            elif kind == "rea_env":
                rea_env_targets.append(spec)
            elif kind == "rea_mcp":
                rea_mcp_target = spec
        py_res = (
            await abort_overdue_python_procs(max_age_sec=req.subprocess_max_age_sec, targets=py_targets)
            if py_targets
            else {"killed": 0, "pruned": 0, "pids": [], "skipped_state_changed": []}
        )
        src_res = (
            await source_exec_manager.stop_overdue(max_age_sec=req.subprocess_max_age_sec, targets=src_targets)
            if src_targets
            else {"stopped": 0, "exec_ids": [], "skipped_state_changed": []}
        )
        rea_res = (
            await rea_client.reclaim_overdue(
                max_age_sec=req.subprocess_max_age_sec,
                idle_ttl_sec=req.rea_idle_ttl_sec,
                env_targets=rea_env_targets,
                mcp_target=rea_mcp_target,
                exact_mode=True,
            )
            if (rea_env_targets or rea_mcp_target is not None)
            else {
                "killed_env_procs": 0,
                "pruned_env_procs": 0,
                "reset_mcp": False,
                "mcp_reason": "",
                "skipped_state_changed": [],
            }
        )
        result["subprocesses"] = {
            "python": py_res,
            "source_exec": src_res,
            "rea": rea_res,
        }
    elif req.reclaim_subprocesses:
        py_res = await abort_overdue_python_procs(max_age_sec=req.subprocess_max_age_sec)
        src_res = await source_exec_manager.stop_overdue(max_age_sec=req.subprocess_max_age_sec)
        rea_res = await rea_client.reclaim_overdue(
            max_age_sec=req.subprocess_max_age_sec,
            idle_ttl_sec=req.rea_idle_ttl_sec,
        )
        result["subprocesses"] = {
            "python": py_res,
            "source_exec": src_res,
            "rea": rea_res,
        }
    if req.http_pool_targets is not None:
        result["http_pool"] = await protocol_pool.reclaim_idle_clients(
            max_idle_sec=req.http_idle_sec,
            target_entries=req.http_pool_targets,
        )
    elif req.reclaim_http_pool:
        result["http_pool"] = await protocol_pool.reclaim_idle_clients(max_idle_sec=req.http_idle_sec)
    browser_targets: list[tuple[str, str | None, int | None]] = []
    seen_targets: set[str] = set()
    for t in req.close_browser_targets[:64]:
        sid = normalize_session_key(str(t.session_key or ""))
        if sid and sid not in seen_targets:
            seen_targets.add(sid)
            browser_targets.append((sid, t.expected_instance_id, t.expected_generation))
    for raw_sid in req.close_browser_sessions[:64]:
        sid = normalize_session_key(str(raw_sid or ""))
        if sid and sid not in seen_targets:
            seen_targets.add(sid)
            browser_targets.append((sid, None, None))
    if browser_targets:
        closed_all: list[str] = []
        skipped_all: list[str] = []
        errors: list[str] = []
        # Check live in-flight actions atomically per session inside BrowserSessionPool._pool_lock
        # so an action that starts while an earlier session is closing is never disrupted.
        def _live_in_flight_for(session_key: str) -> int:
            return _count_in_flight_actions_by_session().get(session_key, 0)

        for sid, expected_inst, expected_gen in browser_targets:
            try:
                closed_keys, details = await camoucat_pool.close_session_detailed(
                    sid,
                    include_children=False,
                    flush_artifacts=False,
                    expected_instance_id=expected_inst,
                    expected_generation=expected_gen,
                    skip_if_busy=True,
                    in_flight_check=_live_in_flight_for,
                )
                skipped = list((details or {}).get("skipped_state_changed") or [])
                if skipped:
                    skipped_all.extend(skipped)
                    continue
                if closed_keys:
                    protocol_pool.clear_session(sid, include_children=False)
                    closed_all.extend(closed_keys)
            except Exception as exc:
                errors.append(f"{sid}: {exc}")
        result["browser_sessions"] = {
            "closed": closed_all,
            "skipped_state_changed": skipped_all,
            "errors": errors,
        }
    return result


@app.post("/internal/reload", dependencies=[Depends(verify_token)])
async def internal_reload() -> dict[str, Any]:
    invalidate_health_runtime_cache()
    flag_raw = os.environ.get("JINGHONG_RELOAD_FLAG", "").strip()
    if not flag_raw:
        raise HTTPException(
            status_code=409,
            detail="Sandbox reload supervisor not enabled; rebuild Docker base image once.",
        )
    Path(flag_raw).write_text(f"sandbox:{time.time()}\n", encoding="utf-8")
    loop = asyncio.get_running_loop()
    loop.call_later(0.35, lambda: os.kill(os.getpid(), signal.SIGTERM))
    rt = _sandbox_runtime_info()
    return {
        "ok": True,
        "service": "sandbox",
        "reloading": True,
        "previous_version": rt["version"],
        "previous_code_root": rt["code_root"],
    }


# --- Native Python 3.12 noVNC Static Assets & WebSocket<->VNC Bridge (replaces Debian novnc/websockify/nodejs18/python3-numpy) ---
NOVNC_DIR = Path(os.environ.get("NOVNC_WEB_DIR", "/opt/novnc"))
if NOVNC_DIR.exists():
    app.mount("/novnc", StaticFiles(directory=str(NOVNC_DIR)), name="novnc")


class ClipboardRequest(BaseModel):
    expires_at: float
    copy_selection: bool = False
    session_id: str
    text: str | None = None


@app.post("/browser/clipboard", dependencies=[Depends(verify_token)])
async def browser_clipboard(body: ClipboardRequest) -> dict[str, Any]:
    try:
        async with camoucat_pool.clipboard_display(body.session_id, body.expires_at) as display:
            if not display:
                return {"error": "desktop_unavailable"}
            text = await clipboard.exchange(
                display, body.text, copy_deadline=body.expires_at if body.copy_selection else None
            )
    except clipboard.TooLarge:
        return {"error": "too_large"}
    except TimeoutError:
        return {"error": "timeout"}
    except (OSError, RuntimeError, ValueError):
        return {"error": "unavailable"}
    return {"text": text}


@app.websocket("/websockify")
async def vnc_websockify_bridge(ws: WebSocket) -> None:
    if _SANDBOX_IN_DOCKER:
        raw_peer = (ws.client.host if ws.client else "").strip()
        ok, _detail = check_sandbox_rpc_peer(
            raw_peer,
            in_docker=_SANDBOX_IN_DOCKER,
            self_ips=_SELF_IPS,
            allowed_gateway_ips=await _allowed_gateway_ips_async(),
        )
        if not ok:
            ok, _detail = check_sandbox_rpc_peer(
                raw_peer,
                in_docker=_SANDBOX_IN_DOCKER,
                self_ips=_SELF_IPS,
                allowed_gateway_ips=await _allowed_gateway_ips_async(force_refresh=True),
            )
        if not ok:
            await ws.close(code=1008)
            return
    tok = (ws.headers.get("x-workbench-token") or ws.query_params.get("token") or "").strip()
    if not tok or not hmac.compare_digest(tok, SANDBOX_RPC_TOKEN):
        await ws.close(code=1008)
        return
    subprotocols = ws.headers.get("sec-websocket-protocol", "")
    offered = [p.strip() for p in subprotocols.split(",") if p.strip()]
    chosen = "binary" if "binary" in offered else (offered[0] if offered else None)
    await ws.accept(subprotocol=chosen)
    session_id = ws.query_params.get("session_id", "")
    vnc_port = await camoucat_pool.ensure_vnc_started(session_id)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", vnc_port)
        raw_sock = writer.get_extra_info("socket")
        if raw_sock is not None:
            try:
                raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
    except Exception as exc:
        # A dead VNC display is the usual cause; the client only sees 1011 without this.
        log_exception(f"vnc_websockify_bridge: connect 127.0.0.1:{vnc_port}", exc)
        await ws.close(code=1011)
        return

    async def ws_to_tcp() -> None:
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is None and msg.get("text") is not None:
                    data = msg["text"].encode("latin1")
                if data:
                    writer.write(data)
                    transport = writer.transport
                    if transport is None or transport.get_write_buffer_size() > 65536:
                        await writer.drain()
        except Exception as exc:
            # Normal when the browser-side socket closes first during teardown.
            log_exception("vnc_websockify_bridge: ws_to_tcp", exc)

    async def tcp_to_ws() -> None:
        try:
            while True:
                chunk = await reader.read(262144)
                if not chunk:
                    break
                await ws.send_bytes(chunk)
        except Exception as exc:
            log_exception("vnc_websockify_bridge: tcp_to_ws", exc)

    t1 = asyncio.create_task(ws_to_tcp())
    t2 = asyncio.create_task(tcp_to_ws())
    try:
        _, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception as exc:
            log_exception("vnc_websockify_bridge: writer.wait_closed", exc)
        try:
            await ws.close()
        except Exception as exc:
            log_exception("vnc_websockify_bridge: ws.close", exc)


@app.post("/abort", dependencies=[Depends(verify_token)])
async def abort_inflight_actions(req: AbortRequest | None = None) -> dict[str, Any]:
    """Synchronously abort in-flight browser, REA, and Python actions scoped by exact `run_id` or `session_id`."""
    raw_run = (req.run_id if req else "").strip()
    raw_sid = (req.session_id if req else "").strip()
    sid_has_browser = SESSION_KEY_SEP in raw_sid
    target_run = normalize_session_id(raw_run) if raw_run else ""
    target_sid = normalize_session_key(raw_sid) if raw_sid else ""
    scope_run = normalize_session_id(raw_sid) if (raw_sid and not sid_has_browser) else ""
    tasks: list[asyncio.Task[Any]] = []
    for t, (task_sid, task_run) in list(_active_action_tasks.items()):
        if not target_run and not target_sid:
            tasks.append(t)
        elif target_run and (task_run == target_run or (task_sid and session_matches_scope(task_sid, target_run))):
            tasks.append(t)
        elif target_sid and (
            (task_sid == target_sid)
            if sid_has_browser
            else (task_run == scope_run or (task_sid and session_matches_scope(task_sid, scope_run)))
        ):
            tasks.append(t)
    for t in tasks:
        if not t.done():
            t.cancel()
    killed_python = await abort_active_python_procs(session_id=raw_sid, run_id=target_run)
    # Scope REA cancellation to this run so concurrent sibling runs keep their REA session intact.
    rea_scope_run = target_run or scope_run or (parse_session_key(target_sid)[0] if target_sid else "")
    rea_aborted = (
        await rea_client.abort_active(run_id=rea_scope_run)
        if (not target_run and not target_sid) or len(tasks) > 0
        else {"killed_env_procs": 0, "reset_mcp": False}
    )
    browser_stopped = await camoucat_pool.abort_inflight_navigation(session_id=raw_sid, run_id=target_run)
    if tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.5)
        except asyncio.TimeoutError:
            pass
    return {
        "ok": True,
        "session_id": target_run or target_sid or "all",
        "cancelled_tasks": len(tasks),
        "killed_python": killed_python,
        "rea_aborted": rea_aborted,
        "browser_stopped_loading": browser_stopped,
    }


# --- Per-Session Camoucat Browser Endpoints ---
@app.get("/browser/status", dependencies=[Depends(verify_token)])
async def browser_status(session_id: str = "") -> dict[str, Any]:
    if session_id.strip():
        return camoucat_pool.status(session_id)
    return {
        **camoucat_pool.summary_status(),
        "sessions": camoucat_pool.all_sessions_status(),
    }


@app.post("/browser/start", dependencies=[Depends(verify_token)])
async def browser_start(req: BrowserStartRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    parsed_run, parsed_bid = parse_session_key(sid)
    task_id = normalize_session_id(req.run_id) if (req.run_id or "").strip() else parsed_run
    eff_browser = (req.browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
    try:
        engine = normalize_browser_engine(req.browser_engine)
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.start_or_reset_session(
                proxy_url=req.proxy_url,
                geo_profile=req.geo_profile,
                capture_id=req.capture_id,
                block_heavy_media=req.block_heavy_media,
                block_trackers=req.block_trackers,
                direct_egress_url=req.direct_egress_url,
                task_id=task_id,
                browser_id=eff_browser,
                reset=req.reset,
                profile_id=req.profile_id,
                storage_state=req.storage_state,
                firefox_user_prefs=req.firefox_user_prefs or None,
                camou_config=req.camou_config or None,
                fingerprint=req.fingerprint or None,
                chromeless=req.chromeless,
                humanize=(
                    req.humanize
                    if "humanize" in req.model_fields_set
                    else None
                ),
            ),
            run_id=task_id,
            browser_id=eff_browser,
            browser_engine=engine,
            create=True,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        invalidate_health_runtime_cache()
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/close", dependencies=[Depends(verify_token)])
async def browser_close(req: BrowserSessionRequest | None = None) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id if req else "")
    run_id = (req.run_id if req else "").strip()
    include_children = bool(req.include_children) if req else False
    closed_keys, reclaimed = await camoucat_pool.close_session_detailed(
        sid, run_id=run_id, include_children=include_children
    )
    cleared_jars = protocol_pool.clear_session(sid, run_id=run_id, include_children=include_children)
    reclaimed["cleared_cookie_jars"] = len(cleared_jars)
    return {
        "closed": bool(closed_keys or cleared_jars),
        "closed_sessions": closed_keys,
        "cleared_cookie_jars": cleared_jars,
        "reclaimed": reclaimed,
        "session_id": sid,
    }


# --- Protocol-First HTTP Probing & Asset Fetching ---
@app.post("/protocol/request", dependencies=[Depends(verify_token)])
async def protocol_request(req: ProtocolHttpRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    parsed_run, parsed_bid = parse_session_key(sid)
    task_id = normalize_session_id(req.run_id) if (req.run_id or "").strip() else parsed_run
    eff_browser = (req.browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
    try:
        return await _run_cancellable(
            protocol_pool.request(
                session_id=sid,
                task_id=task_id,
                browser_id=eff_browser,
                method=req.method,
                url=req.url,
                headers=req.headers or None,
                params=req.params or None,
                json_body=req.json_body,
                body=req.body,
                cookies=req.cookies or None,
                reset_cookies=req.reset_cookies,
                proxy_url=req.proxy_url,
                follow_redirects=req.follow_redirects,
                save_to_path=req.save_to_path,
                timeout_sec=req.timeout_sec,
            ),
            session_id=sid,
            run_id=task_id,
        )
    except HTTPException:
        raise
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _require_running_browser_session(sid: str):
    mgr = camoucat_pool.get_existing(sid)
    if mgr is None or not mgr.status().get("running"):
        raise HTTPException(status_code=400, detail="浏览器会话未启动，请先启动浏览器")
    return mgr


@app.post("/browser/goto", dependencies=[Depends(verify_token)])
async def browser_goto(req: BrowserGotoRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        if req.require_running:
            create = False
            req_running = True
            missing_detail = "浏览器会话未启动，请先启动浏览器"
        elif req.tab_id.strip() or req.new_tab:
            create = False
            req_running = True
            missing_detail = "当前浏览器未运行，请先调用 browser_open_session 启动浏览器后再操作标签页"
        else:
            create = True
            req_running = False
            missing_detail = ""
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.goto(
                req.url,
                wait_until=req.wait_until,
                new_tab=req.new_tab,
                tab_id=req.tab_id,
                lightweight=req.lightweight,
            ),
            run_id=run_id,
            create=create,
            require_running=req_running,
            missing_detail=missing_detail,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/back", dependencies=[Depends(verify_token)])
async def browser_back(req: BrowserSessionRequest | None = None) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id if req else "")
    run_id, _ = parse_session_key(sid)
    lightweight = bool(req.lightweight) if req else False
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.go_back(lightweight=lightweight),
            run_id=run_id,
            create=False,
            require_running=True,
            missing_detail="浏览器会话未启动，请先启动浏览器",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/forward", dependencies=[Depends(verify_token)])
async def browser_forward(req: BrowserSessionRequest | None = None) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id if req else "")
    run_id, _ = parse_session_key(sid)
    lightweight = bool(req.lightweight) if req else False
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.go_forward(lightweight=lightweight),
            run_id=run_id,
            create=False,
            require_running=True,
            missing_detail="浏览器会话未启动，请先启动浏览器",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/reload", dependencies=[Depends(verify_token)])
async def browser_reload(req: BrowserReloadRequest | None = None) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id if req else "")
    run_id, _ = parse_session_key(sid)
    wait_until = req.wait_until if req else "domcontentloaded"
    lightweight = bool(req.lightweight) if req else False
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.reload(wait_until=wait_until, lightweight=lightweight),
            run_id=run_id,
            create=False,
            require_running=True,
            missing_detail="浏览器会话未启动，请先启动浏览器",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/browser/tabs", dependencies=[Depends(verify_token)])
async def browser_list_tabs(session_id: str = "") -> dict[str, Any]:
    sid = normalize_session_key(session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.list_tabs(),
            run_id=run_id,
            create=False,
            missing_result={
                "session_id": sid,
                "display": "",
                "running": False,
                "active_tab_id": "",
                "tab_count": 0,
                "tabs": [],
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/tabs/new", dependencies=[Depends(verify_token)])
async def browser_new_tab(req: BrowserTabNewRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.new_tab(
                req.url, wait_until=req.wait_until, switch=req.switch, lightweight=req.lightweight
            ),
            run_id=run_id,
            create=False,
            require_running=True,
            missing_detail="当前浏览器未运行，请先调用 browser_open_session 启动浏览器后再新建标签页",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/tabs/switch", dependencies=[Depends(verify_token)])
async def browser_switch_tab(req: BrowserTabSwitchRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.switch_tab(req.tab_id, lightweight=req.lightweight),
            run_id=run_id,
            create=False,
            missing_detail="当前浏览器未运行，无法切换标签页",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/tabs/close", dependencies=[Depends(verify_token)])
async def browser_close_tab(req: BrowserTabCloseRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.close_tab(req.tab_id, lightweight=req.lightweight),
            run_id=run_id,
            create=False,
            missing_result={
                "session_id": sid,
                "closed": False,
                "message": "当前没有运行中的浏览器实例",
                "active_tab_id": "",
                "tab_count": 0,
                "tabs": [],
            },
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/browser/snapshot", dependencies=[Depends(verify_token)])
async def browser_snapshot(session_id: str = "") -> dict[str, Any]:
    sid = normalize_session_key(session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.snapshot(),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/browser/screenshot", dependencies=[Depends(verify_token)])
async def browser_screenshot(
    session_id: str = "", full_page: bool = False, quality: int = 72, max_side: int = 1600
) -> dict[str, Any]:
    sid = normalize_session_key(session_id)
    run_id, _ = parse_session_key(sid)
    safe_max_side = max(120, min(int(max_side), 4096))
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.screenshot(full_page=full_page, quality=quality, max_side=safe_max_side),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/browser/screenshot-raw", dependencies=[Depends(verify_token)])
async def browser_screenshot_raw(
    session_id: str = "",
    full_page: bool = False,
    quality: int = 72,
    max_side: int = 1600,
    if_none_match: str = Header(default=""),
) -> Response:
    """Lightweight raw JPEG screenshot endpoint supporting ETag / If-None-Match -> 304 Not Modified."""
    sid = normalize_session_key(session_id)
    run_id, _ = parse_session_key(sid)
    safe_max_side = max(120, min(int(max_side), 4096))
    try:
        shot = await _run_with_browser_session(
            sid,
            lambda mgr: mgr.screenshot_raw(full_page=full_page, quality=quality, max_side=safe_max_side),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    etag_val = f'"{shot["etag"]}"'
    incoming = (if_none_match or "").strip()
    if incoming:
        candidates = [tok.strip().removeprefix("W/") for tok in incoming.split(",") if tok.strip()]
        if etag_val in candidates or shot["etag"] in candidates or "*" in candidates:
            return Response(status_code=304, headers={"ETag": etag_val, "Cache-Control": "no-cache"})

    headers = {
        "ETag": etag_val,
        "Cache-Control": "no-cache",
        "X-Image-Width": str(shot.get("width", 0)),
        "X-Image-Height": str(shot.get("height", 0)),
        "X-Active-Tab-Id": str(shot.get("active_tab_id") or ""),
    }
    return Response(
        content=shot["raw"],
        status_code=200,
        media_type=str(shot.get("image_mime") or "image/jpeg"),
        headers=headers,
    )


async def _dispatch_captcha_driver(
    *,
    session_id: str,
    action: str,
    commands: list[dict[str, Any]] | None = None,
    level: int = 1,
    humanize: str = "",
    allow_token_injection: bool = False,
    include_shot: bool = True,
    force_shot: bool = False,
) -> dict[str, Any]:
    sid = normalize_session_key(session_id)
    run_id, _ = parse_session_key(sid)
    clean_action = (action or "probe").strip().lower()
    # Explicit request wins; otherwise the captcha driver inherits the live session's
    # humanization level (so a session launched with humanize="off" stays off here).
    explicit_hlevel: int | None = None
    raw_humanize = str(humanize or "").strip().lower()
    if raw_humanize:
        if raw_humanize not in ("off", "balanced", "strict"):
            raise HTTPException(status_code=422, detail="humanize 必须是 off / balanced / strict")
        explicit_hlevel = normalize_humanize_level(raw_humanize, default=1)
    try:
        if clean_action == "read_commands":
            cmds = await captcha_frame_driver.read_commands(sid)
            return {"ok": True, "commands": cmds}
        if clean_action not in ("probe", "apply"):
            raise HTTPException(status_code=400, detail=f"未知动作: {clean_action}")

        async def _run_locked(mgr: Any) -> dict[str, Any]:
            async with mgr._op_lock:
                page = await mgr._require_page()
                hlevel = explicit_hlevel
                if hlevel is None:
                    hlevel = normalize_humanize_level(getattr(mgr, "_humanize_level", 1), default=1)
                if clean_action == "probe":
                    return await captcha_frame_driver.probe(
                        page,
                        sid,
                        level=max(1, level),
                        include_shot=bool(include_shot),
                        force_shot=bool(force_shot),
                    )
                resolved_cmds = commands or await captcha_frame_driver.read_commands(sid)
                return await captcha_frame_driver.apply(
                    page,
                    sid,
                    resolved_cmds,
                    level=max(1, level),
                    humanize=hlevel,
                    internal_token_injection=bool(allow_token_injection),
                    include_shot=bool(include_shot),
                    force_shot=bool(force_shot),
                )

        return await _run_with_browser_session(sid, _run_locked, run_id=run_id, create=True)
    except HTTPException:
        raise
    except captcha_frame_driver.CaptchaDriverError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/captcha-driver", dependencies=[Depends(verify_token)])
async def browser_captcha_driver(req: BrowserCaptchaDriverRequest) -> dict[str, Any]:
    """Controlled iframe driver for verification widgets.

    `probe` reads the live challenge (instruction text, tile boxes, cropped grid image);
    `apply` runs one whitelisted command batch from the request body or from the
    per-session commands.json, then re-probes so the caller can verify the result.
    """
    return await _dispatch_captcha_driver(
        session_id=req.session_id,
        action=req.action,
        commands=req.commands,
        level=req.level,
        humanize=req.humanize,
        allow_token_injection=req.allow_token_injection,
        include_shot=req.include_shot,
        force_shot=req.force_shot,
    )


@app.post("/captcha/probe", dependencies=[Depends(verify_token)])
async def captcha_probe(req: CaptchaProbeRequest) -> dict[str, Any]:
    return await _dispatch_captcha_driver(
        session_id=req.session_id,
        action="probe",
        level=req.level,
        humanize=req.humanize,
        include_shot=req.include_shot,
        force_shot=req.force_shot,
    )


@app.post("/captcha/apply", dependencies=[Depends(verify_token)])
async def captcha_apply(req: CaptchaApplyRequest) -> dict[str, Any]:
    return await _dispatch_captcha_driver(
        session_id=req.session_id,
        action="apply",
        commands=req.commands,
        level=req.level,
        humanize=req.humanize,
        allow_token_injection=req.allow_token_injection,
        include_shot=req.include_shot,
        force_shot=req.force_shot,
    )


@app.post("/browser/click", dependencies=[Depends(verify_token)])
async def browser_click(req: BrowserClickRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.click(req.target),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/drag", dependencies=[Depends(verify_token)])
async def browser_drag(req: BrowserDragRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.drag(
                target=req.target,
                end_target=req.end_target,
                start_x=req.start_x,
                start_y=req.start_y,
                end_x=req.end_x,
                end_y=req.end_y,
                delta_x=req.delta_x,
                delta_y=req.delta_y,
                duration_ms=req.duration_ms,
                steps=req.steps,
            ),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/type", dependencies=[Depends(verify_token)])
async def browser_type(req: BrowserTypeRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.type_text(
                req.target,
                req.text,
                clear=req.clear,
                sequential=req.sequential,
                press_enter=req.press_enter,
                skip_overlay=req.skip_overlay,
            ),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/act-batch", dependencies=[Depends(verify_token)])
async def browser_act_batch(req: BrowserActBatchRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        skip_set = {int(i) for i in (req.skip_overlay_steps or [])}
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.act_batch(req.steps, skip_overlay_steps=skip_set),
            run_id=run_id,
            create=False,
            require_running=True,
            missing_detail="浏览器会话未启动，请先启动浏览器",
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/press", dependencies=[Depends(verify_token)])
async def browser_press(req: BrowserKeyRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.press_key(req.key),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/scroll", dependencies=[Depends(verify_token)])
async def browser_scroll(req: BrowserScrollRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.scroll(req.delta_y),
            run_id=run_id,
            create=True,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/export-artifacts", dependencies=[Depends(verify_token)])
async def browser_export_artifacts(req: BrowserSessionRequest | None = None, session_id: str = "") -> dict[str, Any]:
    sid = normalize_session_key((req.session_id if req and req.session_id else session_id))
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.export_artifacts(),
            run_id=run_id,
            create=False,
            missing_runtime_error=f"No active Camoucat collector session for '{sid}'",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/storage-state", dependencies=[Depends(verify_token)])
async def browser_storage_state(req: BrowserSessionRequest | None = None, session_id: str = "") -> dict[str, Any]:
    sid = normalize_session_key((req.session_id if req and req.session_id else session_id))
    run_id, _ = parse_session_key(sid)
    try:
        return await _run_with_browser_session(
            sid,
            lambda mgr: mgr.export_storage_state(),
            run_id=run_id,
            create=False,
            missing_runtime_error=f"当前没有运行的浏览器实例 ({sid})",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/browser/network-search", dependencies=[Depends(verify_token)])
async def browser_network_search(req: BrowserNetworkSearchRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id)
    try:
        async with camoucat_pool.acquire_session(sid, create=False) as mgr:
            if mgr is None:
                raise RuntimeError(f"当前没有运行的浏览器抓包实例 ({sid})")
            return mgr.search_network(
                url_keyword=req.url_keyword,
                method=req.method,
                status_code=req.status_code,
                body_keyword=req.body_keyword,
                skip_static=req.skip_static,
                limit=req.limit,
                entry_index=req.entry_index,
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --- REA Reverse Engineering Endpoints ---
@app.post("/rea/call", dependencies=[Depends(verify_token)])
async def rea_call(req: ReaCallRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id) if req.session_id else ""
    run_id = parse_session_key(sid)[0] if sid else ""
    try:
        return await _run_cancellable(
            rea_client.call_tool(req.tool_name, req.arguments, run_id=run_id),
            session_id=sid,
            run_id=run_id,
        )
    except HTTPException:
        raise
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/rea/environment-build", dependencies=[Depends(verify_token)])
async def rea_env_build(req: ReaEnvBuildRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id) if req.session_id else ""
    run_id = parse_session_key(sid)[0] if sid else ""
    try:
        return await _run_cancellable(
            rea_client.build_environment_from_har(req.har_path, req.output_dir, run_id=run_id),
            session_id=sid,
            run_id=run_id,
        )
    except HTTPException:
        raise
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/rea/restart", dependencies=[Depends(verify_token)])
async def rea_restart() -> dict[str, Any]:
    """Reset the persistent REA MCP process so freshly provisioned tool env is picked up."""
    await rea_client.restart()
    return {"ok": True, "rea_installed": bool(resolve_rea_bin())}


# --- Sandbox Virtual Filesystem & Script Execution ---
@app.get("/fs/list", dependencies=[Depends(verify_token)])
async def fs_list(path: str = "") -> dict[str, Any]:
    try:
        target = resolve_sandbox_path(path or SANDBOX_ROOT)
        return await asyncio.to_thread(safe_list_sandbox_dir, target)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail=f"Path not found: {path}") from exc


@app.get("/fs/read", dependencies=[Depends(verify_token)])
async def fs_read(
    path: str, max_bytes: int = 131072, session_id: str = "", run_id: str = "", browser_id: str = ""
) -> dict[str, Any]:
    parsed_run, parsed_bid = parse_session_key(session_id) if (session_id or "").strip() else ("", "")
    task_id = (run_id or parsed_run).strip()
    eff_browser = (browser_id or "").strip() or ("" if parsed_bid in {"", "default"} else parsed_bid)
    try:
        target = (
            resolve_task_path(path, task_id, browser_id=eff_browser)
            if task_id
            else resolve_sandbox_path(path, allow_root=False)
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    capped_bytes = min(max(int(max_bytes or 131072), 1), 2 * 1024 * 1024)

    def _read_pinned() -> dict[str, Any]:
        fd, st = safe_open_sandbox_read(target)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(capped_bytes + 1)
        total_size = st.st_size
        truncated = len(raw) > capped_bytes or total_size > capped_bytes
        return {
            "path": str(target),
            "size": total_size,
            "truncated": truncated,
            "content": raw[:capped_bytes].decode("utf-8", errors="replace"),
        }

    try:
        return await asyncio.to_thread(_read_pinned)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail=f"File not found: {path}") from exc


class TaskPurgeRequest(BaseModel):
    session_id: str


class IntermediateCleanupRequest(BaseModel):
    session_id: str


class StaleArtifactsPreviewRequest(BaseModel):
    max_age_sec: float = 86400.0
    active_run_ids: list[str] = Field(default_factory=list)


class StaleArtifactsCommitRequest(BaseModel):
    operation_id: str = ""
    max_age_sec: float = 86400.0
    active_run_ids: list[str] = Field(default_factory=list)
    target_scopes: list[str] = Field(default_factory=list)
    expected_mtimes: dict[str, float] = Field(default_factory=dict)


class StaleArtifactsCleanupRequest(BaseModel):
    max_age_sec: float = 86400.0
    active_run_ids: list[str] = Field(default_factory=list)
    dry_run: bool = False
    target_scopes: list[str] | None = None
    expected_mtimes: dict[str, float] | None = None


@app.post("/fs/stale_artifacts/preview", dependencies=[Depends(verify_token)])
async def fs_stale_artifacts_preview(req: StaleArtifactsPreviewRequest) -> dict[str, Any]:
    """Strictly read-only Phase 1 scan of stale `/sandbox/artifacts/run_*` candidates.

    Separated onto its own route so an older sandbox container returns 404 instead of ignoring
    an unknown `dry_run` field on a mutating cleanup route (R5 P1-03).
    """
    clean_active = {str(rid).strip() for rid in (req.active_run_ids or []) if str(rid).strip()}
    try:
        candidates, protected_count, deferred = await asyncio.to_thread(
            _scan_stale_artifacts_sync,
            max_age_sec=float(req.max_age_sec),
            active_run_ids=clean_active,
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {
        "protocol": "two_phase_v1",
        "dry_run": True,
        "removed": 0,
        "candidates": candidates,
        "protected_count": protected_count,
        "deferred_unscoped_activity": deferred,
        "max_age_sec": float(req.max_age_sec),
    }


_STALE_CLEANUP_OPS_MAX = 128
_STALE_CLEANUP_TOMBSTONE_TTL_SEC = 3600.0
_STALE_CLEANUP_TOMBSTONES_MAX = 1024
_stale_cleanup_ops_lock = threading.Lock()
_stale_cleanup_ops: OrderedDict[str, dict[str, Any]] = OrderedDict()


def _prune_stale_cleanup_ops_locked(now: float | None = None) -> None:
    cur_now = time.time() if now is None else float(now)
    # 1. Remove expired cancel tombstones first.
    for k, rec in list(_stale_cleanup_ops.items()):
        if rec.get("tombstone") and cur_now >= float(rec.get("tombstone_expires_at") or 0.0):
            _stale_cleanup_ops.pop(k, None)

    # 2. Enforce cap on completed non-tombstone records without evicting running ops or unexpired tombstones.
    non_tombstone_keys = [k for k, rec in _stale_cleanup_ops.items() if not rec.get("tombstone")]
    overflow = len(non_tombstone_keys) - _STALE_CLEANUP_OPS_MAX
    for k in non_tombstone_keys:
        if overflow <= 0:
            break
        rec = _stale_cleanup_ops.get(k)
        if rec is not None and rec.get("status") != "running":
            _stale_cleanup_ops.pop(k, None)
            overflow -= 1

    # 3. Bound active tombstones against pathological memory growth.
    tombstone_keys = [k for k, rec in _stale_cleanup_ops.items() if rec.get("tombstone")]
    tomb_overflow = len(tombstone_keys) - _STALE_CLEANUP_TOMBSTONES_MAX
    for k in tombstone_keys:
        if tomb_overflow <= 0:
            break
        _stale_cleanup_ops.pop(k, None)
        tomb_overflow -= 1


def _format_stale_cleanup_op(op: dict[str, Any]) -> dict[str, Any]:
    return {
        "found": True,
        "protocol": "two_phase_v1",
        "operation_id": str(op["operation_id"]),
        "status": str(op["status"]),
        "cancel_requested": bool(op["cancel_event"].is_set()),
        "tombstone": bool(op.get("tombstone", False)),
        "dry_run": False,
        "removed": int(op["removed"]),
        "removed_scopes": list(op["removed_scopes"]),
        "skipped_scopes": list(op["skipped_scopes"]),
        "protected_count": int(op["protected_count"]),
        "deferred_unscoped_activity": bool(op["deferred_unscoped_activity"]),
        "max_age_sec": float(op["max_age_sec"]),
        "started_at": float(op["started_at"]),
        "finished_at": op.get("finished_at"),
        "error": str(op.get("error") or ""),
    }


@app.post("/fs/stale_artifacts/commit", dependencies=[Depends(verify_token)])
async def fs_stale_artifacts_commit(req: StaleArtifactsCommitRequest) -> dict[str, Any]:
    """Idempotent Phase 2 explicit-scope commit with operation status tracking, cancel tombstones & cooperative cancellation."""
    clean_active = {str(rid).strip() for rid in (req.active_run_ids or []) if str(rid).strip()}
    clean_targets = {str(sc).strip() for sc in (req.target_scopes or []) if str(sc).strip()}
    clean_mtimes = {
        str(k).strip(): float(v)
        for k, v in (req.expected_mtimes or {}).items()
        if str(k).strip()
    }
    op_id = str(req.operation_id or "").strip() or ("artop_" + uuid.uuid4().hex)

    with _stale_cleanup_ops_lock:
        _prune_stale_cleanup_ops_locked()
        existing = _stale_cleanup_ops.get(op_id)
        if existing is not None:
            existing_done = existing["done_event"]
            is_running = existing["status"] == "running"
            if existing.get("tombstone") and clean_targets:
                # Record which targets the late commit was prevented from touching.
                existing["skipped_scopes"] = sorted(set(existing.get("skipped_scopes") or []) | clean_targets)
            existing_snap = _format_stale_cleanup_op(existing) if not is_running else None
        else:
            existing_done = None
            is_running = False
            existing_snap = None
            op_rec: dict[str, Any] = {
                "operation_id": op_id,
                "status": "running",
                "cancel_event": threading.Event(),
                "done_event": threading.Event(),
                "tombstone": False,
                "target_scopes": sorted(clean_targets),
                "removed": 0,
                "removed_scopes": [],
                "skipped_scopes": [],
                "protected_count": len(clean_active),
                "deferred_unscoped_activity": False,
                "max_age_sec": float(req.max_age_sec),
                "started_at": time.time(),
                "finished_at": None,
                "error": "",
                "boundary_error": None,
            }
            _stale_cleanup_ops[op_id] = op_rec
            _prune_stale_cleanup_ops_locked()

    if existing is not None:
        if is_running and existing_done is not None:
            await asyncio.to_thread(existing_done.wait)
            with _stale_cleanup_ops_lock:
                existing_snap = _format_stale_cleanup_op(existing)
        assert existing_snap is not None
        return existing_snap

    if not clean_targets:
        with _stale_cleanup_ops_lock:
            op_rec["status"] = "completed"
            op_rec["finished_at"] = time.time()
            op_rec["done_event"].set()
            return _format_stale_cleanup_op(op_rec)

    cancel_ev: threading.Event = op_rec["cancel_event"]

    def _run_commit_worker() -> None:
        try:
            detail = _cleanup_stale_artifacts_detailed_sync(
                max_age_sec=float(req.max_age_sec),
                active_run_ids=clean_active,
                target_scopes=clean_targets,
                expected_mtimes=clean_mtimes,
                cancel_check=cancel_ev.is_set,
            )
            with _stale_cleanup_ops_lock:
                op_rec["removed"] = int(detail["removed"])
                op_rec["removed_scopes"] = list(detail["removed_scopes"])
                op_rec["skipped_scopes"] = list(detail["skipped_scopes"])
                op_rec["protected_count"] = int(detail["protected_count"])
                op_rec["deferred_unscoped_activity"] = bool(detail["deferred"])
                op_rec["status"] = (
                    "cancelled"
                    if (detail.get("cancelled") or cancel_ev.is_set())
                    else "completed"
                )
                op_rec["finished_at"] = time.time()
        except SandboxBoundaryError as exc:
            with _stale_cleanup_ops_lock:
                op_rec["error"] = str(exc)
                op_rec["boundary_error"] = exc
                op_rec["status"] = "failed"
                op_rec["finished_at"] = time.time()
        except Exception as exc:
            with _stale_cleanup_ops_lock:
                op_rec["error"] = str(exc)
                op_rec["status"] = "failed"
                op_rec["finished_at"] = time.time()
        finally:
            op_rec["done_event"].set()
            with _stale_cleanup_ops_lock:
                _prune_stale_cleanup_ops_locked()

    await asyncio.to_thread(_run_commit_worker)

    with _stale_cleanup_ops_lock:
        b_err = op_rec.get("boundary_error")
        snap = _format_stale_cleanup_op(op_rec)
    if b_err is not None:
        raise HTTPException(status_code=403, detail=str(b_err)) from b_err
    return snap


@app.get("/fs/stale_artifacts/operations/{operation_id}", dependencies=[Depends(verify_token)])
async def fs_stale_artifacts_operation_status(operation_id: str) -> dict[str, Any]:
    """Query execution state and final outcome of a stale-artifact commit operation (R5 P1-01)."""
    op_id = str(operation_id or "").strip()
    with _stale_cleanup_ops_lock:
        _prune_stale_cleanup_ops_locked()
        op = _stale_cleanup_ops.get(op_id)
        if op is None:
            return {
                "found": False,
                "protocol": "two_phase_v1",
                "operation_id": op_id,
                "status": "not_found",
            }
        return _format_stale_cleanup_op(op)


@app.post("/fs/stale_artifacts/operations/{operation_id}/cancel", dependencies=[Depends(verify_token)])
async def fs_stale_artifacts_operation_cancel(operation_id: str) -> dict[str, Any]:
    """Request cooperative cancellation or plant a TTL cancel tombstone for an unknown/late commit (R6 P1-01)."""
    op_id = str(operation_id or "").strip()
    if not op_id:
        raise HTTPException(status_code=400, detail="operation_id is required")
    now_ts = time.time()
    with _stale_cleanup_ops_lock:
        _prune_stale_cleanup_ops_locked(now_ts)
        op = _stale_cleanup_ops.get(op_id)
        if op is None:
            cancel_ev = threading.Event()
            cancel_ev.set()
            done_ev = threading.Event()
            done_ev.set()
            op = {
                "operation_id": op_id,
                "status": "cancelled",
                "cancel_event": cancel_ev,
                "done_event": done_ev,
                "tombstone": True,
                "tombstone_expires_at": now_ts + _STALE_CLEANUP_TOMBSTONE_TTL_SEC,
                "target_scopes": [],
                "removed": 0,
                "removed_scopes": [],
                "skipped_scopes": [],
                "protected_count": 0,
                "deferred_unscoped_activity": False,
                "max_age_sec": 0.0,
                "started_at": now_ts,
                "finished_at": now_ts,
                "error": "",
                "boundary_error": None,
            }
            _stale_cleanup_ops[op_id] = op
            _prune_stale_cleanup_ops_locked(now_ts)
            return _format_stale_cleanup_op(op)
        op["cancel_event"].set()
        return _format_stale_cleanup_op(op)


@app.post("/fs/cleanup_stale_artifacts", dependencies=[Depends(verify_token)])
async def fs_cleanup_stale_artifacts(req: StaleArtifactsCleanupRequest) -> dict[str, Any]:
    """Two-phase stale `/sandbox/artifacts/run_*` reclamation protecting Host + Sandbox active runs."""
    clean_active = {str(rid).strip() for rid in (req.active_run_ids or []) if str(rid).strip()}
    try:
        if req.dry_run:
            candidates, protected_count, deferred = await asyncio.to_thread(
                _scan_stale_artifacts_sync,
                max_age_sec=float(req.max_age_sec),
                active_run_ids=clean_active,
            )
            return {
                "dry_run": True,
                "removed": 0,
                "candidates": candidates,
                "protected_count": protected_count,
                "deferred_unscoped_activity": deferred,
                "max_age_sec": float(req.max_age_sec),
            }
        clean_targets = (
            {str(sc).strip() for sc in req.target_scopes if str(sc).strip()}
            if req.target_scopes is not None
            else None
        )
        clean_mtimes = (
            {str(k).strip(): float(v) for k, v in req.expected_mtimes.items() if str(k).strip()}
            if req.expected_mtimes is not None
            else None
        )
        detail = await asyncio.to_thread(
            _cleanup_stale_artifacts_detailed_sync,
            max_age_sec=float(req.max_age_sec),
            active_run_ids=clean_active,
            target_scopes=clean_targets,
            expected_mtimes=clean_mtimes,
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {
        "dry_run": False,
        "removed": detail["removed"],
        "removed_scopes": detail["removed_scopes"],
        "skipped_scopes": detail["skipped_scopes"],
        "protected_count": detail["protected_count"],
        "deferred_unscoped_activity": detail["deferred"],
        "max_age_sec": float(req.max_age_sec),
    }


@app.post("/fs/cleanup_intermediate", dependencies=[Depends(verify_token)])
async def fs_cleanup_intermediate(req: IntermediateCleanupRequest) -> dict[str, Any]:
    """Remove only intermediate folders (`tmp` and `artifacts`) after task completion; never touches `workspace`."""
    try:
        removed = await asyncio.to_thread(cleanup_intermediate_dirs, req.session_id)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"session_id": req.session_id, "removed": removed}


@app.post("/fs/purge_task", dependencies=[Depends(verify_token)])
async def fs_purge_task(req: TaskPurgeRequest) -> dict[str, Any]:
    """Remove ALL folders (`tmp`, `workspace`, `artifacts`) for this task when the conversation is deleted."""
    try:
        removed = await asyncio.to_thread(purge_task_dirs, req.session_id)
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"session_id": req.session_id, "removed": removed}


@app.post("/fs/write", dependencies=[Depends(verify_token)])
async def fs_write(req: FsWriteRequest) -> dict[str, Any]:
    parsed_run, parsed_bid = parse_session_key(req.session_id) if (req.session_id or "").strip() else ("", "")
    task_id = (req.run_id or parsed_run).strip()
    eff_browser = (req.browser_id or "").strip() or ("" if parsed_bid in {"", "default"} else parsed_bid)
    try:
        target = resolve_output_path(req.path, task_id, persist=req.persist, browser_id=eff_browser)
        data = req.content.encode("utf-8")
        written, total_bytes = await asyncio.to_thread(
            safe_write_sandbox_bytes, target, data, append=bool(req.append)
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    return {
        "path": str(target),
        "bytes_written": written,
        "total_bytes": total_bytes,
        "appended": bool(req.append),
    }


@app.post("/exec/python", dependencies=[Depends(verify_token)])
async def exec_python(req: ExecPythonRequest) -> dict[str, Any]:
    sid = normalize_session_key(req.session_id) if req.session_id else ""
    parsed_run, parsed_bid = parse_session_key(sid) if sid else ("", "")
    task_id = normalize_session_id(req.run_id) if (req.run_id or "").strip() else parsed_run
    eff_browser = (req.browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
    try:
        return await _run_cancellable(
            run_python_script(
                code=req.code,
                script_path=req.script_path,
                args=req.args,
                proxy_url=req.proxy_url,
                direct_proxy_url=req.direct_proxy_url,
                timeout_sec=req.timeout_sec,
                session_id=sid,
                task_id=task_id,
                browser_id=eff_browser,
            ),
            session_id=sid,
            run_id=task_id,
        )
    except HTTPException:
        raise
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# --- Streaming Source Code Execution (for Source Code Management One-Click Run) ---
@app.post("/source/exec/start", dependencies=[Depends(verify_token)])
async def source_exec_start(req: SourceExecStartRequest) -> dict[str, Any]:
    try:
        return await source_exec_manager.start(
            exec_id=req.exec_id,
            filename=req.filename,
            code=req.code,
            language=req.language,
            args=req.args,
            env_vars=req.env_vars,
            proxy_url=req.proxy_url,
            direct_proxy_url=req.direct_proxy_url,
            proxy_geo_json=req.proxy_geo_json,
            bridge_url=req.bridge_url,
            exec_token=req.exec_token,
            runtime_helper_source=req.runtime_helper_source,
            timeout_sec=req.timeout_sec,
        )
    except SandboxBoundaryError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/source/exec/{exec_id}/stream", dependencies=[Depends(verify_token)])
async def source_exec_stream(exec_id: str) -> StreamingResponse:
    try:
        sess, owner_id = source_exec_manager.acquire_stream(exec_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    def _release_stream() -> None:
        source_exec_manager.release_stream(sess, owner_id)

    return StreamingResponse(
        source_exec_manager.stream_ndjson(exec_id, _acquired=(sess, owner_id)),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        background=BackgroundTask(_release_stream),
    )


@app.post("/source/exec/{exec_id}/stop", dependencies=[Depends(verify_token)])
async def source_exec_stop(exec_id: str) -> dict[str, Any]:
    try:
        return await source_exec_manager.stop(exec_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/source/exec/{exec_id}/status", dependencies=[Depends(verify_token)])
async def source_exec_status(exec_id: str) -> dict[str, Any]:
    try:
        return source_exec_manager.get_status(exec_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

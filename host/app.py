"""jinghong Host Supervisor & Web Console Server (listens on 127.0.0.1:10000)."""

from __future__ import annotations

import asyncio
import hmac
import io
import json
import os
import re
import shutil
import time
import zipfile
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .agent_orchestrator import (
    AgentOrchestrator,
)
from .analysis_api import analysis_router
from .app_updater import AppReleaseChecker, read_app_version
from .auth import AuthManager, validate_auth_runtime_config
from .sandbox_fs import walk_zip_entries_nofollow
from .camoucat_provisioner import CamoucatProvisioner
from .chrome_provisioner import ChromeProvisioner
from .docker_manager import DockerSandboxManager
from .feishu_app import FeishuCallbackService, FeishuLongConnectionManager
from .llm_gateway import UnifiedLLMGateway
from .log_utils import log_exception
from .maildesk_bridge import MaildeskScopedGateway
from .watchdog import SystemWatchdog
from .rea_provisioner import ReaProvisioner
from .rea_tools_provisioner import ReaToolsProvisioner
from .remote_approval import RemoteApprovalManager
from .resource_monitor import ResourceLeakMonitor
from .source_batch_jobs import SourceBatchCoordinator
from .source_runner import SourceExecutionRunner
from .state_db import PROJECT_ROOT, HostStateStore, RedactionUnavailable

from .event_hub import EventHub
from .project_service import build_project_router
from .knowledge import build_knowledge_router
from .executions import build_execution_router
from .regression import build_regression_router, check_due
from .routes import (
    AppContext,
    build_agent_sandbox_router,
    build_asset_ledger_router,
    build_assets_router,
    build_auth_system_router,
    build_llm_analytics_router,
    build_mail_router,
    build_network_inspector_router,
    build_profiles_router,
    build_providers_proxies_router,
    build_realtime_router,
    build_source_jobs_router,
)

# Hot updates run the app from an overlay code root (`JINGHONG_CODE_ROOT`, exported by
# run-service.sh). Static assets must follow that root too, otherwise the Python side comes
# from the overlay while the UI is still served from the baked-in image copy.
WEB_DIR = (Path(os.environ.get("JINGHONG_CODE_ROOT") or PROJECT_ROOT) / "web").resolve()
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}

_GZIP_COMPRESSIBLE_TYPES = frozenset(
    {
        "application/json",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "application/xml",
        "application/manifest+json",
        "image/svg+xml",
    }
)


def _accepts_gzip(headers: list[tuple[bytes, bytes]]) -> bool:
    for name, value in headers:
        if name.lower() != b"accept-encoding":
            continue
        for token in value.decode("latin-1").split(","):
            parts = [p.strip().lower() for p in token.split(";") if p.strip()]
            if not parts or parts[0] != "gzip":
                continue
            q_zero = False
            for param in parts[1:]:
                if param.startswith("q="):
                    try:
                        if float(param[2:]) <= 0.0:
                            q_zero = True
                    except ValueError:
                        pass
            if not q_zero:
                return True
    return False


def _is_gzip_excluded_path(path: str) -> bool:
    if (
        "/browser-frame" in path
        or "/browser-preview" in path
        or "/uploads/" in path
        or "/novnc/" in path
        or path.endswith("/bundle")
        or "/bundle/" in path
        or path.endswith("/archive")
        or "/archive/" in path
    ):
        return True
    return False


def _is_gzip_compressible_content_type(raw_ct: str) -> bool:
    media = (raw_ct or "").split(";", 1)[0].strip().lower()
    if not media or media == "text/event-stream":
        return False
    if media.startswith("text/"):
        return True
    if media in _GZIP_COMPRESSIBLE_TYPES:
        return True
    if media.endswith("+json") or media.endswith("+xml"):
        return True
    return False


def _with_vary_accept_encoding(
    raw_headers: list[tuple[bytes, bytes]],
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    vary_values: list[str] = []
    for k, v in raw_headers:
        if k.lower() == b"vary":
            vary_values.extend(part.strip() for part in v.decode("latin-1").split(",") if part.strip())
            continue
        out.append((k, v))
    if not any(item.lower() == "accept-encoding" for item in vary_values):
        vary_values.append("Accept-Encoding")
    out.append((b"vary", ", ".join(vary_values).encode("latin-1")))
    return out


def _with_gzip_headers(
    raw_headers: list[tuple[bytes, bytes]],
    *,
    content_length: int | None,
) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    vary_values: list[str] = []
    for k, v in raw_headers:
        kl = k.lower()
        if kl == b"content-length":
            continue
        if kl == b"etag":
            raw_etag = v.decode("latin-1").strip()
            if raw_etag and not raw_etag.startswith(("W/", "w/")):
                out.append((k, f"W/{raw_etag}".encode("latin-1")))
            else:
                out.append((k, v))
            continue
        if kl == b"vary":
            vary_values.extend(part.strip() for part in v.decode("latin-1").split(",") if part.strip())
            continue
        out.append((k, v))
    out.append((b"content-encoding", b"gzip"))
    if content_length is not None:
        out.append((b"content-length", str(content_length).encode("ascii")))
    if not any(item.lower() == "accept-encoding" for item in vary_values):
        vary_values.append("Accept-Encoding")
    out.append((b"vary", ", ".join(vary_values).encode("latin-1")))
    return out


class _SafeGZipMiddleware:
    """ASGI GZip middleware that strictly skips SSE streams and binary/already-compressed routes."""

    def __init__(self, app: Any, *, minimum_size: int = 1024, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = max(0, int(minimum_size))
        self.compresslevel = int(compresslevel)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if _is_gzip_excluded_path(path):
            await self.app(scope, receive, send)
            return

        is_head = scope.get("method") == "HEAD"
        can_gzip = (not is_head) and _accepts_gzip(scope.get("headers") or [])

        if not can_gzip:
            async def vary_only_send(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    status = int(message.get("status") or 200)
                    raw_headers: list[tuple[bytes, bytes]] = list(message.get("headers") or [])
                    content_type = ""
                    has_encoding = False
                    has_content_range = False
                    for k, v in raw_headers:
                        kl = k.lower()
                        if kl == b"content-encoding":
                            has_encoding = True
                        elif kl == b"content-range":
                            has_content_range = True
                        elif kl == b"content-type":
                            content_type = v.decode("latin-1")
                    if (
                        status >= 200
                        and status not in (204, 206, 304)
                        and not has_encoding
                        and not has_content_range
                        and _is_gzip_compressible_content_type(content_type)
                    ):
                        message = {
                            "type": "http.response.start",
                            "status": status,
                            "headers": _with_vary_accept_encoding(raw_headers),
                        }
                await send(message)

            await self.app(scope, receive, vary_only_send)
            return

        initial_message: dict[str, Any] | None = None
        passthrough = False
        streaming_gzip = False
        compressor: Any = None
        buffered = bytearray()

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal initial_message, passthrough, streaming_gzip, compressor

            if passthrough:
                await send(message)
                return

            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status = int(message.get("status") or 200)
                raw_headers: list[tuple[bytes, bytes]] = list(message.get("headers") or [])
                content_type = ""
                has_encoding = False
                has_content_range = False
                declared_length: int | None = None
                for k, v in raw_headers:
                    kl = k.lower()
                    if kl == b"content-encoding":
                        has_encoding = True
                    elif kl == b"content-range":
                        has_content_range = True
                    elif kl == b"content-type":
                        content_type = v.decode("latin-1")
                    elif kl == b"content-length":
                        try:
                            declared_length = int(v.decode("ascii").strip())
                        except ValueError:
                            declared_length = None

                compressible = (
                    status >= 200
                    and status not in (204, 206, 304)
                    and not has_encoding
                    and not has_content_range
                    and _is_gzip_compressible_content_type(content_type)
                )
                if not compressible or (declared_length is not None and declared_length < self.minimum_size):
                    passthrough = True
                    if compressible:
                        message = {
                            "type": "http.response.start",
                            "status": status,
                            "headers": _with_vary_accept_encoding(raw_headers),
                        }
                    await send(message)
                    return

                initial_message = {"type": "http.response.start", "status": status, "headers": raw_headers}
                return

            if msg_type == "http.response.pathsend":
                passthrough = True
                if initial_message is not None:
                    start_msg = {
                        "type": "http.response.start",
                        "status": initial_message["status"],
                        "headers": _with_vary_accept_encoding(initial_message["headers"]),
                    }
                    initial_message = None
                    await send(start_msg)
                await send(message)
                return

            if msg_type != "http.response.body" or initial_message is None:
                await send(message)
                return

            chunk = bytes(message.get("body") or b"")
            more_body = bool(message.get("more_body", False))

            if streaming_gzip:
                out_bytes = compressor.compress(chunk) if chunk else b""
                if not more_body:
                    out_bytes += compressor.flush()
                elif chunk:
                    out_bytes += compressor.flush(zlib.Z_SYNC_FLUSH)
                await send({"type": "http.response.body", "body": out_bytes, "more_body": more_body})
                return

            buffered.extend(chunk)
            if not more_body:
                if len(buffered) < self.minimum_size:
                    passthrough = True
                    await send(
                        {
                            "type": "http.response.start",
                            "status": initial_message["status"],
                            "headers": _with_vary_accept_encoding(initial_message["headers"]),
                        }
                    )
                    await send({"type": "http.response.body", "body": bytes(buffered), "more_body": False})
                    return
                comp = zlib.compressobj(self.compresslevel, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
                compressed = comp.compress(bytes(buffered)) + comp.flush()
                headers = _with_gzip_headers(initial_message["headers"], content_length=len(compressed))
                await send({"type": "http.response.start", "status": initial_message["status"], "headers": headers})
                await send({"type": "http.response.body", "body": compressed, "more_body": False})
                return

            if len(buffered) >= self.minimum_size:
                streaming_gzip = True
                compressor = zlib.compressobj(self.compresslevel, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
                headers = _with_gzip_headers(initial_message["headers"], content_length=None)
                await send({"type": "http.response.start", "status": initial_message["status"], "headers": headers})
                first_compressed = compressor.compress(bytes(buffered)) + compressor.flush(zlib.Z_SYNC_FLUSH)
                buffered.clear()
                if first_compressed:
                    await send({"type": "http.response.body", "body": first_compressed, "more_body": True})

        await self.app(scope, receive, send_wrapper)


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


def _clear_workspace(store: HostStateStore, scope: str) -> int:
    if scope == "all":
        names: tuple[str, ...] = ("tmp", "artifacts", "workspace")
    elif scope == "both":
        names = ("tmp", "workspace")
    else:
        names = (scope,)
    roots = []
    for name in names:
        if name not in {"tmp", "artifacts", "workspace"}:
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


def create_workbench_app(data_dir: Path | None = None) -> FastAPI:
    validate_auth_runtime_config()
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
    rea_tools_provisioner = ReaToolsProvisioner(
        store.data_dir,
        docker_mgr=docker_mgr,
        enabled_getter=lambda: bool(store.get_settings().get("rea_extended_tools")),
    )
    camoucat_provisioner = CamoucatProvisioner(store.data_dir, docker_mgr=docker_mgr)
    chrome_provisioner = ChromeProvisioner(store.data_dir, docker_mgr=docker_mgr)
    app_updater = AppReleaseChecker(
        PROJECT_ROOT,
        data_dir=store.data_dir,
        docker_mgr=docker_mgr,
        orchestrator=orchestrator,
        source_runner=source_runner,
    )
    auth = AuthManager(store)
    novnc_http_client: httpx.AsyncClient | None = None

    def _build_zip_archive_bytes(
        root_dir: Path,
        entries: list[tuple[Path, str]],
        extra_json: dict[str, Any] | None = None,
        *,
        max_files: int = 1000,
        max_bytes: int = 50 * 1024 * 1024,
        extra_warnings: list[dict[str, Any]] | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        buf = io.BytesIO()
        total_files = 0
        total_bytes = 0
        skipped_count = 0
        skipped_preview: list[dict[str, Any]] = []
        root_resolved = root_dir.resolve()

        def _record_skip(arcname: str, reason: str, size: int) -> None:
            nonlocal skipped_count
            skipped_count += 1
            if len(skipped_preview) < 200:
                skipped_preview.append({"path": arcname, "reason": reason, "size": size})

        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for base_path, arc_prefix in entries:
                try:
                    rel_parts = list(base_path.relative_to(root_dir).parts)
                except ValueError:
                    try:
                        rel_parts = list(base_path.relative_to(root_resolved).parts)
                    except ValueError:
                        continue
                if not rel_parts or any(p in ("", ".", "..") for p in rel_parts):
                    continue
                for arcname, fd, sz in walk_zip_entries_nofollow(
                    root_dir, rel_parts, arc_prefix, on_error=_record_skip
                ):
                    if total_files + 1 > max_files:
                        os.close(fd)
                        _record_skip(arcname, "max_files", sz)
                        continue
                    if total_bytes + sz > max_bytes:
                        os.close(fd)
                        _record_skip(arcname, "max_bytes", sz)
                        continue
                    try:
                        with os.fdopen(fd, "rb") as fin, zf.open(arcname, "w") as zout:
                            shutil.copyfileobj(fin, zout, 65536)
                        total_files += 1
                        total_bytes += sz
                    except OSError:
                        _record_skip(arcname, "read_error", sz)
            for fname, payload_obj in (extra_json or {}).items():
                if fname in ("README.md", "report.md") and isinstance(payload_obj, str):
                    encoded = payload_obj.encode("utf-8")
                else:
                    encoded = json.dumps(payload_obj, ensure_ascii=False, indent=2).encode("utf-8")
                if total_bytes + len(encoded) <= max_bytes:
                    zf.writestr(fname, encoded)
                    total_bytes += len(encoded)
                else:
                    _record_skip(fname, "max_bytes", len(encoded))
            for warn in (extra_warnings or []):
                w_path = str(warn.get("path") or "metadata")
                w_reason = str(warn.get("reason") or "incomplete")
                w_size = int(warn.get("size") or 0)
                _record_skip(w_path, w_reason, w_size)
            if skipped_count > 0:
                max_mib = round(max_bytes / (1024 * 1024), 2)
                lines = [
                    "Jinghong Archive Warning — Some files or metadata records were omitted/incomplete.",
                    f"Limits: max_files={max_files}, max_bytes={max_bytes} ({max_mib} MiB)",
                    f"Included files: {total_files} ({total_bytes} bytes)",
                    f"Skipped/warning items: {skipped_count}",
                    "",
                    "Details:",
                ]
                for item in skipped_preview:
                    lines.append(f"- {item['path']} ({item['size']} bytes, reason={item['reason']})")
                if skipped_count > len(skipped_preview):
                    lines.append(f"... and {skipped_count - len(skipped_preview)} more omitted item(s).")
                zf.writestr("ARCHIVE_MANIFEST_WARNINGS.txt", ("\n".join(lines) + "\n").encode("utf-8"))
        meta = {
            "included_files": total_files,
            "included_bytes": total_bytes,
            "skipped_count": skipped_count,
            "skipped_files": skipped_preview,
            "truncated": skipped_count > 0,
            "max_files": max_files,
            "max_bytes": max_bytes,
        }
        return buf.getvalue(), meta

    def _safe_archive_filename(raw: str, fallback: str = "archive") -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")
        return (cleaned or fallback)[:64]

    orchestrator.diagnostics.set_on_change(
        lambda rid: hub.emit("diagnostics_updated", {"run_id": rid, "ts": time.time()})
    )

    source_batch = SourceBatchCoordinator(store, source_runner)

    resource_monitor = ResourceLeakMonitor(
        store=store,
        docker_mgr=docker_mgr,
        orchestrator=orchestrator,
        llm_gw=llm_gw,
        mail_gw=mail_gw,
        remote_approval=remote_approval,
        source_runner=source_runner,
        get_novnc_http_client=lambda: novnc_http_client,
        cleanup_lock=cleanup_lock,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal novnc_http_client
        novnc_http_client = httpx.AsyncClient(timeout=15.0, trust_env=False)
        hub.bind_loop(asyncio.get_running_loop())
        await asyncio.to_thread(store.scrub_vault_secrets_from_runs, if_changed_only=True)
        store.mark_stale_source_executions_stopped()
        orchestrator.recover_interrupted_runs()
        for cleanup in (orchestrator.diagnostics.recover_stale_running, orchestrator.evidence_center.purge_expired):
            try:
                await asyncio.to_thread(cleanup)
            except Exception as exc:
                log_exception("analysis startup maintenance", exc)
        try:
            await asyncio.to_thread(rea_tools_provisioner.cleanup_stale_dirs)
        except Exception as exc:
            log_exception("rea_tools startup cleanup", exc)
        source_runner.start_scheduler()
        await app_updater.reconcile_boot_health()
        await feishu_ws.reconcile()
        try:
            await docker_mgr.sync_gateway_traffic_policy()
        except Exception as exc:
            log_exception("startup sync_gateway_traffic_policy", exc)
        maintenance_stop = asyncio.Event()

        async def _maintenance_loop() -> None:
            # Perform an initial baseline patrol shortly after startup without blocking lifespan startup.
            try:
                await asyncio.wait_for(maintenance_stop.wait(), timeout=15.0)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await resource_monitor.inspect(trigger="startup", write_audit=True)
            except Exception as exc:
                log_exception("startup resource leak inspect", exc)
            try:
                await resource_monitor.cleanup_stale_sandbox_artifacts()
            except Exception as exc:
                log_exception("startup stale artifacts cleanup", exc)

            while not maintenance_stop.is_set():
                try:
                    await asyncio.wait_for(maintenance_stop.wait(), timeout=300.0)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    orchestrator.evict_idle_runs()
                except Exception as exc:
                    log_exception("evict idle runs", exc)
                try:
                    await asyncio.to_thread(check_due, store)
                except Exception as exc:
                    log_exception("scheduled regression checks", exc)
                try:
                    await resource_monitor.inspect(trigger="periodic", write_audit=True)
                except Exception as exc:
                    log_exception("periodic resource leak inspect", exc)
                try:
                    await resource_monitor.cleanup_stale_sandbox_artifacts()
                except Exception as exc:
                    log_exception("periodic stale artifacts cleanup", exc)
                try:
                    await asyncio.to_thread(orchestrator.evidence_center.purge_expired)
                    if hasattr(store, "run_maintenance"):
                        await asyncio.to_thread(store.run_maintenance)
                    if app_updater.has_pending_recovery():
                        await app_updater.reconcile_boot_health()
                except Exception as exc:
                    log_exception("periodic maintenance loop", exc)

        maintenance_task = asyncio.create_task(_maintenance_loop())
        try:
            yield
        finally:
            maintenance_stop.set()
            maintenance_task.cancel()
            try:
                await maintenance_task
            except (asyncio.CancelledError, Exception):
                pass
            await feishu_ws.stop()
            await source_batch.shutdown()
            await source_runner.shutdown()
            try:
                await rea_tools_provisioner.shutdown()
            except Exception as exc:
                log_exception("lifespan: rea_tools shutdown", exc)
            await orchestrator.notifier.aclose()
            if hasattr(llm_gw, "aclose"):
                await llm_gw.aclose()
            if hasattr(docker_mgr, "aclose"):
                await docker_mgr.aclose()
            if hasattr(mail_gw, "aclose"):
                await mail_gw.aclose()
            try:
                from .yescaptcha import aclose_pooled_clients as _aclose_yescaptcha

                await _aclose_yescaptcha()
            except Exception as exc:
                log_exception("lifespan: aclose_yescaptcha", exc)
            if novnc_http_client is not None:
                await novnc_http_client.aclose()
                novnc_http_client = None

    app = FastAPI(title="jinghong Web Console", lifespan=lifespan)

    @app.exception_handler(RedactionUnavailable)
    async def redaction_unavailable(request: Request, exc: RedactionUnavailable) -> JSONResponse:
        return JSONResponse({"detail": "暂时无法安全显示内容，请检查密钥存储后重试"}, status_code=503)

    app.include_router(analysis_router(orchestrator))
    app.state.store = store
    app.state.docker_mgr = docker_mgr
    app.state.mail_gw = mail_gw
    app.state.watchdog = watchdog
    app.state.llm_gw = llm_gw
    app.state.orchestrator = orchestrator
    app.state.source_runner = source_runner
    app.state.source_batch = source_batch
    app.state.rea_provisioner = rea_provisioner
    app.state.rea_tools_provisioner = rea_tools_provisioner
    app.state.camoucat_provisioner = camoucat_provisioner
    app.state.chrome_provisioner = chrome_provisioner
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
    app.state.resource_monitor = resource_monitor
    app.state.feishu_callback = feishu_callback
    app.state.feishu_ws = feishu_ws

    ctx = AppContext(
        store=store,
        cleanup_lock=cleanup_lock,
        hub=hub,
        docker_mgr=docker_mgr,
        mail_gw=mail_gw,
        watchdog=watchdog,
        llm_gw=llm_gw,
        remote_approval=remote_approval,
        orchestrator=orchestrator,
        feishu_callback=feishu_callback,
        feishu_ws=feishu_ws,
        source_runner=source_runner,
        rea_provisioner=rea_provisioner,
        rea_tools_provisioner=rea_tools_provisioner,
        camoucat_provisioner=camoucat_provisioner,
        chrome_provisioner=chrome_provisioner,
        app_updater=app_updater,
        auth=auth,
        web_dir=WEB_DIR,
        image_exts=_IMAGE_EXTS,
        spawn_bg_task=_spawn_bg_task,
        get_novnc_http_client=lambda: novnc_http_client,
        resolve_sandbox_host_path=_resolve_sandbox_host_path,
        format_hex_preview=_format_hex_preview,
        clear_workspace=_clear_workspace,
        build_zip_archive_bytes=_build_zip_archive_bytes,
        safe_archive_filename=_safe_archive_filename,
        resource_monitor=resource_monitor,
        source_batch=source_batch,
    )
    for builder in (
        build_auth_system_router,
        build_assets_router,
        build_asset_ledger_router,
        build_project_router,
        build_knowledge_router,
        build_execution_router,
        build_regression_router,
        build_providers_proxies_router,
        build_llm_analytics_router,
        build_mail_router,
        build_profiles_router,
        build_source_jobs_router,
        build_network_inspector_router,
        build_agent_sandbox_router,
        build_realtime_router,
    ):
        app.include_router(builder(ctx))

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

    # --- Static Web Console SPA (immutable cache for content-hashed assets, no-store for shell) ---
    @app.middleware("http")
    async def disable_spa_stale_cache(request: Request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p.startswith("/static/assets/"):
            if resp.status_code < 400:
                resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                if "pragma" in resp.headers:
                    del resp.headers["pragma"]
                if "expires" in resp.headers:
                    del resp.headers["expires"]
            else:
                resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        elif p == "/" or p == "/login" or p.startswith("/static/"):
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

    app.add_middleware(_SafeGZipMiddleware, minimum_size=1024)

    return app


app = create_workbench_app()

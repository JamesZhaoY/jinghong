"""Shared application service context passed to domain APIRouter builders."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass
class AppContext:
    store: Any
    cleanup_lock: asyncio.Lock
    hub: Any
    docker_mgr: Any
    mail_gw: Any
    watchdog: Any
    llm_gw: Any
    remote_approval: Any
    orchestrator: Any
    feishu_callback: Any
    feishu_ws: Any
    source_runner: Any
    rea_provisioner: Any
    rea_tools_provisioner: Any
    camoucat_provisioner: Any
    chrome_provisioner: Any
    app_updater: Any
    auth: Any
    web_dir: Path
    image_exts: set[str]
    spawn_bg_task: Callable[[Any], asyncio.Task[Any]]
    get_novnc_http_client: Callable[[], Any]
    resolve_sandbox_host_path: Callable[..., tuple[Path, str]]
    format_hex_preview: Callable[..., str]
    clear_workspace: Callable[..., int]
    build_zip_archive_bytes: Callable[..., tuple[bytes, dict[str, Any]]]
    safe_archive_filename: Callable[..., str]
    resource_monitor: Any = None
    source_batch: Any = None

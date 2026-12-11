"""Unprivileged Python & CLI script runner strictly confined to /sandbox/workspace."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from typing import Any

from .path_guard import SANDBOX_ROOT, resolve_sandbox_path

ACTIVE_PYTHON_PROCS: dict[asyncio.subprocess.Process, str] = {}


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


async def abort_active_python_procs(session_id: str = "") -> int:
    """Immediately kill active Python script subprocess groups (scoped by session_id or child prefix if given)."""
    target_sid = (session_id or "").strip()
    procs = [
        proc
        for proc, sid in list(ACTIVE_PYTHON_PROCS.items())
        if not target_sid or sid == target_sid or sid.startswith(f"{target_sid}__")
    ]
    killed = 0
    for proc in procs:
        if proc.returncode is None:
            _kill_process_group(proc)
            killed += 1
    for proc in procs:
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        ACTIVE_PYTHON_PROCS.pop(proc, None)
    return killed


async def run_python_script(
    *,
    code: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    proxy_url: str = "",
    timeout_sec: float = 60.0,
    session_id: str = "",
) -> dict[str, Any]:
    """Execute Python code inside `/sandbox/workspace` without access to host filesystem or secrets."""
    workspace_dir = resolve_sandbox_path(SANDBOX_ROOT / "workspace")
    workspace_dir.mkdir(parents=True, exist_ok=True)

    if script_path:
        target_file = resolve_sandbox_path(script_path, allow_root=False)
        if not target_file.is_file():
            raise FileNotFoundError(f"Script not found in sandbox: {target_file}")
    else:
        scripts_dir = workspace_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        target_file = scripts_dir / f"_adhoc_{int(time.time() * 1000)}.py"
        target_file.write_text(code, encoding="utf-8")

    # Scrub internal token from child process environment!
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/home/sandbox"),
        "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME", "/opt/camoufox-cache"),
        "DISPLAY": os.environ.get("DISPLAY", ":99"),
        "SANDBOX_ROOT": str(SANDBOX_ROOT),
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
    }
    if proxy_url:
        clean_env["HTTP_PROXY"] = proxy_url
        clean_env["HTTPS_PROXY"] = proxy_url
        clean_env["ALL_PROXY"] = proxy_url

    cmd = [sys.executable, str(target_file), *(args or [])]
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(workspace_dir),
        env=clean_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    ACTIVE_PYTHON_PROCS[proc] = (session_id or "").strip()
    timed_out = False
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=min(max(timeout_sec, 1.0), 300.0))
    except asyncio.TimeoutError:
        timed_out = True
        _kill_process_group(proc)
        stdout, stderr = await proc.communicate()
    except asyncio.CancelledError:
        _kill_process_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass
        raise
    finally:
        ACTIVE_PYTHON_PROCS.pop(proc, None)

    return {
        "script_path": str(target_file),
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stdout": stdout.decode("utf-8", errors="replace")[:32000],
        "stderr": stderr.decode("utf-8", errors="replace")[:16000],
    }

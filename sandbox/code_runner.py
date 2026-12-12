"""Run Python scripts with per-session scratch storage."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .log_utils import log_exception
from .path_guard import SANDBOX_ROOT, resolve_output_path, resolve_sandbox_path, session_tmp_dir

ACTIVE_PYTHON_PROCS: dict[asyncio.subprocess.Process, str] = {}


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception as exc:
        log_exception("_kill_process_group: killpg", exc)
        try:
            proc.kill()
        except Exception as exc2:
            log_exception("_kill_process_group: kill fallback", exc2)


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
        except Exception as exc:
            # Still dropped from ACTIVE_PYTHON_PROCS below: an unreapable child cannot
            # be tracked, but it can hold CPU.
            log_exception("abort_active_python_procs: reap", exc)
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
    work_dir = session_tmp_dir(session_id)

    if script_path:
        target_file = resolve_output_path(script_path, session_id)
        if not target_file.is_file():
            raise FileNotFoundError(f"Script not found in sandbox: {target_file}")
    else:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=work_dir, prefix="_adhoc_", suffix=".py", delete=False
        ) as script:
            script.write(code)
            target_file = resolve_sandbox_path(script.name, allow_root=False)

    # Scrub internal token from child process environment!
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(work_dir),
        "XDG_CACHE_HOME": str(work_dir / ".cache"),
        "TMPDIR": str(work_dir),
        "TMP": str(work_dir),
        "TEMP": str(work_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DISPLAY": os.environ.get("DISPLAY", ":99"),
        "SANDBOX_ROOT": str(SANDBOX_ROOT),
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
    }
    if proxy_url:
        clean_env["HTTP_PROXY"] = proxy_url
        clean_env["HTTPS_PROXY"] = proxy_url
        clean_env["ALL_PROXY"] = proxy_url

    launcher = Path(__file__).resolve().with_name("scratch_exec.py")
    cmd = [sys.executable, "-I", "-S", str(launcher), str(target_file), *(args or [])]
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(work_dir),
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
        except Exception as exc:
            log_exception("run_python_script: reap after cancel", exc)
        raise
    finally:
        ACTIVE_PYTHON_PROCS.pop(proc, None)

    return {
        "script_path": str(target_file),
        "work_dir": str(work_dir),
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stdout": stdout.decode("utf-8", errors="replace")[:32000],
        "stderr": stderr.decode("utf-8", errors="replace")[:16000],
    }

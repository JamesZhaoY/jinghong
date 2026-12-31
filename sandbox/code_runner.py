"""Run Python scripts with per-session scratch storage."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from .log_utils import log_exception
from .path_guard import (
    SANDBOX_ROOT,
    SESSION_KEY_SEP,
    SandboxBoundaryError,
    normalize_session_id,
    normalize_session_key,
    parse_session_key,
    python_exec_dir,
    resolve_output_path,
    resolve_sandbox_path,
    safe_open_sandbox_read,
    session_matches_scope,
    session_tmp_dir,
    source_exec_dir,
)

ACTIVE_PYTHON_PROCS: dict[asyncio.subprocess.Process, tuple[str, str]] = {}
ACTIVE_PYTHON_PROC_META: dict[asyncio.subprocess.Process, dict[str, Any]] = {}
_LANDLOCK_WRITE_CACHE: dict[int, bool] = {}
_STAGE_MAX_FILE_BYTES = 64 * 1024 * 1024
_STAGE_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_STAGE_MAX_FILES = 500
_STAGE_HASH_MAX_BYTES = 2 * 1024 * 1024
_SYNC_SKIP_MIN_BYTES = 65536
_SYNC_RACY_STAT_WINDOW_NS = 2_000_000_000
_STAGE_SKIP_DIRS = frozenset({".cache", "__pycache__"})


class _ExecManifest(dict):
    """Per-stage exec manifest carrying `(st_ctime_ns, st_ino)` metadata without global state."""

    def __init__(self, *args: Any, stat_meta: dict[str, tuple[int, int]] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stat_meta: dict[str, tuple[int, int]] = stat_meta if stat_meta is not None else {}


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


async def abort_active_python_procs(session_id: str = "", *, run_id: str = "") -> int:
    """Immediately kill active Python script subprocess groups scoped by exact `run_id` or `session_id`."""
    raw_run = (run_id or "").strip()
    raw_sid = (session_id or "").strip()
    sid_has_browser = SESSION_KEY_SEP in raw_sid
    target_run = normalize_session_id(raw_run) if raw_run else ""
    target_sid = normalize_session_key(raw_sid) if raw_sid else ""
    scope_run = normalize_session_id(raw_sid) if (raw_sid and not sid_has_browser) else ""
    procs: list[asyncio.subprocess.Process] = []
    for proc, (proc_sid, proc_run) in list(ACTIVE_PYTHON_PROCS.items()):
        if not target_run and not target_sid:
            procs.append(proc)
        elif target_run and (proc_run == target_run or session_matches_scope(proc_sid, target_run)):
            procs.append(proc)
        elif target_sid and (
            (proc_sid == target_sid)
            if sid_has_browser
            else (proc_run == scope_run or session_matches_scope(proc_sid, scope_run))
        ):
            procs.append(proc)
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
        ACTIVE_PYTHON_PROC_META.pop(proc, None)
    return killed


def list_active_python_subprocesses(now: float | None = None) -> list[dict[str, Any]]:
    """Return metadata snapshots for tracked Python script subprocesses."""
    ts = time.time() if now is None else float(now)
    items: list[dict[str, Any]] = []
    for proc, (proc_sid, proc_run) in list(ACTIVE_PYTHON_PROCS.items()):
        meta = ACTIVE_PYTHON_PROC_META.get(proc) or {}
        started_at = float(meta.get("started_at") or 0.0)
        timeout_sec = float(meta.get("timeout_sec") or 300.0)
        age_sec = round(max(0.0, ts - started_at), 1) if started_at > 0 else 0.0
        items.append(
            {
                "kind": "python",
                "pid": proc.pid,
                "session_id": proc_sid,
                "run_id": proc_run,
                "script_path": str(meta.get("script_path") or ""),
                "started_at": started_at,
                "age_sec": age_sec,
                "timeout_sec": timeout_sec,
                "alive": proc.returncode is None,
                "returncode": proc.returncode,
            }
        )
    return items


async def abort_overdue_python_procs(
    max_age_sec: float = 900.0,
    *,
    now: float | None = None,
    targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Terminate tracked Python subprocesses running past their timeout/max-age bound and prune dead entries.

    When ``targets`` is provided (exact preview snapshot mode), ONLY the specifically snapshotted
    ``(pid, started_at)`` subprocesses are eligible; newly spawned subprocesses are never touched.
    """
    ts = time.time() if now is None else float(now)
    floor_age = max(30.0, float(max_age_sec))
    selected_procs: list[tuple[asyncio.subprocess.Process, bool]] = []
    skipped_state_changed: list[str] = []

    if targets is not None:
        matched_procs: set[asyncio.subprocess.Process] = set()
        for spec in targets:
            if not isinstance(spec, dict):
                continue
            raw_pid = spec.get("pid")
            exp_pid = int(raw_pid) if raw_pid is not None else None
            exp_started = float(spec.get("started_at") or 0.0)
            found: asyncio.subprocess.Process | None = None
            for proc in list(ACTIVE_PYTHON_PROCS.keys()):
                if proc in matched_procs:
                    continue
                if exp_pid is not None and proc.pid != exp_pid:
                    continue
                meta = ACTIVE_PYTHON_PROC_META.get(proc) or {}
                cur_started = float(meta.get("started_at") or 0.0)
                if exp_started > 0.0 and cur_started > 0.0 and abs(cur_started - exp_started) > 0.1:
                    continue
                found = proc
                break
            if found is None:
                skipped_state_changed.append(f"python:{exp_pid}")
                continue
            matched_procs.add(found)
            if found.returncode is not None:
                selected_procs.append((found, False))
                continue
            meta = ACTIVE_PYTHON_PROC_META.get(found) or {}
            started_at = float(meta.get("started_at") or 0.0)
            timeout_sec = float(meta.get("timeout_sec") or 300.0)
            age_sec = (ts - started_at) if started_at > 0 else floor_age
            if age_sec >= max(timeout_sec + 60.0, floor_age):
                selected_procs.append((found, True))
            else:
                skipped_state_changed.append(f"python:{exp_pid}")
    else:
        for proc in list(ACTIVE_PYTHON_PROCS.keys()):
            meta = ACTIVE_PYTHON_PROC_META.get(proc) or {}
            if proc.returncode is not None:
                selected_procs.append((proc, False))
                continue
            started_at = float(meta.get("started_at") or 0.0)
            timeout_sec = float(meta.get("timeout_sec") or 300.0)
            age_sec = (ts - started_at) if started_at > 0 else floor_age
            if age_sec >= max(timeout_sec + 60.0, floor_age):
                selected_procs.append((proc, True))

    killed = 0
    pruned = 0
    pids: list[int] = []
    for proc, should_kill in selected_procs:
        if should_kill and proc.returncode is None:
            _kill_process_group(proc)
            killed += 1
            if proc.pid is not None:
                pids.append(int(proc.pid))
        else:
            pruned += 1
    for proc, should_kill in selected_procs:
        if should_kill:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as exc:
                log_exception("abort_overdue_python_procs: reap", exc)
        ACTIVE_PYTHON_PROCS.pop(proc, None)
        ACTIVE_PYTHON_PROC_META.pop(proc, None)
    return {
        "killed": killed,
        "pruned": pruned,
        "pids": pids,
        "skipped_state_changed": skipped_state_changed,
    }


def _file_signature(path: Path, st: os.stat_result) -> tuple[int, int, str]:
    digest = ""
    if st.st_size <= _STAGE_HASH_MAX_BYTES:
        h = hashlib.blake2b(digest_size=16)
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest()
    return (st.st_size, st.st_mtime_ns, digest)


def _has_symlink_component(root: Path, rel: Path) -> bool:
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _stage_in_workdir(
    work_dir: Path,
    exec_dir: Path,
    *,
    required_rel: Path | None = None,
    return_stat_meta: bool = False,
) -> Any:
    """Copy non-symlink regular files from `work_dir` into container-local `exec_dir`."""
    work_manifest: dict[str, tuple[int, int, str]] = {}
    exec_stat_meta: dict[str, tuple[int, int]] = {}
    exec_manifest = _ExecManifest(stat_meta=exec_stat_meta)
    total_bytes = 0
    file_count = 0

    for dirpath, dirnames, filenames in os.walk(work_dir, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(work_dir)
        kept_dirs: list[str] = []
        for dname in dirnames:
            if dname in _STAGE_SKIP_DIRS or dname.startswith("._ll_probe_"):
                continue
            cand = cur_dir / dname
            if cand.is_symlink():
                continue
            kept_dirs.append(dname)
            (exec_dir / rel_dir / dname).mkdir(parents=True, exist_ok=True)
        dirnames[:] = kept_dirs

        for fname in filenames:
            src = cur_dir / fname
            rel = rel_dir / fname
            rel_key = rel.as_posix()
            try:
                st = os.lstat(src)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            is_required = required_rel is not None and rel == required_rel
            if not is_required:
                if file_count >= _STAGE_MAX_FILES or st.st_size > _STAGE_MAX_FILE_BYTES:
                    continue
                if total_bytes + st.st_size > _STAGE_MAX_TOTAL_BYTES:
                    continue
            dst = exec_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            total_bytes += st.st_size
            file_count += 1
            # Hash src once and reuse the BLAKE2b digest for the exact dst copy.
            src_sig = _file_signature(src, st)
            work_manifest[rel_key] = src_sig
            try:
                est = os.lstat(dst)
                exec_manifest[rel_key] = (est.st_size, est.st_mtime_ns, src_sig[2])
                exec_stat_meta[rel_key] = (est.st_ctime_ns, est.st_ino)
            except OSError:
                pass

    if return_stat_meta:
        return work_manifest, exec_manifest, exec_stat_meta
    return work_manifest, exec_manifest


def _sync_back_workdir(
    exec_dir: Path,
    work_dir: Path,
    work_manifest: dict[str, tuple[int, int, str]],
    exec_manifest: dict[str, tuple[int, int, str]],
    *,
    exec_stat_meta: dict[str, tuple[int, int]] | None = None,
) -> dict[str, int]:
    """Sync files created/modified/deleted inside `exec_dir` safely back into `work_dir`."""
    written = 0
    deleted = 0
    total_bytes = 0
    seen_files: set[str] = set()
    stat_meta = exec_stat_meta if exec_stat_meta is not None else getattr(exec_manifest, "stat_meta", None)
    now_ns = time.time_ns()

    for dirpath, dirnames, filenames in os.walk(exec_dir, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(exec_dir)
        kept_dirs: list[str] = []
        for dname in dirnames:
            if dname in _STAGE_SKIP_DIRS or dname.startswith("._ll_probe_"):
                continue
            cand = cur_dir / dname
            if cand.is_symlink():
                continue
            kept_dirs.append(dname)
            rel_sub = rel_dir / dname
            dest_dir = work_dir / rel_sub
            if not _has_symlink_component(work_dir, rel_sub):
                try:
                    if resolve_sandbox_path(dest_dir, allow_root=False) == dest_dir:
                        dest_dir.mkdir(parents=True, exist_ok=True)
                except SandboxBoundaryError:
                    pass
        dirnames[:] = kept_dirs

        for fname in filenames:
            src = cur_dir / fname
            rel = rel_dir / fname
            rel_key = rel.as_posix()
            try:
                st = os.lstat(src)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen_files.add(rel_key)
            prev_sig = exec_manifest.get(rel_key)
            if prev_sig is not None:
                # Fail closed: always re-hash small files (<= 64 KiB), files within the 2s
                # racy-stat window, or files lacking per-stage `(ctime_ns, ino)` metadata.
                orig_meta = stat_meta.get(rel_key) if isinstance(stat_meta, dict) else None
                if (
                    orig_meta is not None
                    and st.st_size > _SYNC_SKIP_MIN_BYTES
                    and abs(now_ns - st.st_mtime_ns) >= _SYNC_RACY_STAT_WINDOW_NS
                    and st.st_size == prev_sig[0]
                    and st.st_mtime_ns == prev_sig[1]
                    and st.st_ctime_ns == orig_meta[0]
                    and st.st_ino == orig_meta[1]
                ):
                    continue
                if _file_signature(src, st) == prev_sig:
                    continue
            if written >= _STAGE_MAX_FILES or st.st_size > _STAGE_MAX_FILE_BYTES:
                continue
            if total_bytes + st.st_size > _STAGE_MAX_TOTAL_BYTES:
                continue
            if _has_symlink_component(work_dir, rel):
                continue
            dest = work_dir / rel
            try:
                if resolve_sandbox_path(dest, allow_root=False) != dest:
                    continue
            except SandboxBoundaryError:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink() or dest.is_dir():
                continue
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".jh_sync_", dir=str(dest.parent))
            os.close(tmp_fd)
            try:
                shutil.copy2(src, tmp_name)
                os.replace(tmp_name, dest)
                written += 1
                total_bytes += st.st_size
            except Exception as exc:
                log_exception("_sync_back_workdir: copy", exc)
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    for rel_key, orig_sig in work_manifest.items():
        if rel_key in seen_files:
            continue
        rel = Path(rel_key)
        if _has_symlink_component(work_dir, rel):
            continue
        dest = work_dir / rel
        try:
            if resolve_sandbox_path(dest, allow_root=False) != dest:
                continue
            st = os.lstat(dest)
            if stat.S_ISREG(st.st_mode) and _file_signature(dest, st) == orig_sig:
                dest.unlink(missing_ok=True)
                deleted += 1
        except (OSError, SandboxBoundaryError):
            pass

    return {"written": written, "deleted": deleted}


async def _supports_landlock_write_in_dir(work_dir: Path, launcher: Path) -> bool:
    """Detect whether `work_dir`'s filesystem allows `open(..., 'w')` under Landlock.

    On macOS Docker Desktop bind mounts (`fakeowner` stacked over VirtioFS), Landlock
    `LANDLOCK_RULE_PATH_BENEATH` on `/sandbox/tmp/...` rejects `O_WRONLY` file opens
    with `EACCES`. Detecting this once per mount device lets `run_python_script` stage
    execution into a container-local overlayfs directory while keeping full Landlock
    isolation intact.
    """
    try:
        dev_id = os.stat(work_dir).st_dev
    except OSError:
        return True
    cached = _LANDLOCK_WRITE_CACHE.get(dev_id)
    if cached is not None:
        return cached

    probe_dir = Path(tempfile.mkdtemp(prefix="._ll_probe_", dir=work_dir))
    try:
        probe_script = probe_dir / "_probe.py"
        probe_script.write_text('with open("_ok.tmp", "w", encoding="utf-8") as fh:\n    fh.write("ok")\n', encoding="utf-8")
        probe_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(probe_dir),
            "TMPDIR": str(probe_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            str(launcher),
            str(probe_script),
            cwd=str(probe_dir),
            env=probe_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except asyncio.TimeoutError:
            _kill_process_group(proc)
            await proc.communicate()
            return True
        if proc.returncode == 0 and (probe_dir / "_ok.tmp").is_file():
            _LANDLOCK_WRITE_CACHE[dev_id] = True
            return True
        err_text = stderr.decode("utf-8", errors="replace")
        # If Landlock itself is unavailable (e.g. non-Linux host), do not mask that error.
        if "无法启用沙箱临时目录写入限制" in err_text or "无法禁用沙盒进程内存转储保护" in err_text:
            return True
        _LANDLOCK_WRITE_CACHE[dev_id] = False
        return False
    except Exception as exc:
        log_exception("_supports_landlock_write_in_dir", exc)
        return True
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


async def run_python_script(
    *,
    code: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    proxy_url: str = "",
    direct_proxy_url: str = "",
    timeout_sec: float = 60.0,
    session_id: str = "",
    task_id: str = "",
    browser_id: str = "",
) -> dict[str, Any]:
    norm_sid = normalize_session_key(session_id) if session_id else ""
    parsed_run, parsed_bid = parse_session_key(norm_sid) if norm_sid else ("", "")
    fs_task = normalize_session_id(task_id) if (task_id or "").strip() else parsed_run
    eff_browser = (browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
    work_dir = session_tmp_dir(fs_task, browser_id=eff_browser)

    if script_path:
        target_file = resolve_output_path(script_path, fs_task, browser_id=eff_browser)
        try:
            fd, _ = safe_open_sandbox_read(target_file)
            os.close(fd)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            raise FileNotFoundError(f"Script not found in sandbox: {target_file}") from exc
    else:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=work_dir, prefix="_adhoc_", suffix=".py", delete=False
        ) as script:
            script.write(code)
            target_file = resolve_sandbox_path(script.name, allow_root=False)

    launcher = Path(__file__).resolve().with_name("scratch_exec.py")
    use_staging = not await _supports_landlock_write_in_dir(work_dir, launcher)
    exec_dir: Path | None = None
    work_manifest: dict[str, tuple[int, int, str]] = {}
    exec_manifest: dict[str, tuple[int, int, str]] = {}
    exec_stat_meta: dict[str, tuple[int, int]] = {}
    run_cwd = work_dir
    exec_script = target_file
    if use_staging:
        exec_dir = python_exec_dir(f"{fs_task or 'run'}_{uuid.uuid4().hex[:8]}")
        try:
            try:
                rel_target = target_file.relative_to(work_dir)
            except ValueError:
                rel_target = None
            work_manifest, exec_manifest, exec_stat_meta = await asyncio.to_thread(
                _stage_in_workdir, work_dir, exec_dir, required_rel=rel_target, return_stat_meta=True
            )
            run_cwd = exec_dir
            if rel_target is not None:
                exec_script = exec_dir / rel_target
            else:
                staged_copy = exec_dir / target_file.name
                shutil.copy2(target_file, staged_copy)
                exec_script = staged_copy
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, exec_dir, True)
            raise

    # Scrub internal token from child process environment!
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(run_cwd),
        "XDG_CACHE_HOME": str(run_cwd / ".cache"),
        "TMPDIR": str(run_cwd),
        "TMP": str(run_cwd),
        "TEMP": str(run_cwd),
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
    clean_direct_proxy = str(direct_proxy_url or "").strip()
    if clean_direct_proxy:
        clean_env["JINGHONG_DIRECT_PROXY"] = clean_direct_proxy

    cmd = [sys.executable, "-I", "-S", str(launcher), str(exec_script), *(args or [])]
    t0 = time.perf_counter()
    proc: asyncio.subprocess.Process | None = None
    timed_out = False
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(run_cwd),
            env=clean_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        effective_timeout = min(max(timeout_sec, 1.0), 300.0)
        ACTIVE_PYTHON_PROCS[proc] = (norm_sid, fs_task)
        ACTIVE_PYTHON_PROC_META[proc] = {
            "pid": proc.pid,
            "session_id": norm_sid,
            "run_id": fs_task,
            "script_path": str(target_file),
            "started_at": time.time(),
            "timeout_sec": effective_timeout,
        }
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=effective_timeout)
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
        if proc is not None:
            ACTIVE_PYTHON_PROCS.pop(proc, None)
            ACTIVE_PYTHON_PROC_META.pop(proc, None)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                pass
        if exec_dir is not None:
            try:
                await asyncio.to_thread(
                    _sync_back_workdir,
                    exec_dir,
                    work_dir,
                    work_manifest,
                    exec_manifest,
                    exec_stat_meta=exec_stat_meta,
                )
            except Exception as exc:
                log_exception("run_python_script: sync_back", exc)
            finally:
                await asyncio.to_thread(shutil.rmtree, exec_dir, True)

    return {
        "script_path": str(target_file),
        "work_dir": str(work_dir),
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        "stdout": stdout.decode("utf-8", errors="replace")[:32000],
        "stderr": stderr.decode("utf-8", errors="replace")[:16000],
    }


# --- Streaming Source Code Execution Manager (used by Source Code Management) ---
_SOURCE_MAX_OUTPUT_BYTES = 512 * 1024
_SOURCE_MAX_CONCURRENT = 8
_SAFE_EXEC_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")
_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SCRUBBED_ENV_EXACT = frozenset(
    {
        "WORKBENCH_INTERNAL_TOKEN",
        "SANDBOX_RPC_TOKEN",
        "SANDBOX_RPC_TOKEN_FD",
        "SANDBOX_IN_DOCKER",
        "JINGHONG_EXEC_TOKEN",
        "JINGHONG_EXEC_TOKEN_FD",
        "JINGHONG_BRIDGE_URL",
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "XDG_CACHE_HOME",
        "DISPLAY",
        "SANDBOX_ROOT",
        "BASH_ENV",
        "ENV",
        "SHELL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
_SCRUBBED_ENV_PREFIXES = ("WORKBENCH_", "LD_", "DYLD_", "PYTHON")


def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


@dataclass
class SourceExecSession:
    exec_id: str
    work_dir: Path
    script_path: Path
    language: str
    proc: asyncio.subprocess.Process
    timeout_sec: float
    started_at: float = field(default_factory=time.time)
    t0: float = field(default_factory=time.perf_counter)
    ended_at: float = 0.0
    status: str = "running"  # running | succeeded | failed | stopped | timeout
    exit_code: int | None = None
    output_bytes: int = 0
    truncated: bool = False
    stop_requested: bool = False
    queue: asyncio.Queue[dict[str, Any] | None] = field(default_factory=lambda: asyncio.Queue(maxsize=2048))
    driver_task: asyncio.Task[Any] | None = None
    stream_active: bool = False
    stream_owner_id: int = 0
    stream_drained: bool = False
    terminal_event: dict[str, Any] | None = None
    cleaned: bool = False


class SourceExecManager:
    """Manage live streaming script executions inside Landlock-confined sandbox temp dirs."""

    def __init__(self) -> None:
        self._sessions: dict[str, SourceExecSession] = {}

    def _cleanup_workdir(self, sess: SourceExecSession) -> None:
        if sess.cleaned:
            return
        sess.cleaned = True
        try:
            shutil.rmtree(sess.work_dir, ignore_errors=True)
        except Exception as exc:
            log_exception("SourceExecManager._cleanup_workdir", exc)

    def _prune_finished(self) -> None:
        now = time.time()
        for eid, sess in list(self._sessions.items()):
            if sess.status != "running" and sess.ended_at > 0 and (now - sess.ended_at) > 300.0:
                self._cleanup_workdir(sess)
                self._sessions.pop(eid, None)

    async def start(
        self,
        *,
        exec_id: str,
        filename: str,
        code: str,
        language: str = "python",
        args: list[str] | None = None,
        env_vars: dict[str, str] | None = None,
        proxy_url: str = "",
        direct_proxy_url: str = "",
        proxy_geo_json: str = "",
        bridge_url: str = "",
        exec_token: str = "",
        runtime_helper_source: str = "",
        timeout_sec: float = 300.0,
    ) -> dict[str, Any]:
        self._prune_finished()
        active_count = sum(1 for s in self._sessions.values() if s.status == "running")
        if active_count >= _SOURCE_MAX_CONCURRENT:
            raise RuntimeError(f"并发执行数量已达上限（{_SOURCE_MAX_CONCURRENT}），请等待已有任务完成或手动停止")

        eid = normalize_session_id(exec_id)
        if eid in self._sessions:
            raise ValueError(f"执行 ID 冲突：{eid}")
        lang = (language or "python").strip().lower()
        if lang not in ("python", "bash"):
            raise ValueError(f"当前沙盒仅支持直接执行 python 或 bash 脚本（收到：{lang}）")

        clean_name = Path((filename or "script.py").strip()).name
        if not clean_name or ".." in clean_name or not _SAFE_EXEC_FILENAME_RE.match(clean_name):
            clean_name = "script.sh" if lang == "bash" else "script.py"

        raw_timeout = float(timeout_sec) if timeout_sec is not None else 300.0
        if not math.isfinite(raw_timeout):
            raw_timeout = 300.0
        capped_timeout = min(max(raw_timeout, 5.0), 600.0)

        work_dir = source_exec_dir(eid)
        try:
            script_path = work_dir / clean_name
            if Path(os.path.realpath(script_path)).parent != Path(os.path.realpath(work_dir)):
                raise SandboxBoundaryError("非法脚本目标路径")
            script_path.write_text(code or "", encoding="utf-8")

            # Place jinghong_runtime.py in an isolated helper subdir on PYTHONPATH.
            # NEVER put work_dir on PYTHONPATH so a user script named ctypes.py / platform.py /
            # struct.py / runpy.py / site.py cannot shadow stdlib before PR_SET_DUMPABLE=0;
            # scratch_exec.py inserts script_dir onto sys.path safely AFTER stdlib & prctl.
            helper_dir = work_dir / "_jh_runtime"
            pythonpath_entries: list[str] = []
            if runtime_helper_source and lang == "python":
                helper_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                (helper_dir / "jinghong_runtime.py").write_text(runtime_helper_source, encoding="utf-8")
                pythonpath_entries.append(str(helper_dir))

            clean_env: dict[str, str] = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": str(work_dir),
                "XDG_CACHE_HOME": str(work_dir / ".cache"),
                "TMPDIR": str(work_dir),
                "TMP": str(work_dir),
                "TEMP": str(work_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1",
                "DISPLAY": os.environ.get("DISPLAY", ":99"),
                "SANDBOX_ROOT": str(SANDBOX_ROOT),
                "LANG": "C.UTF-8",
                "NO_PROXY": "proxy-gateway,localhost,127.0.0.1",
                "no_proxy": "proxy-gateway,localhost,127.0.0.1",
            }
            if pythonpath_entries:
                clean_env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)

            # Apply user/runtime env vars with strict defense-in-depth scrubbing at the sandbox boundary.
            for k, v in (env_vars or {}).items():
                key = str(k).strip()
                if (
                    not key
                    or not _SAFE_ENV_KEY_RE.match(key)
                    or key in _SCRUBBED_ENV_EXACT
                    or key.startswith(_SCRUBBED_ENV_PREFIXES)
                ):
                    continue
                clean_env[key] = str(v)

            if proxy_url:
                clean_env["HTTP_PROXY"] = proxy_url
                clean_env["HTTPS_PROXY"] = proxy_url
                clean_env["ALL_PROXY"] = proxy_url
                clean_env["http_proxy"] = proxy_url
                clean_env["https_proxy"] = proxy_url
                clean_env["all_proxy"] = proxy_url
                clean_env["JINGHONG_PROXY_URL"] = proxy_url
            clean_direct_proxy = str(direct_proxy_url or "").strip()
            if clean_direct_proxy:
                clean_env["JINGHONG_DIRECT_PROXY"] = clean_direct_proxy
            if proxy_geo_json:
                clean_env["JINGHONG_PROXY_GEO_JSON"] = proxy_geo_json
            if bridge_url:
                clean_env["JINGHONG_BRIDGE_URL"] = bridge_url

            # Deliver exec_token strictly through a one-shot anonymous pipe FD (never via env)
            # so /proc/<pid>/environ never contains JINGHONG_EXEC_TOKEN and child processes
            # spawned by user code never inherit it.
            pass_fds: tuple[int, ...] = ()
            token_r_fd = -1
            try:
                if exec_token and lang == "python":
                    r_fd, w_fd = os.pipe()
                    token_r_fd = r_fd
                    try:
                        os.write(w_fd, exec_token.encode("utf-8"))
                    finally:
                        os.close(w_fd)
                    os.set_inheritable(r_fd, True)
                    pass_fds = (r_fd,)
                    clean_env["JINGHONG_EXEC_TOKEN_FD"] = str(r_fd)

                launcher = Path(__file__).resolve().with_name("scratch_exec.py")
                if lang == "bash":
                    cmd = [sys.executable, "-I", "-S", str(launcher), "--exec-bash", str(script_path), *(args or [])]
                else:
                    cmd = [sys.executable, "-I", "-S", str(launcher), str(script_path), *(args or [])]

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(work_dir),
                    env=clean_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    pass_fds=pass_fds,
                )
            finally:
                if token_r_fd >= 0:
                    try:
                        os.close(token_r_fd)
                    except OSError:
                        pass
        except BaseException:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise

        sess = SourceExecSession(
            exec_id=eid,
            work_dir=work_dir,
            script_path=script_path,
            language=lang,
            proc=proc,
            timeout_sec=capped_timeout,
        )
        self._sessions[eid] = sess
        sess.driver_task = asyncio.create_task(self._drive_session(sess))
        return {
            "exec_id": eid,
            "pid": proc.pid,
            "work_dir": str(work_dir),
            "script_path": str(script_path),
            "status": sess.status,
            "started_at": sess.started_at,
        }

    async def _push_event(self, sess: SourceExecSession, item: dict[str, Any] | None) -> None:
        is_terminal = item is None or item.get("type") == "exit"
        try:
            sess.queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        if is_terminal:
            # Make room for terminal events by evicting oldest non-terminal log entries.
            for _ in range(4):
                try:
                    old = sess.queue.get_nowait()
                    if old is None or old.get("type") == "exit":
                        sess.queue.put_nowait(old)
                        return
                except asyncio.QueueEmpty:
                    break
                try:
                    sess.queue.put_nowait(item)
                    return
                except asyncio.QueueFull:
                    continue

    async def _drive_session(self, sess: SourceExecSession) -> None:
        async def _pump(reader: asyncio.StreamReader | None, stream_name: str) -> None:
            if reader is None:
                return
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    tail = decoder.decode(b"", final=True)
                    if tail and not sess.truncated:
                        await self._push_event(
                            sess,
                            {"type": "log", "stream": stream_name, "text": tail, "ts": time.time()},
                        )
                    break
                remaining = _SOURCE_MAX_OUTPUT_BYTES - sess.output_bytes
                if remaining <= 0:
                    if not sess.truncated:
                        sess.truncated = True
                        await self._push_event(
                            sess,
                            {
                                "type": "log",
                                "stream": "system",
                                "text": "\n[jinghong] 日志输出已达单次 512 KB 上限，后续输出已截断。\n",
                                "ts": time.time(),
                            },
                        )
                    continue
                hit_limit = False
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                    hit_limit = True
                sess.output_bytes += len(chunk)
                text = decoder.decode(chunk, final=hit_limit)
                if text:
                    await self._push_event(
                        sess,
                        {"type": "log", "stream": stream_name, "text": text, "ts": time.time()},
                    )
                if hit_limit and not sess.truncated:
                    sess.truncated = True
                    await self._push_event(
                        sess,
                        {
                            "type": "log",
                            "stream": "system",
                            "text": "\n[jinghong] 日志输出已达单次 512 KB 上限，后续输出已截断。\n",
                            "ts": time.time(),
                        },
                    )

        stdout_task = asyncio.create_task(_pump(sess.proc.stdout, "stdout"))
        stderr_task = asyncio.create_task(_pump(sess.proc.stderr, "stderr"))
        timed_out = False
        cancelled = False
        try:
            try:
                await asyncio.wait_for(sess.proc.wait(), timeout=sess.timeout_sec)
            except asyncio.TimeoutError:
                timed_out = True
                _terminate_process_group(sess.proc)
                try:
                    await asyncio.wait_for(sess.proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    _kill_process_group(sess.proc)
                    await sess.proc.wait()
            except asyncio.CancelledError:
                cancelled = True
                sess.stop_requested = True
                _kill_process_group(sess.proc)
                try:
                    await asyncio.wait_for(sess.proc.wait(), timeout=2.0)
                except Exception:
                    pass
                raise
            finally:
                # Reap any lingering background grandchildren in the process group before cleanup.
                try:
                    os.killpg(sess.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(asyncio.gather(stdout_task, stderr_task, return_exceptions=True), timeout=3.0)
                except asyncio.TimeoutError:
                    stdout_task.cancel()
                    stderr_task.cancel()
                    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        finally:
            sess.exit_code = sess.proc.returncode
            sess.ended_at = time.time()
            duration_ms = round((time.perf_counter() - sess.t0) * 1000, 1)
            if sess.stop_requested or cancelled:
                sess.status = "stopped"
            elif timed_out:
                sess.status = "timeout"
            elif sess.exit_code == 0:
                sess.status = "succeeded"
            else:
                sess.status = "failed"

            exit_ev = {
                "type": "exit",
                "status": sess.status,
                "exit_code": sess.exit_code,
                "duration_ms": duration_ms,
                "truncated": sess.truncated,
                "ts": sess.ended_at,
            }
            sess.terminal_event = exit_ev
            await self._push_event(sess, exit_ev)
            await self._push_event(sess, None)
            self._cleanup_workdir(sess)

    def acquire_stream(self, exec_id: str) -> tuple[SourceExecSession, int]:
        eid = normalize_session_id(exec_id)
        sess = self._sessions.get(eid)
        if not sess:
            raise KeyError(f"执行记录不存在：{eid}")
        if sess.stream_active:
            raise RuntimeError(f"执行流已被占用：{eid}")
        sess.stream_owner_id += 1
        sess.stream_active = True
        return sess, sess.stream_owner_id

    def release_stream(self, sess: SourceExecSession, owner_id: int) -> None:
        if sess.stream_owner_id == owner_id:
            sess.stream_active = False

    async def stream_ndjson(
        self,
        exec_id: str,
        *,
        _acquired: tuple[SourceExecSession, int] | None = None,
    ) -> AsyncIterator[bytes]:
        sess, owner_id = _acquired if _acquired is not None else self.acquire_stream(exec_id)
        try:
            if sess.stream_drained and sess.terminal_event is not None:
                yield (json.dumps(sess.terminal_event, ensure_ascii=False) + "\n").encode("utf-8")
                return
            while True:
                item = await sess.queue.get()
                if item is None:
                    sess.stream_drained = True
                    break
                yield (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        finally:
            self.release_stream(sess, owner_id)
            if sess.status != "running":
                self._cleanup_workdir(sess)

    async def stop(self, exec_id: str) -> dict[str, Any]:
        eid = normalize_session_id(exec_id)
        sess = self._sessions.get(eid)
        if not sess:
            raise KeyError(f"执行记录不存在：{eid}")
        sess.stop_requested = True
        if sess.proc.returncode is None:
            _terminate_process_group(sess.proc)
            try:
                await asyncio.wait_for(sess.proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                _kill_process_group(sess.proc)
                try:
                    await asyncio.wait_for(sess.proc.wait(), timeout=2.0)
                except Exception:
                    pass
        return self.get_status(eid)

    def get_status(self, exec_id: str) -> dict[str, Any]:
        eid = normalize_session_id(exec_id)
        sess = self._sessions.get(eid)
        if not sess:
            raise KeyError(f"执行记录不存在：{eid}")
        return {
            "exec_id": sess.exec_id,
            "status": sess.status,
            "exit_code": sess.exit_code,
            "started_at": sess.started_at,
            "ended_at": sess.ended_at,
            "truncated": sess.truncated,
        }

    def list_running_subprocesses(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return metadata snapshots for active or lingering source-exec subprocesses."""
        ts = time.time() if now is None else float(now)
        items: list[dict[str, Any]] = []
        for sess in list(self._sessions.values()):
            alive = sess.proc.returncode is None
            if sess.status != "running" and not alive:
                continue
            age_sec = round(max(0.0, ts - sess.started_at), 1) if sess.started_at > 0 else 0.0
            items.append(
                {
                    "kind": "source_exec",
                    "exec_id": sess.exec_id,
                    "pid": sess.proc.pid,
                    "language": sess.language,
                    "script_path": str(sess.script_path),
                    "status": sess.status,
                    "started_at": sess.started_at,
                    "age_sec": age_sec,
                    "timeout_sec": sess.timeout_sec,
                    "alive": alive,
                    "returncode": sess.proc.returncode,
                }
            )
        return items

    async def stop_overdue(
        self,
        max_age_sec: float = 900.0,
        *,
        now: float | None = None,
        targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Stop source-exec sessions that outlived their timeout/max-age bound and prune finished workdirs.

        When ``targets`` is provided (exact preview snapshot mode), ONLY the snapshotted
        ``exec_id`` / ``(pid, started_at)`` sessions are eligible.
        """
        if targets is None:
            self._prune_finished()
        ts = time.time() if now is None else float(now)
        floor_age = max(30.0, float(max_age_sec))
        stopped_ids: list[str] = []
        skipped_state_changed: list[str] = []

        if targets is not None:
            for spec in targets:
                if not isinstance(spec, dict):
                    continue
                raw_eid = str(spec.get("exec_id") or "").strip()
                eid = normalize_session_id(raw_eid) if raw_eid else ""
                sess = self._sessions.get(eid) if eid else None
                if sess is None:
                    skipped_state_changed.append(f"source_exec:{raw_eid or spec.get('pid')}")
                    continue
                raw_pid = spec.get("pid")
                if raw_pid is not None and sess.proc.pid is not None and int(sess.proc.pid) != int(raw_pid):
                    skipped_state_changed.append(f"source_exec:{eid}")
                    continue
                exp_started = float(spec.get("started_at") or 0.0)
                if exp_started > 0.0 and sess.started_at > 0.0 and abs(sess.started_at - exp_started) > 0.1:
                    skipped_state_changed.append(f"source_exec:{eid}")
                    continue
                alive = sess.proc.returncode is None
                age_sec = max(0.0, ts - sess.started_at) if sess.started_at > 0 else floor_age
                overdue = age_sec >= max(sess.timeout_sec + 60.0, floor_age)
                if (sess.status == "running" and (overdue or not alive)) or (alive and overdue):
                    try:
                        await self.stop(eid)
                        stopped_ids.append(eid)
                    except Exception as exc:
                        log_exception(f"SourceExecManager.stop_overdue({eid})", exc)
                else:
                    skipped_state_changed.append(f"source_exec:{eid}")
            return {
                "stopped": len(stopped_ids),
                "exec_ids": stopped_ids,
                "skipped_state_changed": skipped_state_changed,
            }

        for eid, sess in list(self._sessions.items()):
            alive = sess.proc.returncode is None
            age_sec = max(0.0, ts - sess.started_at) if sess.started_at > 0 else floor_age
            overdue = age_sec >= max(sess.timeout_sec + 60.0, floor_age)
            if (sess.status == "running" and (overdue or not alive)) or (alive and overdue):
                try:
                    await self.stop(eid)
                    stopped_ids.append(eid)
                except Exception as exc:
                    log_exception(f"SourceExecManager.stop_overdue({eid})", exc)
        return {
            "stopped": len(stopped_ids),
            "exec_ids": stopped_ids,
            "skipped_state_changed": skipped_state_changed,
        }

    async def stop_all(self) -> None:
        for eid, sess in list(self._sessions.items()):
            if sess.proc.returncode is None:
                sess.stop_requested = True
                _kill_process_group(sess.proc)
            if sess.driver_task and not sess.driver_task.done():
                sess.driver_task.cancel()
            self._cleanup_workdir(sess)
        self._sessions.clear()


source_exec_manager = SourceExecManager()

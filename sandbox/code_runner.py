"""Run Python scripts with per-session scratch storage."""

from __future__ import annotations

import asyncio
import codecs
import json
import math
import os
import re
import shutil
import signal
import sys
import tempfile
import time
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
    resolve_output_path,
    resolve_sandbox_path,
    session_matches_scope,
    session_tmp_dir,
    source_exec_dir,
)

ACTIVE_PYTHON_PROCS: dict[asyncio.subprocess.Process, tuple[str, str]] = {}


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
    return killed


async def run_python_script(
    *,
    code: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    proxy_url: str = "",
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
    ACTIVE_PYTHON_PROCS[proc] = (norm_sid, fs_task)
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

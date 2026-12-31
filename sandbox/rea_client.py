"""Persistent REA (Reverse Engineer Anything) MCP stdio client & Evidence Ledger."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import os
import platform
import shutil
import signal
import time
from pathlib import Path
from typing import Any

from .log_utils import log_exception
from .path_guard import SANDBOX_ROOT, resolve_sandbox_path

_PATH_FIELDS_SINGLE = (
    "input_path",
    "capture_path",
    "path",
    "output_directory",
    "save_path",
    "binary_path",
    "mapping_path",
    "snapshot_path",
    "symbol_path",
    "pdb_path",
    "script_path",
    "project_path",
    "project_directory",
    "output_path",
    "target_path",
    "source_path",
    "working_directory",
)
_PATH_FIELDS_LIST = ("glue_paths", "candidate_paths", "rule_paths", "additional_paths")
_ALL_PATH_FIELDS = frozenset(_PATH_FIELDS_SINGLE) | frozenset(_PATH_FIELDS_LIST)
_PATH_KEY_SUFFIXES = ("_path", "_paths", "_dir", "_directory")
REA_HOME = os.environ.get("REA_HOME", "/opt/rea")
REA_TOOLS_HOME = os.path.join(REA_HOME, "tools")


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _ghidra_native_decompiler_rel() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "Ghidra/Features/Decompiler/os/linux_x86_64/decompile"
    if machine in ("aarch64", "arm64"):
        return "Ghidra/Features/Decompiler/os/linux_arm_64/decompile"
    return ""


def rea_tool_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Expose the host-provisioned, opt-in extended analyzer toolchain to REA.

    The host materialises `/opt/rea/tools` (read-only bind mount) only after the
    operator enables 「REA 扩展分析工具」; `manifest.json` is written atomically on
    install and the whole directory is removed on disable, so its presence is the
    single source of truth. Without it REA sees exactly the base image toolset
    (wabt + sqlite3).

    Java-dependent tools (`GHIDRA_INSTALL_DIR`, `REA_JADX_MCP_JAR`,
    `REA_APKTOOL_COMMAND`) are only injected when the bundled JDK's `java`
    binary is executable, and Ghidra additionally requires both `analyzeHeadless`
    and the native architecture `decompile` binary to be executable.
    """
    env = dict(base_env if base_env is not None else os.environ)
    tools = Path(REA_TOOLS_HOME)
    if not (tools / "manifest.json").is_file():
        return env

    path_parts: list[str] = []
    jdk_home = tools / "jdk"
    jdk_ok = _is_executable_file(jdk_home / "bin" / "java")
    if jdk_ok:
        env["JAVA_HOME"] = str(jdk_home)
        path_parts.append(str(jdk_home / "bin"))

    bin_dir = tools / "bin"
    if jdk_ok:
        ghidra = tools / "ghidra"
        decomp_rel = _ghidra_native_decompiler_rel()
        if (
            _is_executable_file(ghidra / "support" / "analyzeHeadless")
            and decomp_rel
            and _is_executable_file(ghidra / decomp_rel)
        ):
            env["GHIDRA_INSTALL_DIR"] = str(ghidra)

        jadx_dir = tools / "jadx-mcp"
        if jadx_dir.is_dir():
            jars = sorted(p for p in jadx_dir.glob("*.jar") if p.is_file())
            if jars:
                env["REA_JADX_MCP_JAR"] = str(jars[0])

        if _is_executable_file(bin_dir / "apktool"):
            env["REA_APKTOOL_COMMAND"] = str(bin_dir / "apktool")

    rizin_wrapper = bin_dir / "rizin"
    rizin_bin = tools / "rizin" / "bin" / "rizin"
    rizin_ok = False
    if _is_executable_file(rizin_wrapper):
        env["REA_RIZIN_COMMAND"] = str(rizin_wrapper)
        rizin_ok = True
    elif _is_executable_file(rizin_bin):
        env["REA_RIZIN_COMMAND"] = str(rizin_bin)
        rizin_ok = True

    if bin_dir.is_dir() and (jdk_ok or rizin_ok):
        path_parts.append(str(bin_dir))
    if path_parts:
        existing = env.get("PATH", "")
        env["PATH"] = ":".join(path_parts + ([existing] if existing else []))
    return env


def resolve_rea_bin() -> str:
    """Locate the on-demand installed REA wrapper, falling back to PATH."""
    for base in (REA_HOME, str(SANDBOX_ROOT / ".rea")):
        wrapper = os.path.join(base, "bin", "rea")
        if os.path.isfile(wrapper) and os.access(wrapper, os.X_OK):
            return wrapper
    return shutil.which("rea") or ""


class ReaMcpClient:
    """Manages a persistent `rea --mcp` stdio process so retained Evidence IDs (`ev_...`) remain in session."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._io_lock = asyncio.Lock()
        self._req_id = 0
        self._busy_rpc = False
        self._busy_rpc_run_id = ""
        self._started_at: float = 0.0
        self._last_activity_at: float = 0.0
        self._busy_rpc_started_at: float = 0.0
        self._active_env_procs: dict[asyncio.subprocess.Process, str] = {}
        self._active_env_started: dict[asyncio.subprocess.Process, float] = {}
        self._tools_cache: dict[str, dict[str, Any]] = {}
        self.evidence_ledger: list[dict[str, Any]] = []
        self._stderr_lines: deque[str] = deque(maxlen=200)
        self._stderr_task: asyncio.Task[None] | None = None

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain `proc.stderr` into a bounded ring buffer to prevent 64KB pipe deadlock."""
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    self._stderr_lines.append(line[:2000])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _recent_stderr_tail(self, max_lines: int = 30, max_chars: int = 4000) -> str:
        if not self._stderr_lines:
            return ""
        tail = "\n".join(list(self._stderr_lines)[-max_lines:])
        return tail[-max_chars:] if len(tail) > max_chars else tail

    async def ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        await self.stop()
        rea_bin = resolve_rea_bin()
        if not rea_bin:
            raise RuntimeError("REA 运行时尚未安装，请在「系统设置 → 运行时环境」中初始化。")
        env = rea_tool_env()
        env.setdefault("REA_WABT_BIN_DIRECTORY", "/usr/bin")
        self._stderr_lines.clear()
        self._proc = await asyncio.create_subprocess_exec(
            rea_bin,
            "--mcp",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(SANDBOX_ROOT),
            env=env,
            limit=32 * 1024 * 1024,  # 32 MiB line buffer for large REA JSON responses
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        now = time.time()
        self._started_at = now
        self._last_activity_at = now
        try:
            init_res = await self._rpc_raw(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "jinghong-sandbox", "version": "1.0.0"},
                },
            )
            _ = init_res
            await self._notify_raw("notifications/initialized", {})
            tools_res = await self._rpc_raw("tools/list", {})
            for t in tools_res.get("tools", []):
                self._tools_cache[t["name"]] = t
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=1.0)
                except Exception as exc:
                    # The child ignored SIGKILL or is a zombie; the MCP session is reset
                    # either way, but a leaked pid would exhaust the container.
                    log_exception("ReaMcpClient.stop: reap after kill", exc)
        stderr_task = self._stderr_task
        self._stderr_task = None
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            try:
                await asyncio.wait_for(stderr_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._proc = None
        self._busy_rpc = False
        self._busy_rpc_run_id = ""
        self._started_at = 0.0
        self._last_activity_at = 0.0
        self._busy_rpc_started_at = 0.0

    async def restart(self) -> None:
        """Stop the persistent MCP subprocess under `_io_lock` and clear cached tool schemas."""
        async with self._io_lock:
            await self.stop()
            self._tools_cache.clear()

    async def abort_active(self, *, run_id: str = "") -> dict[str, Any]:
        """Kill matching `rea environment-build` subprocesses and reset `rea --mcp` only if this run owns the RPC."""
        scope = (run_id or "").strip()
        killed_env = 0
        matched: list[asyncio.subprocess.Process] = [
            proc
            for proc, owner in list(self._active_env_procs.items())
            if not scope or owner == scope
        ]
        for proc in matched:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception as exc:
                    log_exception("ReaMcpClient.abort_active: killpg", exc)
                    try:
                        proc.kill()
                    except Exception as exc2:
                        log_exception("ReaMcpClient.abort_active: kill fallback", exc2)
                killed_env += 1
        for proc in matched:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as exc:
                log_exception("ReaMcpClient.abort_active: reap env proc", exc)
            self._active_env_procs.pop(proc, None)
            self._active_env_started.pop(proc, None)

        reset_mcp = False
        if self._busy_rpc and (not scope or self._busy_rpc_run_id == scope):
            await self.stop()
            reset_mcp = True
        return {"killed_env_procs": killed_env, "reset_mcp": reset_mcp}

    async def _notify_raw(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc and self._proc.stdin
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        await self._proc.stdin.drain()

    async def _rpc_raw(
        self, method: str, params: dict[str, Any], timeout: float = 150.0, *, run_id: str = ""
    ) -> dict[str, Any]:
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._req_id += 1
        rid = self._req_id
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n"
        self._proc.stdin.write(payload.encode("utf-8"))
        await self._proc.stdin.drain()

        self._busy_rpc = True
        self._busy_rpc_run_id = (run_id or "").strip()
        self._busy_rpc_started_at = time.time()
        self._last_activity_at = self._busy_rpc_started_at
        try:
            while True:
                line = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout)
                if not line:
                    if self._stderr_task is not None and not self._stderr_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(self._stderr_task), timeout=0.25)
                        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                            pass
                    stderr_tail = self._recent_stderr_tail()
                    raise RuntimeError(f"REA MCP process exited unexpectedly. {stderr_tail}")
                msg = json.loads(line.decode("utf-8", errors="replace"))
                if msg.get("id") == rid:
                    if "error" in msg:
                        raise RuntimeError(f"REA RPC error: {json.dumps(msg['error'], ensure_ascii=False)}")
                    return msg.get("result", {})
        except asyncio.CancelledError:
            # Reset MCP stdio child so a cancelled mid-flight response cannot desync future JSON-RPC calls
            await self.stop()
            raise
        finally:
            self._busy_rpc = False
            self._busy_rpc_run_id = ""
            self._busy_rpc_started_at = 0.0
            self._last_activity_at = time.time()

    @classmethod
    def _sanitize_value(cls, value: Any, *, key: str = "") -> Any:
        key_low = key.strip().lower()
        if key_low == "inferior_tty":
            if value is not None and str(value).strip():
                raise ValueError("不允许指定外部 TTY 设备路径")
            return value

        is_path_key = bool(key_low) and (
            key_low in _ALL_PATH_FIELDS or key_low.endswith(_PATH_KEY_SUFFIXES)
        )
        if isinstance(value, dict):
            return {k: cls._sanitize_value(v, key=str(k)) for k, v in value.items()}
        if isinstance(value, list):
            if is_path_key:
                out_list: list[Any] = []
                for item in value:
                    if isinstance(item, str):
                        if item.strip():
                            out_list.append(str(resolve_sandbox_path(item, allow_root=False)))
                    else:
                        out_list.append(cls._sanitize_value(item))
                return out_list
            return [cls._sanitize_value(item) for item in value]
        if isinstance(value, str) and is_path_key and value.strip():
            return str(resolve_sandbox_path(value, allow_root=False))
        return value

    def _sanitize_arguments(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # Enforce strict /sandbox confinement recursively on all filesystem path arguments
        args = self._sanitize_value(dict(arguments or {}))

        # Enforce Summary-First guardrail on potentially large JS bundle analyses
        if tool_name == "analyze_javascript_application":
            schema_props = (
                self._tools_cache.get(tool_name, {}).get("inputSchema", {}).get("properties", {})
            )
            if "detail" in schema_props and "detail" not in args:
                args["detail"] = "summary"
        return args

    async def list_tools(self, keyword: str = "") -> list[dict[str, Any]]:
        async with self._io_lock:
            await self.ensure_started()
        kw = keyword.strip().lower()
        items = []
        for name, spec in sorted(self._tools_cache.items()):
            desc = spec.get("description", "")
            if kw and kw not in name.lower() and kw not in desc.lower():
                continue
            items.append(
                {
                    "name": name,
                    "description": desc[:260],
                    "required": spec.get("inputSchema", {}).get("required", []),
                }
            )
        return items

    async def get_tool_schema(self, tool_name: str) -> dict[str, Any]:
        async with self._io_lock:
            await self.ensure_started()
        if tool_name not in self._tools_cache:
            raise KeyError(f"Unknown REA tool: {tool_name}")
        return self._tools_cache[tool_name]

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], *, run_id: str = "") -> dict[str, Any]:
        async with self._io_lock:
            await self.ensure_started()
            if tool_name not in self._tools_cache:
                raise KeyError(f"Tool '{tool_name}' is not advertised by rea@7.1.0")
            safe_args = self._sanitize_arguments(tool_name, arguments)
            raw_res = await self._rpc_raw(
                "tools/call", {"name": tool_name, "arguments": safe_args}, run_id=run_id
            )

        parsed_payload: Any = None
        text_blocks: list[str] = []
        for block in raw_res.get("content", []):
            if block.get("type") == "text":
                txt = block.get("text", "")
                text_blocks.append(txt)
                if parsed_payload is None:
                    try:
                        parsed_payload = json.loads(txt)
                    except Exception:
                        # MCP text blocks are not always JSON (plain status messages);
                        # falling through to the text-only result is the intended path.
                        pass

        is_error = bool(raw_res.get("isError", False))
        ev_id = ""
        parent_ev_id = ""
        if isinstance(parsed_payload, dict):
            ev_id = str(parsed_payload.get("evidence_id") or "")
            norm = parsed_payload.get("normalized_result")
            if isinstance(norm, dict):
                parent_ev_id = str(norm.get("parent_evidence_id") or "")

        if ev_id or parent_ev_id:
            target_hint = (
                safe_args.get("input_path")
                or safe_args.get("capture_path")
                or safe_args.get("path")
                or ""
            )
            self.evidence_ledger.append(
                {
                    "timestamp": time.time(),
                    "tool": tool_name,
                    "evidence_id": ev_id,
                    "parent_evidence_id": parent_ev_id,
                    "target": str(target_hint),
                    "is_error": is_error,
                }
            )
            if len(self.evidence_ledger) > 200:
                self.evidence_ledger = self.evidence_ledger[-200:]

        return {
            "tool": tool_name,
            "is_error": is_error,
            "evidence_id": ev_id,
            "parent_evidence_id": parent_ev_id,
            "data": parsed_payload if parsed_payload is not None else "\n".join(text_blocks),
        }

    async def build_environment_from_har(self, har_path: str, output_dir: str, *, run_id: str = "") -> dict[str, Any]:
        """Run `rea environment-build <capture.har> <output_dir>` inside /sandbox."""
        safe_har = resolve_sandbox_path(har_path, allow_root=False)
        safe_out = resolve_sandbox_path(output_dir, allow_root=False)
        if not safe_har.is_file():
            raise FileNotFoundError(f"HAR capture not found: {safe_har}")
        safe_out.parent.mkdir(parents=True, exist_ok=True)
        rea_bin = resolve_rea_bin()
        if not rea_bin:
            raise RuntimeError("REA 运行时尚未安装，请在「系统设置 → 运行时环境」中初始化。")

        proc = await asyncio.create_subprocess_exec(
            rea_bin,
            "environment-build",
            str(safe_har),
            str(safe_out),
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(SANDBOX_ROOT),
            env=rea_tool_env(),
            start_new_session=True,
        )
        self._active_env_procs[proc] = (run_id or "").strip()
        self._active_env_started[proc] = time.time()
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception as exc:
                    log_exception("ReaMcpClient.run_environment_build: killpg", exc)
                    try:
                        proc.kill()
                    except Exception as exc2:
                        log_exception("ReaMcpClient.run_environment_build: kill fallback", exc2)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception as exc:
                log_exception("ReaMcpClient.run_environment_build: reap", exc)
            raise
        finally:
            self._active_env_procs.pop(proc, None)
            self._active_env_started.pop(proc, None)
        out_txt = stdout.decode("utf-8", errors="replace").strip()
        err_txt = stderr.decode("utf-8", errors="replace").strip()
        parsed: Any = out_txt
        try:
            parsed = json.loads(out_txt)
        except Exception:
            # `rea environment-build` may print non-JSON; the raw text is returned below.
            pass
        return {
            "exit_code": proc.returncode,
            "output_dir": str(safe_out),
            "result": parsed,
            "stderr": err_txt[:4000],
        }

    def subprocess_status(self, now: float | None = None) -> dict[str, Any]:
        """Return runtime status for the persistent REA MCP child and any active `environment-build` procs."""
        ts = time.time() if now is None else float(now)
        mcp_running = bool(self._proc is not None and self._proc.returncode is None)
        mcp_age = round(max(0.0, ts - self._started_at), 1) if (mcp_running and self._started_at > 0) else 0.0
        mcp_idle = round(max(0.0, ts - self._last_activity_at), 1) if (mcp_running and self._last_activity_at > 0) else 0.0
        busy_age = (
            round(max(0.0, ts - self._busy_rpc_started_at), 1)
            if (self._busy_rpc and self._busy_rpc_started_at > 0)
            else 0.0
        )
        env_items: list[dict[str, Any]] = []
        for proc, owner in list(self._active_env_procs.items()):
            started_at = float(self._active_env_started.get(proc) or 0.0)
            age_sec = round(max(0.0, ts - started_at), 1) if started_at > 0 else 0.0
            env_items.append(
                {
                    "kind": "rea_env",
                    "pid": proc.pid,
                    "run_id": owner,
                    "started_at": started_at,
                    "age_sec": age_sec,
                    "timeout_sec": 120.0,
                    "alive": proc.returncode is None,
                    "returncode": proc.returncode,
                }
            )
        return {
            "mcp": {
                "kind": "rea_mcp",
                "running": mcp_running,
                "pid": self._proc.pid if self._proc is not None else None,
                "started_at": self._started_at,
                "last_activity_at": self._last_activity_at,
                "age_sec": mcp_age,
                "idle_sec": mcp_idle,
                "busy_rpc": bool(self._busy_rpc),
                "busy_rpc_run_id": self._busy_rpc_run_id,
                "busy_rpc_age_sec": busy_age,
            },
            "env_procs": env_items,
        }

    async def reclaim_overdue(
        self,
        max_age_sec: float = 900.0,
        *,
        idle_ttl_sec: float = 1800.0,
        now: float | None = None,
        env_targets: list[dict[str, Any]] | None = None,
        mcp_target: dict[str, Any] | None = None,
        exact_mode: bool = False,
    ) -> dict[str, Any]:
        """Reap overdue `rea environment-build` procs and stop stuck or long-idle `rea --mcp` subprocesses.

        When ``exact_mode=True`` (preview snapshot confirmation), ONLY the explicitly provided
        ``env_targets`` and ``mcp_target`` are eligible, and live state/activity is re-verified.
        """
        ts = time.time() if now is None else float(now)
        floor_age = max(30.0, float(max_age_sec))
        env_limit = max(180.0, floor_age)
        killed_env = 0
        pruned_env = 0
        skipped_state_changed: list[str] = []
        selected_env: list[tuple[asyncio.subprocess.Process, bool]] = []

        if exact_mode:
            matched_env: set[asyncio.subprocess.Process] = set()
            for spec in (env_targets or []):
                if not isinstance(spec, dict):
                    continue
                raw_pid = spec.get("pid")
                exp_pid = int(raw_pid) if raw_pid is not None else None
                exp_started = float(spec.get("started_at") or 0.0)
                found: asyncio.subprocess.Process | None = None
                for proc in list(self._active_env_procs.keys()):
                    if proc in matched_env:
                        continue
                    if exp_pid is not None and proc.pid != exp_pid:
                        continue
                    cur_started = float(self._active_env_started.get(proc) or 0.0)
                    if exp_started > 0.0 and cur_started > 0.0 and abs(cur_started - exp_started) > 0.1:
                        continue
                    found = proc
                    break
                if found is None:
                    skipped_state_changed.append(f"rea_env:{exp_pid}")
                    continue
                matched_env.add(found)
                if found.returncode is not None:
                    selected_env.append((found, False))
                    continue
                started_at = float(self._active_env_started.get(found) or 0.0)
                age_sec = (ts - started_at) if started_at > 0 else env_limit
                if age_sec >= env_limit:
                    selected_env.append((found, True))
                else:
                    skipped_state_changed.append(f"rea_env:{exp_pid}")
        else:
            for proc in list(self._active_env_procs.keys()):
                if proc.returncode is not None:
                    selected_env.append((proc, False))
                    continue
                started_at = float(self._active_env_started.get(proc) or 0.0)
                age_sec = (ts - started_at) if started_at > 0 else env_limit
                if age_sec >= env_limit:
                    selected_env.append((proc, True))

        for proc, should_kill in selected_env:
            if should_kill and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception as exc:
                    log_exception("ReaMcpClient.reclaim_overdue: killpg", exc)
                    try:
                        proc.kill()
                    except Exception as exc2:
                        log_exception("ReaMcpClient.reclaim_overdue: kill fallback", exc2)
                killed_env += 1
            else:
                pruned_env += 1
        for proc, should_kill in selected_env:
            if should_kill:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception as exc:
                    log_exception("ReaMcpClient.reclaim_overdue: reap env proc", exc)
            self._active_env_procs.pop(proc, None)
            self._active_env_started.pop(proc, None)

        reset_mcp = False
        mcp_reason = ""
        mcp_running = bool(self._proc is not None and self._proc.returncode is None)
        if exact_mode:
            if mcp_target is not None:
                exp_pid = mcp_target.get("pid")
                exp_started = float(mcp_target.get("started_at") or 0.0)
                exp_last_act = float(mcp_target.get("last_activity_at") or 0.0)
                pid_ok = (
                    mcp_running
                    and self._proc is not None
                    and (exp_pid is None or self._proc.pid == int(exp_pid))
                    and (exp_started <= 0.0 or self._started_at <= 0.0 or abs(self._started_at - exp_started) <= 0.1)
                )
                if not pid_ok:
                    skipped_state_changed.append(f"rea_mcp:{exp_pid}")
                elif self._busy_rpc and self._busy_rpc_started_at > 0 and (ts - self._busy_rpc_started_at) >= floor_age:
                    await self.stop()
                    reset_mcp = True
                    mcp_reason = "stuck_busy_rpc"
                elif (
                    not self._busy_rpc
                    and idle_ttl_sec > 0
                    and self._last_activity_at > 0
                    and (exp_last_act <= 0.0 or self._last_activity_at <= exp_last_act + 1e-6)
                    and (ts - self._last_activity_at) >= float(idle_ttl_sec)
                ):
                    async with self._io_lock:
                        if (
                            self._proc is not None
                            and self._proc.returncode is None
                            and (exp_pid is None or self._proc.pid == int(exp_pid))
                            and not self._busy_rpc
                            and self._last_activity_at > 0
                            and (exp_last_act <= 0.0 or self._last_activity_at <= exp_last_act + 1e-6)
                            and (ts - self._last_activity_at) >= float(idle_ttl_sec)
                        ):
                            await self.stop()
                            reset_mcp = True
                            mcp_reason = "idle_ttl_exceeded"
                        else:
                            skipped_state_changed.append(f"rea_mcp:{exp_pid}")
                else:
                    skipped_state_changed.append(f"rea_mcp:{exp_pid}")
        elif mcp_running:
            if self._busy_rpc and self._busy_rpc_started_at > 0 and (ts - self._busy_rpc_started_at) >= floor_age:
                await self.stop()
                reset_mcp = True
                mcp_reason = "stuck_busy_rpc"
            elif (
                not self._busy_rpc
                and idle_ttl_sec > 0
                and self._last_activity_at > 0
                and (ts - self._last_activity_at) >= float(idle_ttl_sec)
            ):
                async with self._io_lock:
                    if (
                        self._proc is not None
                        and self._proc.returncode is None
                        and not self._busy_rpc
                        and self._last_activity_at > 0
                        and (ts - self._last_activity_at) >= float(idle_ttl_sec)
                    ):
                        await self.stop()
                        reset_mcp = True
                        mcp_reason = "idle_ttl_exceeded"
        return {
            "killed_env_procs": killed_env,
            "pruned_env_procs": pruned_env,
            "reset_mcp": reset_mcp,
            "mcp_reason": mcp_reason,
            "skipped_state_changed": skipped_state_changed,
        }

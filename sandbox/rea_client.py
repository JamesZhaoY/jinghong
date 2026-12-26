"""Persistent REA (Reverse Engineer Anything) MCP stdio client & Evidence Ledger."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import os
import shutil
import signal
import time
from typing import Any

from .log_utils import log_exception
from .path_guard import SANDBOX_ROOT, resolve_sandbox_path

_PATH_FIELDS_SINGLE = ("input_path", "capture_path", "path", "output_directory", "save_path", "binary_path")
_PATH_FIELDS_LIST = ("glue_paths", "candidate_paths", "rule_paths", "additional_paths")
REA_HOME = os.environ.get("REA_HOME", "/opt/rea")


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
        self._active_env_procs: dict[asyncio.subprocess.Process, str] = {}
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
        env = dict(os.environ)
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

    def _sanitize_arguments(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        args = dict(arguments or {})
        # Enforce strict /sandbox confinement on every filesystem path argument
        for key in _PATH_FIELDS_SINGLE:
            if key in args and isinstance(args[key], str) and args[key].strip():
                args[key] = str(resolve_sandbox_path(args[key], allow_root=False))
        for key in _PATH_FIELDS_LIST:
            if key in args and isinstance(args[key], list):
                args[key] = [
                    str(resolve_sandbox_path(item, allow_root=False))
                    for item in args[key]
                    if isinstance(item, str) and item.strip()
                ]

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
            start_new_session=True,
        )
        self._active_env_procs[proc] = (run_id or "").strip()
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

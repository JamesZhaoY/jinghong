"""Supervisor for Source Code Management one-click executions, real-time log streaming,
default system proxy slot lifecycle, and least-privilege sandbox runtime bridge.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from . import identity_gen
from .docker_manager import DockerSandboxManager
from .log_utils import log_exception
from .maildesk_bridge import MaildeskScopedGateway
from .source_params import (
    EXECUTABLE_SOURCE_LANGUAGES,
    JINGHONG_RUNTIME_MODULE_SOURCE,
    build_execution_invocation,
    inspect_source_parameters,
)
from .state_db import HostStateStore

_MAX_LIVE_LOG_CHARS = 512 * 1024
_MAX_LEASES_PER_EXEC = 30
_DEFAULT_BRIDGE_URL = "http://proxy-gateway:10001/internal/exec-bridge"


@dataclass
class ActiveSourceExecution:
    exec_id: str
    source_id: str
    source_title: str
    filename: str
    site: str
    exec_token: str
    use_proxy: bool
    proxy_region: str
    use_mail: bool
    mail_provider: str
    mail_domain: str
    secret_values: list[str] = field(default_factory=list)
    slot_id: int = 0
    proxy_url: str = ""
    geo_profile: dict[str, Any] = field(default_factory=dict)
    leased_emails: dict[str, float] = field(default_factory=dict)
    lease_attempts: int = 0
    status: str = "running"
    exit_code: int | None = None
    error_message: str = ""
    started_at: float = field(default_factory=time.time)
    ended_at: float = 0.0
    duration_ms: float = 0.0
    stop_requested: bool = False
    log_parts: list[str] = field(default_factory=list)
    log_chars: int = 0
    log_seq: int = 0
    scrub_buffers: dict[str, str] = field(default_factory=dict)
    stream_task: asyncio.Task[Any] | None = None
    slot_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    bridge_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


class SourceExecutionRunner:
    """Coordinate sandbox script runs, system proxy/mailbox integration, and live WS log fan-out."""

    def __init__(
        self,
        *,
        store: HostStateStore,
        docker_mgr: DockerSandboxManager,
        mail_gw: MaildeskScopedGateway,
        event_broadcaster: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self.store = store
        self.docker_mgr = docker_mgr
        self.mail_gw = mail_gw
        self._emit = event_broadcaster
        self._active: dict[str, ActiveSourceExecution] = {}

    def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        try:
            self._emit(event, payload)
        except Exception as exc:
            log_exception(f"SourceExecutionRunner._broadcast:{event}", exc)

    @staticmethod
    def _scrub_pairs(sess: ActiveSourceExecution) -> list[tuple[str, str]]:
        seen: dict[str, str] = {}
        if sess.exec_token:
            seen[sess.exec_token] = "[redacted]"
        for sec in sess.secret_values:
            if sec and sec not in seen:
                seen[sec] = "***"
        return sorted(seen.items(), key=lambda item: len(item[0]), reverse=True)

    def _scrub_text(self, sess: ActiveSourceExecution, text: str) -> str:
        if not text:
            return text
        pairs = self._scrub_pairs(sess)
        if not pairs:
            return text
        pat = re.compile("|".join(re.escape(needle) for needle, _ in pairs))
        repl_map = dict(pairs)
        return pat.sub(lambda m: repl_map[m.group(0)], text)

    def _emit_scrubbed_log(self, sess: ActiveSourceExecution, stream: str, safe_text: str) -> None:
        if not safe_text:
            return
        sess.log_seq += 1
        remaining = _MAX_LIVE_LOG_CHARS - sess.log_chars
        if remaining > 0:
            clipped = safe_text[:remaining]
            sess.log_parts.append(clipped)
            sess.log_chars += len(clipped)
        self._broadcast(
            "source_exec_log",
            {
                "exec_id": sess.exec_id,
                "source_id": sess.source_id,
                "seq": sess.log_seq,
                "stream": stream,
                "text": safe_text,
                "ts": time.time(),
            },
        )

    def _append_log(self, sess: ActiveSourceExecution, stream: str, text: str) -> None:
        if not text:
            return
        if stream == "system":
            self._emit_scrubbed_log(sess, stream, self._scrub_text(sess, text))
            return
        pairs = self._scrub_pairs(sess)
        if not pairs:
            buf = sess.scrub_buffers.pop(stream, "") + text
            self._emit_scrubbed_log(sess, stream, buf)
            return
        buf = sess.scrub_buffers.get(stream, "") + text
        max_len = len(pairs[0][0])
        holdback = max(0, max_len - 1)
        no_nl = all("\n" not in needle for needle, _ in pairs)
        nl_cut = (buf.rfind("\n") + 1) if (no_nl and "\n" in buf) else 0
        safe_cut = max(nl_cut, len(buf) - holdback)
        if safe_cut <= 0:
            sess.scrub_buffers[stream] = buf
            return
        pat = re.compile("|".join(re.escape(needle) for needle, _ in pairs))
        repl_map = dict(pairs)
        emitted: list[str] = []
        pos = 0
        for m in pat.finditer(buf):
            if m.start() >= safe_cut:
                break
            emitted.append(buf[pos : m.start()])
            emitted.append(repl_map[m.group(0)])
            pos = m.end()
        if pos < safe_cut:
            emitted.append(buf[pos:safe_cut])
            pos = safe_cut
        sess.scrub_buffers[stream] = buf[pos:]
        out = "".join(emitted)
        if out:
            self._emit_scrubbed_log(sess, stream, out)

    def _flush_scrub_buffers(self, sess: ActiveSourceExecution) -> None:
        for stream, leftover in list(sess.scrub_buffers.items()):
            sess.scrub_buffers.pop(stream, None)
            if leftover:
                self._emit_scrubbed_log(sess, stream, self._scrub_text(sess, leftover))

    def _broadcast_status(self, sess: ActiveSourceExecution) -> None:
        self._broadcast(
            "source_exec_status",
            {
                "exec_id": sess.exec_id,
                "source_id": sess.source_id,
                "status": sess.status,
                "exit_code": sess.exit_code,
                "error_message": sess.error_message,
                "proxy_exit_ip": str(sess.geo_profile.get("ip") or ""),
                "proxy_country": str(sess.geo_profile.get("country_code") or ""),
                "started_at": sess.started_at,
                "ended_at": sess.ended_at,
                "duration_ms": sess.duration_ms,
                "log_seq": sess.log_seq,
                "ts": time.time(),
            },
        )

    async def _reserve_proxy_slot(self) -> int:
        if hasattr(self.docker_mgr, "reserve_free_slot"):
            return await self.docker_mgr.reserve_free_slot(max_slot=15)
        # Fallback for mock docker_mgr objects in unit tests without reserve_free_slot.
        slots_res = await self.docker_mgr.gateway_request("GET", "slots", timeout=5.0)
        disabled_slots = [
            int(s["slot_id"])
            for s in (slots_res.get("slots") or [])
            if 1 <= int(s.get("slot_id") or 0) <= 15
            and not s.get("session_id")
            and str(s.get("mode") or "disabled") in ("", "disabled", "off")
        ]
        if not disabled_slots:
            raise RuntimeError("当前无空闲的系统代理槽位，请等待已有任务释放后再试")
        return max(disabled_slots)

    async def _release_proxy_slot(self, slot_id: int) -> None:
        if slot_id <= 0:
            return
        if hasattr(self.docker_mgr, "release_reserved_slot"):
            await self.docker_mgr.release_reserved_slot(slot_id)
            return
        try:
            await self.docker_mgr.gateway_request("POST", f"slots/{slot_id}/release", timeout=8.0)
        except Exception as exc:
            log_exception(f"SourceExecutionRunner._release_proxy_slot({slot_id})", exc)

    async def _cancel_bridge_tasks(self, sess: ActiveSourceExecution) -> None:
        tasks = [t for t in list(sess.bridge_tasks) if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        sess.bridge_tasks.clear()

    def resolve_active_by_token(self, exec_token: str) -> ActiveSourceExecution | None:
        tok = (exec_token or "").strip()
        if not tok:
            return None
        for sess in list(self._active.values()):
            if (
                sess.status == "running"
                and not sess.stop_requested
                and sess.exec_token
                and hmac.compare_digest(sess.exec_token, tok)
            ):
                return sess
        return None

    def get_live_execution(self, exec_id: str) -> dict[str, Any] | None:
        sess = self._active.get(exec_id)
        if not sess:
            return None
        return {
            "id": sess.exec_id,
            "source_id": sess.source_id,
            "source_title": sess.source_title,
            "filename": sess.filename,
            "status": sess.status,
            "use_proxy": sess.use_proxy,
            "proxy_region": sess.proxy_region,
            "proxy_exit_ip": str(sess.geo_profile.get("ip") or ""),
            "proxy_country": str(sess.geo_profile.get("country_code") or ""),
            "use_mail": sess.use_mail,
            "mail_provider": sess.mail_provider,
            "mail_domain": sess.mail_domain,
            "exit_code": sess.exit_code,
            "error_message": sess.error_message,
            "log_text": self._scrub_text(sess, "".join(sess.log_parts)),
            "log_seq": sess.log_seq,
            "started_at": sess.started_at,
            "ended_at": sess.ended_at,
            "duration_ms": sess.duration_ms,
        }

    def list_active_executions(self, source_id: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for sess in list(self._active.values()):
            if source_id and sess.source_id != source_id:
                continue
            out.append(
                {
                    "id": sess.exec_id,
                    "source_id": sess.source_id,
                    "status": sess.status,
                    "started_at": sess.started_at,
                    "proxy_exit_ip": str(sess.geo_profile.get("ip") or ""),
                    "proxy_country": str(sess.geo_profile.get("country_code") or ""),
                }
            )
        return out

    async def start_execution(
        self,
        source_id: str,
        *,
        params: dict[str, Any] | None = None,
        extra_args: list[str] | str | None = None,
        extra_env: dict[str, str] | None = None,
        use_proxy: bool | None = None,
        proxy_region: str | None = None,
        use_mail: bool | None = None,
        mail_provider: str | None = None,
        mail_domain: str | None = None,
        timeout_sec: float = 300.0,
    ) -> dict[str, Any]:
        script = self.store.get_source_script(source_id)
        if not script:
            raise KeyError(source_id)
        lang = str(script.get("language") or "python").strip().lower()
        if lang not in EXECUTABLE_SOURCE_LANGUAGES:
            raise ValueError(f"当前仅支持一键执行 Python / Bash 脚本（该源码语言为：{lang}）")

        schema = script.get("params_schema") or inspect_source_parameters(str(script.get("code") or ""), language=lang)
        if schema.get("syntax_error"):
            raise ValueError(f"源码存在语法错误，无法执行：{schema['syntax_error']}")

        argv, redacted_argv, user_env, redacted_params, secret_values = build_execution_invocation(
            schema,
            params=params,
            extra_args=extra_args,
            extra_env=extra_env,
        )

        eff_use_proxy = bool(script.get("default_use_proxy", True)) if use_proxy is None else bool(use_proxy)
        eff_proxy_region = (
            str(proxy_region).strip().lower()
            if proxy_region is not None and str(proxy_region).strip()
            else str(script.get("default_proxy_region") or "any").strip().lower() or "any"
        )
        eff_use_mail = bool(script.get("default_use_mail", True)) if use_mail is None else bool(use_mail)
        eff_mail_provider = (
            str(mail_provider).strip().lower()
            if mail_provider is not None and str(mail_provider).strip()
            else str(script.get("default_mail_provider") or "any").strip().lower() or "any"
        )
        if eff_mail_provider not in ("any", "microsoft", "icloud", "domain"):
            eff_mail_provider = "any"
        eff_mail_domain = (
            str(mail_domain).strip().lower()
            if mail_domain is not None
            else str(script.get("default_mail_domain") or "").strip().lower()
        )
        if eff_mail_provider not in ("any", "domain"):
            eff_mail_domain = ""

        raw_timeout = float(timeout_sec) if timeout_sec is not None else 300.0
        if not math.isfinite(raw_timeout):
            raise ValueError("执行超时时间必须为有效数字")
        capped_timeout = min(max(raw_timeout, 5.0), 600.0)

        exec_id = f"exec_{uuid.uuid4().hex[:12]}"
        # Only Python scripts run under the post-exec PR_SET_DUMPABLE=0 wrapper and can safely
        # receive a scoped runtime bridge token; Bash scripts must never receive an exec token.
        exec_token = secrets.token_urlsafe(32) if lang == "python" else ""
        sess = ActiveSourceExecution(
            exec_id=exec_id,
            source_id=source_id,
            source_title=str(script.get("title") or ""),
            filename=str(script.get("filename") or "script.py"),
            site=str(script.get("site") or ""),
            exec_token=exec_token,
            use_proxy=eff_use_proxy,
            proxy_region=eff_proxy_region,
            use_mail=eff_use_mail,
            mail_provider=eff_mail_provider,
            mail_domain=eff_mail_domain,
            secret_values=secret_values,
        )

        record: dict[str, Any] | None = None
        db_created = False
        sandbox_start_attempted = False
        try:
            if eff_use_proxy:
                slot_id = await self._reserve_proxy_slot()
                sess.slot_id = slot_id
                try:
                    alloc = await self.docker_mgr.allocate_working_slot(
                        slot_id=slot_id,
                        region=eff_proxy_region,
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"分配系统代理失败：{exc}（可在运行配置中关闭「使用系统代理池」或先在设置页添加可用代理）"
                    ) from exc
                slot_info = alloc.get("slot") if isinstance(alloc, dict) else {}
                sess.proxy_url = str((slot_info or {}).get("proxy_url") or "")
                geo = (slot_info or {}).get("geo_profile")
                sess.geo_profile = geo if isinstance(geo, dict) else {}

            # Re-verify script was not concurrently deleted while awaiting proxy slot allocation.
            if not self.store.get_source_script(source_id):
                raise KeyError(source_id)

            record = self.store.create_source_execution(
                exec_id=exec_id,
                source_id=source_id,
                source_title=sess.source_title,
                filename=sess.filename,
                params=redacted_params,
                extra_args=redacted_argv,
                use_proxy=eff_use_proxy,
                proxy_region=eff_proxy_region,
                use_mail=eff_use_mail,
                mail_provider=eff_mail_provider,
                mail_domain=eff_mail_domain,
            )
            db_created = True
            if sess.geo_profile:
                self.store.update_source_execution_proxy(
                    exec_id,
                    exit_ip=str(sess.geo_profile.get("ip") or ""),
                    country=str(sess.geo_profile.get("country_code") or ""),
                )

            self._active[exec_id] = sess

            runtime_env = {
                **user_env,
                "JINGHONG_USE_PROXY": "1" if eff_use_proxy else "0",
                "JINGHONG_PROXY_REGION": eff_proxy_region,
                "JINGHONG_USE_MAIL": "1" if eff_use_mail else "0",
                "JINGHONG_MAIL_PROVIDER": eff_mail_provider,
                "JINGHONG_MAIL_DOMAIN": eff_mail_domain,
            }

            try:
                sandbox_start_attempted = True
                await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "source/exec/start",
                    json_body={
                        "exec_id": exec_id,
                        "filename": sess.filename,
                        "code": str(script.get("code") or ""),
                        "language": lang,
                        "args": argv,
                        "env_vars": runtime_env,
                        "proxy_url": sess.proxy_url,
                        "proxy_geo_json": json.dumps(sess.geo_profile, ensure_ascii=False) if sess.geo_profile else "",
                        "bridge_url": _DEFAULT_BRIDGE_URL if lang == "python" else "",
                        "exec_token": exec_token if lang == "python" else "",
                        "runtime_helper_source": JINGHONG_RUNTIME_MODULE_SOURCE if lang == "python" else "",
                        "timeout_sec": capped_timeout,
                    },
                    timeout=20.0,
                )
            except Exception as exc:
                raise RuntimeError(f"启动沙盒执行失败：{exc}") from exc
        except BaseException as exc:
            sess.status = "stopped" if isinstance(exc, asyncio.CancelledError) else "failed"
            sess.error_message = str(exc) if isinstance(exc, Exception) else "启动已取消"
            sess.ended_at = time.time()
            self._active.pop(exec_id, None)
            if sandbox_start_attempted:
                try:
                    await asyncio.shield(
                        self.docker_mgr.sandbox_rpc("POST", f"source/exec/{exec_id}/stop", timeout=5.0)
                    )
                except BaseException:
                    pass
            if db_created:
                self._append_log(sess, "system", f"[jinghong] {sess.error_message}\n")
                self.store.finish_source_execution(
                    exec_id,
                    status=sess.status,
                    exit_code=-1,
                    log_text=self._scrub_text(sess, "".join(sess.log_parts)),
                    duration_ms=0.0,
                    error_message=sess.error_message,
                )
                self._broadcast_status(sess)
            if sess.slot_id > 0:
                slot_to_release = sess.slot_id
                sess.slot_id = 0
                try:
                    await asyncio.shield(self._release_proxy_slot(slot_to_release))
                except BaseException:
                    pass
            raise

        # If stop_execution() or DELETE /api/sources/{id} raced while `source/exec/start` was in flight,
        # tear down the sandbox process & slot immediately instead of spawning `_consume_sandbox_stream`.
        if sess.stop_requested:
            sess.status = "stopped"
            sess.error_message = "执行在启动阶段已停止"
            sess.ended_at = time.time()
            self._active.pop(exec_id, None)
            try:
                await asyncio.shield(
                    self.docker_mgr.sandbox_rpc("POST", f"source/exec/{exec_id}/stop", timeout=5.0)
                )
            except BaseException:
                pass
            try:
                await self._cancel_bridge_tasks(sess)
            except BaseException:
                pass
            self._append_log(sess, "system", "[jinghong] 执行在启动阶段已被停止。\n")
            full_scrubbed = self._scrub_text(sess, "".join(sess.log_parts))
            self.store.finish_source_execution(
                exec_id,
                status="stopped",
                exit_code=-1,
                log_text=full_scrubbed,
                duration_ms=0.0,
                error_message=sess.error_message,
            )
            if sess.slot_id > 0:
                slot_to_release = sess.slot_id
                sess.slot_id = 0
                try:
                    await asyncio.shield(self._release_proxy_slot(slot_to_release))
                except BaseException:
                    pass
            self._broadcast_status(sess)
            assert record is not None
            record["status"] = "stopped"
            record["exit_code"] = -1
            record["error_message"] = sess.error_message
            record["log_text"] = full_scrubbed
            record["log_seq"] = sess.log_seq
            return record

        # Emit startup runtime banner lines into live terminal log (using redacted_argv only!).
        if eff_use_proxy:
            ip_str = str(sess.geo_profile.get("ip") or "unknown")
            cc_str = str(sess.geo_profile.get("country_code") or eff_proxy_region or "any")
            self._append_log(
                sess,
                "system",
                f"[jinghong] 系统代理已就绪：出口 {cc_str} ({ip_str}) · 槽位 #{sess.slot_id}\n",
            )
        else:
            self._append_log(sess, "system", "[jinghong] 系统代理已关闭（纯沙盒内离线执行）。\n")

        if eff_use_mail:
            dom_part = f" · 域名 {eff_mail_domain}" if eff_mail_domain else ""
            if lang == "python":
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 系统邮箱池已接入：通道 {eff_mail_provider}{dom_part}（可通过 jinghong_runtime.lease_email() 按需取号）\n",
                )
            else:
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 系统邮箱池已配置：通道 {eff_mail_provider}{dom_part}（仅 Python 脚本注入 jinghong_runtime 桥接令牌）\n",
                )
        else:
            self._append_log(sess, "system", "[jinghong] 系统邮箱池未启用。\n")

        arg_preview = " ".join(redacted_argv) if redacted_argv else "(无命令行参数)"
        self._append_log(sess, "system", f"[jinghong] 开始执行 {sess.filename} {arg_preview}\n")
        self._broadcast_status(sess)

        assert record is not None
        record["proxy_exit_ip"] = str(sess.geo_profile.get("ip") or "")
        record["proxy_country"] = str(sess.geo_profile.get("country_code") or "")
        record["log_text"] = self._scrub_text(sess, "".join(sess.log_parts))
        record["log_seq"] = sess.log_seq

        sess.stream_task = asyncio.create_task(self._consume_sandbox_stream(sess))
        return record

    async def _consume_sandbox_stream(self, sess: ActiveSourceExecution) -> None:
        url = f"{self.docker_mgr.gateway_url}/sandbox-rpc-stream/source/exec/{sess.exec_id}/stream"
        t0 = time.perf_counter()
        final_status = ""
        final_code: int | None = None
        final_duration_ms = 0.0
        err_msg = ""
        received_exit = False
        try:
            timeout = httpx.Timeout(connect=10.0, read=None, write=15.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                async with client.stream("GET", url, headers=self.docker_mgr.auth_headers) as resp:
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        raise RuntimeError(
                            f"日志流连接失败 ({resp.status_code}): {body.decode('utf-8', errors='replace')[:300]}"
                        )
                    async for raw_line in resp.aiter_lines():
                        line = (raw_line or "").strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        ev_type = ev.get("type")
                        if ev_type == "log":
                            self._append_log(
                                sess,
                                str(ev.get("stream") or "stdout"),
                                str(ev.get("text") or ""),
                            )
                        elif ev_type == "exit":
                            received_exit = True
                            final_status = str(ev.get("status") or "")
                            final_code = ev.get("exit_code")
                            final_duration_ms = float(ev.get("duration_ms") or 0.0)
        except asyncio.CancelledError:
            final_status = "stopped"
            err_msg = "执行已取消"
        except Exception as exc:
            err_msg = str(exc)
            if sess.stop_requested:
                final_status = "stopped"
            else:
                final_status = "failed"
                self._append_log(sess, "system", f"\n[jinghong] 日志流异常中断：{exc}\n")
        finally:
            try:
                if not final_status:
                    final_status = "stopped" if sess.stop_requested else ("succeeded" if final_code == 0 else "failed")
                if final_duration_ms <= 0:
                    final_duration_ms = round((time.perf_counter() - t0) * 1000, 1)
                sess.status = final_status
                sess.exit_code = final_code
                sess.error_message = err_msg
                sess.ended_at = time.time()
                sess.duration_ms = final_duration_ms

                # Revoke token immediately and flush any held-back stream scrub tails.
                self._active.pop(sess.exec_id, None)
                self._flush_scrub_buffers(sess)

                if not received_exit:
                    try:
                        await asyncio.shield(
                            self.docker_mgr.sandbox_rpc("POST", f"source/exec/{sess.exec_id}/stop", timeout=5.0)
                        )
                    except BaseException:
                        pass

                # Cancel in-flight runtime bridge calls BEFORE releasing the proxy slot.
                try:
                    await self._cancel_bridge_tasks(sess)
                except BaseException:
                    pass
            finally:
                status_label = {
                    "succeeded": "执行完成",
                    "failed": "执行失败",
                    "stopped": "已手动停止",
                    "timeout": "执行超时已终止",
                }.get(sess.status, sess.status)
                code_part = f"exit={sess.exit_code}" if sess.exit_code is not None else "exit=N/A"
                try:
                    self._append_log(
                        sess,
                        "system",
                        f"\n[jinghong] {status_label}（{code_part}，耗时 {sess.duration_ms / 1000:.2f}s）\n",
                    )
                except Exception:
                    pass
                full_scrubbed_log = self._scrub_text(sess, "".join(sess.log_parts))
                try:
                    self.store.finish_source_execution(
                        sess.exec_id,
                        status=sess.status,
                        exit_code=sess.exit_code,
                        log_text=full_scrubbed_log,
                        duration_ms=sess.duration_ms,
                        error_message=sess.error_message,
                    )
                except Exception as exc:
                    log_exception(f"SourceExecutionRunner.finish_source_execution({sess.exec_id})", exc)
                slot_to_release = 0
                try:
                    async with sess.slot_lock:
                        slot_to_release = sess.slot_id
                        sess.slot_id = 0
                except BaseException:
                    slot_to_release = sess.slot_id
                    sess.slot_id = 0
                if slot_to_release > 0:
                    try:
                        await asyncio.shield(self._release_proxy_slot(slot_to_release))
                    except BaseException as exc:
                        if isinstance(exc, Exception):
                            log_exception(f"SourceExecutionRunner._release_proxy_slot({slot_to_release})", exc)
                self._broadcast_status(sess)

    async def stop_execution(self, exec_id: str) -> dict[str, Any]:
        sess = self._active.get(exec_id)
        if not sess:
            existing = self.store.get_source_execution(exec_id)
            if not existing:
                raise KeyError(exec_id)
            return existing
        sess.stop_requested = True
        self._append_log(sess, "system", "\n[jinghong] 正在停止执行进程…\n")
        await self._cancel_bridge_tasks(sess)
        try:
            await self.docker_mgr.sandbox_rpc("POST", f"source/exec/{exec_id}/stop", timeout=10.0)
        except Exception as exc:
            log_exception(f"SourceExecutionRunner.stop_execution({exec_id})", exc)
            if sess.stream_task and not sess.stream_task.done():
                sess.stream_task.cancel()
        if sess.stream_task and not sess.stream_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(sess.stream_task), timeout=4.0)
            except Exception:
                sess.stream_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(sess.stream_task), timeout=2.0)
                except Exception:
                    pass
        rec = self.store.get_source_execution(exec_id)
        return rec or self.get_live_execution(exec_id) or {"id": exec_id, "status": "stopped"}

    async def handle_bridge_action(
        self,
        action: str,
        payload: dict[str, Any],
        *,
        exec_token: str,
    ) -> dict[str, Any]:
        """Handle a strictly scoped runtime bridge call from an active sandbox script."""
        sess = self.resolve_active_by_token(exec_token)
        if not sess:
            raise PermissionError("无效或已过期的执行令牌")

        cur_task = asyncio.current_task()
        if cur_task is not None:
            sess.bridge_tasks.add(cur_task)
        try:
            return await self._dispatch_bridge_action(sess, action, payload)
        finally:
            if cur_task is not None:
                sess.bridge_tasks.discard(cur_task)

    async def _dispatch_bridge_action(
        self,
        sess: ActiveSourceExecution,
        action: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        clean_action = (action or "").strip().strip("/")
        if clean_action == "proxy/info":
            return {
                "enabled": sess.use_proxy,
                "proxy_url": sess.proxy_url,
                "geo_profile": sess.geo_profile,
                "region": sess.proxy_region,
                "slot_id": sess.slot_id,
            }

        if clean_action == "proxy/rotate":
            if not sess.use_proxy:
                raise ValueError("本次执行未启用系统代理池，无法轮换代理")
            async with sess.slot_lock:
                if sess.status != "running" or sess.slot_id <= 0 or sess.exec_id not in self._active:
                    raise PermissionError("当前执行已结束，无法轮换代理")
                req_region = str(payload.get("region") or "").strip().lower() or sess.proxy_region
                slot_id = sess.slot_id
                alloc = await self.docker_mgr.allocate_working_slot(
                    slot_id=slot_id,
                    region=req_region,
                )
                if sess.status != "running" or sess.exec_id not in self._active:
                    raise PermissionError("当前执行已结束，代理轮换已丢弃")
                slot_info = alloc.get("slot") if isinstance(alloc, dict) else {}
                sess.proxy_url = str((slot_info or {}).get("proxy_url") or sess.proxy_url)
                geo = (slot_info or {}).get("geo_profile")
                sess.geo_profile = geo if isinstance(geo, dict) else {}
                sess.proxy_region = req_region
                self.store.update_source_execution_proxy(
                    sess.exec_id,
                    exit_ip=str(sess.geo_profile.get("ip") or ""),
                    country=str(sess.geo_profile.get("country_code") or ""),
                )
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 系统代理已轮换：{sess.geo_profile.get('country_code') or req_region} ({sess.geo_profile.get('ip') or 'unknown'})\n",
                )
                self._broadcast_status(sess)
                return {
                    "proxy_url": sess.proxy_url,
                    "geo_profile": sess.geo_profile,
                    "slot_id": slot_id,
                    "region": req_region,
                }

        if clean_action == "mail/lease":
            if not sess.use_mail:
                raise ValueError("本次执行未启用系统邮箱池，无法分配邮箱")
            if sess.lease_attempts >= _MAX_LEASES_PER_EXEC:
                raise ValueError(f"单次执行最多分配 {_MAX_LEASES_PER_EXEC} 个系统邮箱")
            req_provider = str(payload.get("provider") or "").strip().lower()
            if sess.mail_provider != "any":
                if req_provider and req_provider != sess.mail_provider:
                    raise PermissionError(f"本次执行已锁定系统邮箱通道为 {sess.mail_provider}，禁止越权切换至 {req_provider}")
                provider = sess.mail_provider
            else:
                provider = req_provider if req_provider in ("any", "microsoft", "icloud", "domain") else "any"

            req_domain = str(payload.get("domain") or "").strip().lower()
            if sess.mail_domain:
                if req_domain and req_domain != sess.mail_domain:
                    raise PermissionError(f"本次执行已锁定域名邮箱为 {sess.mail_domain}，禁止切换至 {req_domain}")
                domain = sess.mail_domain
            else:
                domain = req_domain if provider in ("any", "domain") else ""

            strategy = str(payload.get("strategy") or "least_used").strip()
            target_scope = str(payload.get("target_scope") or sess.site or sess.filename).strip()[:120]
            lease_ts = time.time()
            # Reserve quota slot synchronously before awaiting so concurrent requests cannot race past the cap.
            sess.lease_attempts += 1
            try:
                leased = await self.mail_gw.lease_address(
                    target_scope=target_scope,
                    strategy=strategy,
                    provider=provider,
                    domain=domain,
                )
            except BaseException:
                sess.lease_attempts = max(0, sess.lease_attempts - 1)
                raise
            email_addr = str(leased.get("email") or "").strip()
            if email_addr:
                sess.leased_emails.setdefault(email_addr.lower(), lease_ts)
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 已从系统邮箱池分配：{email_addr} ({leased.get('kind') or provider})\n",
                )
            return leased

        if clean_action == "mail/wait-verification":
            if not sess.use_mail:
                raise ValueError("本次执行未启用系统邮箱池")
            email_addr = str(payload.get("email") or "").strip()
            lease_ts = sess.leased_emails.get(email_addr.lower()) if email_addr else None
            if lease_ts is None:
                raise PermissionError("仅允许查询本次执行通过 lease_email() 分配的系统邮箱验证码")
            raw_timeout = float(payload.get("timeout_sec") or 90)
            if not math.isfinite(raw_timeout):
                raw_timeout = 90.0
            timeout_sec = max(5.0, min(raw_timeout, 180.0))
            raw_poll = float(payload.get("poll_interval") or 4.0)
            if not math.isfinite(raw_poll):
                raw_poll = 4.0
            poll_interval = max(2.0, min(raw_poll, 15.0))
            raw_since = float(payload.get("since_epoch") or 0.0)
            if not math.isfinite(raw_since) or raw_since < 0:
                raw_since = 0.0
            # Never allow fetching historical emails predating this execution's lease!
            eff_since = max(raw_since, lease_ts - 60.0)
            res = await self.mail_gw.wait_for_verification(
                email_addr,
                subject_keyword=str(payload.get("subject_keyword") or ""),
                sender_keyword=str(payload.get("sender_keyword") or ""),
                since_epoch=eff_since,
                timeout_sec=timeout_sec,
                poll_interval_sec=poll_interval,
            )
            matched = bool(
                res.get("found") or res.get("code") or res.get("primary_code") or res.get("verification_code") or res.get("links")
            )
            if matched:
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 邮箱 {email_addr} 已收到验证邮件（已提取验证码/链接）\n",
                )
            return res

        if clean_action == "identity/generate":
            cc = str(payload.get("country_code") or sess.geo_profile.get("country_code") or "US").strip()
            count = max(1, min(int(payload.get("count") or 1), 10))
            min_age = max(18, min(int(payload.get("min_age") or 18), 80))
            max_age = max(min_age, min(int(payload.get("max_age") or 30), 85))
            return identity_gen.generate_identity(
                country_code=cc,
                locale=str(sess.geo_profile.get("locale") or ""),
                country=str(sess.geo_profile.get("country") or ""),
                city=str(sess.geo_profile.get("city") or ""),
                exit_ip=str(sess.geo_profile.get("ip") or ""),
                geo_source="active_slot" if sess.geo_profile.get("country_code") else "explicit",
                count=count,
                min_age=min_age,
                max_age=max_age,
            )

        raise PermissionError(f"不支持的运行时桥接操作：{clean_action}")

    async def shutdown(self) -> None:
        for eid in list(self._active.keys()):
            try:
                await self.stop_execution(eid)
            except Exception as exc:
                log_exception(f"SourceExecutionRunner.shutdown({eid})", exc)

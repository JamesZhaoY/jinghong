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
_MAX_SAVED_CREDS_PER_EXEC = 50
_MAX_OUTPUT_ROWS_PER_EXEC = 500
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
    trigger_kind: str = "manual"
    authorized_vault_ids: list[str] = field(default_factory=list)
    auto_save_vault: bool = False
    outputs: list[dict[str, Any]] = field(default_factory=list)
    saved_credentials_count: int = 0
    secret_values: list[str] = field(default_factory=list)
    secret_version: int = 0
    _scrub_cache: tuple[tuple[int, int, str], re.Pattern[str] | None, dict[str, str], int, bool] | None = None
    _clean_log_key: tuple[int, int, str] | None = None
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
        notifier: Any = None,
    ) -> None:
        self.store = store
        self.docker_mgr = docker_mgr
        self.mail_gw = mail_gw
        self._emit = event_broadcaster
        self.notifier = notifier
        self._active: dict[str, ActiveSourceExecution] = {}
        self._scheduler_task: asyncio.Task[Any] | None = None
        self._stopping = False

    def start_scheduler(self, poll_sec: float = 20.0) -> None:
        """Start background loop that dispatches due scheduled source scripts."""
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        self._stopping = False

        async def _loop() -> None:
            while not self._stopping:
                try:
                    await asyncio.sleep(max(5.0, poll_sec))
                    if self._stopping:
                        break
                    due_list = self.store.claim_due_scheduled_sources()
                    try:
                        from .source_batch_jobs import claim_due_cron_sources

                        cron_due = claim_due_cron_sources(self.store)
                    except Exception as exc:
                        log_exception("SourceExecutionRunner.claim_due_cron_sources", exc)
                        cron_due = []
                    seen_due_ids: set[str] = set()
                    for item in [*due_list, *cron_due]:
                        sid = str(item.get("id") or "")
                        if not sid or sid in seen_due_ids or self.list_active_executions(source_id=sid):
                            continue
                        seen_due_ids.add(sid)
                        sched_params = item.get("schedule_params")
                        try:
                            await self.start_execution(
                                sid,
                                params=sched_params if isinstance(sched_params, dict) else {},
                                trigger_kind="schedule",
                            )
                        except Exception as exc:
                            log_exception(f"SourceExecutionRunner.schedule_start({sid})", exc)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    log_exception("SourceExecutionRunner._scheduler_loop", exc)

        try:
            self._scheduler_task = asyncio.get_running_loop().create_task(_loop())
        except RuntimeError:
            self._scheduler_task = None

    def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        try:
            self._emit(event, payload)
        except Exception as exc:
            log_exception(f"SourceExecutionRunner._broadcast:{event}", exc)

    @staticmethod
    def _secret_cache_key(sess: ActiveSourceExecution) -> tuple[int, int, str]:
        return (sess.secret_version, len(sess.secret_values), sess.exec_token)

    @staticmethod
    def _register_secret(sess: ActiveSourceExecution, value: str, *, min_len: int = 4) -> None:
        clean = str(value or "")
        if len(clean) >= min_len and clean not in sess.secret_values:
            sess.secret_values.append(clean)
            sess.secret_version += 1

    @staticmethod
    def _scrub_pairs(sess: ActiveSourceExecution) -> list[tuple[str, str]]:
        seen: dict[str, str] = {}
        if sess.exec_token:
            seen[sess.exec_token] = "[redacted]"
        for sec in sess.secret_values:
            if sec and sec not in seen:
                seen[sec] = "***"
        return sorted(seen.items(), key=lambda item: len(item[0]), reverse=True)

    @classmethod
    def _get_scrub_spec(
        cls, sess: ActiveSourceExecution
    ) -> tuple[tuple[int, int, str], re.Pattern[str] | None, dict[str, str], int, bool]:
        cache_key = cls._secret_cache_key(sess)
        cached = sess._scrub_cache
        if cached is not None and cached[0] == cache_key:
            return cached
        pairs = cls._scrub_pairs(sess)
        if not pairs:
            spec: tuple[tuple[int, int, str], re.Pattern[str] | None, dict[str, str], int, bool] = (
                cache_key,
                None,
                {},
                0,
                True,
            )
        else:
            pat = re.compile("|".join(re.escape(needle) for needle, _ in pairs))
            repl_map = dict(pairs)
            max_len = len(pairs[0][0])
            no_nl = all("\n" not in needle for needle, _ in pairs)
            spec = (cache_key, pat, repl_map, max_len, no_nl)
        sess._scrub_cache = spec
        return spec

    def _scrub_text(self, sess: ActiveSourceExecution, text: str) -> str:
        if not text:
            return text
        _, pat, repl_map, _, _ = self._get_scrub_spec(sess)
        if pat is None:
            return text
        return pat.sub(lambda m: repl_map[m.group(0)], text)

    def _get_full_scrubbed_log(self, sess: ActiveSourceExecution) -> str:
        """Return full log text, skipping a 512KB re-scrub unless `secret_version` changed."""
        if not sess.log_parts:
            sess._clean_log_key = self._secret_cache_key(sess)
            return ""
        cache_key, pat, repl_map, _, _ = self._get_scrub_spec(sess)
        joined = "".join(sess.log_parts)
        if sess._clean_log_key == cache_key:
            return joined
        scrubbed = pat.sub(lambda m: repl_map[m.group(0)], joined) if pat is not None else joined
        sess.log_parts = [scrubbed]
        sess.log_chars = len(scrubbed)
        sess._clean_log_key = cache_key
        return scrubbed

    def _emit_scrubbed_log(self, sess: ActiveSourceExecution, stream: str, safe_text: str) -> None:
        if not safe_text:
            return
        if not sess.log_parts:
            sess._clean_log_key = self._secret_cache_key(sess)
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
        _, pat, repl_map, max_len, no_nl = self._get_scrub_spec(sess)
        if pat is None:
            buf = sess.scrub_buffers.pop(stream, "") + text
            self._emit_scrubbed_log(sess, stream, buf)
            return
        buf = sess.scrub_buffers.get(stream, "") + text
        holdback = max(0, max_len - 1)
        nl_cut = (buf.rfind("\n") + 1) if (no_nl and "\n" in buf) else 0
        safe_cut = max(nl_cut, len(buf) - holdback)
        if safe_cut <= 0:
            sess.scrub_buffers[stream] = buf
            return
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
                "outputs_count": len(sess.outputs),
                "saved_credentials_count": sess.saved_credentials_count,
                "trigger_kind": sess.trigger_kind,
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
            "trigger_kind": sess.trigger_kind,
            "outputs_count": len(sess.outputs),
            "outputs": list(sess.outputs),
            "saved_credentials_count": sess.saved_credentials_count,
            "log_text": self._get_full_scrubbed_log(sess),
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
        vault_ids: list[str] | None = None,
        auto_save_vault: bool = False,
        trigger_kind: str = "manual",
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

        clean_vault_ids: list[str] = []
        seen_vids: set[str] = set()
        for raw_vid in vault_ids or []:
            vid = str(raw_vid or "").strip()
            if vid and vid not in seen_vids:
                seen_vids.add(vid)
                clean_vault_ids.append(vid)
                if len(clean_vault_ids) >= 20:
                    break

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
            trigger_kind=(trigger_kind or "manual").strip().lower()[:32] or "manual",
            authorized_vault_ids=clean_vault_ids,
            auto_save_vault=bool(auto_save_vault),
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
                        owner_exec_id=exec_id,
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
                trigger_kind=sess.trigger_kind,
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
                    log_text=self._get_full_scrubbed_log(sess),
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
            full_scrubbed = self._get_full_scrubbed_log(sess)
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

        if sess.auto_save_vault:
            if lang == "python" and not bool((schema.get("runtime_hints") or {}).get("uses_vault_save")):
                self._append_log(
                    sess,
                    "system",
                    "[jinghong] 提示：已开启「产出凭据直存保险库」，但当前脚本未检测到 jinghong_runtime.save_credential() 调用，执行产出不会自动入库。\n",
                )
            elif lang == "python":
                self._append_log(
                    sess,
                    "system",
                    "[jinghong] 已开启「产出凭据直存保险库」：脚本调用 jinghong_runtime.save_credential() 时将直接加密入库（日志自动脱敏）。\n",
                )

        arg_preview = " ".join(redacted_argv) if redacted_argv else "(无命令行参数)"
        self._append_log(sess, "system", f"[jinghong] 开始执行 {sess.filename} {arg_preview}\n")
        self._broadcast_status(sess)

        assert record is not None
        record["proxy_exit_ip"] = str(sess.geo_profile.get("ip") or "")
        record["proxy_country"] = str(sess.geo_profile.get("country_code") or "")
        record["log_text"] = self._get_full_scrubbed_log(sess)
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
                    last_log_flush = time.monotonic()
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
                            now_mono = time.monotonic()
                            if now_mono - last_log_flush >= 5.0:
                                last_log_flush = now_mono
                                flush_fn = getattr(self.store, "update_source_execution_log", None)
                                if callable(flush_fn):
                                    try:
                                        snapshot_log = self._get_full_scrubbed_log(sess)
                                        await asyncio.to_thread(flush_fn, sess.exec_id, snapshot_log)
                                    except Exception:
                                        pass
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
                full_scrubbed_log = self._get_full_scrubbed_log(sess)
                if sess.status != "running":
                    mark_unknown = getattr(self.store, "mark_run_reserved_usages_unknown", None)
                    if callable(mark_unknown):
                        try:
                            mark_unknown(
                                sess.exec_id,
                                note=f"源码脚本执行结束（{sess.status}）但未上报邮箱注册结果，请人工核实。",
                            )
                        except Exception:
                            pass
                try:
                    self.store.finish_source_execution(
                        sess.exec_id,
                        status=sess.status,
                        exit_code=sess.exit_code,
                        log_text=full_scrubbed_log,
                        duration_ms=sess.duration_ms,
                        error_message=sess.error_message,
                        outputs=sess.outputs,
                        saved_credentials_count=sess.saved_credentials_count,
                    )
                except Exception as exc:
                    log_exception(f"SourceExecutionRunner.finish_source_execution({sess.exec_id})", exc)
                if sess.status in ("failed", "timeout") and self.notifier is not None:
                    try:
                        err_summary = sess.error_message or f"脚本退出码 {sess.exit_code}，请前往源码管理查看日志或一键交给 AI 修复。"
                        self.notifier.emit(
                            "source_exec_failed",
                            title=f"源码执行失败：{sess.source_title or sess.filename}",
                            summary=self._scrub_text(sess, err_summary)[:400],
                            run_id=sess.exec_id,
                            site=sess.site,
                            status=sess.status,
                        )
                    except Exception as exc:
                        log_exception("SourceExecutionRunner.notify_failed", exc)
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
                    owner_exec_id=sess.exec_id,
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
            raw_site_key = str(payload.get("site_key") or "").strip()[:200]
            raw_purpose = str(payload.get("purpose") or "register").strip()[:32]
            raw_inc = payload.get("include_tag_ids")
            raw_exc = payload.get("exclude_tag_ids")
            inc_tags = [str(x).strip() for x in raw_inc] if isinstance(raw_inc, list) else None
            exc_tags = [str(x).strip() for x in raw_exc] if isinstance(raw_exc, list) else None
            lease_ts = time.time()
            # Reserve quota slot synchronously before awaiting so concurrent requests cannot race past the cap.
            sess.lease_attempts += 1
            try:
                leased = await self.mail_gw.lease_address(
                    target_scope=target_scope,
                    strategy=strategy,
                    provider=provider,
                    domain=domain,
                    site_key=raw_site_key,
                    purpose=raw_purpose,
                    include_tag_ids=inc_tags or None,
                    exclude_tag_ids=exc_tags or None,
                    run_id=sess.exec_id,
                    reuse_existing=False,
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

        if clean_action == "mail/report-usage":
            if not sess.use_mail:
                raise ValueError("本次执行未启用系统邮箱池")
            usage_id = str(payload.get("usage_id") or "").strip()
            status = str(payload.get("status") or "").strip().lower()
            evidence = str(payload.get("evidence") or "").strip()
            note = str(payload.get("note") or "").strip()
            return self.store.report_mail_site_usage(
                usage_id=usage_id,
                status=status,
                run_id=sess.exec_id,
                actor="task",
                evidence=evidence,
                note=note,
                allow_manual_override=False,
            )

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

        if clean_action == "vault/get":
            if not sess.authorized_vault_ids:
                raise PermissionError("本次执行未授权读取任何保险库条目（请在运行面板勾选授权条目后再执行）")
            target = str(
                payload.get("target")
                or payload.get("vault_id")
                or payload.get("entry_id")
                or payload.get("id")
                or ""
            ).strip()
            if not target and len(sess.authorized_vault_ids) > 1:
                raise ValueError("本次执行已授权多条保险库凭据，调用 get_vault_secret(target) 时请明确指定条目 ID、名称或账号")
            matched_id = ""
            for vid in sess.authorized_vault_ids:
                meta = self.store.get_vault_entry(vid, reveal=False)
                if not meta:
                    continue
                if not target or target in (
                    str(meta.get("id") or ""),
                    str(meta.get("label") or ""),
                    str(meta.get("account") or ""),
                ):
                    matched_id = str(meta.get("id") or vid)
                    break
            if not matched_id:
                raise PermissionError("未在本次已授权的保险库条目中找到目标凭据")
            matched_entry = self.store.get_vault_entry(matched_id, reveal=True)
            if not matched_entry:
                raise PermissionError("未在本次已授权的保险库条目中找到目标凭据")
            sec_plain = str(matched_entry.get("secret") or "")
            self._register_secret(sess, sec_plain, min_len=4)
            card_sec = matched_entry.get("card_secret")
            if isinstance(card_sec, dict):
                for ck in ("card_number", "card_number_formatted", "cvv"):
                    cval = str(card_sec.get(ck) or "").strip()
                    self._register_secret(sess, cval, min_len=3)
            self.store.log_audit(
                "vault",
                "source_exec_read",
                {"exec_id": sess.exec_id, "source_id": sess.source_id, "entry_id": matched_entry["id"]},
            )
            self._append_log(
                sess,
                "system",
                f"[jinghong] 已读取授权保险库凭据：{matched_entry.get('label') or matched_entry.get('id')}\n",
            )
            return {
                "id": matched_entry["id"],
                "site": matched_entry.get("site") or "",
                "kind": matched_entry.get("kind") or "account",
                "label": matched_entry.get("label") or "",
                "account": matched_entry.get("account") or "",
                "secret": sec_plain,
                "note": matched_entry.get("note") or "",
            }

        if clean_action == "vault/save":
            if sess.saved_credentials_count >= _MAX_SAVED_CREDS_PER_EXEC:
                raise ValueError(f"单次执行最多保存 {_MAX_SAVED_CREDS_PER_EXEC} 条凭据")
            sec_val = str(payload.get("secret") or "").strip()
            if not sec_val:
                raise ValueError("凭据 secret 不能为空")
            self._register_secret(sess, sec_val, min_len=4)
            site_val = str(payload.get("site") or sess.site or "general").strip()[:120] or "general"
            raw_kind = str(payload.get("kind") or "account").strip().lower()
            kind_alias = {
                "apikey": "api_key",
                "api-key": "api_key",
                "key": "api_key",
                "access_token": "token",
                "bearer": "token",
                "jwt": "token",
                "cookies": "cookie",
                "2fa": "totp",
                "otp": "totp",
            }
            kind_val = kind_alias.get(raw_kind, raw_kind)
            if kind_val not in ("account", "api_key", "token", "cookie", "totp"):
                kind_val = "account"
            acct_val = str(payload.get("account") or "").strip()[:200]
            label_val = str(payload.get("label") or acct_val or f"{sess.source_title or sess.filename} 产出").strip()[:160]
            note_val = str(payload.get("note") or f"由源码 {sess.filename} ({sess.exec_id}) 自动产出").strip()[:1000]
            if sess.auto_save_vault:
                entry = await asyncio.to_thread(
                    self.store.create_vault_entry,
                    site=site_val,
                    kind=kind_val,
                    label=label_val,
                    account=acct_val,
                    secret=sec_val,
                    note=note_val,
                    status="active",
                    source="source_exec",
                )
                sess.saved_credentials_count += 1
                self._append_log(
                    sess,
                    "system",
                    f"[jinghong] 产出凭据已直存保险库：{site_val} / {label_val} ({entry['id']})\n",
                )
                self._broadcast_status(sess)
                return {"saved": True, "mode": "vault", "entry_id": entry["id"], "site": site_val}
            prop = await asyncio.to_thread(
                self.store.create_proposal,
                kind="credential",
                title=label_val,
                site=site_val,
                summary=f"源码「{sess.source_title or sess.filename}」执行产出的凭据（待审核入库）",
                payload={
                    "site": site_val,
                    "kind": kind_val,
                    "label": label_val,
                    "account": acct_val,
                    "note": note_val,
                    "status": "active",
                },
                secret=sec_val,
                agent_label=f"Source:{sess.filename}",
                dedupe_pending=False,
            )
            sess.saved_credentials_count += 1
            self._broadcast("proposal_created", {"proposal": prop})
            self._append_log(
                sess,
                "system",
                f"[jinghong] 产出凭据已提交待审核提案：{site_val} / {label_val} ({prop['id']})\n",
            )
            self._broadcast_status(sess)
            return {"saved": True, "mode": "proposal", "proposal_id": prop["id"], "site": site_val}

        if clean_action == "output/emit":
            if len(sess.outputs) >= _MAX_OUTPUT_ROWS_PER_EXEC:
                raise ValueError(f"单次执行最多记录 {_MAX_OUTPUT_ROWS_PER_EXEC} 条结构化结果")
            rec = payload.get("record")
            if not isinstance(rec, dict):
                raise ValueError("record 必须为 JSON 对象")
            raw_json = json.dumps(rec, ensure_ascii=False)
            if len(raw_json) > 16384:
                raise ValueError("单条结果记录不能超过 16KB")
            scrubbed_json = self._scrub_text(sess, raw_json)
            try:
                safe_rec = json.loads(scrubbed_json)
            except Exception:
                safe_rec = {"value": scrubbed_json}
            sess.outputs.append(safe_rec)
            self._broadcast_status(sess)
            return {"ok": True, "index": len(sess.outputs), "count": len(sess.outputs)}

        raise PermissionError(f"不支持的运行时桥接操作：{clean_action}")

    async def shutdown(self) -> None:
        self._stopping = True
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except BaseException:
                pass
        self._scheduler_task = None
        for eid in list(self._active.keys()):
            try:
                await self.stop_execution(eid)
            except Exception as exc:
                log_exception(f"SourceExecutionRunner.shutdown({eid})", exc)

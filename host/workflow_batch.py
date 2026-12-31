"""Host-side parameterized batch executor (`Explore-1 -> Run-N` workflow primitive).

Allows the agent to explore & verify 1 case interactively, crystallize a Python runner
script inside `/sandbox/tmp/run_<id>/`, and then execute N isolated cases in O(1) main
conversation context with per-case proxy allocation, deduplicated mailbox leasing,
region-aligned identity generation, password generation, and structured outcome reporting.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from . import identity_gen, password_gen
from .log_utils import log_exception
from .state_common import redact_secret_values


_SAFE_RUN_SCOPE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _try_unlink_host_case_file(orch: Any, run_id: str, case_file_name: str, staged_path: str = "") -> bool:
    """Best-effort host-side unlink for a staged `_batch_case_*.json` inside `store.sandbox_root/tmp/`.

    Eliminates spawning a second Python subprocess per case when the sandbox directory is bind-mounted
    on the host. Returns True iff the file was confirmed removed on the host filesystem.
    """
    if not case_file_name or "/" in case_file_name or "\\" in case_file_name or ".." in case_file_name:
        return False
    sandbox_root = getattr(getattr(orch, "store", None), "sandbox_root", None)
    if not sandbox_root:
        return False
    try:
        root_resolved = Path(sandbox_root).resolve()
        tmp_root = (root_resolved / "tmp").resolve()
    except OSError:
        return False

    candidates: list[Path] = []
    clean_staged = str(staged_path or "").strip()
    if clean_staged.startswith("/sandbox/"):
        rel = clean_staged[len("/sandbox/") :].lstrip("/")
        if rel and ".." not in Path(rel).parts:
            candidates.append(root_resolved / rel)
    raw_rid = _SAFE_RUN_SCOPE_RE.sub("_", str(run_id or "").strip()).strip("._-")[:64] or "default"
    scope = raw_rid if raw_rid.startswith("run_") else f"run_{raw_rid}"
    candidates.append(tmp_root / scope / case_file_name)

    for cand in candidates:
        try:
            if cand.is_symlink() or cand.name != case_file_name:
                continue
            resolved = cand.resolve()
            resolved.relative_to(tmp_root)
            if resolved.is_file():
                resolved.unlink(missing_ok=True)
                return True
        except (OSError, ValueError):
            continue
    return False


def _extract_trailing_json_object(stdout_text: str) -> dict[str, Any] | None:
    """Parse an optional trailing JSON object line printed by a batch case script."""
    if not stdout_text:
        return None
    for raw_line in reversed(stdout_text.strip().splitlines()[-12:]):
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            parsed = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _format_arg_template(template: str, mapping: dict[str, str]) -> str:
    out = str(template)
    for k, v in mapping.items():
        out = out.replace("{" + k + "}", v)
    return out


async def run_parameterized_batch(
    orch: Any,
    run: Any,
    args: dict[str, Any],
    *,
    tool_call_id: str = "",
) -> dict[str, Any]:
    """Execute `count` isolated iterations of a verified sandbox Python script."""
    script_path = str(args.get("script_path") or "").strip()
    if not script_path:
        return {"ok": False, "error": "script_path 不能为空；请先在 /sandbox/tmp 中验证单样本脚本后再批量执行。"}

    try:
        count = int(args.get("count") if args.get("count") is not None else 2)
    except (TypeError, ValueError):
        return {"ok": False, "error": "count 必须是 1..20 的整数"}
    if not 1 <= count <= 20:
        return {"ok": False, "error": "单次 workflow_run_batch 的 count 范围为 1..20"}

    try:
        concurrency = int(args.get("concurrency") if args.get("concurrency") is not None else 1)
    except (TypeError, ValueError):
        concurrency = 1
    concurrency = max(1, min(concurrency, 4))

    try:
        delay_ms = int(args.get("delay_ms") if args.get("delay_ms") is not None else 500)
    except (TypeError, ValueError):
        delay_ms = 500
    delay_ms = max(0, min(delay_ms, 15_000))

    try:
        timeout_sec = float(args.get("timeout_sec") if args.get("timeout_sec") is not None else 90.0)
    except (TypeError, ValueError):
        timeout_sec = 90.0
    timeout_sec = max(5.0, min(timeout_sec, 180.0))

    use_proxy = bool(args.get("use_proxy", True))
    proxy_region = str(args.get("proxy_region") or "any").strip() or "any"
    lease_mail = bool(args.get("lease_mail", False))
    mail_provider = str(args.get("mail_provider") or "any").strip().lower() or "any"
    mail_domain = str(args.get("mail_domain") or "").strip()
    site_key = str(args.get("site_key") or "").strip()
    mail_purpose = str(args.get("mail_purpose") or "register").strip() or "register"
    auto_report_mail = bool(args.get("auto_report_mail", True))
    gen_identity = bool(args.get("generate_identity", False))
    gen_password = bool(args.get("generate_password", False))
    raw_pw_comp = str(args.get("password_complexity") or "high").strip().lower() or "high"
    pw_complexity = {"strong": "high", "simple": "low"}.get(raw_pw_comp, raw_pw_comp)
    if pw_complexity not in {"low", "medium", "high", "paranoid", "custom"}:
        pw_complexity = "high"
    pw_length = args.get("password_length")
    raw_script_args = args.get("script_args")
    if raw_script_args is not None and not isinstance(raw_script_args, list):
        return {"ok": False, "error": "script_args 必须是字符串数组"}
    script_arg_templates = [str(x) for x in (raw_script_args or [])[:32]]
    needs_case_file = bool(args.get("write_case_file", False)) or any(
        "{case_file}" in tpl for tpl in script_arg_templates
    )

    sem = asyncio.Semaphore(concurrency)
    pace_lock = asyncio.Lock()
    next_dispatch_at = 0.0
    allocated_slot_ids: set[int] = set()
    remaining_case_files: list[str] = []
    detail_logs: list[dict[str, Any]] = [{} for _ in range(count)]
    summaries: list[dict[str, Any]] = [{} for _ in range(count)]
    progress_done = 0
    progress_ok = 0
    progress_fail = 0

    def _is_run_owned_slot(slot_num: int) -> bool:
        active_sid = int((getattr(run, "active_slot", None) or {}).get("slot_id") or 0)
        if slot_num == active_sid:
            return True
        for mapping in (getattr(run, "browser_slots", None), getattr(run, "proxy_slots", None)):
            if isinstance(mapping, dict):
                for s in mapping.values():
                    if isinstance(s, dict) and int(s.get("slot_id") or 0) == slot_num:
                        return True
        return False

    async def _release_case_slot(slot_num: int) -> None:
        if slot_num <= 0 or _is_run_owned_slot(slot_num):
            return
        release_fn = getattr(orch.docker_mgr, "release_reserved_slot", None)
        if callable(release_fn):
            try:
                await release_fn(slot_num)
            except Exception as exc:
                log_exception(f"workflow_run_batch: release_reserved_slot({slot_num})", exc)
        else:
            reserved = getattr(orch.docker_mgr, "_reserved_slots", None)
            if isinstance(reserved, set):
                reserved.discard(slot_num)

    def _emit_progress(case_row: dict[str, Any]) -> None:
        nonlocal progress_done, progress_ok, progress_fail
        progress_done += 1
        ok_flag = bool(case_row.get("ok") is True)
        if ok_flag:
            progress_ok += 1
        else:
            progress_fail += 1
        rec_ev = getattr(orch, "_record_event", None)
        if callable(rec_ev):
            try:
                rec_ev(
                    run,
                    "batch_progress",
                    {
                        "tool_call_id": str(tool_call_id or ""),
                        "completed": progress_done,
                        "succeeded": progress_ok,
                        "failed": progress_fail,
                        "total": count,
                        "latest_case": {
                            "index": int(case_row.get("case") or progress_done),
                            "ok": ok_flag,
                            "proxy_ip": str(case_row.get("proxy_ip") or ""),
                            "proxy_country": str(case_row.get("proxy_country") or ""),
                            "mail_status": str(case_row.get("mail_status") or ""),
                            "exit_code": int(case_row.get("exit_code") if case_row.get("exit_code") is not None else -1),
                            "error": str(case_row.get("error") or ""),
                        },
                    },
                    persist=False,
                )
            except Exception as exc:
                log_exception("workflow_run_batch: emit batch_progress", exc)

    async def _run_single_case(idx0: int) -> None:
        nonlocal next_dispatch_at
        case_no = idx0 + 1

        async with sem:
            if getattr(run, "stop_requested", False) or getattr(run, "deleted", False):
                row = {"case": case_no, "ok": False, "skipped": True, "error": "任务已停止"}
                summaries[idx0] = row
                _emit_progress(row)
                return

            if delay_ms > 0:
                wait_sec = 0.0
                async with pace_lock:
                    now = time.monotonic()
                    if next_dispatch_at > now:
                        wait_sec = next_dispatch_at - now
                        next_dispatch_at += delay_ms / 1000.0
                    else:
                        next_dispatch_at = now + (delay_ms / 1000.0)
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                    if getattr(run, "stop_requested", False) or getattr(run, "deleted", False):
                        row = {"case": case_no, "ok": False, "skipped": True, "error": "任务已停止"}
                        summaries[idx0] = row
                        _emit_progress(row)
                        return

            reserved_slot = 0
            proxy_url = ""
            proxy_geo: dict[str, Any] = {}
            slot_id_used = 0
            email = ""
            usage_id = ""
            lease_id = ""
            case_file_name = ""
            staged_host_path = ""

            async def _cleanup_orphaned_mail(stage_reason: str, err_detail: str = "") -> None:
                if usage_id:
                    ev_txt = f"batch_case_{case_no}_{stage_reason}"[:240]
                    note_txt = f"workflow_run_batch case #{case_no} aborted before execution: {err_detail}"[:240]
                    mail_report_fn = getattr(orch.mail_gw, "report_usage", None)
                    if callable(mail_report_fn):
                        try:
                            res_rep = mail_report_fn(
                                usage_id=usage_id,
                                status="failed",
                                run_id=run.run_id,
                                evidence=ev_txt,
                                note=note_txt,
                            )
                            if inspect.isawaitable(res_rep):
                                await res_rep
                        except Exception as exc:
                            log_exception("workflow_run_batch: mail_gw.report_usage cleanup", exc)
                    elif hasattr(orch.store, "report_mail_site_usage"):
                        try:
                            orch.store.report_mail_site_usage(
                                usage_id=usage_id,
                                status="failed",
                                run_id=run.run_id,
                                actor="task",
                                evidence=ev_txt,
                                note=note_txt,
                                allow_manual_override=False,
                            )
                        except Exception as exc:
                            log_exception("workflow_run_batch: report_mail_site_usage cleanup", exc)
                if lease_id:
                    rel_fn = getattr(orch.mail_gw, "release_lease", None)
                    if callable(rel_fn):
                        try:
                            res_rel = rel_fn(lease_id)
                            if inspect.isawaitable(res_rel):
                                await res_rel
                        except Exception as exc:
                            log_exception("workflow_run_batch: mail_gw.release_lease cleanup", exc)
                    elif hasattr(orch.store, "release_mail_lease"):
                        try:
                            orch.store.release_mail_lease(lease_id)
                        except Exception as exc:
                            log_exception("workflow_run_batch: release_mail_lease cleanup", exc)

            try:
                async def _setup_proxy() -> dict[str, Any] | None:
                    nonlocal reserved_slot, proxy_url, proxy_geo, slot_id_used
                    try:
                        reserve_fn = getattr(orch.docker_mgr, "reserve_free_slot", None)
                        if callable(reserve_fn):
                            reserved_slot = int(await reserve_fn() or 0)
                            if reserved_slot > 0:
                                allocated_slot_ids.add(reserved_slot)
                        alloc_kw: dict[str, Any] = {"owner_run_id": run.run_id}
                        if reserved_slot > 0:
                            alloc_kw["slot_id"] = reserved_slot
                        if proxy_region and proxy_region != "any":
                            alloc_kw["region"] = proxy_region
                        alloc_res = await orch.docker_mgr.allocate_working_slot(**alloc_kw)
                        slot = (alloc_res.get("slot") if isinstance(alloc_res, dict) else None) or {}
                        proxy_url = str(slot.get("proxy_url") or "")
                        proxy_geo = dict(slot.get("geo_profile") or {}) if isinstance(slot.get("geo_profile"), dict) else {}
                        slot_id_used = int(slot.get("slot_id") or reserved_slot or 0)
                        if slot_id_used > 0:
                            allocated_slot_ids.add(slot_id_used)
                        return None
                    except Exception as exc:
                        return {
                            "case": case_no,
                            "ok": False,
                            "stage": "proxy_allocate",
                            "error": f"分配代理失败：{exc}",
                        }

                async def _setup_mail() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
                    nonlocal email, usage_id, lease_id
                    try:
                        lease_res = await orch.mail_gw.lease_address(
                            target_scope=f"{run.run_id}_batch_{case_no}",
                            strategy="cursor",
                            provider=mail_provider,
                            domain=mail_domain,
                            site_key=site_key,
                            purpose=mail_purpose,
                            run_id=run.run_id,
                            browser_id=f"batch_{case_no}",
                        )
                        if not isinstance(lease_res, dict) or lease_res.get("error") or lease_res.get("ok") is False:
                            err_msg = str((lease_res or {}).get("error") or "租用邮箱失败")
                            return (
                                {"case": case_no, "ok": False, "stage": "mail_lease", "error": err_msg},
                                {"case": case_no, "ok": False, "lease_result": lease_res},
                            )
                        email = str(lease_res.get("email") or lease_res.get("address") or "")
                        usage_id = str(lease_res.get("usage_id") or "")
                        lease_id = str(lease_res.get("lease_id") or "")
                        orch._record_runtime_watchdog_secrets(
                            run, "mail_lease_address", lease_res, tool_args={"site_key": site_key}
                        )
                        return None, None
                    except Exception as exc:
                        row = {"case": case_no, "ok": False, "stage": "mail_lease", "error": str(exc)}
                        return row, dict(row)

                if use_proxy and lease_mail:
                    proxy_err, (mail_err, mail_detail) = await asyncio.gather(_setup_proxy(), _setup_mail())
                elif use_proxy:
                    proxy_err = await _setup_proxy()
                    mail_err, mail_detail = None, None
                elif lease_mail:
                    proxy_err = None
                    mail_err, mail_detail = await _setup_mail()
                else:
                    proxy_err, mail_err, mail_detail = None, None, None

                if proxy_err is not None:
                    await _cleanup_orphaned_mail("proxy_allocate_failed", str(proxy_err.get("error") or ""))
                    summaries[idx0] = proxy_err
                    detail_logs[idx0] = dict(proxy_err)
                    _emit_progress(proxy_err)
                    return
                if mail_err is not None:
                    summaries[idx0] = mail_err
                    detail_logs[idx0] = mail_detail or dict(mail_err)
                    _emit_progress(mail_err)
                    return

                password = ""
                if gen_password:
                    try:
                        pw_res = password_gen.generate_password(
                            complexity=pw_complexity,
                            length=pw_length,
                            count=1,
                            exclude_ambiguous=True,
                        )
                        password = str(pw_res.get("password") or (pw_res.get("passwords") or [""])[0] or "")
                        if password:
                            pw_key = f"batch_pw_{run.run_id}_{case_no}_{uuid.uuid4().hex[:6]}"
                            runtime_secrets = getattr(run, "watchdog_runtime_secrets", None)
                            if isinstance(runtime_secrets, dict):
                                runtime_secrets[pw_key] = password
                                while len(runtime_secrets) > 256:
                                    oldest = next(iter(runtime_secrets))
                                    runtime_secrets.pop(oldest, None)
                            wd_scope = getattr(run, "watchdog_scope", None)
                            merge_fn = getattr(wd_scope, "merge_known_secrets", None)
                            if callable(merge_fn):
                                merge_fn([(pw_key, password)])
                    except Exception as exc:
                        await _cleanup_orphaned_mail("password_generate_failed", str(exc))
                        row = {"case": case_no, "ok": False, "stage": "password_generate", "error": str(exc)}
                        summaries[idx0] = row
                        detail_logs[idx0] = dict(row)
                        _emit_progress(row)
                        return

                identity_obj: dict[str, Any] = {}
                if gen_identity:
                    try:
                        cc = str(proxy_geo.get("country_code") or args.get("country_code") or "US").strip() or "US"
                        id_res = identity_gen.generate_identity(
                            country_code=cc,
                            locale=str(proxy_geo.get("locale") or ""),
                            country=str(proxy_geo.get("country") or ""),
                            city=str(proxy_geo.get("city") or ""),
                            exit_ip=str(proxy_geo.get("ip") or ""),
                            geo_source="active_slot" if proxy_geo.get("country_code") else "fallback",
                            count=1,
                        )
                        profiles = id_res.get("identities") if isinstance(id_res.get("identities"), list) else []
                        identity_obj = dict(profiles[0]) if profiles and isinstance(profiles[0], dict) else dict(id_res)
                    except Exception as exc:
                        log_exception("workflow_run_batch: identity_generate", exc)

                addr_obj = identity_obj.get("address") if isinstance(identity_obj.get("address"), dict) else {}
                case_file_name = f"_batch_case_{case_no}_{uuid.uuid4().hex[:6]}.json" if needs_case_file else ""
                if case_file_name:
                    case_manifest = {
                        "case": case_no,
                        "run_id": run.run_id,
                        "site_key": site_key,
                        "email": email,
                        "usage_id": usage_id,
                        "password": password,
                        "identity": identity_obj,
                        "proxy": {
                            "slot_id": slot_id_used,
                            "ip": str(proxy_geo.get("ip") or ""),
                            "country_code": str(proxy_geo.get("country_code") or ""),
                            "locale": str(proxy_geo.get("locale") or ""),
                            "timezone": str(proxy_geo.get("timezone") or ""),
                        },
                    }
                    try:
                        write_res = await orch.docker_mgr.sandbox_rpc(
                            "POST",
                            "fs/write",
                            json_body={
                                "path": case_file_name,
                                "content": json.dumps(case_manifest, ensure_ascii=False),
                                "session_id": run.run_id,
                                "run_id": run.run_id,
                                "persist": False,
                                "append": False,
                            },
                        )
                        if isinstance(write_res, dict):
                            staged_host_path = str(write_res.get("path") or "")
                    except Exception as exc:
                        await _cleanup_orphaned_mail("stage_case_file_failed", str(exc))
                        row = {"case": case_no, "ok": False, "stage": "stage_case_file", "error": str(exc)}
                        summaries[idx0] = row
                        detail_logs[idx0] = dict(row)
                        case_file_name = ""
                        _emit_progress(row)
                        return

                tpl_vars = {
                    "case": str(case_no),
                    "email": email,
                    "usage_id": usage_id,
                    "password": password,
                    "username": str(identity_obj.get("username") or ""),
                    "first_name": str(identity_obj.get("first_name") or ""),
                    "last_name": str(identity_obj.get("last_name") or ""),
                    "full_name": str(identity_obj.get("full_name") or ""),
                    "birth_date": str(identity_obj.get("birth_date") or ""),
                    "country_code": str(proxy_geo.get("country_code") or addr_obj.get("country_code") or ""),
                    "city": str(addr_obj.get("city") or proxy_geo.get("city") or ""),
                    "postal_code": str(addr_obj.get("postal_code") or ""),
                    "proxy_ip": str(proxy_geo.get("ip") or ""),
                    "case_file": case_file_name,
                }
                formatted_args = [_format_arg_template(t, tpl_vars) for t in script_arg_templates]

                try:
                    exec_res = await orch.docker_mgr.sandbox_rpc(
                        "POST",
                        "exec/python",
                        json_body={
                            "session_id": run.run_id,
                            "run_id": run.run_id,
                            "browser_id": "",
                            "script_path": script_path,
                            "args": formatted_args,
                            "proxy_url": proxy_url,
                            "timeout_sec": timeout_sec,
                        },
                        timeout=timeout_sec + 15.0,
                    )
                except Exception as exc:
                    exec_res = {"exit_code": -1, "stderr": str(exc), "error": str(exc)}

                exit_code = int(exec_res.get("exit_code") if exec_res.get("exit_code") is not None else -1)
                stdout_txt = str(exec_res.get("stdout") or "")
                stderr_txt = str(exec_res.get("stderr") or "")
                structured = _extract_trailing_json_object(stdout_txt)
                if structured is not None and "ok" in structured:
                    case_ok = bool(structured.get("ok"))
                else:
                    case_ok = exit_code == 0 and not exec_res.get("error") and not exec_res.get("timed_out")

                mail_reported_status = ""
                if auto_report_mail and usage_id and hasattr(orch.store, "report_mail_site_usage"):
                    explicit_ms = str((structured or {}).get("mail_status") or "").strip().lower()
                    if explicit_ms in ("registered", "failed", "unknown"):
                        target_ms = explicit_ms
                    else:
                        target_ms = "registered" if case_ok else ""
                    if target_ms:
                        try:
                            orch.store.report_mail_site_usage(
                                usage_id=usage_id,
                                status=target_ms,
                                run_id=run.run_id,
                                actor="task",
                                evidence=str((structured or {}).get("summary") or f"batch_case_{case_no}_exit_{exit_code}")[:240],
                                note=f"workflow_run_batch case #{case_no}",
                                allow_manual_override=False,
                            )
                            mail_reported_status = target_ms
                        except Exception as exc:
                            log_exception("workflow_run_batch: report_mail_site_usage", exc)

                pairs = orch._collect_redaction_pairs(run, include_mail_otp=True)
                raw_summary = str((structured or {}).get("summary") or "").strip()
                if not raw_summary:
                    last_lines = [ln.strip() for ln in stdout_txt.splitlines() if ln.strip()]
                    raw_summary = last_lines[-1][:200] if last_lines else ""
                raw_err = str(
                    (structured or {}).get("error")
                    or exec_res.get("error")
                    or (stderr_txt.strip().splitlines()[-1] if (not case_ok and stderr_txt.strip()) else "")
                )[:240]
                if pairs:
                    raw_summary = str(redact_secret_values(raw_summary, pairs))
                    raw_err = str(redact_secret_values(raw_err, pairs))

                case_row: dict[str, Any] = {
                    "case": case_no,
                    "ok": case_ok,
                    "exit_code": exit_code,
                }
                if structured and structured.get("stage"):
                    raw_stage = str(structured["stage"])
                    if pairs:
                        raw_stage = str(redact_secret_values(raw_stage, pairs))
                    case_row["stage"] = raw_stage[:128] if len(raw_stage) > 64 and "{{vault:" in raw_stage else raw_stage[:64]
                if proxy_geo.get("ip"):
                    case_row["proxy_ip"] = str(proxy_geo["ip"])
                if proxy_geo.get("country_code"):
                    case_row["proxy_country"] = str(proxy_geo["country_code"])
                if usage_id:
                    case_row["usage_id"] = usage_id
                if mail_reported_status:
                    case_row["mail_status"] = mail_reported_status
                if raw_summary:
                    case_row["summary"] = raw_summary
                if raw_err:
                    case_row["error"] = raw_err

                summaries[idx0] = case_row
                detail_logs[idx0] = {
                    **case_row,
                    "stdout": str(redact_secret_values(stdout_txt[-4000:], pairs)) if pairs else stdout_txt[-4000:],
                    "stderr": str(redact_secret_values(stderr_txt[-4000:], pairs)) if pairs else stderr_txt[-4000:],
                }
                _emit_progress(case_row)
            finally:
                if case_file_name:
                    if not _try_unlink_host_case_file(orch, run.run_id, case_file_name, staged_host_path):
                        remaining_case_files.append(case_file_name)
                slot_to_release = reserved_slot or slot_id_used
                if slot_to_release > 0:
                    await _release_case_slot(slot_to_release)
                    allocated_slot_ids.discard(slot_to_release)

    try:
        if concurrency <= 1:
            for i in range(count):
                await _run_single_case(i)
        else:
            await asyncio.gather(*(_run_single_case(i) for i in range(count)))
    finally:
        # Batch-level cleanup for any case files not directly unlinked on host bind-mount
        # (at most ONE single Python call for the entire batch instead of 1 per case).
        # Nested try/finally guarantees proxy slots are ALWAYS released even on asyncio.CancelledError.
        try:
            if remaining_case_files:
                try:
                    await orch.docker_mgr.sandbox_rpc(
                        "POST",
                        "exec/python",
                        json_body={
                            "session_id": run.run_id,
                            "run_id": run.run_id,
                            "code": (
                                "import os\n"
                                f"for _p in {remaining_case_files!r}:\n"
                                "    try:\n"
                                "        os.remove(_p)\n"
                                "    except OSError:\n"
                                "        pass\n"
                            ),
                            "timeout_sec": 10.0,
                        },
                    )
                except Exception:
                    pass
        finally:
            # Defense-in-depth: release any temporary batch proxy slots still remaining.
            for sid_num in list(allocated_slot_ids):
                try:
                    await _release_case_slot(sid_num)
                finally:
                    allocated_slot_ids.discard(sid_num)

    completed_cases = [c for c in summaries if c]
    succeeded = sum(1 for c in completed_cases if c.get("ok") is True)
    failed = len(completed_cases) - succeeded

    detail_ev_id = ""
    if getattr(orch, "evidence", None) is not None:
        try:
            ref = await orch._retain_result_async(
                run,
                "workflow_run_batch",
                {"script_path": script_path, "cases": detail_logs},
                f"batch_{uuid.uuid4().hex[:8]}",
            )
            detail_ev_id = str(ref.get("evidence_id") or "")
        except Exception as exc:
            log_exception("workflow_run_batch: retain detail logs", exc)

    out: dict[str, Any] = {
        "ok": succeeded > 0 and failed == 0,
        "partial_ok": succeeded > 0 and failed > 0,
        "script_path": script_path,
        "total": len(completed_cases),
        "succeeded": succeeded,
        "failed": failed,
    }
    if detail_ev_id:
        out["detail_evidence_id"] = detail_ev_id
        out["hint"] = "完整逐样本 stdout/stderr 已存入 detail_evidence_id，可用 result_read 按需排查失败样本。"
    out["cases"] = completed_cases
    return out

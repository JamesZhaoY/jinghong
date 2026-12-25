"""Host-side parameterized batch executor (`Explore-1 -> Run-N` workflow primitive).

Allows the agent to explore & verify 1 case interactively, crystallize a Python runner
script inside `/sandbox/tmp/run_<id>/`, and then execute N isolated cases in O(1) main
conversation context with per-case proxy allocation, deduplicated mailbox leasing,
region-aligned identity generation, password generation, and structured outcome reporting.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from . import identity_gen, password_gen
from .log_utils import log_exception
from .state_common import redact_secret_values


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
    allocated_slot_ids: set[int] = set()
    detail_logs: list[dict[str, Any]] = [{} for _ in range(count)]
    summaries: list[dict[str, Any]] = [{} for _ in range(count)]

    async def _run_single_case(idx0: int) -> None:
        case_no = idx0 + 1
        if idx0 > 0 and delay_ms > 0:
            await asyncio.sleep((delay_ms / 1000.0) * (idx0 if concurrency > 1 else 1))

        async with sem:
            if getattr(run, "stop_requested", False) or getattr(run, "deleted", False):
                summaries[idx0] = {"case": case_no, "ok": False, "skipped": True, "error": "任务已停止"}
                return

            proxy_url = ""
            proxy_geo: dict[str, Any] = {}
            slot_id_used = 0
            if use_proxy:
                try:
                    alloc_kw: dict[str, Any] = {}
                    if proxy_region and proxy_region != "any":
                        alloc_kw["region"] = proxy_region
                    alloc_res = await orch.docker_mgr.allocate_working_slot(**alloc_kw)
                    slot = (alloc_res.get("slot") if isinstance(alloc_res, dict) else None) or {}
                    proxy_url = str(slot.get("proxy_url") or "")
                    proxy_geo = dict(slot.get("geo_profile") or {}) if isinstance(slot.get("geo_profile"), dict) else {}
                    slot_id_used = int(slot.get("slot_id") or 0)
                    if slot_id_used > 0:
                        allocated_slot_ids.add(slot_id_used)
                except Exception as exc:
                    summaries[idx0] = {
                        "case": case_no,
                        "ok": False,
                        "stage": "proxy_allocate",
                        "error": f"分配代理失败：{exc}",
                    }
                    detail_logs[idx0] = dict(summaries[idx0])
                    return

            email = ""
            usage_id = ""
            if lease_mail:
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
                        summaries[idx0] = {"case": case_no, "ok": False, "stage": "mail_lease", "error": err_msg}
                        detail_logs[idx0] = {"case": case_no, "ok": False, "lease_result": lease_res}
                        return
                    email = str(lease_res.get("email") or lease_res.get("address") or "")
                    usage_id = str(lease_res.get("usage_id") or "")
                    orch._record_runtime_watchdog_secrets(
                        run, "mail_lease_address", lease_res, tool_args={"site_key": site_key}
                    )
                except Exception as exc:
                    summaries[idx0] = {"case": case_no, "ok": False, "stage": "mail_lease", "error": str(exc)}
                    detail_logs[idx0] = dict(summaries[idx0])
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
                    if password and hasattr(run, "watchdog_runtime_secrets"):
                        run.watchdog_runtime_secrets[f"batch_pw_{run.run_id}_{case_no}"] = password
                except Exception as exc:
                    summaries[idx0] = {"case": case_no, "ok": False, "stage": "password_generate", "error": str(exc)}
                    detail_logs[idx0] = dict(summaries[idx0])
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
                    await orch.docker_mgr.sandbox_rpc(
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
                except Exception as exc:
                    summaries[idx0] = {"case": case_no, "ok": False, "stage": "stage_case_file", "error": str(exc)}
                    detail_logs[idx0] = dict(summaries[idx0])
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
            finally:
                if case_file_name:
                    try:
                        await orch.docker_mgr.sandbox_rpc(
                            "POST",
                            "exec/python",
                            json_body={
                                "session_id": run.run_id,
                                "run_id": run.run_id,
                                "code": f"import os\ntry:\n os.remove({case_file_name!r})\nexcept OSError:\n pass\n",
                                "timeout_sec": 5.0,
                            },
                        )
                    except Exception:
                        pass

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
                case_row["stage"] = str(structured["stage"])[:64]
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

    try:
        if concurrency <= 1:
            for i in range(count):
                await _run_single_case(i)
        else:
            await asyncio.gather(*(_run_single_case(i) for i in range(count)))
    finally:
        # Release temporary batch proxy slots back to docker_mgr pool without touching main active_slot.
        reserved = getattr(orch.docker_mgr, "_reserved_slots", None)
        active_sid = int((getattr(run, "active_slot", None) or {}).get("slot_id") or 0)
        held_sids = {
            int(s.get("slot_id") or 0)
            for s in (getattr(run, "browser_slots", None) or {}).values()
            if isinstance(s, dict)
        }
        if isinstance(reserved, set):
            for sid_num in allocated_slot_ids:
                if sid_num != active_sid and sid_num not in held_sids:
                    reserved.discard(sid_num)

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
        "cases": completed_cases,
    }
    if detail_ev_id:
        out["detail_evidence_id"] = detail_ev_id
        out["hint"] = "完整逐样本 stdout/stderr 已存入 detail_evidence_id，可用 result_read 按需排查失败样本。"
    return out

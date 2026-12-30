"""Watchdog page-context and vault-handle mixin."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .log_utils import log_exception
from .orchestrator_models import (
    ActiveRunState,
    VAULT_CARD_CONTROLLED_FIELDS,
    VAULT_CONTROLLED_FIELDS,
    VAULT_CONTROLLED_TOOLS,
    _find_vault_handles,
    _substitute_vault_handles,
)
from .watchdog import WatchdogScope

_PAYMENT_FIELD_RE = re.compile(r"(?i)(?:cc[-_ ]?num|card[-_ ]?num|cardnumber|cvv|cvc|csc|expir|卡号|安全码|有效期)")


class WatchdogContextMixin:
    def _prepare_watchdog_scope(self, run: ActiveRunState) -> WatchdogScope:
        """Populate and return the run's transient in-memory watchdog placeholder scope."""
        run.watchdog_scope.run_id = run.run_id
        extra: list[tuple[str, str]] = []
        for k, v in run.seen_vault_secrets.items():
            if v:
                extra.append((f"vault:{k}", v))
        for grant in run.vault_handles.values():
            if grant.secret:
                extra.append((f"vault:{grant.entry_id}", grant.secret))
        for k, v in run.watchdog_runtime_secrets.items():
            if v:
                extra.append((k, v))
        known = self.watchdog.collect_known_secrets(extra_pairs=extra)
        run.watchdog_scope.merge_known_secrets(known)
        return run.watchdog_scope

    def _read_sandbox_script_for_gate(self, run_id: str, script_path: str) -> str:
        """Best-effort read of a sandbox script file inside this run's task dirs for gate inspection."""
        clean = str(script_path or "").strip()
        if not clean or ".." in Path(clean).parts:
            return ""
        root = getattr(self.store, "sandbox_root", None)
        if not root:
            return ""
        base_root = Path(root).resolve()
        candidates: list[Path] = []
        if clean.startswith("/sandbox/"):
            candidates.append((base_root / clean.removeprefix("/sandbox/")).resolve())
        else:
            candidates.append((base_root / "tmp" / f"run_{run_id}" / clean.lstrip("/")).resolve())
            candidates.append((base_root / "workspace" / f"run_{run_id}" / clean.lstrip("/")).resolve())
        for cand in candidates:
            try:
                cand.relative_to(base_root)
            except ValueError:
                continue
            if cand.is_file():
                try:
                    return cand.read_text(encoding="utf-8", errors="replace")[:65536]
                except OSError:
                    return ""
        return ""

    def _record_runtime_watchdog_secrets(
        self,
        run: ActiveRunState,
        tool_name: str,
        result: Any,
        *,
        tool_args: dict[str, Any] | None = None,
    ) -> None:
        """Capture transient session secrets and restorable leased emails/OTPs purely in memory."""
        targs = tool_args if isinstance(tool_args, dict) else {}
        extracted = self.watchdog.extract_runtime_secrets_from_tool_result(tool_name, result)
        for idx, (label, val) in enumerate(extracted):
            key = f"{label}:{idx}:{hash(val) & 0xFFFF:x}"
            run.watchdog_runtime_secrets[key] = val
            if len(run.watchdog_runtime_secrets) > 256:
                oldest = next(iter(run.watchdog_runtime_secrets))
                run.watchdog_runtime_secrets.pop(oldest, None)
        registered_any = bool(extracted)
        if tool_name == "mail_lease_address" and isinstance(result, dict):
            email = str(result.get("email") or "").strip()
            raw_sk = str(result.get("site_key") or targs.get("site_key") or "").strip()
            bound_origin = f"site:{raw_sk.lower()}" if raw_sk else ""
            if email and "@" in email:
                if bound_origin:
                    run.leased_email_sites[email.lower()] = bound_origin
                run.watchdog_scope.register_restorable(
                    "EMAIL",
                    email,
                    kind="email",
                    source_trust="trusted_operator",
                    source="mail_lease",
                    bound_origin=bound_origin,
                )
                registered_any = True
        elif tool_name == "mail_list_accounts" and isinstance(result, dict):
            raw_accounts = result.get("accounts")
            if isinstance(raw_accounts, list):
                for item in raw_accounts:
                    if not isinstance(item, dict):
                        continue
                    email = str(item.get("email") or "").strip()
                    if email and "@" in email:
                        run.watchdog_scope.register_restorable(
                            "EMAIL",
                            email,
                            kind="email",
                            source_trust="trusted_operator",
                            source="mail_list",
                        )
                        registered_any = True
        elif tool_name == "mail_list_site_usages" and isinstance(result, dict):
            raw_usages = result.get("usages")
            if isinstance(raw_usages, list):
                for item in raw_usages:
                    if not isinstance(item, dict):
                        continue
                    email = str(item.get("email") or "").strip()
                    if email and "@" in email:
                        run.watchdog_scope.register_restorable(
                            "EMAIL",
                            email,
                            kind="email",
                            source_trust="trusted_operator",
                            source="mail_list",
                        )
                        registered_any = True
        elif tool_name in ("mail_wait_verification", "mail_read_messages") and isinstance(result, dict):
            target_email = str(result.get("email") or targs.get("email") or "").strip().lower()
            bound_origin = run.leased_email_sites.get(target_email, "")
            if target_email and "@" in target_email:
                run.watchdog_scope.register_restorable(
                    "EMAIL",
                    target_email,
                    kind="email",
                    source_trust="trusted_operator",
                    source="mail_lease" if bound_origin else "mail_list",
                    bound_origin=bound_origin,
                )
                registered_any = True
            artifacts = self.watchdog.extract_mail_runtime_artifacts(tool_name, result)
            for code in artifacts.get("codes") or []:
                run.watchdog_scope.register_restorable(
                    "OTP",
                    code,
                    kind="otp",
                    source_trust="trusted_operator",
                    source="mail_code",
                    bound_origin=bound_origin,
                )
                registered_any = True
            if artifacts.get("links"):
                infra_vals = {
                    val
                    for lbl, val in self.watchdog.collect_known_secrets()
                    if val
                    and str(lbl or "").startswith(
                        ("provider:", "proxy:", "notification:", "yescaptcha:", "icloud_prime:")
                    )
                }
                for link_info in artifacts["links"]:
                    link_origin = str(link_info.get("origin") or "").strip()
                    if not link_origin:
                        continue
                    for tok in link_info.get("tokens") or []:
                        if tok in infra_vals:
                            continue
                        run.watchdog_scope.register_restorable(
                            "TOKEN",
                            tok,
                            kind="mail_token",
                            source_trust="trusted_operator",
                            source="mail_token",
                            bound_origin=link_origin,
                        )
                        registered_any = True
                    for em in link_info.get("emails") or []:
                        run.watchdog_scope.register_restorable(
                            "EMAIL",
                            em,
                            kind="email",
                            source_trust="trusted_operator",
                            source="mail_link",
                            bound_origin=link_origin,
                        )
                        registered_any = True
                    for c_val in link_info.get("codes") or []:
                        run.watchdog_scope.register_restorable(
                            "OTP",
                            c_val,
                            kind="otp",
                            source_trust="trusted_operator",
                            source="mail_code",
                            bound_origin=link_origin,
                        )
                        registered_any = True
        if registered_any:
            self._prepare_watchdog_scope(run)

    def _update_watchdog_page_context(
        self,
        run_id: str,
        browser_id: str,
        tool_name: str,
        result: Any,
        *,
        tool_args: dict[str, Any] | None = None,
    ) -> None:
        if tool_name not in (
            "browser_open_session",
            "browser_goto",
            "browser_snapshot",
            "browser_click",
            "browser_drag",
            "browser_type",
            "browser_act_batch",
            "browser_press_key",
            "browser_new_tab",
            "browser_switch_tab",
            "browser_close_tab",
            "browser_wait_for_human",
            "browser_close_session",
        ):
            return
        targs = tool_args if isinstance(tool_args, dict) else {}
        if tool_name == "browser_new_tab" and targs.get("switch") is False:
            # Background tab creation does not change foreground page context.
            return
        key = (run_id, browser_id)
        if tool_name == "browser_close_session":
            self._browser_page_contexts.pop(key, None)
            return
        if tool_name == "browser_wait_for_human":
            # Operator may have navigated manually in noVNC: clear stale element refs & sync frame URL.
            cur = dict(self._browser_page_contexts.get(key) or {})
            cur["elements"] = {}
            cur["has_payment_fields"] = False
            frame = self._browser_frames.get(key)
            if isinstance(frame, dict) and frame.get("url"):
                cur["url"] = str(frame.get("url") or "")
                if frame.get("title"):
                    cur["title"] = str(frame.get("title") or "")[:200]
            self._browser_page_contexts[key] = cur
            return
        if not isinstance(result, dict):
            return
        cur = dict(self._browser_page_contexts.get(key) or {})
        new_url = str(result.get("url") or result.get("current_url") or "").strip()
        if (
            tool_name in ("browser_new_tab", "browser_switch_tab", "browser_close_tab", "browser_open_session")
            or result.get("lightweight") is True
        ):
            # Active tab/session changed or operator used lightweight nav/reload -> always drop
            # stale DOM refs before applying updated metadata.
            cur["elements"] = {}
            cur["has_payment_fields"] = False
        if new_url:
            if new_url != cur.get("url"):
                # Page changed -> clear stale element refs so old refs never spoof new page fields.
                cur["elements"] = {}
                cur["has_payment_fields"] = False
            cur["url"] = new_url
        if result.get("title"):
            cur["title"] = str(result.get("title") or "")[:200]
        raw_elems = result.get("interactive_elements")
        if isinstance(raw_elems, list):
            elem_map: dict[str, dict[str, Any]] = {}
            has_payment_fields = False
            for item in raw_elems:
                if not isinstance(item, dict):
                    continue
                ref = str(item.get("ref") or "").strip()
                sel = str(item.get("selector") or "").strip()
                meta = {
                    "tag": str(item.get("tag") or item.get("role") or ""),
                    "role": str(item.get("role") or ""),
                    "type": str(item.get("type") or ""),
                    "name": str(item.get("name") or ""),
                    "id": str(item.get("id") or ""),
                    "label": str(item.get("label") or ""),
                    "aria_label": str(item.get("aria_label") or ""),
                    "placeholder": str(item.get("placeholder") or ""),
                    "autocomplete": str(item.get("autocomplete") or ""),
                    "text": str(item.get("text") or ""),
                    "href": str(item.get("href") or ""),
                }
                sig = " ".join(meta.values())
                if meta["tag"].lower() in ("input", "") and _PAYMENT_FIELD_RE.search(sig):
                    has_payment_fields = True
                if ref:
                    elem_map[ref] = meta
                    elem_map[ref.lower()] = meta
                    elem_map[f"@{ref}"] = meta
                if sel:
                    elem_map[sel] = meta
            cur["elements"] = elem_map
            cur["has_payment_fields"] = has_payment_fields
        self._browser_page_contexts[key] = cur

    def _get_watchdog_page_context(self, run_id: str, browser_id: str, *, target: str = "") -> dict[str, Any]:
        key = (run_id, browser_id)
        ctx = dict(self._browser_page_contexts.get(key) or {})
        if not ctx.get("url"):
            frame = self._browser_frames.get(key)
            if isinstance(frame, dict) and frame.get("url"):
                ctx["url"] = str(frame.get("url") or "")
                ctx.setdefault("title", str(frame.get("title") or ""))
        if target and isinstance(ctx.get("elements"), dict):
            clean_t = target.strip()
            elem = ctx["elements"].get(clean_t) or ctx["elements"].get(clean_t.lstrip("@")) or ctx["elements"].get(clean_t.lower())
            if isinstance(elem, dict):
                ctx["element"] = elem
        return ctx

    def _collect_redaction_pairs(self, run: ActiveRunState, *, include_mail_otp: bool = False) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(entry_id: str, secret: str) -> None:
            if not secret:
                return
            key = (entry_id, secret)
            if key not in seen:
                seen.add(key)
                out.append(key)

        get_pairs = getattr(self.store, "get_vault_secret_pairs", None)
        if callable(get_pairs):
            try:
                for entry_id, secret in get_pairs():
                    _add(entry_id, secret)
            except Exception as exc:
                log_exception("AgentOrchestrator._collect_redaction_pairs", exc)
        get_prov_pairs = getattr(self.store, "get_provider_secret_pairs", None)
        if callable(get_prov_pairs):
            try:
                for entry_id, secret in get_prov_pairs():
                    _add(entry_id, secret)
            except Exception as exc:
                log_exception("AgentOrchestrator._collect_redaction_pairs.providers", exc)
        for entry_id, secret in run.seen_vault_secrets.items():
            _add(entry_id, secret)
        for grant in run.vault_handles.values():
            if grant.redact and grant.secret:
                _add(grant.entry_id, grant.secret)
        for k, v in (getattr(run, "watchdog_runtime_secrets", None) or {}).items():
            if not v:
                continue
            sk = str(k)
            # Keep mail_code / mail_token out of generic `{{vault:...}}` replacement on tool outputs
            # so Watchdog manages `[OTP_A]` cleanly; still include them for external notifications.
            if not include_mail_otp and sk.startswith(("mail_code:", "mail_token:")):
                continue
            _add(sk, str(v))
        return out

    def _resolve_vault_handles_for_tool(
        self, run: ActiveRunState, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any] | None, list[tuple[str, str]]]:
        handles_in_args = _find_vault_handles(args)
        if not handles_in_args:
            return args, None, []
        if name == "sandbox_run_python":
            return (
                args,
                {
                    "ok": False,
                    "error": (
                        "安全策略禁止将保险库密钥句柄传给 sandbox_run_python（脚本 stdout/stderr 会返回模型上下文）。"
                        "请改用受控凭据提交接口 browser_type 或 protocol_http_request。"
                    ),
                    "error_kind": "vault_tool_not_allowed",
                    "retryable": False,
                },
                [],
            )
        if name not in VAULT_CONTROLLED_TOOLS:
            # Non-submission tools (sandbox_fs, document_propose_archive, task_checkpoint, etc.)
            # keep the opaque handle literal so plaintext never touches disk or archived docs.
            return args, None, []

        # Enforce strict per-tool submission field whitelist BEFORE consuming any single-use handle.
        allowed_fields = VAULT_CONTROLLED_FIELDS.get(name, frozenset())
        card_allowed_fields = VAULT_CARD_CONTROLLED_FIELDS.get(name, frozenset())
        disallowed_keys: list[str] = []
        for field_key, field_val in args.items():
            field_handles = _find_vault_handles(field_val)
            if not field_handles:
                continue
            has_card_handle = any(h.endswith((".card_number}}", ".cvv}}")) for h in field_handles)
            effective_allowed = card_allowed_fields if has_card_handle else allowed_fields
            if field_key not in effective_allowed:
                disallowed_keys.append(str(field_key))
        if disallowed_keys:
            allowed_desc = "、".join(sorted(card_allowed_fields if any(h.endswith((".card_number}}", ".cvv}}")) for h in handles_in_args) else allowed_fields))
            return (
                args,
                {
                    "ok": False,
                    "error": (
                        f"安全策略禁止将保险库密钥句柄填入参数 {', '.join(disallowed_keys)}。"
                        f"{name} 仅允许在 {allowed_desc} 中使用密钥句柄。"
                    ),
                    "error_kind": "vault_field_not_allowed",
                    "retryable": False,
                },
                [],
            )
        if name == "protocol_http_request" and str(args.get("save_to_path") or "").strip():
            return (
                args,
                {
                    "ok": False,
                    "error": "安全策略禁止在携带保险库密钥句柄的 protocol_http_request 中使用 save_to_path（避免响应中回显的敏感凭据落盘）。",
                    "error_kind": "vault_save_to_path_not_allowed",
                    "retryable": False,
                },
                [],
            )

        resolved_map: dict[str, str] = {}
        cvv_used_pairs: list[tuple[str, str]] = []
        for handle in handles_in_args:
            grant = run.vault_handles.get(handle)
            expired = (
                grant is None
                or (grant.scope != "session" and grant.turn_id != run.turn_seq)
                or (grant.remaining_uses is not None and grant.remaining_uses <= 0)
            )
            if expired:
                if grant is not None:
                    run.vault_handles.pop(handle, None)
                renew_tool = "vault_card_cvv" if handle.endswith(".cvv}}") else "vault_reference"
                return (
                    args,
                    {
                        "ok": False,
                        "error": f"密钥句柄 {handle} 未授权、单次授权已使用或已跨轮失效，请重新调用 {renew_tool} 申请审批授权。",
                        "error_kind": "vault_handle_expired",
                        "retryable": False,
                    },
                    [],
                )
            resolved_map[handle] = grant.secret
            if handle.endswith(".cvv}}"):
                cvv_used_pairs.append((grant.entry_id, grant.secret))

        patched = dict(args)
        for field_key in allowed_fields:
            if field_key in patched:
                patched[field_key] = _substitute_vault_handles(patched[field_key], resolved_map)
        for handle in handles_in_args:
            grant = run.vault_handles.get(handle)
            if grant and grant.remaining_uses is not None:
                grant.remaining_uses -= 1
                if grant.remaining_uses <= 0:
                    run.vault_handles.pop(handle, None)
        return patched, None, cvv_used_pairs

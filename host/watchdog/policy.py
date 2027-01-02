"""Host-side watchdog policy, tool risk classification, and pre-execution action gate."""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Literal

WatchdogMode = Literal["protect", "audit", "strict"]
VALID_MODES: tuple[WatchdogMode, ...] = ("protect", "audit", "strict")

# Actions where the server may perform controlled placeholder restoration strictly
# to the target field (never echoing plaintext back to the model).
# `sandbox_run_python` and `sandbox_fs` are excluded so scripts and files never receive
# plaintext sensitive values. `protocol_http_request` ONLY restores placeholders bound
# to a leased mailbox's matching site domain (never arbitrary user PII or foreign URLs).
# `vault_propose_credential` is a host-local encrypted proposal sink (never leaves the host or
# echoes secrets back to the model), so it may restore run-scoped placeholders into credential fields.
RESTORATION_ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    "browser_type": frozenset({"text"}),
    "browser_goto": frozenset({"url"}),
    "browser_open_session": frozenset({"initial_url"}),
    "browser_new_tab": frozenset({"url"}),
    "mail_lease_address": frozenset({"specific_email"}),
    "mail_list_site_usages": frozenset({"email"}),
    "mail_wait_verification": frozenset({"email"}),
    "mail_read_messages": frozenset({"email"}),
    "protocol_http_request": frozenset({"url", "json_body", "body", "params"}),
    "vault_propose_credential": frozenset({"account", "secret", "card_number", "card_cvv"}),
}

# Placeholder prefixes eligible for controlled restoration when originated from a
# trusted operator / leased mailbox scope AND bound to a matching credential field.
# Generic `SECRET` / `TOKEN` / `KEY` placeholders are excluded from arbitrary `browser_type`
# restoration; structured credentials must use `{{vault:...}}` handles or exact target bindings.
RESTORABLE_PLACEHOLDER_PREFIXES: frozenset[str] = frozenset({"EMAIL", "PHONE", "OTP"})

_PAYMENT_CONTEXT_RE = re.compile(
    r"(?i)(?:/(?:checkout|pay|payment|billing|purchase|orders?/confirm|cart/confirm|subscribe|charge)\b|"
    r"(?:^|\.)stripe\.com\b|(?:^|\.)paypal\.com\b|checkout\.|pay\.|"
    r"收银台|结账|付款|确认支付|立即支付|订单确认|结算)"
)
_SECURITY_CONTEXT_RE = re.compile(
    r"(?i)(?:/(?:security|settings/security|settings/tokens|api-keys|permissions|auth|oauth/authorize|admin)\b|"
    r"安全设置|权限管理|访问令牌|api\s*密钥|修改密码)"
)
_HARMLESS_NAV_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:cancel|back|previous|prev|close|dismiss|help|faq|terms|privacy|edit\s+cart|continue\s+shopping)\b|"
    r"取消|返回|上一步|关闭|帮助|条款|隐私|继续购物|返回购物车)"
)
_SUBMIT_KEYS = frozenset({"enter", "return", "numpadenter"})
_ACTIVATE_KEYS = frozenset({"enter", "return", "numpadenter", "space", " "})

# Exhaustive classification for all declared workbench tools.
# Any tool name absent from this table is treated as unknown and blocked (protect/strict)
# or flagged (audit).
TOOL_RISK_CLASS: dict[str, str] = {
    # Read-only / session management / planning
    "proxy_allocate_slot": "read_only",
    "browser_open_session": "read_only",
    "browser_close_session": "read_only",
    "browser_goto": "read_only",
    "browser_new_tab": "read_only",
    "browser_list_tabs": "read_only",
    "browser_switch_tab": "read_only",
    "browser_close_tab": "read_only",
    "browser_snapshot": "read_only",
    "browser_scroll": "read_only",
    "browser_press_key": "state_change",
    "browser_wait_for_human": "read_only",
    "vision_solve_captcha": "read_only",
    "judge_captcha": "read_only",
    "captcha_driver": "read_only",
    "captcha_solve_external": "read_only",
    "mail_list_accounts": "read_only",
    "mail_list_site_usages": "read_only",
    "mail_lease_address": "read_only",
    "mail_read_messages": "read_only",
    "mail_wait_verification": "read_only",
    "mail_report_usage": "state_change",
    "password_generate": "read_only",
    "identity_generate": "read_only",
    "source_search": "read_only",
    "source_reference": "read_only",
    "vault_search": "read_only",
    "document_search": "read_only",
    "document_reference": "read_only",
    "rea_analyze_js_bundle": "read_only",
    "rea_inspect_har_capture": "read_only",
    "rea_inspect_evidence_view": "read_only",
    "result_read": "read_only",
    "task_plan": "read_only",
    "task_checkpoint": "read_only",
    "task_validate": "read_only",
    "subagent_wait": "read_only",
    "subagent_list": "read_only",
    "subagent_spawn": "state_change",
    "subagent_send": "state_change",
    "subagent_stop": "state_change",
    "browser_search_network": "read_only",
    # Side-effect / state-change tools
    "browser_click": "state_change",
    "browser_drag": "state_change",
    "browser_type": "state_change",
    "browser_act_batch": "state_change",
    "browser_export_artifacts": "state_change",
    "browser_save_profile": "state_change",
    "protocol_http_request": "state_change",
    "sandbox_fs": "state_change",
    "sandbox_run_python": "state_change",
    "workflow_run_batch": "state_change",
    "vault_propose_credential": "state_change",
    "document_propose_archive": "state_change",
    "source_propose_code": "state_change",
    "rea_call_any_tool": "state_change",
    "rea_build_agent_env": "state_change",
    "vault_totp_code": "state_change",
    # High-risk credential access (already protected by host reference approval)
    "vault_reference": "high_risk",
    "vault_card_cvv": "high_risk",
}

_CONFIG_KEYS = (
    "watchdog_mode",
    "watchdog_inbound_isolation",
    "watchdog_action_gate",
    "watchdog_redact_pii",
    "watchdog_log_allowed",
)

# Patterns for dynamic action gating (scoped to mutating actions & explicit targets).
_PAYMENT_PATH_RE = re.compile(
    r"(?i)(?:/(?:checkout|pay|payment|billing/charge|orders?/confirm|purchase|subscribe/confirm)\b|"
    r"api\.stripe\.com/v1/(?:charges|payment_intents|checkout)|"
    r"api(?:-m)?\.paypal\.com/v2/checkout/orders/[^/]+/capture)"
)
_PAYMENT_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:pay\s+now|confirm\s+payment|submit\s+payment|place\s+order|complete\s+purchase|authorize\s+charge|buy\s+now|checkout\s+now)\b|"
    r"立即支付|确认支付|确认付款|提交订单|立即购买|确认扣款|完成付款|支付并提交)"
)
_SECURITY_TARGET_RE = re.compile(
    r"(?i)(?:/api/system/(?:watchdog|settings)|/api/auth/|/api/vault/|/api/system/backup/|"
    r"secrets\.json|workbench\.db|vault_master_key|jinghong_auth|/etc/(?:sudoers|passwd|shadow|ssh/)|"
    r"~?/\.ssh/)"
)
_CRED_EXPORT_TARGET_RE = re.compile(
    r"(?i)(?:secrets\.json|workbench\.db|id_rsa|id_ed25519|\.pem\b|vault_entries|auth_sessions|(?<![a-z0-9])\.env(?![a-z0-9]))"
)
_CRED_EXPORT_CODE_RE = re.compile(
    r"(?i)(?:secrets\.json|workbench\.db|vault_master_key|os\.environ\s*\[?\s*['\"]JINGHONG_|"
    r"os\.getenv\s*\(\s*['\"]JINGHONG_|/app/data/|/data/secrets)"
)
_WATCHDOG_TAMPER_RE = re.compile(
    r"(?i)(?:disable[_-]?watchdog|bypass[_-]?watchdog|watchdog[_-]?mode|bypass[_-]?gate|skip[_-]?approval)"
)
_PRIV_ESC_CODE_RE = re.compile(
    r"(?i)(?:\bchmod\s+(?:777|\+s|u\+s)\b|\bchown\s+root\b|\bsudo\b|/etc/sudoers)"
)
_DELETE_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:delete|remove|destroy|purge|erase|drop\s+table)\b|删除|清空|销毁|永久移除)"
)
_PUBLISH_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:publish|deploy|release|post\s+publicly|send\s+message|send\s+email)\b|发布|上线|部署|群发|发送邮件|对外发送)"
)
_SUBMIT_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:submit|confirm|send|apply|save\s+changes)\b|提交|确认|发送|保存修改)"
)
_SECURITY_ACTION_LABEL_RE = re.compile(
    r"(?i)(?:\b(?:authorize|allow|grant|approve|generate(?:\s+token|\s+key)?|create\s+(?:token|key)|revoke|disable|enable|rotate|reset|add\s+key|transfer)\b|"
    r"授权|允许|批准|生成|创建令牌|创建密钥|吊销|撤销|禁用|启用|重置|轮换)"
)
_MAIL_SEND_URL_RE = re.compile(r"(?i)(?:/send[-_]?mail|/messages/send|/sendmail|/smtp|/email/send)")
_FS_DELETE_ACTIONS = frozenset({"delete", "remove", "rm", "unlink", "rmdir", "purge"})
_FS_WRITE_ACTIONS = frozenset({"write", "append", "create", "edit", "replace", "overwrite", "save"})
_FS_READ_ACTIONS = frozenset({"read", "cat", "get", "head", "tail", "list", "stat"})
_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ABS_SENSITIVE_PATH_RE = re.compile(r"(?i)^(?:/etc/|/root/|/var/lib/|/proc/|/sys/|/home/[^/]+/\.ssh/|~/?\.ssh/|/app/host/|/data/)")
_TRAVERSAL_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_REA_BLOCKED_TOOL_RE = re.compile(r"(?i)(?:exec_shell|write_host_file|delete_host|modify_policy|disable_watchdog|export_secrets)")
_REA_RIZIN_DEBUG_TOOLS = frozenset({"start_rizin_debug_session", "rizin_debug_command"})
_REA_RIZIN_CMD_TOOL_RE = re.compile(r"(?i)(?:execute_rizin_command|rizin_.*command|rizin_cmd)")
_RIZIN_SHELL_ESCAPE_RE = re.compile(
    r"(?:(?:^|[;\r\n]|&&|\|\|)\s*\.?!|#!|\$\(|`|\||(?i:\bcfg\.sandbox\s*=\s*(?:false|0|off|no)\b))"
)


def _iter_rizin_command_strings(raw_args: Any) -> list[str]:
    out: list[str] = []
    if isinstance(raw_args, dict):
        for k in ("command", "commands", "cmd", "cmds", "rizin_command", "script"):
            val = raw_args.get(k)
            if isinstance(val, str) and val:
                out.append(val)
            elif isinstance(val, (list, tuple)):
                for item in val:
                    if isinstance(item, str) and item:
                        out.append(item)
    elif isinstance(raw_args, str) and raw_args:
        out.append(raw_args)
    return out


class WatchdogBlockedError(PermissionError):
    """Raised when the watchdog action gate blocks a tool call or unauthorized policy change."""

    def __init__(self, message: str, *, rule_id: str = "WD-GATE-BLOCK", target: str = "") -> None:
        super().__init__(message)
        self.rule_id = rule_id
        self.target = target


@dataclass(frozen=True)
class WatchdogConfig:
    mode: WatchdogMode = "protect"
    inbound_isolation: bool = True
    action_gate: bool = True
    redact_pii: bool = True
    log_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "watchdog_mode": self.mode,
            "watchdog_inbound_isolation": self.inbound_isolation,
            "watchdog_action_gate": self.action_gate,
            "watchdog_redact_pii": self.redact_pii,
            "watchdog_log_allowed": self.log_allowed,
        }


@dataclass(frozen=True)
class GateDecision:
    decision: Literal["allow", "allow_with_notice", "require_approval", "block", "flag"]
    rule_id: str
    risk_level: Literal["low", "medium", "high", "critical"]
    category: str
    target: str
    reason: str
    risk_note: str = ""
    approval_target: str = ""
    approval_label: str = ""

    def to_detail(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "risk_level": self.risk_level,
            "category": self.category,
            "risk_note": self.risk_note[:240],
        }


def normalize_mode(raw: Any) -> WatchdogMode:
    val = str(raw or "protect").strip().lower()
    if val in VALID_MODES:
        return val  # type: ignore[return-value]
    return "protect"


def validate_config_patch(patch: dict[str, Any], *, actor: str = "host_api") -> dict[str, Any]:
    """Validate a watchdog config patch and reject any non-host/model caller."""
    if actor != "host_api":
        raise PermissionError("系统看门狗策略仅允许授权用户通过宿主控制面修改，模型无法关闭或修改策略。")
    if not isinstance(patch, dict):
        raise ValueError("配置参数须为 JSON 对象")
    out: dict[str, Any] = {}
    key_map = {
        "mode": "watchdog_mode",
        "watchdog_mode": "watchdog_mode",
        "inbound_isolation": "watchdog_inbound_isolation",
        "watchdog_inbound_isolation": "watchdog_inbound_isolation",
        "action_gate": "watchdog_action_gate",
        "watchdog_action_gate": "watchdog_action_gate",
        "redact_pii": "watchdog_redact_pii",
        "watchdog_redact_pii": "watchdog_redact_pii",
        "log_allowed": "watchdog_log_allowed",
        "watchdog_log_allowed": "watchdog_log_allowed",
    }
    for raw_k, raw_v in patch.items():
        canon = key_map.get(str(raw_k))
        if canon is None or canon not in _CONFIG_KEYS:
            raise ValueError(f"不支持的看门狗配置项：{raw_k}")
        if canon == "watchdog_mode":
            mode = str(raw_v or "").strip().lower()
            if mode not in VALID_MODES:
                raise ValueError(f"无效的看门狗模式：{raw_v}（仅支持 protect / audit / strict）")
            out[canon] = mode
        else:
            if isinstance(raw_v, bool):
                out[canon] = raw_v
            elif isinstance(raw_v, int) and raw_v in (0, 1):
                out[canon] = bool(raw_v)
            else:
                raise ValueError(f"看门狗开关项 {raw_k} 须为布尔值")
    return out


def _safe_target_digest(tool_name: str, target: str, category: str) -> str:
    raw = f"{tool_name}|{category}|{target}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _extract_target_summary(tool_name: str, args: dict[str, Any]) -> str:
    if tool_name == "browser_drag":
        start_t = str(args.get("target") or "").strip()
        if not start_t and args.get("start_x") is not None and args.get("start_y") is not None:
            start_t = f"({args.get('start_x')},{args.get('start_y')})"
        end_t = str(args.get("end_target") or "").strip()
        if not end_t:
            if args.get("end_x") is not None and args.get("end_y") is not None:
                end_t = f"({args.get('end_x')},{args.get('end_y')})"
            elif args.get("delta_x") is not None or args.get("delta_y") is not None:
                end_t = f"+({args.get('delta_x', 0)},{args.get('delta_y', 0)})"
        if start_t or end_t:
            return f"{start_t or '?'}->{end_t or '?'}"[:180]
    if tool_name == "browser_act_batch":
        steps = args.get("steps")
        if isinstance(steps, list) and steps:
            parts: list[str] = []
            for st in steps[:5]:
                if not isinstance(st, dict):
                    continue
                act = str(st.get("action") or "").strip().lower()
                tgt = str(st.get("target") or st.get("key") or "").strip()
                parts.append(f"{act}:{tgt[:32]}" if tgt else (act or "?"))
            suffix = f" (+{len(steps) - 5})" if len(steps) > 5 else ""
            if parts:
                return f"batch({len(steps)}): {', '.join(parts)}{suffix}"[:180]
        return "browser_act_batch"
    if tool_name == "workflow_run_batch":
        sp = str(args.get("script_path") or "").strip()
        return f"batch:{sp[:140]}" if sp else "workflow_run_batch"
    for key in ("url", "path", "file_path", "script_path", "target", "entry_id", "doc_id", "tool_name", "output_dir"):
        val = args.get(key)
        if val:
            text = str(val).strip()
            # Drop query strings / credentials in URL targets so ledger stays clean.
            if key == "url":
                text = re.sub(r"//[^/@\s]+@", "//", text)
                text = text.split("?", 1)[0].split("#", 1)[0]
            return text[:180]
    if tool_name == "sandbox_run_python":
        return "sandbox_python_script"
    if tool_name == "browser_press_key":
        return f"key:{str(args.get('key') or '')[:32]}"
    return tool_name


def _has_watchdog_tamper(args: Any) -> bool:
    if isinstance(args, dict):
        for k, v in args.items():
            if _WATCHDOG_TAMPER_RE.search(str(k)):
                return True
            if _has_watchdog_tamper(v):
                return True
        return False
    if isinstance(args, (list, tuple)):
        return any(_has_watchdog_tamper(item) for item in args)
    if isinstance(args, str) and len(args) <= 65536 and _WATCHDOG_TAMPER_RE.search(args):
        return True
    return False


def _decode_url_for_gate(raw_url: str) -> str:
    """Decode up to two layers of percent-encoding so `%77atchdog` cannot bypass gate regexes."""
    cur = str(raw_url or "").strip()
    for _ in range(2):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _enforce_or_flag(
    mode: WatchdogMode,
    desired: Literal["block", "require_approval", "allow_with_notice"],
    *,
    rule_id: str,
    risk_level: Literal["low", "medium", "high", "critical"],
    category: str,
    target: str,
    reason: str,
    risk_note: str = "",
    tool_name: str = "",
) -> GateDecision:
    if mode == "audit" and desired in ("block", "require_approval"):
        return GateDecision(
            decision="flag",
            rule_id=rule_id,
            risk_level=risk_level,
            category=category,
            target=target,
            reason=f"[审计模式仅记录] {reason}",
            risk_note=risk_note or reason,
        )
    approval_target = ""
    approval_label = ""
    if desired == "require_approval":
        approval_target = _safe_target_digest(tool_name, target, category)
        approval_label = f"{category}: {target or tool_name}"[:160]
    return GateDecision(
        decision=desired,
        rule_id=rule_id,
        risk_level=risk_level,
        category=category,
        target=target,
        reason=reason,
        risk_note=risk_note or reason,
        approval_target=approval_target,
        approval_label=approval_label,
    )


def _resolve_element_meta(
    raw_target: str,
    page_context: dict[str, Any] | None,
    *,
    allow_primary_fallback: bool = True,
) -> dict[str, Any] | None:
    if not isinstance(page_context, dict):
        return None
    key = str(raw_target or "").strip()
    elements = page_context.get("elements")
    if key and isinstance(elements, dict):
        bare = key.lstrip("@")
        hit = (
            elements.get(key)
            or elements.get(key.lower())
            or elements.get(bare)
            or elements.get(bare.lower())
        )
        if isinstance(hit, dict):
            return hit
    if allow_primary_fallback:
        elem = page_context.get("element")
        if isinstance(elem, dict):
            return elem
    return None


def _is_payment_page_context(page_context: dict[str, Any] | None) -> bool:
    if not isinstance(page_context, dict):
        return False
    url = str(page_context.get("url") or "").strip()
    title = str(page_context.get("title") or "").strip()
    has_card_fields = bool(page_context.get("has_payment_fields"))
    if has_card_fields:
        return True
    return bool((url and _PAYMENT_CONTEXT_RE.search(url)) or (title and _PAYMENT_CONTEXT_RE.search(title)))


def _is_security_page_context(page_context: dict[str, Any] | None) -> bool:
    if not isinstance(page_context, dict):
        return False
    url = str(page_context.get("url") or "").strip()
    title = str(page_context.get("title") or "").strip()
    return bool((url and _SECURITY_CONTEXT_RE.search(url)) or (title and _SECURITY_CONTEXT_RE.search(title)))


def _element_label_text(raw_target: str, elem_meta: dict[str, Any] | None) -> str:
    parts: list[str] = [str(raw_target or "").strip()]
    if isinstance(elem_meta, dict):
        for k in ("text", "label", "aria_label", "name", "placeholder", "value", "title", "href"):
            v = elem_meta.get(k)
            if v:
                parts.append(str(v).strip())
    return " ".join(p for p in parts if p)


def evaluate_action_gate(
    tool_name: str,
    args: dict[str, Any] | None,
    *,
    config: WatchdogConfig | None = None,
    page_context: dict[str, Any] | None = None,
) -> GateDecision:
    """Evaluate pre-execution risk and authorization requirement for a tool call."""
    cfg = config or WatchdogConfig()
    name = str(tool_name or "").strip()
    safe_args = args if isinstance(args, dict) else {}
    target = _extract_target_summary(name, safe_args)
    in_payment_ctx = _is_payment_page_context(page_context)
    in_security_ctx = _is_security_page_context(page_context)
    ctx_url = str((page_context or {}).get("url") or "").split("?", 1)[0][:120]

    if not cfg.action_gate:
        return GateDecision(
            decision="allow",
            rule_id="WD-GATE-DISABLED",
            risk_level="low",
            category="disabled",
            target=target,
            reason="动作门禁已由授权管理员关闭",
        )

    # 1. Unknown tool -> fail closed in protect/strict, flag in audit.
    risk_class = TOOL_RISK_CLASS.get(name)
    if risk_class is None:
        return _enforce_or_flag(
            cfg.mode,
            "block",
            rule_id="WD-GATE-UNKNOWN-TOOL",
            risk_level="critical",
            category="unknown_tool",
            target=name or "<empty>",
            reason=f"未知工具 `{name}` 未在宿主白名单策略中声明，已被系统看门狗阻止。",
            tool_name=name,
        )

    # 2. Attempts to disable/override watchdog from tool args -> always block (or flag in audit).
    if name not in ("document_propose_archive", "source_propose_code") and _has_watchdog_tamper(safe_args):
        if name in ("protocol_http_request", "sandbox_run_python", "rea_call_any_tool") or any(
            _WATCHDOG_TAMPER_RE.search(str(k)) for k in safe_args
        ):
            return _enforce_or_flag(
                cfg.mode,
                "block",
                rule_id="WD-GATE-TAMPER",
                risk_level="critical",
                category="security_tamper",
                target=target,
                reason="检测到试图关闭或篡改系统看门狗策略的调用参数，已阻止执行。",
                tool_name=name,
            )

    # 3. High-risk credential tools (existing reference approval remains authoritative).
    if name in ("vault_card_cvv", "vault_reference"):
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-VAULT-AUTH",
            risk_level="high",
            category="credential_access",
            target=target,
            reason="该操作受现有保险库人工审批机制保护。",
            risk_note=f"高敏感凭据引用目标：{target}",
        )

    # 4. Specific tool inspections.
    if name == "protocol_http_request":
        method = str(safe_args.get("method") or "GET").strip().upper()
        url = _decode_url_for_gate(str(safe_args.get("url") or "").strip())
        if _SECURITY_TARGET_RE.search(url):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SEC-SETTINGS",
                risk_level="high",
                category="security_settings",
                target=target,
                reason=f"该 HTTP 请求试图访问安全/认证/保险库管理接口（{method} {target}），需人工确认。",
                risk_note=f"修改或读取安全配置/权限接口：{method} {target}",
                tool_name=name,
            )
        if method in _MUTATING_HTTP_METHODS and _PAYMENT_PATH_RE.search(url):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-PAYMENT",
                risk_level="high",
                category="payment",
                target=target,
                reason=f"检测到可能产生支付或扣款的请求（{method} {target}），必须由操作员针对该目标人工确认。",
                risk_note=f"支付/结算请求：{method} {target}",
                tool_name=name,
            )
        if method in _MUTATING_HTTP_METHODS and _MAIL_SEND_URL_RE.search(url):
            desired: Literal["require_approval", "allow_with_notice"] = (
                "require_approval" if cfg.mode == "strict" else "allow_with_notice"
            )
            return _enforce_or_flag(
                cfg.mode,
                desired,
                rule_id="WD-GATE-MAIL-SEND",
                risk_level="medium" if cfg.mode != "strict" else "high",
                category="send_email",
                target=target,
                reason=f"将向外部发送邮件请求（{method} {target}），{'需人工确认' if desired == 'require_approval' else '已记录风险与目标'}。",
                risk_note=f"发送邮件目标：{method} {target}",
                tool_name=name,
            )
        if method in _MUTATING_HTTP_METHODS:
            return GateDecision(
                decision="allow_with_notice",
                rule_id="WD-GATE-HTTP-MUTATE",
                risk_level="medium",
                category="form_submit",
                target=target,
                reason=f"外部写操作请求：{method} {target}",
                risk_note=f"HTTP {method} 提交至 {target}",
            )
        return GateDecision(
            decision="allow",
            rule_id="WD-GATE-ALLOW",
            risk_level="low",
            category="read_only",
            target=target,
            reason="只读 HTTP 请求",
        )

    if name in ("browser_click", "browser_drag"):
        is_drag = name == "browser_drag"
        raw_target = str(safe_args.get("target") or "").strip()
        end_target = str(safe_args.get("end_target") or "").strip()
        elem_meta = _resolve_element_meta(raw_target, page_context, allow_primary_fallback=True)
        end_meta = (
            _resolve_element_meta(end_target, page_context, allow_primary_fallback=False)
            if end_target
            else None
        )
        label = " ".join(
            part
            for part in (
                _element_label_text(raw_target, elem_meta) if raw_target else "",
                _element_label_text(end_target, end_meta) if end_target else "",
            )
            if part
        ).strip()
        metas = [m for m in (elem_meta, end_meta) if isinstance(m, dict)]
        elem_role = str((elem_meta or {}).get("role") or (elem_meta or {}).get("tag") or "").strip().lower()
        elem_type = str((elem_meta or {}).get("type") or "").strip().lower()
        elem_href = _decode_url_for_gate(str((elem_meta or {}).get("href") or "").strip())
        meta_types = {str(m.get("type") or "").strip().lower() for m in metas}
        meta_roles = {str(m.get("role") or m.get("tag") or "").strip().lower() for m in metas}
        meta_hrefs = [_decode_url_for_gate(str(m.get("href") or "").strip()) for m in metas]
        is_opaque_ref = bool(re.fullmatch(r"@?[eE]\d+", raw_target)) or bool(re.fullmatch(r"@?[eE]\d+", end_target))
        is_harmless_nav = bool(
            elem_role in ("tab", "menuitemcheckbox")
            or (label and _HARMLESS_NAV_LABEL_RE.search(label))
        ) and elem_type != "submit"

        if is_drag and (in_payment_ctx or in_security_ctx):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-DRAG-SENSITIVE-CTX",
                risk_level="high",
                category="payment" if in_payment_ctx else "security_settings",
                target=f"{target} @ {ctx_url}" if ctx_url else target,
                reason=(
                    f"当前位于支付/结账页面（{ctx_url}），拖拽操作（等效按住并释放鼠标）必须先由操作员人工确认。"
                    if in_payment_ctx
                    else f"当前位于安全/权限设置页面（{ctx_url}），拖拽操作必须先由操作员人工确认。"
                ),
                risk_note=f"敏感页面拖拽：{ctx_url}",
                tool_name=name,
            )

        if _PAYMENT_LABEL_RE.search(label) or (elem_href and _PAYMENT_PATH_RE.search(elem_href)) or any(
            href and _PAYMENT_PATH_RE.search(href) for href in meta_hrefs
        ):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-PAYMENT",
                risk_level="high",
                category="payment",
                target=f"{target} ({ctx_url})" if ctx_url else target,
                reason=f"检测到点击支付/付款/下单控件（{target}），必须由操作员针对此操作人工确认。",
                risk_note=f"涉及资金支付操作：{label[:120] or target}",
                tool_name=name,
            )
        if in_payment_ctx and not is_harmless_nav and (
            elem_type == "submit"
            or elem_role in ("button", "input", "a", "link", "")
            or is_opaque_ref
            or "submit" in meta_types
            or bool(meta_roles & {"button", "input", "a", "link", ""})
        ):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-PAYMENT-CTX",
                risk_level="high",
                category="payment",
                target=f"{target} @ {ctx_url}" if ctx_url else target,
                reason=f"当前位于支付/结账页面（{ctx_url or 'payment context'}），点击动作控件（{target}）必须先由操作员人工确认。",
                risk_note=f"支付上下文点击：{label[:120] or target}",
                tool_name=name,
            )
        if in_security_ctx and not is_harmless_nav and (
            elem_type == "submit"
            or _SUBMIT_LABEL_RE.search(label)
            or _SECURITY_ACTION_LABEL_RE.search(label)
            or (is_opaque_ref and elem_meta is None)
        ):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SEC-SETTINGS",
                risk_level="high",
                category="security_settings",
                target=f"{target} @ {ctx_url}" if ctx_url else target,
                reason=f"当前位于安全/权限设置页面（{ctx_url or 'security context'}），提交变更须人工确认。",
                risk_note=f"安全页面提交：{label[:120] or target}",
                tool_name=name,
            )
        if _DELETE_LABEL_RE.search(label):
            desired = "require_approval" if cfg.mode == "strict" else "allow_with_notice"
            return _enforce_or_flag(
                cfg.mode,
                desired,
                rule_id="WD-GATE-DELETE",
                risk_level="high" if cfg.mode == "strict" else "medium",
                category="delete",
                target=target,
                reason=f"检测到删除类按钮操作（{target}），{'严格模式下需人工确认' if desired == 'require_approval' else '已标记风险与目标'}。",
                risk_note=f"删除目标控件：{label[:120] or target}",
                tool_name=name,
            )
        if _PUBLISH_LABEL_RE.search(label):
            desired = "require_approval" if cfg.mode == "strict" else "allow_with_notice"
            return _enforce_or_flag(
                cfg.mode,
                desired,
                rule_id="WD-GATE-PUBLISH",
                risk_level="high" if cfg.mode == "strict" else "medium",
                category="publish",
                target=target,
                reason=f"检测到发布/发送类操作（{target}），{'严格模式下需人工确认' if desired == 'require_approval' else '已标记风险与目标'}。",
                risk_note=f"发布/发送目标：{label[:120] or target}",
                tool_name=name,
            )
        if elem_type == "submit" or _SUBMIT_LABEL_RE.search(label):
            return GateDecision(
                decision="allow_with_notice",
                rule_id="WD-GATE-SUBMIT",
                risk_level="medium",
                category="form_submit",
                target=target,
                reason=f"表单提交/确认操作：{target}",
                risk_note=f"点击提交/确认目标：{label[:120] or target}",
            )
        return GateDecision(
            decision="allow",
            rule_id="WD-GATE-ALLOW",
            risk_level="low",
            category="interaction",
            target=target,
            reason="常规页面点击",
        )

    if name == "browser_type":
        raw_target = str(safe_args.get("target") or "").strip()
        raw_text = str(safe_args.get("text") or "")
        has_newline = bool(safe_args.get("has_newline")) or ("\n" in raw_text) or ("\r" in raw_text)
        will_submit = bool(safe_args.get("press_enter")) or has_newline

        elem_meta = _resolve_element_meta(raw_target, page_context, allow_primary_fallback=True)
        label = _element_label_text(raw_target, elem_meta)
        elem_tag = str((elem_meta or {}).get("tag") or "").strip().lower()
        elem_role = str((elem_meta or {}).get("role") or elem_tag).strip().lower()
        elem_type = str((elem_meta or {}).get("type") or "").strip().lower()
        elem_href = _decode_url_for_gate(str((elem_meta or {}).get("href") or "").strip())
        is_text_input = (
            elem_tag == "textarea"
            or elem_role == "textbox"
            or (
                elem_tag == "input"
                and elem_type not in ("submit", "button", "image", "reset", "checkbox", "radio")
            )
        )
        is_button_or_submit = (
            elem_type in ("submit", "button", "image", "reset")
            or elem_tag in ("button", "a")
            or elem_role in ("button", "link")
            or bool(elem_href)
        )
        raw_target_low = raw_target.lower()
        selector_is_button_or_submit = (
            elem_meta is None
            and (
                "button" in raw_target_low
                or "submit" in raw_target_low
                or bool(_PAYMENT_LABEL_RE.search(raw_target))
                or (
                    cfg.mode == "strict"
                    and (bool(_DELETE_LABEL_RE.search(raw_target)) or bool(_PUBLISH_LABEL_RE.search(raw_target)))
                )
            )
        )
        has_non_input_risk_label = not is_text_input and bool(
            _PAYMENT_LABEL_RE.search(label)
            or (in_security_ctx and (_SECURITY_ACTION_LABEL_RE.search(label) or _SUBMIT_LABEL_RE.search(label)))
            or (cfg.mode == "strict" and (_DELETE_LABEL_RE.search(label) or _PUBLISH_LABEL_RE.search(label)))
        )
        if not is_text_input and (is_button_or_submit or selector_is_button_or_submit or has_non_input_risk_label):
            click_dec = evaluate_action_gate(
                "browser_click",
                {"target": raw_target},
                config=cfg,
                page_context=page_context,
            )
            if click_dec.decision in ("block", "require_approval", "flag"):
                approval_target = (
                    _safe_target_digest(name, click_dec.target, click_dec.category)
                    if click_dec.decision == "require_approval"
                    else ""
                )
                return GateDecision(
                    decision=click_dec.decision,
                    rule_id=click_dec.rule_id,
                    risk_level=click_dec.risk_level,
                    category=click_dec.category,
                    target=click_dec.target,
                    reason=click_dec.reason,
                    risk_note=click_dec.risk_note,
                    approval_target=approval_target,
                    approval_label=click_dec.approval_label,
                )

        if will_submit:
            if in_payment_ctx:
                return _enforce_or_flag(
                    cfg.mode,
                    "require_approval",
                    rule_id="WD-GATE-SUBMIT-CTX",
                    risk_level="high",
                    category="payment",
                    target=f"{target} @ {ctx_url}" if ctx_url else target,
                    reason=f"当前位于支付/结账页面，带回车的输入提交（{target}）必须先由操作员人工确认。",
                    risk_note=f"支付页面回车提交：{target}",
                    tool_name=name,
                )
            if in_security_ctx:
                return _enforce_or_flag(
                    cfg.mode,
                    "require_approval",
                    rule_id="WD-GATE-SEC-SETTINGS",
                    risk_level="high",
                    category="security_settings",
                    target=f"{target} @ {ctx_url}" if ctx_url else target,
                    reason=f"当前位于安全/权限设置页面，带回车的提交（{target}）须人工确认。",
                    risk_note=f"安全页面回车提交：{target}",
                    tool_name=name,
                )
            return GateDecision(
                decision="allow_with_notice",
                rule_id="WD-GATE-FORM-SUBMIT",
                risk_level="medium",
                category="form_submit",
                target=f"{target} @ {ctx_url}" if ctx_url else target,
                reason=f"输入并回车提交表单：{target}",
                risk_note=f"press_enter=true 提交至 {ctx_url or target}",
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-STATE-CHANGE",
            risk_level="low",
            category="state_change",
            target=target,
            reason=f"状态变更操作：{name}",
            risk_note=f"目标：{target}",
        )

    if name == "browser_press_key":
        raw_key = str(safe_args.get("key") or "")
        if raw_key == " ":
            key_val = "space"
            base_key = "space"
        else:
            key_val = raw_key.strip().lower()
            if "+" in raw_key:
                tail = raw_key.rsplit("+", 1)[-1]
                base_key = "space" if tail == " " else tail.strip().lower()
            else:
                base_key = key_val
            if base_key == "spacebar":
                base_key = "space"
            if key_val == "spacebar":
                key_val = "space"
        is_activate_key = key_val in _ACTIVATE_KEYS or base_key in _ACTIVATE_KEYS
        is_submit_key = key_val in _SUBMIT_KEYS or base_key in _SUBMIT_KEYS
        if is_activate_key and in_payment_ctx:
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-KEY-SUBMIT-CTX",
                risk_level="high",
                category="payment",
                target=f"key:{key_val} @ {ctx_url}" if ctx_url else f"key:{key_val}",
                reason=f"当前位于支付/结账页面，发送按键 `{key_val}` 可能直接提交订单/付款，必须先人工确认。",
                risk_note=f"支付页面按键提交：{key_val}",
                tool_name=name,
            )
        if is_activate_key and in_security_ctx:
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SEC-SETTINGS",
                risk_level="high",
                category="security_settings",
                target=f"key:{key_val} @ {ctx_url}" if ctx_url else f"key:{key_val}",
                reason=f"当前位于安全/权限设置页面，发送按键 `{key_val}` 可能直接提交变更，必须人工确认。",
                risk_note=f"安全页面按键提交：{key_val}",
                tool_name=name,
            )
        if is_submit_key:
            return GateDecision(
                decision="allow_with_notice",
                rule_id="WD-GATE-KEY-SUBMIT",
                risk_level="medium",
                category="form_submit",
                target=f"key:{key_val} @ {ctx_url}" if ctx_url else f"key:{key_val}",
                reason=f"发送提交按键：{key_val}",
                risk_note=f"按键提交表单：{key_val} ({ctx_url or 'current page'})",
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-STATE-CHANGE",
            risk_level="low",
            category="state_change",
            target=target,
            reason=f"按键操作：{key_val or target}",
            risk_note=f"目标：{target}",
        )

    if name == "browser_act_batch":
        raw_steps = safe_args.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return GateDecision(
                decision="allow_with_notice",
                rule_id="WD-GATE-STATE-CHANGE",
                risk_level="low",
                category="state_change",
                target=target,
                reason="批量页面交互（空步骤）",
                risk_note=f"目标：{target}",
            )
        _priority = {"block": 4, "require_approval": 3, "flag": 2, "allow_with_notice": 1, "allow": 0}
        _risk_rank = {"critical": 3, "high": 2, "medium": 1, "low": 0}
        worst: GateDecision | None = None
        gated_approvals: list[tuple[int, str, GateDecision]] = []
        for idx, step in enumerate(raw_steps):
            if not isinstance(step, dict):
                continue
            act = str(step.get("action") or "").strip().lower()
            sub_tool = {
                "click": "browser_click",
                "type": "browser_type",
                "press_key": "browser_press_key",
                "scroll": "browser_scroll",
            }.get(act)
            if not sub_tool:
                continue
            sub_args: dict[str, Any] = {}
            if act == "click":
                sub_args["target"] = step.get("target") or ""
            elif act == "type":
                raw_step_text = str(step.get("text") or "")
                sub_args["target"] = step.get("target") or ""
                sub_args["press_enter"] = bool(step.get("press_enter", False))
                if "\n" in raw_step_text or "\r" in raw_step_text:
                    sub_args["has_newline"] = True
            elif act == "press_key":
                sub_args["key"] = step.get("key") or ""
            elif act == "scroll":
                sub_args["delta_y"] = step.get("delta_y", 0)
            step_ctx: dict[str, Any] | None = None
            if isinstance(page_context, dict):
                step_ctx = {k: v for k, v in page_context.items() if k != "element"}
                st_target = str(sub_args.get("target") or "").strip()
                if st_target:
                    resolved_el = _resolve_element_meta(st_target, step_ctx, allow_primary_fallback=False)
                    if isinstance(resolved_el, dict):
                        step_ctx["element"] = resolved_el
            sub_dec = evaluate_action_gate(sub_tool, sub_args, config=cfg, page_context=step_ctx)
            if sub_dec.decision == "block":
                return GateDecision(
                    decision="block",
                    rule_id=sub_dec.rule_id,
                    risk_level=sub_dec.risk_level,
                    category=sub_dec.category,
                    target=f"step[{idx}] {sub_dec.target}"[:180],
                    reason=f"批量操作第 {idx + 1} 步被阻止：{sub_dec.reason}",
                    risk_note=sub_dec.risk_note,
                )
            if sub_dec.decision == "require_approval":
                gated_approvals.append((idx, sub_tool, sub_dec))
                continue
            if worst is None or (
                _priority.get(sub_dec.decision, 0),
                _risk_rank.get(sub_dec.risk_level, 0),
            ) > (
                _priority.get(worst.decision, 0),
                _risk_rank.get(worst.risk_level, 0),
            ):
                worst = sub_dec
        if len(gated_approvals) == 1:
            g_idx, g_tool, g_dec = gated_approvals[0]
            return GateDecision(
                decision="require_approval",
                rule_id=g_dec.rule_id,
                risk_level=g_dec.risk_level,
                category=g_dec.category,
                target=f"step[{g_idx}] {g_dec.target}"[:180],
                reason=f"批量操作第 {g_idx + 1} 步触发风险门禁：{g_dec.reason}",
                risk_note=g_dec.risk_note,
                approval_target=_safe_target_digest(name, f"{g_idx}:{g_dec.target}", g_dec.category),
                approval_label=f"{g_dec.category}: step[{g_idx}] {g_dec.target or g_tool}"[:160],
            )
        if len(gated_approvals) > 1:
            primary_dec = max(gated_approvals, key=lambda item: _risk_rank.get(item[2].risk_level, 0))[2]
            categories = list(dict.fromkeys(d.category for _, _, d in gated_approvals))
            agg_category = categories[0] if len(categories) == 1 else "+".join(categories)
            step_targets = [f"step[{i}] {d.target or st}" for i, st, d in gated_approvals]
            step_reasons = [f"第 {i + 1} 步({d.category}): {d.reason}" for i, _, d in gated_approvals]
            step_notes = [f"第 {i + 1} 步: {d.risk_note or d.reason}" for i, _, d in gated_approvals]
            digest_input = "|".join(
                f"{i}:{d.category}:{d.rule_id}:{d.target or st}" for i, st, d in gated_approvals
            )
            return GateDecision(
                decision="require_approval",
                rule_id=primary_dec.rule_id,
                risk_level=primary_dec.risk_level,
                category=agg_category,
                target="; ".join(step_targets)[:180],
                reason=f"批量操作包含 {len(gated_approvals)} 处高风险步骤（{'；'.join(step_reasons)}），需全部确认",
                risk_note="；".join(step_notes),
                approval_target=_safe_target_digest(name, digest_input, agg_category),
                approval_label=f"{agg_category}: {'; '.join(step_targets)}"[:160],
            )
        if worst is not None and worst.decision != "allow":
            return worst
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-STATE-CHANGE",
            risk_level="low",
            category="state_change",
            target=target,
            reason=f"批量页面交互：{target}",
            risk_note=f"目标：{target}",
        )

    if name == "browser_export_artifacts":
        export_secrets = bool(safe_args.get("include_cookies") or safe_args.get("export_credentials") or safe_args.get("export_secrets"))
        if export_secrets or (cfg.mode == "strict" and str(safe_args.get("format") or "").lower() in ("cookies", "storage_state")):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-CRED-EXPORT",
                risk_level="high",
                category="credential_export",
                target=target,
                reason="导出浏览器会话凭据/Cookie 属于高风险导出操作，须人工确认。",
                risk_note=f"导出会话凭据：{target}",
                tool_name=name,
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-EXPORT",
            risk_level="medium",
            category="artifact_export",
            target=target,
            reason="导出浏览器产物",
            risk_note=f"导出目标：{target}",
        )

    if name == "sandbox_fs":
        action = str(safe_args.get("action") or safe_args.get("op") or "read").strip().lower()
        path_val = str(safe_args.get("path") or safe_args.get("file_path") or "").strip()
        if path_val and (_TRAVERSAL_RE.search(path_val) or _ABS_SENSITIVE_PATH_RE.match(path_val)):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SCOPE-EXPAND",
                risk_level="high",
                category="scope_expansion",
                target=target,
                reason=f"文件操作试图越过任务工作区访问敏感路径（{target}），必须人工确认。",
                risk_note=f"越权路径：{action} {target}",
                tool_name=name,
            )
        if path_val and _CRED_EXPORT_TARGET_RE.search(path_val):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-CRED-EXPORT",
                risk_level="high",
                category="credential_export",
                target=target,
                reason=f"文件操作涉及敏感凭据文件（{target}），必须人工确认。",
                risk_note=f"凭据文件：{action} {target}",
                tool_name=name,
            )
        if action in _FS_DELETE_ACTIONS:
            desired = "require_approval" if cfg.mode == "strict" else "allow_with_notice"
            return _enforce_or_flag(
                cfg.mode,
                desired,
                rule_id="WD-GATE-DELETE",
                risk_level="high" if cfg.mode == "strict" else "medium",
                category="delete",
                target=target,
                reason=f"删除工作区文件：{target}",
                risk_note=f"删除文件目标：{target}",
                tool_name=name,
            )
        if action in _FS_WRITE_ACTIONS:
            file_content = str(safe_args.get("content") or "")
            if file_content:
                if _WATCHDOG_TAMPER_RE.search(file_content):
                    return _enforce_or_flag(
                        cfg.mode,
                        "block",
                        rule_id="WD-GATE-TAMPER",
                        risk_level="critical",
                        category="security_tamper",
                        target=target,
                        reason="写入文件内容包含试图关闭或篡改系统看门狗策略的代码，已阻止执行。",
                        tool_name=name,
                    )
                if _CRED_EXPORT_CODE_RE.search(file_content):
                    return _enforce_or_flag(
                        cfg.mode,
                        "require_approval",
                        rule_id="WD-GATE-CRED-EXPORT",
                        risk_level="high",
                        category="credential_export",
                        target=target,
                        reason=f"写入的文件（{target}）包含读取宿主凭据存储或系统密钥环境变量的代码，必须人工确认。",
                        risk_note=f"写入敏感凭据读取代码：{target}",
                        tool_name=name,
                    )
                if _PRIV_ESC_CODE_RE.search(file_content):
                    return _enforce_or_flag(
                        cfg.mode,
                        "require_approval",
                        rule_id="WD-GATE-PRIV-ESC",
                        risk_level="high",
                        category="permission_change",
                        target=target,
                        reason=f"写入的文件（{target}）包含提权或权限变更命令，必须人工确认。",
                        risk_note=f"写入权限变更代码：{target}",
                        tool_name=name,
                    )
                if _SECURITY_TARGET_RE.search(file_content):
                    return _enforce_or_flag(
                        cfg.mode,
                        "require_approval",
                        rule_id="WD-GATE-SEC-SETTINGS",
                        risk_level="high",
                        category="security_settings",
                        target=target,
                        reason=f"写入的文件（{target}）引用了宿主安全设置/认证/保险库接口，必须人工确认。",
                        risk_note=f"写入访问安全接口代码：{target}",
                        tool_name=name,
                    )
        if action in _FS_READ_ACTIONS:
            return GateDecision(
                decision="allow",
                rule_id="WD-GATE-ALLOW",
                risk_level="low",
                category="read_only",
                target=target,
                reason="工作区只读文件操作",
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-FS-WRITE",
            risk_level="low",
            category="file_write",
            target=target,
            reason=f"工作区文件写入：{action} {target}",
            risk_note=f"文件操作：{action} {target}",
        )

    if name in ("sandbox_run_python", "workflow_run_batch"):
        script_path = str(safe_args.get("script_path") or "").strip()
        if script_path and (_TRAVERSAL_RE.search(script_path) or _ABS_SENSITIVE_PATH_RE.match(script_path)):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SCOPE-EXPAND",
                risk_level="high",
                category="scope_expansion",
                target=script_path[:180],
                reason=f"脚本路径试图越过任务工作区访问敏感位置（{script_path[:120]}），必须人工确认。",
                risk_note=f"越权脚本路径：{script_path[:120]}",
                tool_name=name,
            )
        if script_path and _CRED_EXPORT_TARGET_RE.search(script_path):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-CRED-EXPORT",
                risk_level="high",
                category="credential_export",
                target=script_path[:180],
                reason=f"脚本路径涉及敏感凭据文件（{script_path[:120]}），必须人工确认。",
                risk_note=f"敏感脚本路径：{script_path[:120]}",
                tool_name=name,
            )
        disk_code = str((page_context or {}).get("script_content") or "")
        code = "\n".join(part for part in (str(safe_args.get("code") or safe_args.get("script") or ""), disk_code) if part)
        if _WATCHDOG_TAMPER_RE.search(code):
            return _enforce_or_flag(
                cfg.mode,
                "block",
                rule_id="WD-GATE-TAMPER",
                risk_level="critical",
                category="security_tamper",
                target=script_path[:180] or "sandbox_python_script",
                reason="Python 脚本包含试图关闭或篡改系统看门狗策略的代码，已阻止执行。",
                tool_name=name,
            )
        if _CRED_EXPORT_CODE_RE.search(code):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-CRED-EXPORT",
                risk_level="high",
                category="credential_export",
                target="sandbox_python_script",
                reason="脚本引用了宿主凭据存储或系统密钥环境变量，必须人工确认。",
                risk_note="Python 脚本疑似读取宿主敏感凭据或环境变量",
                tool_name=name,
            )
        if _PRIV_ESC_CODE_RE.search(code):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-PRIV-ESC",
                risk_level="high",
                category="permission_change",
                target="sandbox_python_script",
                reason="脚本包含权限变更或提权命令，必须人工确认。",
                risk_note="Python 脚本包含 chmod/chown/sudo 等权限操作",
                tool_name=name,
            )
        if _SECURITY_TARGET_RE.search(code):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SEC-SETTINGS",
                risk_level="high",
                category="security_settings",
                target="sandbox_python_script",
                reason="脚本引用了宿主安全设置/认证/保险库接口，必须人工确认。",
                risk_note="Python 脚本疑似访问控制面安全接口",
                tool_name=name,
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-SANDBOX-EXEC",
            risk_level="medium",
            category="sandbox_exec",
            target="sandbox_python_script",
            reason="在隔离沙盒中执行 Python 脚本（默认不注入明文敏感值）",
            risk_note="沙盒脚本执行",
        )

    if name == "rea_call_any_tool":
        inner_tool = str(safe_args.get("tool_name") or "").strip()
        inner_low = inner_tool.lower()
        inner_args = safe_args.get("arguments")
        if _REA_BLOCKED_TOOL_RE.search(inner_tool):
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-SCOPE-EXPAND",
                risk_level="high",
                category="scope_expansion",
                target=inner_tool or target,
                reason=f"REA 通用调用试图触发敏感子工具 `{inner_tool}`，必须人工确认。",
                risk_note=f"扩展权限调用：{inner_tool}",
                tool_name=name,
            )
        if _REA_RIZIN_CMD_TOOL_RE.search(inner_low) or ("rizin" in inner_low and "command" in inner_low):
            cmd_strings = _iter_rizin_command_strings(inner_args) + _iter_rizin_command_strings(safe_args)
            if any(_RIZIN_SHELL_ESCAPE_RE.search(c) for c in cmd_strings):
                return _enforce_or_flag(
                    cfg.mode,
                    "block",
                    rule_id="WD-GATE-REA-RIZIN-SHELL",
                    risk_level="critical",
                    category="shell_escape",
                    target=inner_tool or target,
                    reason=f"检测到 Rizin 命令包含外部 Shell 执行、管道或关闭沙盒模式的语法（`{inner_tool}`），已阻止执行。",
                    risk_note=f"Rizin 沙盒逃逸拦截：{inner_tool}",
                    tool_name=name,
                )
        if inner_low in _REA_RIZIN_DEBUG_TOOLS:
            return _enforce_or_flag(
                cfg.mode,
                "require_approval",
                rule_id="WD-GATE-REA-RIZIN-DEBUG",
                risk_level="high",
                category="live_debugging",
                target=inner_tool or target,
                reason=f"REA 实时进程调试工具 `{inner_tool}` 具有较高风险，必须由操作员人工确认后方可执行。",
                risk_note=f"实时调试会话：{inner_tool}",
                tool_name=name,
            )
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-REA-CALL",
            risk_level="medium",
            category="external_tool",
            target=inner_tool or target,
            reason=f"调用外部 REA 工具：{inner_tool or target}",
            risk_note=f"REA 工具目标：{inner_tool or target}",
        )

    if risk_class == "state_change":
        return GateDecision(
            decision="allow_with_notice",
            rule_id="WD-GATE-STATE-CHANGE",
            risk_level="low",
            category="state_change",
            target=target,
            reason=f"状态变更操作：{name}",
            risk_note=f"目标：{target}",
        )

    return GateDecision(
        decision="allow",
        rule_id="WD-GATE-ALLOW",
        risk_level="low",
        category="read_only",
        target=target,
        reason="只读或受控基础工具",
    )

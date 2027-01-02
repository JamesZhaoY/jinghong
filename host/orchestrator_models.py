"""Shared data models, constants, and pure helpers for the agent orchestrator."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .bank_card import passes_luhn
from .budget import BudgetLimits, resolve_context_window
from .failure_guard import RepeatFailureGuard
from .watchdog import WatchdogScope
from .watchdog.detectors import _WATCHDOG_PLACEHOLDER_RE, is_placeholder_token
from .workflow_governor import WorkflowGovernor


_INTERNAL_PROMPT_RE = re.compile(r"^\[(?:熔断|恢复信息|系统|内部|提示|人工接管)")
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[，。！？；,;!?\n()（）]+|\b(?:and|but)\s+(?=(?:don['’]?t|do\s+not|never|no\s+need|avoid|without)\b))",
    re.IGNORECASE,
)
_CLAUSE_NEGATION_RE = re.compile(
    r"(?:不要|不用|别|勿|无需|无须|不必|禁止|不需要|不用去|先不|暂不|不再|拒绝|算了|取消|免得|停止"
    r"|不(?:保存|存入|写入|归档|提交|交付|导出|入库|写|存)"
    r"|\bdon['’]?t\b|\bdo\s+not\b|\bnever\b|\bno\s+need\b|\bskip\b|\bstop\b|\bwithout\b|\bnot\s+to\b|\bavoid\b)",
    re.IGNORECASE,
)
_WRITE_VERB_RE = re.compile(
    r"(?:保存|存入|写入|归档|提交|交付|导出|入库|\b(?:save|archive|submit|deliver|store|persist)\b)",
    re.IGNORECASE,
)
_DOC_NOUN_RE = re.compile(r"(?:文档|报告|手册|指南|文档库|知识库|归档|\bdocs?\b|\bdocument(?:ation)?\b|\breport\b|\bwiki\b|\barchive\b)", re.IGNORECASE)
_SOURCE_NOUN_RE = re.compile(r"(?:源码|源代码|源码管理|源码库|代码库|脚本|程序|\.py\b|\.sh\b|\bsource\s*code\b|\bsource\s*library\b|\bscript\b|\bcode\s*library\b)", re.IGNORECASE)

# Verb + noun write intent (NO bare nouns so read-only queries like "查一下源码管理" never unlock writes!)
_DOC_WRITE_INTENT_RE = re.compile(
    r"(?:归档|写文档|存文档|保存文档|写入文档|提交文档|交付文档|导出文档|文档入库|更新文档"
    r"|写报告|存报告|保存报告|交付报告|导出报告|写交付|交付文件|交付物"
    r"|(?:保存|存入|写入|归档|提交|交付|导出|入库|沉淀|存到|放到|整理成|写成|更新|补充).{0,18}(?:文档|报告|手册|指南|文档库|知识库|文档提案)"
    r"|(?:文档|报告|文档库|知识库|文档提案).{0,14}(?:保存|存入|写入|归档|提交|交付|导出|入库|更新)"
    r"|\b(?:archive|save|write|submit|deliver|export|store|update)\b.{0,28}\b(?:doc|docs|document|documentation|report|wiki|kb|markdown|document\s+proposal)\b)",
    re.IGNORECASE,
)
_SOURCE_WRITE_INTENT_RE = re.compile(
    r"(?:交付源码|保存源码|写入源码|写回源码|覆盖源码|提交源码|存源码|导出源码|源码入库|更新源码"
    r"|交付代码|保存代码|写入代码|写回代码|覆盖代码|提交代码|存代码|导出代码|代码入库|更新代码"
    r"|交付脚本|保存脚本|写入脚本|写回脚本|覆盖脚本|提交脚本|存脚本|导出脚本|脚本入库|更新脚本|写交付|交付文件|交付物|交付程序"
    r"|(?:保存|存入|写入|写回|覆盖|同步|上传|归档|提交|交付|导出|入库|存到|放到|整理成|封装成|输出为|更新).{0,18}(?:源码|源代码|源码管理|源码库|代码库|脚本|代码|程序|\.py|\.sh)"
    r"|(?:源码|源代码|源码管理|源码库|代码库|脚本|程序).{0,14}(?:保存|存入|写入|写回|覆盖|同步|上传|归档|提交|交付|导出|入库|存到|放到|更新)"
    r"|\b(?:save|deliver|submit|archive|export|store|put|persist|write|update|overwrite|push)\b.{0,28}\b(?:source\s*code|source\s*library|source\s*management|script\s*file|deliverable|code\s*library|reusable\s*script)\b"
    r"|\b(?:save|deliver|submit|archive|export|store|persist|update)\b.{0,20}\bscript\b)",
    re.IGNORECASE,
)
_ASSISTANT_DOC_OFFER_RE = re.compile(
    r"(?:(?:是否|要不要|需要我|可以帮您|帮您|帮你|为您|为你|要我|是否需要|要不要我).{0,18}(?:保存|写入|归档|提交|存入|入库).{0,12}(?:文档|报告|文档库|知识库)"
    r"|(?:保存|写入|归档|提交|入库).{0,10}(?:文档|报告|文档库|知识库).{0,10}[？?吗呢]"
    r"|\b(?:would you like|want me to|shall i|should i|can i)\b.{0,24}\b(?:save|archive|write|submit|store)\b.{0,24}\b(?:doc|docs|document|documentation|report|document\s+library)\b)",
    re.IGNORECASE,
)
_ASSISTANT_SOURCE_OFFER_RE = re.compile(
    r"(?:(?:是否|要不要|需要我|可以帮您|帮您|帮你|为您|为你|要我|是否需要|要不要我).{0,18}(?:保存|写入|提交|交付|存入|入库).{0,12}(?:源码|源代码|脚本|代码|源码管理|源码库)"
    r"|(?:保存|写入|提交|交付|入库).{0,10}(?:源码|源代码|脚本|代码|源码管理|源码库).{0,10}[？?吗呢]"
    r"|\b(?:would you like|want me to|shall i|should i|can i)\b.{0,24}\b(?:save|deliver|submit|store|write)\b.{0,24}\b(?:source\s*code|script|source\s*library|source\s*management)\b)",
    re.IGNORECASE,
)
_CONTENT_CONSTRAINT_RE = re.compile(
    r"(?:(?:不要|不用|别|勿|禁止|不能|不可).{0,16}(?:在|把|往|进|到).{0,12}(?:文档|报告|手册|指南|源码|源代码|脚本|代码|程序)[里中内]"
    r"|(?:文档|报告|手册|指南|源码|源代码|脚本|代码|程序)[里中内].{0,8}(?:不要|不用|别|勿|禁止|不能|不可)"
    r"|(?:不要|不用|别|勿|禁止|不能|不可).{0,10}(?:包含|硬编码|写入|放|留存|暴露|泄露).{0,16}(?:密码|密钥|凭据|敏感|明文|本地.{0,4}路径|token|secret|key|password|credential)"
    r"|\b(?:don['’]?t|do\s+not|never|avoid|without)\b.{0,30}\b(?:in|inside|into)\s+(?:the\s+)?(?:doc|docs|document|report|script|source\s*code|code)\b"
    r"|\b(?:don['’]?t|do\s+not|never|avoid|without)\b.{0,24}\b(?:include|hardcode|put|embed|store|leak|expose)\b.{0,24}\b(?:secrets?|passwords?|keys?|tokens?|credentials?|plaintext)\b)",
    re.IGNORECASE,
)
_AFFIRMATIVE_REPLY_RE = re.compile(
    r"^(?:好(?:的|呀|啊)?|可以|行|是(?:的)?|要|需要|保存|写入|归档|提交|入库|确认|同意|帮我保存|帮我归档|帮我写入|存吧|写吧|提交吧"
    r"|ok|okay|yes|yep|sure|please|go\s+ahead|save(?:\s+it)?|archive(?:\s+it)?|do\s+it)[!！。.,，\s]*$",
    re.IGNORECASE,
)
_SPLIT_PART_RE = re.compile(
    r"(?:(?:part|chunk|seg|section)[_\s-]*[2-9]|(?:下篇|续篇|第二部分|第2部分|第二份|后半部分))",
    re.IGNORECASE,
)


def _strip_untrusted_user_suffixes(raw: str) -> str:
    """Remove appended manual-reference and uploaded-attachment blocks before intent inspection."""
    text = raw or ""
    for marker in ("\n\n[操作员手动引用]", "\n\n[用户上传附件]", "\n\n[附件数据", "[附件数据"):
        at = text.find(marker)
        if at >= 0:
            text = text[:at]
    cleaned = text.strip()
    if cleaned.startswith("[操作员运行中插话纠偏]"):
        cleaned = cleaned[len("[操作员运行中插话纠偏]") :].strip()
    return cleaned


def _operator_requested_write(run: "ActiveRunState", kind: str) -> bool:
    """Return True iff the operator explicitly requested writing/saving docs or source code
    and has not subsequently retracted that instruction.

    If `run.messages` has no real operator turns (e.g. unit tests invoking `_execute_tool`
    directly on a fresh run state), returns True to preserve direct tool testability.
    """
    msgs = list(getattr(run, "messages", None) or [])
    if not msgs:
        return True
    user_turns: list[tuple[int, str]] = []
    for idx, msg in enumerate(msgs):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        cleaned = _strip_untrusted_user_suffixes(str(msg.get("content") or ""))
        if not cleaned or _INTERNAL_PROMPT_RE.match(cleaned):
            continue
        user_turns.append((idx, cleaned))

    if not user_turns:
        return False

    intent_re = _SOURCE_WRITE_INTENT_RE if kind == "source_code" else _DOC_WRITE_INTENT_RE
    noun_re = _SOURCE_NOUN_RE if kind == "source_code" else _DOC_NOUN_RE
    offer_re = _ASSISTANT_SOURCE_OFFER_RE if kind == "source_code" else _ASSISTANT_DOC_OFFER_RE

    allowed = False
    for idx, text in user_turns:
        for clause in _CLAUSE_SPLIT_RE.split(text):
            c = clause.strip()
            if not c:
                continue
            has_intent = bool(intent_re.search(c))
            has_noun = bool(noun_re.search(c))
            has_write_verb = bool(_WRITE_VERB_RE.search(c))
            neg_match = _CLAUSE_NEGATION_RE.search(c)
            is_content_constraint = bool(_CONTENT_CONSTRAINT_RE.search(c))
            if neg_match and not is_content_constraint and (has_intent or has_noun or (allowed and has_write_verb)):
                # Explicit negation / retraction in this clause vetoes write permission.
                allowed = False
                continue
            if has_intent and not (neg_match and not is_content_constraint):
                allowed = True
        if _AFFIRMATIVE_REPLY_RE.match(text):
            for prev in range(idx - 1, -1, -1):
                pm = msgs[prev]
                if not isinstance(pm, dict):
                    continue
                if pm.get("role") == "assistant":
                    acontent = str(pm.get("content") or "")
                    if offer_re.search(acontent):
                        allowed = True
                    break
    return allowed

_URL_INLINE_RE = re.compile(r"https?://[^\s<>\"'）)】\]，。！？；：]+", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"(?is)<think>.*?</think>")
_THINK_UNCLOSED_RE = re.compile(r"(?is)<think>.*$")
_ZH_FILLER_PREFIX_RE = re.compile(
    r"^(?:请帮我|麻烦帮我|帮忙|请您|请你|帮我|麻烦|我想让你|我想要|我想|能否|能不能|可以|请|试着|尝试|直接|立刻|马上)[，,、:\s]*"
)
_EN_FILLER_PREFIX_RE = re.compile(
    r"^(?:please\s+|could you\s+|can you\s+|help me(?:\s+to)?\s+|i want(?:\s+you)?\s+to\s+)+",
    re.IGNORECASE,
)
_TITLE_LABEL_PREFIX_RE = re.compile(
    r"^(?:(?:默认|推荐|建议|会话)?标题|名称|title|name)\s*[:：\-—]\s*",
    re.IGNORECASE,
)

_VAULT_ENTRY_KINDS = ("account", "api_key", "token", "cookie", "totp", "bank_card")
_DOC_CONFIDENCE_LEVELS = ("low", "medium", "high")
_PLACEHOLDER_SECRET_EXACT = frozenset(
    {
        "redacted",
        "[redacted]",
        "[masked]",
        "masked",
        "placeholder",
        "tbd",
        "todo",
        "n/a",
        "none",
        "null",
        "unknown",
        "changeme",
        "password",
        "your_password",
        "your_api_key",
        "待填写",
        "未设置",
        "已脱敏",
    }
)

_ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>\s]{1,40}>$")
_MASKED_SECRET_RE = re.compile(r"^(?:[\*•·]{3,}|[^\s]{1,6}(?:\*{3,}|•{3,})|[^\s]{6}\.{3}[^\s]{4})$")


def _validate_proposed_secret(secret: str) -> str | None:
    """Reject empty, redacted, vault-handle, watchdog placeholder, masked, or obvious placeholder values before creating a proposal."""
    raw = (secret or "").strip()
    if not raw:
        return "secret 不能为空；请提供需要保存的真实凭据值。"
    if "{{vault:" in raw.lower():
        return "secret 不能是脱敏占位符或保险库句柄（{{vault:...}}），请传入本次实际生成或获取的明文凭据值。"
    if _WATCHDOG_PLACEHOLDER_RE.search(raw) or is_placeholder_token(raw):
        return "secret 包含未还原的看门狗脱敏占位符，已拒绝创建待审核提案；请确认当前会话内存作用域中存在该凭据的真实值或重新获取后再提交。"
    low = raw.lower()
    if low in _PLACEHOLDER_SECRET_EXACT or _ANGLE_PLACEHOLDER_RE.fullmatch(raw) or _MASKED_SECRET_RE.fullmatch(raw):
        return "secret 疑似占位符或脱敏掩码，已拒绝创建待审核提案；请先核实真实凭据值后再提交。"
    return None


def _validate_proposed_account(account: str) -> str | None:
    """Reject unresolved vault handles or watchdog placeholders in proposal account field."""
    raw = (account or "").strip()
    if not raw:
        return None
    if "{{vault:" in raw.lower() or _WATCHDOG_PLACEHOLDER_RE.search(raw) or is_placeholder_token(raw):
        return "account 包含未还原的脱敏占位符，已拒绝创建待审核提案；请确认真实账号/邮箱后再提交。"
    return None


def _trim_display_width(text: str, max_units: int = 34) -> str:
    """Trim text cleanly by visual display width (CJK=2, ASCII=1)."""
    out: list[str] = []
    units = 0
    truncated = False
    for ch in text:
        w = 2 if ord(ch) > 0x7F else 1
        if units + w > max_units:
            truncated = True
            break
        out.append(ch)
        units += w
    res = "".join(out).rstrip(" ,，、:：;；-—_/")
    if truncated:
        # Avoid cutting the last ASCII word right in half if a space is nearby
        if res and res[-1].isascii() and res[-1].isalnum() and " " in res:
            head, tail = res.rsplit(" ", 1)
            if head and len(tail) <= 8:
                res = head.rstrip(" ,，、:：;；-—_/")
        return (res + "…") if res else text[: max(1, max_units // 2)]
    return res


def build_default_run_title(prompt: str) -> str:
    """Build an immediate, clean default conversation title from the user's first message."""
    raw = (prompt or "").strip()
    if raw:
        # Replace raw URLs with concise hostnames so titles stay readable
        def _compact_url(m: re.Match[str]) -> str:
            u = m.group(0)
            try:
                host = (urlsplit(u).hostname or "").strip()
                if host.startswith("www.") and len(host) > 4:
                    host = host[4:]
                return f" {host} " if host else " "
            except Exception:
                return " "

        cleaned = _URL_INLINE_RE.sub(_compact_url, raw)
        cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
        cleaned = cleaned.strip("「」『』《》【】\"'“”‘’`")

        for _ in range(2):
            cand = _ZH_FILLER_PREFIX_RE.sub("", cleaned, count=1).strip()
            if cand != cleaned and len(cand) >= 4:
                cleaned = cand
                continue
            cand_en = _EN_FILLER_PREFIX_RE.sub("", cleaned, count=1).strip()
            if cand_en != cleaned and len(cand_en) >= 4:
                cleaned = cand_en
                continue
            break

        # Keep first sentence/clause if the prompt has multiple long clauses
        first_clause = re.split(r"[。！？!?\n]", cleaned, maxsplit=1)[0].strip()
        if len(first_clause) >= 4:
            cleaned = first_clause

        cleaned = cleaned.strip("，,、:：;；。.!?！？\"'“”‘’` ")
        if cleaned:
            return _trim_display_width(cleaned, max_units=34)

    return f"新任务 {time.strftime('%m-%d %H:%M')}"


def sanitize_generated_title(raw: str) -> str:
    """Sanitize LLM-generated conversation title into a single crisp line."""
    txt = _THINK_BLOCK_RE.sub("", raw or "")
    txt = _THINK_UNCLOSED_RE.sub("", txt).strip()
    if not txt:
        return ""
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    if not lines:
        return ""
    line = lines[0]
    line = re.sub(r"^[\-\*\d\.\)\s#]+", "", line).strip()
    line = _TITLE_LABEL_PREFIX_RE.sub("", line).strip()
    line = line.replace("**", "").replace("__", "").replace("`", "")
    line = re.sub(r"\s{2,}", " ", line).strip()
    for _ in range(3):
        prev = line
        line = line.rstrip("。！？.!?，,；;：: ")
        line = line.strip("「」『』《》【】\"'“”‘’()（） ")
        if line == prev:
            break
    if len(line) < 2:
        return ""
    return _trim_display_width(line, max_units=36)


def _patch_unanswered_tool_calls(messages: list[dict[str, Any]], reason: str) -> list[dict[str, Any]]:
    """Close missing assistant tool responses without replaying uncertain side effects."""
    answered = {
        str(message.get("tool_call_id") or "")
        for message in messages
        if message.get("role") == "tool" and message.get("tool_call_id")
    }
    patched: list[dict[str, Any]] = []
    for message in messages:
        patched.append(message)
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls") or []
        missing = []
        for call in calls:
            call_id = str(call.get("id") or "")
            if not call_id or call_id in answered:
                continue
            tool_name = str(call.get("name") or (call.get("function") or {}).get("name") or "")
            missing.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": tool_name,
                    "content": json.dumps(
                        {
                            "aborted": True,
                            "error_kind": "interrupted_unknown",
                            "retryable": False,
                            "message": reason,
                            "hint": "外部副作用是否已提交未知；先检查当前页面、文件或服务状态，不要直接重放。",
                        },
                        ensure_ascii=False,
                    ),
                }
            )
            answered.add(call_id)
        patched.extend(missing)
    return patched


_CHECKPOINT_SECRET_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|secret|token|cookie|authorization|api[_-]?key|verification_code|"
    r"card[_-]?number|card[_-]?cvv|security[_-]?code|"
    r"(?<![a-z])(?:otp|cvv|cvc|csc|pan|pin)(?![a-z]))"
)


_TRUNCATED_TOOL_FAIL_RE = re.compile(r'"(?:error|aborted)"\s*:\s*(?:true|"[^"]+")|"ok"\s*:\s*false')


def _is_tool_result_ok(result: Any) -> bool:
    if isinstance(result, dict):
        if result.get("error") or result.get("ok") is False or result.get("aborted"):
            return False
    return True


def _successful_tool_call_ids(events: list[dict[str, Any]]) -> set[str]:
    successful: set[str] = set()
    for event in events:
        if event.get("kind") != "tool_end" or event.get("skipped") or event.get("repeat_failure"):
            continue
        call_id = str(event.get("tool_call_id") or "")
        if not call_id:
            continue
        if "ok" in event:
            if event.get("ok") is True:
                successful.add(call_id)
            continue
        raw_preview = str(event.get("result_preview") or "").strip()
        try:
            result = json.loads(raw_preview or "{}")
        except (TypeError, ValueError):
            # Legacy >1200-char truncated preview: avoid dropping valid long tool outputs
            # unless the prefix clearly reports an error/abort/ok:false marker.
            if raw_preview and not _TRUNCATED_TOOL_FAIL_RE.search(raw_preview[:400]):
                successful.add(call_id)
            continue
        if not _is_tool_result_ok(result):
            continue
        successful.add(call_id)
    return successful


def _sanitize_checkpoint_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, dict):
        return {
            str(key)[:120]: _sanitize_checkpoint_value(item, depth=depth + 1)
            for key, item in value.items()
            if not _CHECKPOINT_SECRET_KEY_RE.search(str(key))
        }
    if isinstance(value, list):
        return [_sanitize_checkpoint_value(item, depth=depth + 1) for item in value[:100]]
    if isinstance(value, str):
        text = value[:2000]
        text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1[redacted]", text)
        text = re.sub(r"(?i)((?:api[_-]?key|access[_-]?token|token|password|passwd|secret|otp)=)[^&\s\"']+", r"\1[redacted]", text)
        text = re.sub(r"(?i)(//[^/\s:@]+:)[^@\s/]+(@)", r"\1[redacted]\2", text)
        text = re.sub(r"\bsk-[A-Za-z0-9._\-]{8,}", "[redacted]", text)
        text = re.sub(r"(?i)(?:(?<![a-z])otp(?![a-z])|verification\s*code|验证码)\s*[:=：为是 ]+\d{4,8}", "[redacted]", text)
        text = re.sub(
            r"(?i)(?:(?<![a-z])(?:cvv|cvc|csc)(?![a-z])|security[_\s-]*code|安全码)\s*[:=：为是 ]+\d{3,4}(?!\d)",
            "[redacted]",
            text,
        )
        # Formatted PANs (4-4-4-4..7 and Amex 4-6-5) plus Luhn-valid bare 13-19 digit PAN runs
        text = re.sub(r"(?<!\d)(?:\d{4}[\s-]){3}\d{1,7}(?!\d)", "[redacted]", text)
        text = re.sub(r"(?<!\d)3[47]\d{2}[\s-]\d{6}[\s-]\d{5}(?!\d)", "[redacted]", text)
        text = re.sub(
            r"(?<!\d)(\d{13,19})(?!\d)",
            lambda m: "[redacted]" if passes_luhn(m.group(1)) else m.group(0),
            text,
        )
        return text
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


SESSION_KEY_SEP = "::"


def normalize_browser_id(browser_id: str | None) -> str:
    raw = (browser_id or "").strip()
    if not raw or raw.lower() == "default":
        return "default"
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_-")[:20]
    return cleaned or "default"


def make_browser_session_key(run_id: str, browser_id: str | None = "") -> str:
    """Encode `(run_id, browser_id)` into collision-free `<run_id>::<browser_id>`.

    Because `:` never appears in normalized `run_id` or `browser_id`, a legacy `run_id`
    containing `__` (e.g. `run_legacy__case1::default`) can NEVER collide with another
    task's named browser (`run_legacy::case1`).
    """
    rid = (run_id or "").strip() or "default"
    bid = normalize_browser_id(browser_id)
    return f"{rid}{SESSION_KEY_SEP}{bid}"


def parse_browser_session_key(session_key: str | None) -> tuple[str, str]:
    """Decode `<run_id>::<browser_id>` into `(run_id, browser_id)`; never splits on `__`."""
    raw = (session_key or "").strip()
    if not raw:
        return "default", "default"
    if SESSION_KEY_SEP in raw:
        left, right = raw.split(SESSION_KEY_SEP, 1)
        return (left.strip() or "default"), normalize_browser_id(right)
    return raw, "default"


VAULT_HANDLE_RE = re.compile(r"\{\{vault:((?:vault|cred)_[A-Za-z0-9_-]+(?:\.(?:card_number|cvv))?)\}\}")
VAULT_CONTROLLED_TOOLS = frozenset({"browser_type", "protocol_http_request"})
VAULT_CONTROLLED_FIELDS: dict[str, frozenset[str]] = {
    "browser_type": frozenset({"text"}),
    "protocol_http_request": frozenset({"headers", "body", "json_body", "cookies"}),
}
VAULT_CARD_CONTROLLED_FIELDS: dict[str, frozenset[str]] = {
    "browser_type": frozenset({"text"}),
    "protocol_http_request": frozenset({"headers", "body", "json_body"}),
}
REFERENCE_APPROVAL_TIMEOUT_SEC = 900.0


def _scrub_cvv_values(
    value: Any,
    cvv_pairs: list[tuple[str, str]],
    *,
    scrub_ints: bool = False,
) -> Any:
    """Boundary-aware scrubbing of call-scoped/page-scoped CVV codes from string leaves, dict keys, and optional JSON ints."""
    if not cvv_pairs:
        return value
    compiled: list[tuple[re.Pattern[str], str, str, str]] = []
    for entry_id, cvv in cvv_pairs:
        clean = str(cvv or "").strip()
        if not clean:
            continue
        token = f"{{{{vault:{entry_id}.cvv}}}}" if entry_id else "{{vault:redacted}}"
        b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")
        compiled.append((re.compile(rf"(?<!\d){re.escape(clean)}(?!\d)"), b64, token, clean))
    if not compiled:
        return value

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            out = node
            for pat, b64, token, _clean in compiled:
                out = pat.sub(token, out)
                if len(b64) >= 4 and b64 in out:
                    out = out.replace(b64, token)
            return out
        if scrub_ints and isinstance(node, int) and not isinstance(node, bool):
            s = str(node)
            for _pat, _b64, token, clean in compiled:
                if s == clean:
                    return token
            return node
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, dict):
            return {(_walk(k) if isinstance(k, str) else k): _walk(v) for k, v in node.items()}
        return node

    return _walk(value)


def _scrub_contextual_cvv_text(text: str, cvvs: list[str]) -> str:
    """Scrub proposed CVV codes when echoed near CVV/security-code labels in model text."""
    if not text or not cvvs:
        return text
    out = text
    for cvv in cvvs:
        clean = str(cvv or "").strip()
        if not (clean.isascii() and clean.isdigit() and 3 <= len(clean) <= 4):
            continue
        out = re.sub(
            rf"(?i)((?:cvv|cvc|csc|security[_\s-]*code|安全码)\s*[:=：为是 ]*)(?<!\d){re.escape(clean)}(?!\d)",
            r"\1{{vault:redacted}}",
            out,
        )
    return out


def _mask_typed_snapshot_target(res: Any, target_str: str) -> Any:
    """Ensure interactive_elements[*].value on a vault-typed target is never echoed back."""
    if not isinstance(res, dict) or not isinstance(res.get("interactive_elements"), list):
        return res
    norm_ref = target_str.strip().lstrip("@")
    changed = False
    new_els: list[Any] = []
    for el in res["interactive_elements"]:
        if isinstance(el, dict):
            el_ref = str(el.get("ref") or "").strip().lstrip("@")
            el_sel = str(el.get("selector") or "").strip()
            matched = (norm_ref and el_ref and el_ref == norm_ref) or (target_str and el_sel and el_sel == target_str)
            if matched and el.get("value"):
                new_els.append({**el, "value": "[masked]"})
                changed = True
                continue
        new_els.append(el)
    return {**res, "interactive_elements": new_els} if changed else res


@dataclass
class VaultHandleGrant:
    handle: str
    entry_id: str
    secret: str = field(repr=False)
    scope: str  # "once" | "operator-picked" | "session"
    turn_id: int
    remaining_uses: int | None = None
    redact: bool = True


def _find_vault_handles(value: Any) -> list[str]:
    """Collect unique `{{vault:...}}` handles present anywhere in a nested argument structure."""
    found: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, str):
            for match in VAULT_HANDLE_RE.finditer(node):
                tok = match.group(0)
                if tok not in found:
                    found.append(tok)
        elif isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(value)
    return found


def _substitute_vault_handles(value: Any, handles: dict[str, str]) -> Any:
    """Replace `{{vault:vault_x}}` placeholders in a tool's arguments in place of a copy.

    Runs on the copy the dispatcher already owns, right before a controlled tool uses it, so the
    plaintext never reaches the model context, the event log, or the persisted transcript.
    """
    if isinstance(value, str):
        return VAULT_HANDLE_RE.sub(lambda m: handles.get(m.group(0), m.group(0)), value)
    if isinstance(value, dict):
        return {k: _substitute_vault_handles(v, handles) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_vault_handles(v, handles) for v in value]
    return value


@dataclass
class ActiveRunState:
    run_id: str
    title: str
    provider_id: str
    reasoning_effort: str = ""
    reasoning_effort_override: bool = False
    status: str = "running"  # running | waiting_for_human | completed | stopped | error
    folder_id: str = ""
    # Lead + teammate subagent orchestration. A teammate is an in-memory child run driven
    # by the same agent loop with its own context; it is never persisted, never listed as
    # an operator session, and shares the Lead run's sandbox scope so it can inspect the
    # artifacts the Lead downloaded.
    is_subagent: bool = False
    parent_run_id: str = ""
    subagent_name: str = ""
    subagent_role: str = ""
    subagent_description: str = ""
    system_prompt_override: str = ""
    tool_allowlist: frozenset[str] | None = None
    sandbox_scope_run_id: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    active_slot: dict[str, Any] = field(default_factory=dict)
    browser_slots: dict[str, dict[str, Any]] = field(default_factory=dict)
    proxy_slots: dict[str, dict[str, Any]] = field(default_factory=dict)
    human_resume_event: asyncio.Event = field(default_factory=asyncio.Event)
    human_note: str = field(default="", repr=False)
    human_response: dict[str, Any] = field(default_factory=dict, repr=False)
    pending_hitl_secret: bool = False
    manual_takeover_requested: bool = False
    manual_takeover_browser_id: str = "default"
    manual_takeover_reason: str = ""
    stop_requested: bool = False
    stop_emitted: bool = False
    stop_reason: str = ""
    deleted: bool = False
    title_user_customized: bool = False
    active_tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    task: asyncio.Task[Any] | None = None
    title_task: asyncio.Task[Any] | None = None
    started_at: float = field(default_factory=time.time)
    last_event_at: float = field(default_factory=time.time)
    last_persisted_at: float = 0.0
    # Set once per run after a finish_reason=length turn has been retried with a chunked-write
    # instruction. Without it the retry could itself truncate and loop forever.
    truncation_retried: bool = False
    site_memory_digest_cache: str = ""
    site_memory_prompt_fingerprint: str = ""
    # Token accounting across every LLM turn of this run. `usage` normalizes the four
    # protocols' differing field names; `calls` counts completed turns.
    usage_totals: dict[str, Any] = field(
        default_factory=lambda: {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "calls": 0,
            "last_turn_prompt_tokens": 0,
            "context_window": 0,
            "context_window_estimated": True,
            "estimated_cost_usd": None,
        }
    )
    budget_limits: BudgetLimits = field(default_factory=BudgetLimits)
    budget_token_baseline: int = 0
    budget_cost_baseline: float = 0.0
    turn_cost_usd: float = 0.0
    turn_cost_priced: bool = False
    finishing: bool = False
    reference_pick_kinds: dict[str, str] = field(default_factory=dict)
    # Operator mid-run steering messages queued while the run is executing; drained into
    # `run.messages` right before the next LLM step without stopping or losing live state.
    steer_queue: list[dict[str, Any]] = field(default_factory=list)
    # Counts identical failed calls so a wall the model keeps walking into stops costing
    # another full turn. Scoped per run, not per orchestrator: two conversations that
    # fail the same way are separate problems.
    failure_guard: RepeatFailureGuard = field(default_factory=RepeatFailureGuard)
    workflow_governor: WorkflowGovernor = field(default_factory=WorkflowGovernor)
    # Incremental context-estimation & orchestration performance bookkeeping (transient, in-memory).
    messages_revision: int = 0
    last_fit_sig: tuple[Any, ...] = field(default_factory=tuple, repr=False)
    last_compact_check_sig: tuple[Any, ...] = field(default_factory=tuple, repr=False)
    last_compact_est_tokens: int = 0
    msg_token_cache: dict[int, tuple[tuple[Any, ...], int]] = field(default_factory=dict, repr=False)
    unlocked_tool_groups: set[str] = field(default_factory=set, repr=False)
    pre_completion_gate_retried: bool = False
    persisted_messages_sig: tuple[int, int] = field(default_factory=lambda: (-1, -1), repr=False)
    last_persisted_event_seq: int = -1
    last_persisted_exec_seq: int = -1
    last_persisted_status: str = ""
    exec_event_seq: int = 0
    msg_persist_json_cache: dict[int, tuple[int, str]] = field(default_factory=dict, repr=False)
    ev_persist_json_cache: dict[int, str] = field(default_factory=dict, repr=False)
    perf_metrics: dict[str, Any] = field(
        default_factory=lambda: {
            "dag": {
                "batches": 0,
                "nodes": 0,
                "max_concurrency": 0,
                "peak_concurrency": 0,
                "total_queue_wait_ms": 0.0,
                "max_queue_wait_ms": 0.0,
                "total_run_ms": 0.0,
                "last_batch": None,
            },
            "context_estimate": {"count": 0, "cache_hits": 0, "total_ms": 0.0, "max_ms": 0.0},
            "context_compact": {"count": 0, "total_ms": 0.0, "max_ms": 0.0},
            "evidence_persist": {"count": 0, "total_ms": 0.0, "max_ms": 0.0},
            "persist_wait": {"count": 0, "total_ms": 0.0, "max_ms": 0.0},
            "llm_ttft": {"count": 0, "total_ms": 0.0, "min_ms": None, "max_ms": 0.0, "last_ms": None},
        }
    )
    # Background persistence bookkeeping (see AgentOrchestrator._persist_run).
    persist_inflight: bool = False
    persist_dirty: bool = False
    persist_future: asyncio.Future[Any] | None = None
    last_persist_ok: bool = True
    last_persist_error: str = ""
    persist_retry_task: asyncio.Task[Any] | None = None
    defer_event_io: bool = False
    deferred_broadcasts: list[dict[str, Any]] = field(default_factory=list, repr=False)
    checkpoint: dict[str, Any] = field(default_factory=dict)
    workflow_plan: dict[str, Any] = field(default_factory=dict)
    context_compaction: dict[str, Any] = field(default_factory=dict)
    analysis_mode: str = "auto"
    selected_evidence: list[str] = field(default_factory=list)
    evidence_context: str = ""
    observed_max_prompt_tokens: int = 0
    observed_model_id: str = ""
    site_memory_doc_ids: set[str] = field(default_factory=set)
    event_seq: int = 0
    tools_executed: bool = False
    watchdog_scope: WatchdogScope = field(default_factory=WatchdogScope, repr=False)
    watchdog_runtime_secrets: dict[str, str] = field(default_factory=dict, repr=False)
    leased_email_sites: dict[str, str] = field(default_factory=dict, repr=False)
    validation_passed: bool = False
    execution_id: str = ""
    policy: str = "standard"
    permissions: list[str] = field(default_factory=list)
    validation_rules: list[dict[str, Any]] = field(default_factory=list)
    skill_context: str = ""
    execution_events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    validation_attempted: bool = False
    # `document_reference` / `vault_reference` are read-only but expose archived material
    # (and, for the vault, a real secret) to the model. Autonomous calls need an explicit
    # operator grant: "once" covers this call, "session" covers the rest of the run.
    reference_grants: set[tuple[str, str]] = field(default_factory=set)
    pending_reference: dict[str, Any] = field(default_factory=dict)
    reference_decision: asyncio.Event = field(default_factory=asyncio.Event)
    reference_outcome: dict[str, Any] = field(default_factory=dict)
    # Monotonic user-turn counter so turn-scoped / single-use handles expire across turns.
    turn_seq: int = 0
    # Targets the operator picked by hand for the next turn, keyed by reference id.
    reference_picks: dict[str, str] = field(default_factory=dict)
    # Scoped vault grants keyed by handle (`{{vault:vault_xxx}}`). Lives only in memory:
    # never persisted, never sent to the model, and pruned on single-use exhaustion or turn change.
    vault_handles: dict[str, VaultHandleGrant] = field(default_factory=dict)
    # Secrets touched during this run (entry_id -> plaintext), kept strictly in memory so tool
    # outputs and events are redacted even after a single-use handle has been consumed.
    seen_vault_secrets: dict[str, str] = field(default_factory=dict)
    reference_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    plan_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    compaction_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def sandbox_scope_id(self) -> str:
        """Run id that owns this run's sandbox folders (the Lead id for teammate subagents)."""
        return self.sandbox_scope_run_id or self.run_id


# Results above this size are retained instead of inlined into the model's context.
TOOL_RESULT_INLINE_LIMIT = 18000

# Minimum seconds between background persistence passes of a live run. A long run
# serializes to several megabytes, so write frequency — not write size — is what the
# debounce controls; human-facing events bypass it and flush immediately.
PERSIST_DEBOUNCE_SECONDS = 1.0

# Character budget for the message history sent to the model each turn. Roughly 4 chars per
# token, so this is about 150k tokens. It is the conservative fallback used when the active
# model is unknown or unlisted in MODEL_CONTEXT_WINDOWS; `_fit_context` derives a tighter
# per-model budget from the table below whenever the model is recognised.
CONTEXT_CHAR_BUDGET = 600_000

# When over budget, compress old tool results down to at most this many characters before
# replacing them with a retained-evidence reference.
CONTEXT_COMPRESS_KEEP_CHARS = 1200

# Fraction of the model's real context window that the raw message history may occupy. The
# remaining headroom absorbs the system prompt, tool schemas, and the model's own output.
CONTEXT_BUDGET_HEADROOM = 0.6

# Approximate chars-per-token for mixed English/CJK chat history. Deliberately conservative.
CONTEXT_CHARS_PER_TOKEN = 4

# Maximum number of concurrent proxy slots. Each slot is an isolated egress IP / cookie jar,
# so two sessions sharing one slot would corrupt IP-bound state (e.g. `cf_clearance`).
MAX_SLOTS = max(1, int(os.environ.get("JINGHONG_MAX_SLOTS", "16") or "16"))
MAX_STEER_CONTENT_LEN = 4000
MAX_STEER_QUEUE_SIZE = 8
MAX_BROWSER_PREVIEW_CACHE = 24
MAX_BROWSER_PREVIEW_BYTES = 600_000


def context_char_budget_for_model(model: str, explicit_window: int = 0) -> int:
    """Derive the per-turn character budget from the model's real context window.

    Falls back to the conservative module default when the model id is empty or unmatched,
    so an unrecognised provider never gets a *larger* budget than the old fixed constant.
    """
    window, estimated = resolve_context_window(model, explicit_window=explicit_window)
    if not estimated:
        return int(window * CONTEXT_CHARS_PER_TOKEN * CONTEXT_BUDGET_HEADROOM)
    return CONTEXT_CHAR_BUDGET

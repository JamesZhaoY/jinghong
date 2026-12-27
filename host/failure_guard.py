"""Repeat-failure circuit breaker for tool calls.

A model that hits a hard wall (a 403, an unsolvable challenge, a bad endpoint) tends
to retry the same call with a rewritten comment or a fresh tool_call id. Each retry
costs a full turn of tokens and produces nothing new. This module fingerprints each
failed tool call — tool name, normalized arguments, error class — and reports when
the *same* failure has repeated, so the orchestrator can stop feeding the loop.

Design notes:

* Fingerprints compare inputs, not prose. Rewritten summaries, changed timestamps and
  new tool_call ids do not count as progress, matching how a human reviewer would read
  the transcript.
* Success on the same fingerprint clears its counter: a flaky tool that finally works
  is not held against the run.
* Only exact fingerprint matches trip. A different variant of the same failure (e.g. a
  different route or different arguments) is not suppressed; it stays visible so the
  model can still explore.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Iterable

# Per-call bookkeeping, not inputs. Dropping these keeps a rewritten retry on the same
# fingerprint. `browser_id` is deliberately kept: a different instance is a real change.
_DROP_KEYS = {"_depends_on", "_join", "tool_call_id", "step", "ts", "timestamp"}


def _canonical_args(arguments: dict[str, Any] | None) -> str:
    """Stable JSON for an argument dict, independent of key order and bookkeeping keys."""
    try:
        clean = {k: v for k, v in (arguments or {}).items() if k not in _DROP_KEYS}
        return json.dumps(clean, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return repr(arguments)


def fingerprint(tool: str, arguments: dict[str, Any] | None) -> str:
    digest = hashlib.sha1(f"{tool}\n{_canonical_args(arguments)}".encode("utf-8")).hexdigest()
    return digest[:16]


def error_class(result: Any) -> str:
    """Classify a tool result into a coarse failure family.

    Uses structured error markers first (`error`, `ok=False`, `aborted`), plus semantic
    failure fields returned by sandbox/protocol/mail/REA tools (`is_error`, `timed_out`,
    non-zero `exit_code`, `protocol_supported=False`, `mail_wait_verification` miss,
    unsolved captcha) so silent failures cannot reset circuit-breaker streaks.
    """
    if not isinstance(result, dict):
        return "unknown"
    failed = bool(result.get("error")) or result.get("ok") is False or bool(result.get("aborted"))
    if not failed:
        if result.get("is_error") is True:
            return "rea_error"
        if result.get("timed_out") is True:
            if result.get("ok") is True and ("running" in result or isinstance(result.get("agents"), list)):
                return ""
            return "timeout"
        exit_code = result.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            return "nonzero_exit"
        if result.get("protocol_supported") is False:
            return "protocol_blocked"
        if result.get("found") is False and "email" in result:
            return "mail_not_found"
        if result.get("solved") is False:
            return str(result.get("reason") or "captcha_unsolved").strip() or "captcha_unsolved"
        return ""  # not a failure
    kind = str(result.get("error_kind") or result.get("reason") or "").strip()
    if kind:
        return kind
    if result.get("aborted"):
        return "aborted"
    message = str(result.get("error") or result.get("message") or result.get("reason") or "").strip().lower()
    for marker in ("403", "401", "404", "429", "500", "502", "503", "timeout", "captcha"):
        if marker in message:
            return marker
    return "error"


def _normalize_script_key(raw: Any) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/sandbox/"):
        text = text[len("/sandbox/") :]
    elif text.startswith("sandbox/"):
        text = text[len("sandbox/") :]
    parts = [p for p in text.lstrip("/").split("/") if p and p != "."]
    if len(parts) >= 2 and parts[0] in ("tmp", "workspace", "artifacts") and parts[1].startswith("run_"):
        parts = parts[2:]
        if len(parts) >= 2 and parts[0] == "browsers":
            parts = parts[2:]
    elif parts and parts[0] in ("tmp", "workspace", "artifacts"):
        parts = parts[1:]
    return "/".join(parts)


def _normalize_guard_bid(raw: Any) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(raw or "").strip())
    cleaned = cleaned.strip("_-")[:20]
    return cleaned if cleaned and cleaned.lower() != "default" else "default"


def _script_paths_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return a == b or a.endswith(f"/{b}") or b.endswith(f"/{a}")


@dataclass
class FailureRecord:
    count: int = 0
    first_at: float = 0.0
    last_at: float = 0.0
    tool: str = ""
    kind: str = ""
    sample: str = ""
    browser_id: str = "default"
    script_path: str = ""


@dataclass
class BreakerVerdict:
    """What the orchestrator should do with one finished call."""

    tripped: bool
    count: int
    threshold: int
    kind: str
    tool: str
    hint: str = ""

    def as_payload(self) -> dict[str, Any]:
        return {
            "error": (
                f"同一调用连续失败 {self.count} 次（{self.tool} · {self.kind}），"
                "输入完全相同，已停止继续重试。"
            ),
            "error_kind": "repeat_failure",
            "duplicate_of": self.kind,
            "attempts": self.count,
            "retryable": False,
            "hint": self.hint,
        }


_STALL_BOOKKEEPING_TOOLS = frozenset(
    {"task_plan", "task_checkpoint", "task_validate", "result_read"}
)

_GLOBAL_PIVOT_HINT = (
    "当前路线已连续多步无进展；建议用 task_plan 修订计划并将阻塞步骤标记为 blocked，切换备选路线或请求人工介入。"
)


class RepeatFailureGuard:
    """Per-run counter of identical failed calls plus strategy-stall detection."""

    def __init__(
        self,
        *,
        threshold: int = 3,
        window_sec: float = 1800.0,
        tool_stall_threshold: int = 4,
        global_stall_threshold: int = 5,
    ) -> None:
        self.threshold = max(2, int(threshold))
        self.window_sec = max(60.0, float(window_sec))
        self.tool_stall_threshold = max(3, int(tool_stall_threshold))
        self.global_stall_threshold = max(4, int(global_stall_threshold))
        self._records: dict[str, FailureRecord] = {}
        self._suppressed: dict[str, int] = {}
        self._tool_streaks: dict[str, int] = {}
        self._tool_fail_ts: dict[str, float] = {}
        self._tool_recent_kinds: dict[str, list[str]] = {}
        self._global_fail_streak: int = 0
        self._global_fail_ts: float = 0.0
        self._global_recent_kinds: list[str] = []
        self._last_stall_at: dict[str, int] = {}

    # -- recording ---------------------------------------------------------

    def observe(self, tool: str, arguments: dict[str, Any] | None, result: Any) -> BreakerVerdict:
        """Record one completed call and decide whether the loop should be cut.

        A successful call clears the counter for its fingerprint; a failure increments it.
        Records older than `window_sec` are treated as a fresh start, so a long run is not
        punished for failures that happened hours ago.
        """
        args_dict = arguments if isinstance(arguments, dict) else {}
        fp = fingerprint(tool, arguments)
        kind = (
            ""
            if (
                tool == "subagent_wait"
                and isinstance(result, dict)
                and result.get("ok") is True
                and not result.get("error")
                and not result.get("aborted")
            )
            else error_class(result)
        )
        if not kind:
            self._records.pop(fp, None)
            self._suppressed.pop(fp, None)
            # Propagate environment/code mutations so legitimate retries after fixing a script,
            # rotating a proxy slot, or completing human takeover are never blocked for 30 min.
            if tool == "sandbox_fs":
                act = str(args_dict.get("action") or args_dict.get("op") or "").strip().lower()
                if act in {"write", "append", "delete", "remove", "move", "rename"}:
                    self.invalidate_script_path(str(args_dict.get("path") or ""))
                    if isinstance(result, dict) and result.get("path"):
                        self.invalidate_script_path(str(result.get("path") or ""))
            elif tool == "protocol_http_request" and str(args_dict.get("save_to_path") or "").strip():
                self.invalidate_script_path(str(args_dict.get("save_to_path") or ""))
            elif tool == "proxy_allocate_slot":
                self.invalidate_for_proxy_rotation(str(args_dict.get("browser_id") or ""))
            elif tool == "browser_wait_for_human" and isinstance(result, dict) and result.get("resumed_by_human"):
                self.reset_transient_blocks(browser_id=str(args_dict.get("browser_id") or ""))

            if tool in _STALL_BOOKKEEPING_TOOLS:
                self._tool_streaks.pop(tool, None)
                self._tool_fail_ts.pop(tool, None)
                self._tool_recent_kinds.pop(tool, None)
                self._last_stall_at.pop(tool, None)
            else:
                self._tool_streaks.clear()
                self._tool_fail_ts.clear()
                self._tool_recent_kinds.clear()
                self._last_stall_at.clear()
                self._global_fail_streak = 0
                self._global_fail_ts = 0.0
                self._global_recent_kinds.clear()
            return BreakerVerdict(False, 0, self.threshold, "", tool)

        now = time.time()
        prev_tool_ts = self._tool_fail_ts.get(tool, 0.0)
        if prev_tool_ts and now - prev_tool_ts > self.window_sec:
            self._tool_streaks.pop(tool, None)
            self._tool_recent_kinds.pop(tool, None)
            self._last_stall_at.pop(tool, None)
        if self._global_fail_ts and now - self._global_fail_ts > self.window_sec:
            self._global_fail_streak = 0
            self._global_recent_kinds.clear()
            self._last_stall_at.pop("__global__", None)

        self._tool_streaks[tool] = self._tool_streaks.get(tool, 0) + 1
        self._tool_fail_ts[tool] = now
        self._global_fail_streak += 1
        self._global_fail_ts = now
        recent = self._tool_recent_kinds.setdefault(tool, [])
        recent.append(kind)
        if len(recent) > 6:
            del recent[:-6]
        self._global_recent_kinds.append(kind)
        if len(self._global_recent_kinds) > 6:
            del self._global_recent_kinds[:-6]

        record = self._records.get(fp)
        if record is None or now - record.last_at > self.window_sec:
            record = FailureRecord(count=0, first_at=now, tool=tool, kind=kind)
        record.count += 1
        record.last_at = now
        record.kind = kind
        record.browser_id = _normalize_guard_bid(args_dict.get("browser_id"))
        if tool == "sandbox_run_python":
            record.script_path = _normalize_script_key(args_dict.get("script_path"))
        try:
            record.sample = json.dumps(result, ensure_ascii=False)[:400]
        except (TypeError, ValueError):
            record.sample = str(result)[:400]
        self._records[fp] = record

        if record.count < self.threshold:
            return BreakerVerdict(False, record.count, self.threshold, kind, tool)

        self._suppressed[fp] = record.count
        return BreakerVerdict(
            tripped=True,
            count=record.count,
            threshold=self.threshold,
            kind=kind,
            tool=tool,
            hint=(
                "这一步已经用完全相同的参数反复失败。不要再用相同输入重试："
                "换一条路线（不同接口/选择器/代理槽位）、换一组参数，"
                "或者先把阻塞点写成结论并调用 browser_wait_for_human。"
            ),
        )

    # -- targeted invalidation & turn lifecycle ----------------------------

    def invalidate_script_path(self, raw_path: str) -> int:
        """Clear `sandbox_run_python` failure records matching a modified script path."""
        target = _normalize_script_key(raw_path)
        if not target:
            return 0
        removed = 0
        for fp, rec in list(self._records.items()):
            if rec.tool == "sandbox_run_python" and _script_paths_match(rec.script_path, target):
                self._records.pop(fp, None)
                self._suppressed.pop(fp, None)
                removed += 1
        if removed:
            self._tool_streaks.pop("sandbox_run_python", None)
            self._last_stall_at.pop("sandbox_run_python", None)
        return removed

    def invalidate_for_proxy_rotation(self, browser_id: str = "") -> int:
        """Clear `protocol_http_request` failure records on `browser_id` after rotating proxy egress."""
        bid = _normalize_guard_bid(browser_id)
        removed = 0
        for fp, rec in list(self._records.items()):
            if rec.tool == "protocol_http_request" and rec.browser_id == bid:
                self._records.pop(fp, None)
                self._suppressed.pop(fp, None)
                removed += 1
        if removed:
            self._tool_streaks.pop("protocol_http_request", None)
            self._last_stall_at.pop("protocol_http_request", None)
        return removed

    def reset_transient_blocks(self, *, browser_id: str = "") -> None:
        """Clear suppressed browser/mail/captcha failures after human takeover."""
        bid = _normalize_guard_bid(browser_id) if browser_id else ""
        for fp, rec in list(self._records.items()):
            if rec.tool in ("mail_wait_verification", "captcha_driver", "vision_solve_captcha", "judge_captcha", "captcha_solve_external"):
                self._records.pop(fp, None)
                self._suppressed.pop(fp, None)
            elif rec.tool.startswith("browser_") and (not bid or rec.browser_id == bid):
                self._records.pop(fp, None)
                self._suppressed.pop(fp, None)
        self._tool_streaks.clear()
        self._tool_fail_ts.clear()
        self._tool_recent_kinds.clear()
        self._last_stall_at.clear()
        self._global_fail_streak = 0
        self._global_fail_ts = 0.0
        self._global_recent_kinds.clear()

    def reset_for_new_turn(self) -> None:
        """Clear transient suppression and failure streaks when an operator starts a follow-up turn."""
        self._records.clear()
        self._suppressed.clear()
        self._tool_streaks.clear()
        self._tool_fail_ts.clear()
        self._tool_recent_kinds.clear()
        self._last_stall_at.clear()
        self._global_fail_streak = 0
        self._global_fail_ts = 0.0
        self._global_recent_kinds.clear()

    # -- introspection -----------------------------------------------------

    def is_suppressed(self, tool: str, arguments: dict[str, Any] | None) -> bool:
        fp = fingerprint(tool, arguments)
        record = self._records.get(fp)
        if record is None:
            self._suppressed.pop(fp, None)
            return False
        if time.time() - record.last_at > self.window_sec:
            self._records.pop(fp, None)
            self._suppressed.pop(fp, None)
            return False
        return fp in self._suppressed

    def repeat_count(self, tool: str, arguments: dict[str, Any] | None) -> int:
        fp = fingerprint(tool, arguments)
        record = self._records.get(fp)
        if record is not None and time.time() - record.last_at > self.window_sec:
            self.is_suppressed(tool, arguments)
            return 0
        return record.count if record else 0

    def summary(self) -> list[dict[str, Any]]:
        """Compact view for run summaries and tests, newest failure first."""
        now = time.time()
        expired = [fp for fp, record in self._records.items() if now - record.last_at > self.window_sec]
        for fp in expired:
            self._records.pop(fp, None)
            self._suppressed.pop(fp, None)
        rows = [
            {
                "tool": r.tool,
                "kind": r.kind,
                "count": r.count,
                "suppressed": fp in self._suppressed,
                "last_at": r.last_at,
            }
            for fp, r in self._records.items()
        ]
        rows.sort(key=lambda row: row["last_at"], reverse=True)
        return rows

    def blocked_routes(self) -> Iterable[dict[str, Any]]:
        """Failures that have tripped, as a list the model can be told about."""
        for fp, count in self._suppressed.items():
            record = self._records.get(fp)
            if record:
                yield {"tool": record.tool, "kind": record.kind, "count": count}

    def check_strategy_stall(self, tool: str = "") -> dict[str, Any] | None:
        """Detect same-tool or global consecutive failure streaks even when arguments vary slightly.

        Emits at threshold, then every +2 failures until a successful call clears the streak.
        """
        now = time.time()
        t_name = str(tool or "").strip()
        if t_name and self._tool_fail_ts.get(t_name, 0.0) and now - self._tool_fail_ts[t_name] > self.window_sec:
            self._tool_streaks.pop(t_name, None)
            self._tool_fail_ts.pop(t_name, None)
            self._tool_recent_kinds.pop(t_name, None)
            self._last_stall_at.pop(t_name, None)
        if self._global_fail_ts and now - self._global_fail_ts > self.window_sec:
            self._global_fail_streak = 0
            self._global_fail_ts = 0.0
            self._global_recent_kinds.clear()
            self._last_stall_at.pop("__global__", None)

        t_streak = self._tool_streaks.get(t_name, 0) if t_name else 0
        g_streak = self._global_fail_streak

        if t_name and t_streak >= self.tool_stall_threshold:
            prev = self._last_stall_at.get(t_name, 0)
            if t_streak - prev >= 2 or prev == 0:
                self._last_stall_at[t_name] = t_streak
                self._last_stall_at["__global__"] = max(self._last_stall_at.get("__global__", 0), g_streak)
                return {
                    "scope": "tool",
                    "tool": t_name,
                    "tool_streak": t_streak,
                    "global_streak": g_streak,
                    "recent_kinds": list(self._tool_recent_kinds.get(t_name) or []),
                    "suggested_pivot": _pivot_hint_for_tool(t_name),
                }

        if g_streak >= self.global_stall_threshold:
            prev_g = self._last_stall_at.get("__global__", 0)
            if g_streak - prev_g >= 2 or prev_g == 0:
                self._last_stall_at["__global__"] = g_streak
                return {
                    "scope": "global",
                    "tool": t_name,
                    "tool_streak": t_streak,
                    "global_streak": g_streak,
                    "recent_kinds": list(self._global_recent_kinds),
                    "suggested_pivot": _GLOBAL_PIVOT_HINT,
                }
        return None


def _pivot_hint_for_tool(tool: str) -> str:
    if tool == "protocol_http_request":
        return "协议层请求已连续多次失败；建议检查响应头/Cookie 或切换代理槽位，若存在 JS/TLS 强校验可转入 Camoucat 浏览器执行。"
    if tool in ("browser_click", "browser_type", "browser_act_batch", "browser_press_key", "browser_drag"):
        return "页面交互已连续失败；建议先重新 browser_snapshot 检查元素 ref、弹窗遮罩、iframe 或标签页切换，再更新计划步骤。"
    if tool in ("captcha_driver", "vision_solve_captcha", "judge_captcha", "captcha_solve_external"):
        return "验证码自动识别已连续失败；建议切换识别通道或刷新验证控件，确属不可解时调用 browser_wait_for_human 请求人工协助。"
    if tool == "mail_wait_verification":
        return "等待验证邮件连续超时；建议核对发件人/主题关键词、确认网页是否实际触发重发，或切换其他邮箱通道。"
    if tool == "sandbox_run_python":
        return "沙盒 Python 脚本连续失败；请先读取报错堆栈并修复脚本根因，或改用内置 REA/协议工具，切勿反复空跑同一脚本。"
    if tool.startswith("rea_"):
        return "REA 分析连续失败；请确认目标文件路径存在且有效，已有 evidence_id 时改用 rea_inspect_evidence_view 分页读取。"
    return _GLOBAL_PIVOT_HINT

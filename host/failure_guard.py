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

    Uses the structured `error_kind` when present; falls back to the leading words of
    the message so two different upstream messages do not look like the same failure.
    """
    if not isinstance(result, dict):
        return "unknown"
    failed = bool(result.get("error")) or result.get("ok") is False
    if not failed:
        return ""  # not a failure
    kind = str(result.get("error_kind") or result.get("reason") or "").strip()
    if kind:
        return kind
    message = str(result.get("error") or result.get("message") or result.get("reason") or "").strip().lower()
    for marker in ("403", "401", "404", "429", "500", "502", "503", "timeout", "captcha"):
        if marker in message:
            return marker
    return "error"


@dataclass
class FailureRecord:
    count: int = 0
    first_at: float = 0.0
    last_at: float = 0.0
    tool: str = ""
    kind: str = ""
    sample: str = ""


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


class RepeatFailureGuard:
    """Per-run counter of identical failed calls."""

    def __init__(self, *, threshold: int = 3, window_sec: float = 1800.0) -> None:
        self.threshold = max(2, int(threshold))
        self.window_sec = max(60.0, float(window_sec))
        self._records: dict[str, FailureRecord] = {}
        self._suppressed: dict[str, int] = {}

    # -- recording ---------------------------------------------------------

    def observe(self, tool: str, arguments: dict[str, Any] | None, result: Any) -> BreakerVerdict:
        """Record one completed call and decide whether the loop should be cut.

        A successful call clears the counter for its fingerprint; a failure increments it.
        Records older than `window_sec` are treated as a fresh start, so a long run is not
        punished for failures that happened hours ago.
        """
        fp = fingerprint(tool, arguments)
        kind = error_class(result)
        if not kind:
            self._records.pop(fp, None)
            self._suppressed.pop(fp, None)
            return BreakerVerdict(False, 0, self.threshold, "", tool)

        now = time.time()
        record = self._records.get(fp)
        if record is None or now - record.last_at > self.window_sec:
            record = FailureRecord(count=0, first_at=now, tool=tool, kind=kind)
        record.count += 1
        record.last_at = now
        record.kind = kind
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

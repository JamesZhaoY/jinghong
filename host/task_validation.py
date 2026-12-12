"""Evidence-backed acceptance report normalization for completed agent tasks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MAX_CHECKS = 50
MAX_GOAL_CHARS = 500
MAX_CHECK_NAME_CHARS = 160
MAX_EVIDENCE_CHARS = 1000


def build_validation_report(
    goal: Any,
    checks: Any,
    *,
    successful_tool_call_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Normalize a model-proposed acceptance report and fail closed.

    A check passes only when the caller explicitly marks it passed and supplies
    non-empty evidence. Every check is required by default; optional checks may fail
    without failing the overall report. An empty/malformed check list never passes.

    Each passing check must cite a successful tool-call ID from this run. The evidence
    remains a concise model-written description of that observed output.
    """
    normalized_goal = str(goal or "").strip()[:MAX_GOAL_CHARS]
    if isinstance(checks, (str, bytes)) or not isinstance(checks, Sequence):
        rows: list[Any] = []
        invalid_input = True
    else:
        rows = list(checks)
        invalid_input = False

    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(rows[:MAX_CHECKS], start=1):
        if not isinstance(item, Mapping):
            normalized.append(
                {
                    "name": f"检查项 {index}",
                    "passed": False,
                    "required": True,
                    "evidence": "",
                    "issue": "检查项必须是对象",
                }
            )
            continue

        name = str(item.get("name") or f"检查项 {index}").strip()[:MAX_CHECK_NAME_CHARS]
        evidence = str(item.get("evidence") or "").strip()[:MAX_EVIDENCE_CHARS]
        evidence_tool_call_id = str(item.get("evidence_tool_call_id") or "").strip()[:120]
        required = item.get("required") is not False
        verified_source = bool(evidence_tool_call_id) and (
            successful_tool_call_ids is None or evidence_tool_call_id in successful_tool_call_ids
        )
        passed = item.get("passed") is True and bool(evidence) and verified_source
        row = {
            "name": name or f"检查项 {index}",
            "passed": passed,
            "required": required,
            "evidence": evidence,
            "evidence_tool_call_id": evidence_tool_call_id,
        }
        if item.get("passed") is True and not evidence:
            row["issue"] = "缺少可核对的证据描述"
        elif item.get("passed") is True and not verified_source:
            row["issue"] = "缺少本次运行中成功工具调用的 evidence_tool_call_id"
        normalized.append(row)

    if len(rows) > MAX_CHECKS:
        normalized.append(
            {
                "name": "检查项数量限制",
                "passed": False,
                "required": True,
                "evidence": "",
                "issue": f"最多允许 {MAX_CHECKS} 项检查，收到 {len(rows)} 项",
            }
        )

    required_checks = [row for row in normalized if row["required"]]
    ok = bool(normalized) and not invalid_input and bool(normalized_goal) and all(
        row["passed"] for row in required_checks
    )
    return {
        "goal": normalized_goal,
        "ok": ok,
        "checks": normalized,
        "passed": sum(1 for row in normalized if row["passed"]),
        "total": len(normalized),
        "required_total": len(required_checks),
        "required_failed": sum(1 for row in required_checks if not row["passed"]),
        "issue": "检查列表格式无效" if invalid_input else "",
    }

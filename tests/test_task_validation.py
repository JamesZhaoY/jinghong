"""Acceptance report normalization must fail closed without evidence."""

from __future__ import annotations

from host.task_validation import build_validation_report


def test_all_required_checks_pass_with_evidence() -> None:
    report = build_validation_report(
        "导出结果文件",
        [
            {"name": "文件已生成", "passed": True, "evidence": "sandbox_fs read 返回 /sandbox/workspace/result.csv", "evidence_tool_call_id": "read-1"},
            {"name": "内容可读取", "passed": True, "evidence": "回读首行包含 id,name 两列", "evidence_tool_call_id": "read-2"},
        ],
        successful_tool_call_ids={"read-1", "read-2"},
    )
    assert report["ok"] is True
    assert report["passed"] == report["total"] == 2
    assert report["required_failed"] == 0


def test_empty_evidence_makes_check_fail() -> None:
    report = build_validation_report(
        "完成操作",
        [{"name": "页面已更新", "passed": True, "evidence": "  "}],
    )
    assert report["ok"] is False
    assert report["checks"][0]["passed"] is False
    assert report["checks"][0]["issue"]


def test_failed_required_check_fails_overall_report() -> None:
    report = build_validation_report(
        "完成操作",
        [
            {"name": "第一项", "passed": True, "evidence": "观察到成功响应", "evidence_tool_call_id": "tool-1"},
            {"name": "第二项", "passed": False, "evidence": "页面仍显示错误"},
        ],
        successful_tool_call_ids={"tool-1"},
    )
    assert report["ok"] is False
    assert report["required_failed"] == 1


def test_failed_optional_check_does_not_fail_required_criteria() -> None:
    report = build_validation_report(
        "完成操作",
        [
            {"name": "必要条件", "passed": True, "evidence": "HTTP status 200", "evidence_tool_call_id": "tool-1"},
            {"name": "可选优化", "passed": False, "required": False, "evidence": "未检查"},
        ],
        successful_tool_call_ids={"tool-1"},
    )
    assert report["ok"] is True
    assert report["passed"] == 1
    assert report["required_total"] == 1


def test_empty_checks_and_goal_never_pass() -> None:
    assert build_validation_report("目标", [])["ok"] is False
    assert build_validation_report("", [{"name": "x", "passed": True, "evidence": "observed"}])["ok"] is False


def test_malformed_check_fails_closed() -> None:
    report = build_validation_report("目标", [None])
    assert report["ok"] is False
    assert report["checks"][0]["passed"] is False
    assert report["checks"][0]["required"] is True


def test_passing_check_requires_successful_tool_call_reference() -> None:
    report = build_validation_report(
        "目标",
        [{"name": "结果正确", "passed": True, "evidence": "页面显示成功", "evidence_tool_call_id": "bad-id"}],
        successful_tool_call_ids={"actual-tool-id"},
    )
    assert report["ok"] is False
    assert report["checks"][0]["issue"]


def test_limits_check_count_and_field_lengths() -> None:
    report = build_validation_report(
        "g" * 600,
        [{"name": "n" * 200, "passed": True, "evidence": "e" * 1200} for _ in range(51)],
    )
    assert report["ok"] is False
    assert len(report["goal"]) == 500
    assert len(report["checks"][0]["name"]) == 160
    assert len(report["checks"][0]["evidence"]) == 1000
    assert report["total"] == 51


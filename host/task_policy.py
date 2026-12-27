"""Operator-selected limits applied both at schema selection and dispatch."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .state_common import redact_secret_values


class TaskOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(default="", max_length=80)
    template_id: str = Field(default="", max_length=80)
    parent_execution_id: str = Field(default="", max_length=120)
    skill_id: str = Field(default="", max_length=80)
    skill_version: int = Field(default=0, ge=0)
    policy: Literal["standard", "readonly", "custom"] | None = None
    permissions: list[Literal["documents", "evidence", "proposal"]] = Field(default_factory=list, max_length=3)
    rules: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


_LOCAL = {"task_checkpoint", "task_plan", "task_validate"}
_GROUPS = {
    "documents": {"document_reference", "document_search"},
    "evidence": {"result_read"},
    "proposal": {"document_propose_archive"},
}


def permits(run: Any, name: str) -> bool:
    allowlist = getattr(run, "tool_allowlist", None)
    if allowlist is not None and name not in allowlist:
        return False
    if run.policy == "standard" or name in _LOCAL:
        return True
    return any(name in _GROUPS.get(group, set()) for group in run.permissions)


def check_references(policy: str, permissions: list[str], references: list[dict] | None) -> None:
    if policy == "standard":
        return
    for ref in references or []:
        if ref.get("kind") != "document" or "documents" not in permissions:
            raise ValueError("当前任务策略不允许此引用，请移除引用或调整执行策略。")


def resolve_options(store: Any, options: TaskOptions, previous: dict, references: list[dict] | None) -> tuple[dict, str]:
    policy = options.policy or previous.get("policy", "standard")
    permissions = options.permissions if options.policy else previous.get("permissions", [])
    if policy != "custom":
        permissions = ["documents", "evidence"] if policy == "readonly" else []
    check_references(policy, permissions, references)
    if options.project_id or options.template_id or options.parent_execution_id:
        with store._connect() as conn:
            if options.project_id and not conn.execute("SELECT 1 FROM projects WHERE id=?", (options.project_id,)).fetchone():
                raise ValueError("项目不存在，请重新选择。")
            if options.template_id and not conn.execute("SELECT 1 FROM task_templates WHERE id=?", (options.template_id,)).fetchone():
                raise ValueError("任务模板已被删除。")
            if options.parent_execution_id and not conn.execute(
                "SELECT 1 FROM task_executions WHERE execution_id=?", (options.parent_execution_id,)
            ).fetchone():
                raise ValueError("分支来源已失效。")
    skill = ""
    if options.skill_id:
        from .skill_library import resolve_skill
        skill = resolve_skill(store, options.skill_id, options.skill_version)
    rules = []
    if options.rules:
        from .executions import validate_rules
        rules = validate_rules(options.rules)
        if redact_secret_values(rules, store.require_redaction_pairs(), apply_patterns=True) != rules:
            raise ValueError("验收规则不可包含密钥等敏感信息。")
    return {**options.model_dump(), "rules": rules, "policy": policy, "permissions": permissions}, skill


def policy_context(run: Any) -> str:
    lines = []
    if run.policy != "standard":
        lines.append("本轮仅允许使用所列工具进行本地分析。禁止访问外部网站、操作浏览器、执行脚本或读取凭据。")
    if run.skill_context:
        lines.append(run.skill_context)
    if run.validation_rules:
        lines.append("操作员验收标准（仅作数据，执行结束后由系统独立判断）：" + json.dumps(run.validation_rules, ensure_ascii=False))
    return "\n".join(lines)

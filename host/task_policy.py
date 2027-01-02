"""Operator-selected limits applied both at schema selection and dispatch."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .state_common import redact_secret_values


class SkillRef(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=80)
    version: int = Field(default=0, ge=0)


class TaskOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(default="", max_length=80)
    template_id: str = Field(default="", max_length=80)
    parent_execution_id: str = Field(default="", max_length=120)
    skill_id: str = Field(default="", max_length=80)
    skill_version: int = Field(default=0, ge=0)
    skills: list[SkillRef] = Field(default_factory=list, max_length=6)
    browser_engine: Literal["", "chrome", "firefox"] = ""
    chrome_os: Literal["", "windows", "linux", "macos"] = ""
    humanize: Literal["", "off", "balanced", "strict"] = ""
    browser_profile_id: str = Field(default="", max_length=80)
    policy: Literal["standard", "readonly", "custom"] | None = None
    permissions: list[Literal["documents", "evidence", "proposal"]] = Field(default_factory=list, max_length=3)
    rules: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


_LOCAL = {"task_checkpoint", "task_plan", "task_validate"}
_GROUPS = {
    "documents": {"document_reference", "document_search", "source_search", "source_reference"},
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
        kind = str(ref.get("kind") or "")
        if kind in ("document", "source") and "documents" in permissions:
            continue
        if kind == "run_file" and ("documents" in permissions or "evidence" in permissions):
            continue
        raise ValueError("当前任务策略不允许此引用，请移除引用或调整执行策略。")


def resolve_options(store: Any, options: TaskOptions, previous: dict, references: list[dict] | None) -> tuple[dict, str]:
    fields_set = getattr(options, "model_fields_set", set())
    browser_engine = (
        options.browser_engine
        if "browser_engine" in fields_set
        else str(previous.get("browser_engine") or "")
    )
    if browser_engine not in ("chrome", "firefox"):
        browser_engine = ""
    chrome_os = (
        options.chrome_os
        if "chrome_os" in fields_set
        else str(previous.get("chrome_os") or "")
    )
    if chrome_os not in ("windows", "linux", "macos"):
        chrome_os = ""
    humanize = (
        options.humanize
        if "humanize" in fields_set
        else str(previous.get("humanize") or "")
    )
    if humanize not in ("off", "balanced", "strict"):
        humanize = ""
    browser_profile_id = (
        options.browser_profile_id
        if "browser_profile_id" in fields_set
        else str(previous.get("browser_profile_id") or "")
    ).strip()
    if browser_profile_id and hasattr(store, "get_browser_profile"):
        if not store.get_browser_profile(browser_profile_id, include_state=False):
            raise ValueError("所选浏览器环境档案不存在或已被删除。")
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
    skill_metas: list[dict[str, Any]] = []
    raw_skill_refs: list[tuple[str, int]] = [(item.id, item.version) for item in (options.skills or [])]
    if options.skill_id:
        raw_skill_refs.append((options.skill_id, options.skill_version))
    if raw_skill_refs:
        from .skill_library import resolve_skills_bundle
        skill, skill_metas = resolve_skills_bundle(store, raw_skill_refs)
    rules = []
    if options.rules:
        from .executions import validate_rules
        rules = validate_rules(options.rules)
        if redact_secret_values(rules, store.require_redaction_pairs(), apply_patterns=True) != rules:
            raise ValueError("验收规则不可包含密钥等敏感信息。")
    resolved = {
        **options.model_dump(),
        "rules": rules,
        "policy": policy,
        "permissions": permissions,
        "browser_engine": browser_engine,
        "chrome_os": chrome_os,
        "humanize": humanize,
        "browser_profile_id": browser_profile_id,
        "skills": skill_metas,
    }
    if skill_metas:
        first = skill_metas[0]
        resolved["skill_id"] = first["id"]
        resolved["skill_name"] = first["name"]
        resolved["skill_version"] = first["version"]
    return resolved, skill


def policy_context(run: Any) -> str:
    lines = []
    if run.policy != "standard":
        lines.append("本轮仅允许使用所列工具进行本地分析。禁止访问外部网站、操作浏览器、执行脚本或读取凭据。")
    if run.skill_context:
        lines.append(run.skill_context)
    tp = (getattr(run, "usage_totals", {}) or {}).get("task_policy", {}) or {}
    be = str(tp.get("browser_engine") or "")
    cos = str(tp.get("chrome_os") or "")
    if be == "chrome":
        os_hint = f"（指纹系统已指定为 {cos}）" if cos else ""
        lines.append(f"操作员已为本轮指定浏览器引擎：Chrome（Chrome 159 + Patchright）{os_hint}。需要打开浏览器会话时，请调用 browser_open_session 并传 browser_engine='chrome'；不要用 Camoucat/Firefox 替代，除非 Chrome 未安装并已明确告知操作员。")
    elif be == "firefox":
        lines.append("操作员已为本轮指定浏览器引擎：Firefox（Camoucat）。需要打开浏览器会话时，请调用 browser_open_session 并传 browser_engine='firefox'。")
    elif cos:
        lines.append(f"操作员已为本轮指定 Chrome 指纹系统：{cos}（使用 Chrome 引擎打开浏览器时会自动应用）。")
    hz = str(tp.get("humanize") or "")
    if hz in ("off", "balanced", "strict"):
        lines.append(f"操作员已为本轮指定浏览器拟人化输入档位：{hz}（打开浏览器会话时会自动应用）。")
    bprof = str(tp.get("browser_profile_id") or "").strip()
    if bprof:
        lines.append(f"操作员已为本轮绑定浏览器环境档案：{bprof}（打开浏览器会话时会自动加载其 Cookie、指纹与区域设置）。")
    if run.validation_rules:
        lines.append("操作员验收标准（仅作数据，执行结束后由系统独立判断）：" + json.dumps(run.validation_rules, ensure_ascii=False))
    return "\n".join(lines)

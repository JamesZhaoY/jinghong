"""Local project associations and versioned, non-executing task templates."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import uuid
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .executions import validate_rules
from .orchestrator_models import _strip_untrusted_user_suffixes
from .routes._ctx import AppContext
from .run_history import _is_visible_round_start
from .state_common import build_secret_redactor


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Environment(_Payload):
    name: str = Field(min_length=1, max_length=60)
    url: str = Field(min_length=1, max_length=512)


class Project(_Payload):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=800)
    environments: list[Environment] = Field(default_factory=list, max_length=30)
    version: int = Field(default=0, ge=0)


class RunLink(_Payload):
    run_id: str = Field(min_length=1, max_length=160)


class Parameter(_Payload):
    name: str = Field(pattern=r"^[a-zA-Z_\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,39}$")
    kind: Literal["text", "url", "number", "boolean"] = "text"


class Rule(_Payload):
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["contains", "json_equals", "http_status", "file_exists", "manual", "answer_min_chars", "tool_succeeded", "tool_limit"]
    path: str = Field(default="", max_length=320)
    expected: str = Field(default="", max_length=500)
    tool: str = Field(default="", max_length=100)


class TaskTemplate(_Payload):
    name: str = Field(min_length=1, max_length=100)
    project_id: str = Field(default="", max_length=80)
    version: int = Field(default=0, ge=0)
    prompt: str = Field(min_length=1, max_length=12000)
    parameters: list[Parameter] = Field(default_factory=list, max_length=24)
    rules: list[Rule] = Field(default_factory=list, max_length=20)
    policy: Literal["standard", "readonly"] = "readonly"
    max_steps: int = Field(default=0, ge=0, le=10000)
    max_tokens: int = Field(default=0, ge=0, le=100000000)
    max_cost_usd: float = Field(default=0, ge=0, le=10000, allow_inf_nan=False)


class Preview(_Payload):
    version: int = Field(ge=1)
    values: dict[str, str] = Field(default_factory=dict, max_length=24)


_RESOURCES = {
    "runs": ("agent_runs", "run_id", "status"),
    "documents": ("research_documents", "document_id", "site, version"),
    "sources": ("source_scripts", "source_id", "site, version"),
}
_Kind = Literal["runs", "documents", "sources"]
_SLOT = re.compile(r"\{\{([a-zA-Z_\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,39})\}\}")


def init_project_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, environments_json TEXT NOT NULL,
        version INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
    for kind, (table, column, _) in _RESOURCES.items():
        conn.execute(f"""CREATE TABLE IF NOT EXISTS project_{kind} (
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            {column} TEXT NOT NULL REFERENCES {table}(id) ON DELETE CASCADE,
            PRIMARY KEY(project_id, {column}))""")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_project_{kind}_resource ON project_{kind}({column})")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_templates (
        id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
        name TEXT NOT NULL, version INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_templates_project ON task_templates(project_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_template_revisions (
        template_id TEXT NOT NULL REFERENCES task_templates(id) ON DELETE CASCADE,
        version INTEGER NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY(template_id, version))""")


def _assert_project(conn: sqlite3.Connection, project_id: str) -> None:
    if not conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
        raise HTTPException(404, "项目不存在")


def _check_url(value: str) -> None:
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None
                 and not parsed.query and not parsed.fragment and value.isprintable() and " " not in value
                 and "\\" not in value and parsed.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(400, "请使用不含凭据、查询参数或片段的 HTTP(S) 地址")


def _safe_text(store: Any, value: Any) -> None:
    clean = _masked(store, value)
    if clean != value or "{{vault:" in json.dumps(value, ensure_ascii=False):
        raise HTTPException(400, "请勿在项目或模板中保存密钥、令牌或授权句柄")


def _masked(store: Any, data: Any) -> Any:
    pairs = [("", secret) for _, secret in store.require_redaction_pairs()]
    scrub = build_secret_redactor(pairs, apply_patterns=True)
    metadata = {"id", "project_id", "template_id", "status", "policy", "kind"}

    def visit(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: item if key in metadata else visit(item) for key, item in value.items()}
        if isinstance(value, list):
            return [visit(item) for item in value]
        return scrub(value)

    return visit(data)


def _render(template: TaskTemplate, values: dict[str, str]) -> dict[str, Any]:
    params = {param.name: param.kind for param in template.parameters}
    if len(params) != len(template.parameters) or set(values) != set(params):
        raise HTTPException(400, "参数重复、缺失或包含多余字段")
    for key, value in values.items():
        if not value.strip() or len(value) > 1000 or "{{" in value:
            raise HTTPException(400, "参数值不可为空、超过 1000 字或嵌套变量")
        if params[key] == "url":
            _check_url(value)
        elif params[key] == "number":
            try:
                if not math.isfinite(float(value)):
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(400, "请输入有效数字") from exc
        elif params[key] == "boolean" and value not in ("true", "false"):
            raise HTTPException(400, "请选择 true 或 false")
    used: set[str] = set()

    def fill(text: str) -> str:
        used.update(_SLOT.findall(text))
        rendered = _SLOT.sub(lambda match: values.get(match[1], ""), text)
        if "{{" in rendered:
            raise HTTPException(400, "变量格式应为 {{name}}")
        return rendered

    prompt = fill(template.prompt)
    rules = [{**rule.model_dump(), "expected": fill(rule.expected)} for rule in template.rules]
    if used != set(params) or not prompt.strip() or len(prompt) > 12000:
        raise HTTPException(400, "请核对变量声明及任务内容长度（最多 12000 字）")
    try:
        validated = validate_rules(rules)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**template.model_dump(exclude={"name", "version", "parameters"}), "prompt": prompt, "rules": validated}


def _read_template(conn: sqlite3.Connection, template_id: str) -> dict[str, Any]:
    row = conn.execute("""SELECT t.*, r.payload_json FROM task_templates t JOIN task_template_revisions r
        ON r.template_id=t.id AND r.version=t.version WHERE t.id=?""", (template_id,)).fetchone()
    if not row:
        raise HTTPException(404, "模板不存在")
    data = dict(row)
    data["project_id"] = data["project_id"] or ""
    data.update(json.loads(data.pop("payload_json")))
    return data


def build_project_router(ctx: AppContext) -> APIRouter:
    store = ctx.store
    router = APIRouter(prefix="/api")

    @router.get("/projects")
    def projects() -> dict[str, Any]:
        with store._connect() as conn:
            rows = conn.execute("""SELECT p.*,
                (SELECT COUNT(*) FROM project_runs WHERE project_id=p.id) AS run_count,
                (SELECT COUNT(*) FROM project_documents WHERE project_id=p.id) AS document_count,
                (SELECT COUNT(*) FROM project_sources WHERE project_id=p.id) AS source_count,
                (SELECT COUNT(*) FROM task_templates WHERE project_id=p.id) AS template_count
                FROM projects p ORDER BY p.updated_at DESC""").fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["environments"] = json.loads(item.pop("environments_json"))
        return {"projects": _masked(store, items)}

    def save_project(payload: Project, project_id: str = "") -> dict[str, Any]:
        _safe_text(store, payload.model_dump())
        for env in payload.environments:
            _check_url(env.url)
        environments = json.dumps([env.model_dump() for env in payload.environments], ensure_ascii=False)
        now = time.time()
        with store._lock, store._connect(immediate=True) as conn:
            if project_id:
                _assert_project(conn, project_id)
                if not conn.execute("""UPDATE projects SET name=?, description=?, environments_json=?,
                    version=version+1, updated_at=? WHERE id=? AND version=?""",
                    (payload.name, payload.description, environments, now, project_id, payload.version)).rowcount:
                    raise HTTPException(409, "项目已更新，请刷新后重试")
            else:
                project_id = "project_" + uuid.uuid4().hex
                conn.execute("INSERT INTO projects VALUES (?,?,?,?,1,?,?)",
                             (project_id, payload.name, payload.description, environments, now, now))
        return {"id": project_id}

    @router.post("/projects")
    def create_project(payload: Project) -> dict[str, Any]:
        return save_project(payload)

    @router.put("/projects/{project_id}")
    def update_project(project_id: str, payload: Project) -> dict[str, Any]:
        return save_project(payload, project_id)

    @router.delete("/projects/{project_id}")
    def delete_project(project_id: str, version: int) -> dict[str, bool]:
        with store._lock, store._connect(immediate=True) as conn:
            _assert_project(conn, project_id)
            if not conn.execute("DELETE FROM projects WHERE id=? AND version=?", (project_id, version)).rowcount:
                raise HTTPException(409, "项目已更新，请刷新后重试")
        return {"deleted": True}

    @router.get("/projects/{project_id}/resources/{kind}")
    def resources(project_id: str, kind: _Kind, linked: bool = True, q: str = Query("", max_length=100),
                  offset: int = Query(0, ge=0, le=1000000)) -> dict[str, Any]:
        table, column, fields = _RESOURCES[kind]
        with store._connect() as conn:
            _assert_project(conn, project_id)
            rows = conn.execute(f"""SELECT a.id, a.title, a.updated_at, {fields} FROM {table} a
                LEFT JOIN project_{kind} links ON links.project_id=? AND links.{column}=a.id
                WHERE links.project_id IS {'NOT' if linked else ''} NULL
                AND (instr(lower(a.title), lower(?)) OR instr(a.id, ?))
                ORDER BY a.updated_at DESC, a.id LIMIT 51 OFFSET ?""", (project_id, q, q, offset)).fetchall()
        items = _masked(store, [dict(row) for row in rows[:50]])
        return {"items": items, "more": len(rows) > 50}

    def link_resource(project_id: str, kind: _Kind, target_id: str) -> dict[str, bool]:
        table, column, _ = _RESOURCES[kind]
        with store._lock, store._connect(immediate=True) as conn:
            _assert_project(conn, project_id)
            if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?", (target_id,)).fetchone():
                raise HTTPException(404, "关联对象不存在")
            conn.execute(f"INSERT OR IGNORE INTO project_{kind}(project_id, {column}) VALUES (?,?)",
                         (project_id, target_id))
        return {"linked": True}

    @router.post("/projects/{project_id}/runs")
    def add_run(project_id: str, payload: RunLink) -> dict[str, bool]:
        return link_resource(project_id, "runs", payload.run_id)

    @router.put("/projects/{project_id}/resources/{kind}/{target_id}")
    def link(project_id: str, kind: _Kind, target_id: str) -> dict[str, bool]:
        return link_resource(project_id, kind, target_id)

    @router.delete("/projects/{project_id}/resources/{kind}/{target_id}")
    def unlink(project_id: str, kind: _Kind, target_id: str) -> dict[str, bool]:
        _, column, _ = _RESOURCES[kind]
        with store._lock, store._connect(immediate=True) as conn:
            conn.execute(f"DELETE FROM project_{kind} WHERE project_id=? AND {column}=?", (project_id, target_id))
        return {"linked": False}

    @router.get("/task-templates")
    def templates(project_id: str | None = None) -> dict[str, Any]:
        with store._connect() as conn:
            rows = conn.execute("""SELECT id, name, COALESCE(project_id, '') AS project_id, version, updated_at
                FROM task_templates WHERE (? IS NULL OR COALESCE(project_id,'')=?) ORDER BY updated_at DESC""",
                (project_id, project_id)).fetchall()
        return {"templates": _masked(store, [dict(row) for row in rows])}

    @router.get("/task-templates/from-run/{run_id}")
    def template_draft(run_id: str) -> dict[str, Any]:
        run = store.get_agent_run(run_id)
        if not run:
            raise HTTPException(404, "任务尚未保存")
        event = next((item for item in reversed(run["events"]) if isinstance(item, dict)
                      and item.get("kind") == "user_message"), {})
        prompt = event.get("content")
        if not isinstance(prompt, str) or not prompt.strip():
            prompt = next((message["content"] for message in reversed(run["messages"])
                           if _is_visible_round_start(message) and isinstance(message.get("content"), str)), "")
        with store._connect() as conn:
            rows = conn.execute("SELECT project_id FROM project_runs WHERE run_id=?", (run_id,)).fetchall()
        try:
            rules = validate_rules(event.get("rules", []))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        draft = {
            "name": run["title"][:100], "prompt": _strip_untrusted_user_suffixes(prompt),
            "project_id": rows[0][0] if len(rows) == 1 else "", "rules": rules,
            "policy": "standard" if event.get("policy") == "standard" else "readonly",
        }
        limits = run["usage"].get("budget_limits") or {}
        for key in ("max_steps", "max_tokens", "max_cost_usd"):
            draft[key] = limits.get(key, 0)
        clean = _masked(store, draft)
        for key in ("prompt", "name"):
            clean[key] = re.sub(r"\{\{vault:[^}]*\}\}", "[redacted]", clean[key])
        return clean

    @router.get("/task-templates/{template_id}")
    def template(template_id: str) -> dict[str, Any]:
        with store._connect() as conn:
            item = _read_template(conn, template_id)
            items = conn.execute("""SELECT version,created_at FROM task_template_revisions
                WHERE template_id=? ORDER BY version DESC""", (template_id,)).fetchall()
        return {"template": _masked(store, item), "revisions": [dict(row) for row in items]}

    @router.get("/task-templates/{template_id}/revisions/{version}")
    def revision(template_id: str, version: int) -> dict[str, Any]:
        with store._connect() as conn:
            row = conn.execute("SELECT payload_json FROM task_template_revisions WHERE template_id=? AND version=?",
                               (template_id, version)).fetchone()
        if not row:
            raise HTTPException(404, "模板版本不存在")
        return _masked(store, json.loads(row[0]))

    def save_template(payload: TaskTemplate, template_id: str = "") -> dict[str, Any]:
        _safe_text(store, payload.model_dump())
        samples = {param.name: {"url": "https://unit.test", "boolean": "true"}.get(param.kind, "200")
                   for param in payload.parameters}
        _render(payload, samples)
        data = json.dumps(payload.model_dump(exclude={"version", "project_id"}), ensure_ascii=False)
        now = time.time()
        with store._lock, store._connect(immediate=True) as conn:
            if payload.project_id:
                _assert_project(conn, payload.project_id)
            if template_id:
                if not conn.execute("""UPDATE task_templates SET name=?,project_id=?,version=version+1,updated_at=?
                    WHERE id=? AND version=?""", (payload.name, payload.project_id or None, now,
                                                 template_id, payload.version)).rowcount:
                    raise HTTPException(409, "模板已更新或删除，请刷新后重试")
                version = payload.version + 1
            else:
                template_id = "template_" + uuid.uuid4().hex
                version = 1
                conn.execute("INSERT INTO task_templates VALUES (?,?,?,1,?,?)",
                             (template_id, payload.project_id or None, payload.name, now, now))
            conn.execute("INSERT INTO task_template_revisions VALUES (?,?,?,?)", (template_id, version, data, now))
        return {"id": template_id, "version": version}

    @router.post("/task-templates")
    def create_template(payload: TaskTemplate) -> dict[str, Any]:
        return save_template(payload)

    @router.put("/task-templates/{template_id}")
    def update_template(template_id: str, payload: TaskTemplate) -> dict[str, Any]:
        return save_template(payload, template_id)

    @router.delete("/task-templates/{template_id}")
    def delete_template(template_id: str, version: int) -> dict[str, bool]:
        with store._lock, store._connect(immediate=True) as conn:
            if not conn.execute("DELETE FROM task_templates WHERE id=? AND version=?", (template_id, version)).rowcount:
                raise HTTPException(409, "模板已更新或删除，请刷新后重试")
        return {"deleted": True}

    @router.post("/task-templates/{template_id}/preview")
    def preview(template_id: str, payload: Preview) -> dict[str, Any]:
        with store._connect() as conn:
            item = _read_template(conn, template_id)
        if item["version"] != payload.version:
            raise HTTPException(409, "模板已更新，请重新打开")
        parsed = TaskTemplate.model_validate({key: item[key] for key in TaskTemplate.model_fields})
        result = {**_render(parsed, payload.values), "template_id": template_id}
        _safe_text(store, result)
        return result

    return router

"""Per-turn execution index. Never persist prompts, tool payloads or model text in this index."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .chat_uploads import detect_raster_image
from .run_history import _is_visible_round_start
from .state_common import redact_secret_values

if TYPE_CHECKING:
    from .routes._ctx import AppContext

_RULE_KINDS = {"contains", "json_equals", "http_status", "file_exists", "manual", "answer_min_chars", "tool_succeeded", "tool_limit"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,120}")
_TERMINAL = {"completed", "validation_failed", "error", "stopped"}
_EVENT_KINDS = {
    "user_message", "assistant_message", "tool_end", "task_checkpoint", "workflow_plan", "error",
    "task_validation", "task_completion", "status_change", "waiting_for_human", "human_resumed",
    "budget_exceeded", "reference_requested", "reference_decision", "reference_timeout", "recovery_interrupted",
    "document_proposal_created", "source_proposal_created", "vault_proposal_created", "steer_applied",
}
_METRICS = ("duration_ms", "tools", "failures", "checks", "passed", "proposals")
_MAX_FRAME = 2 * 1024 * 1024


def _file_parts(path: str) -> list[str]:
    if path.startswith("/sandbox/") and not path.startswith(("/sandbox/workspace/", "/sandbox/artifacts/")):
        raise ValueError("文件验收仅支持工作空间与产物目录")
    path = path.removeprefix("/sandbox/")
    parts = path.split("/")
    if any(part in ("", ".", "..") or "\\" in part or "\0" in part for part in parts) or len(parts) > 24:
        raise ValueError("文件路径必须是当前任务内的相对路径")
    if parts[0] not in {"workspace", "artifacts"}:
        parts.insert(0, "workspace")
    if len(parts) < 2:
        raise ValueError("请指定文件名")
    return parts


def validate_rules(rules: Any) -> list[dict[str, str]]:
    if not isinstance(rules, list) or len(rules) > 20:
        raise ValueError("验收规则须为数组，最多 20 条")
    normalized = []
    for raw in rules:
        if not isinstance(raw, dict):
            raise ValueError("验收规则必须为对象")
        rule: dict[str, str] = {}
        for key, limit in (("kind", 30), ("name", 120), ("expected", 500), ("path", 320), ("tool", 100)):
            value = raw.get(key, "")
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f"验收规则 {key} 必须为长度不超过 {limit} 的文本")
            if value.strip():
                rule[key] = value.strip()
        kind = rule.get("kind")
        if kind not in _RULE_KINDS or not rule.get("name"):
            raise ValueError("请填写验收项名称并选择有效类型")
        expected = rule.get("expected", "")
        path = rule.get("path", "")
        if kind in {"contains", "json_equals"} and not expected:
            raise ValueError("请填写预期内容")
        if kind == "json_equals" and not re.fullmatch(r"[\w-]+(?:\.[\w-]+){0,20}", path):
            raise ValueError("请指定点分字段路径，例如 json.items.0.name")
        if kind == "file_exists":
            _file_parts(path)
        if kind == "http_status" and not re.fullmatch(r"[1-5][0-9]{2}", expected):
            raise ValueError("HTTP 状态码范围为 100–599")
        if kind in {"answer_min_chars", "tool_limit"} and (
            not re.fullmatch(r"[0-9]{1,7}", expected) or (kind == "answer_min_chars" and int(expected) < 1)
        ):
            raise ValueError("请填写有效的计数阈值")
        if kind == "tool_succeeded" and "tool" not in rule:
            rule["tool"] = expected
        if "tool" in rule and not re.fullmatch(r"[\w.-]{1,100}", rule["tool"]):
            raise ValueError("请指定有效的工具名称")
        normalized.append(rule)
    return normalized


def _file_present(store: Any, run_id: str, path: str) -> bool:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", run_id):
        return False
    bucket, *parts = _file_parts(path)
    if parts[0] == run_id:
        parts.pop(0)
    if not parts:
        return False
    with ExitStack() as stack:
        folder = None
        for segment in (store.sandbox_root, bucket, run_id, *parts[:-1]):
            folder = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            stack.callback(os.close, folder)
        return stat.S_ISREG(os.stat(parts[-1], dir_fd=folder, follow_symlinks=False).st_mode)


def _resolve_retained_tool_payload(store: Any, run_id: str, match: dict[str, Any]) -> dict[str, Any] | None:
    """Look up the full retained JSON payload in EvidenceStore when `tool_end.result_preview` was truncated."""
    data_dir = getattr(store, "data_dir", None)
    if not data_dir or not run_id:
        return None
    try:
        from pathlib import Path
        from .evidence_store import EvidenceStore, _extract_payload, redact_evidence_value

        base_dir = Path(data_dir)
        ev_stores = [EvidenceStore(base_dir / "tool_evidence"), EvidenceStore(base_dir)]
    except Exception:
        return None

    ev_id = str(match.get("evidence_id") or "").strip()
    if not ev_id:
        raw_prev = str(match.get("result_preview") or "").strip()
        if raw_prev.startswith("{"):
            try:
                parsed_prev = json.loads(raw_prev)
                if isinstance(parsed_prev, dict) and parsed_prev.get("evidence_id"):
                    ev_id = str(parsed_prev["evidence_id"]).strip()
            except Exception:
                pass

    now = time.time()
    if ev_id:
        for ev_store in ev_stores:
            loaded = ev_store.load_record(run_id, ev_id)
            if loaded is not None:
                _, record, mtime = loaded
                retained, expires_at = ev_store._retention_state(record, mtime)
                if retained or expires_at > now:
                    payload = redact_evidence_value(_extract_payload(record))
                    if isinstance(payload, dict):
                        return payload

    call_id = str(match.get("tool_call_id") or "").strip()
    if call_id:
        for ev_store in ev_stores:
            for _, record, mtime in reversed(ev_store.iter_records(run_id)):
                if not isinstance(record, dict) or str(record.get("source_call_id") or "").strip() != call_id:
                    continue
                retained, expires_at = ev_store._retention_state(record, mtime)
                if not retained and expires_at <= now:
                    continue
                payload = redact_evidence_value(_extract_payload(record))
                if isinstance(payload, dict):
                    return payload
    return None


def _check(store: Any, run_id: str, events: list[dict], rule: dict[str, str]) -> tuple[str, str, dict]:
    kind = rule["kind"]
    expected = rule.get("expected", "")
    match: dict = {}
    evidence = ""
    if kind == "manual":
        return "manual", "需人工确认", match
    if kind == "file_exists":
        try:
            passed = _file_present(store, run_id, rule["path"])
        except FileNotFoundError:
            passed = False
        except (OSError, NotImplementedError, AttributeError):
            return "unverified", "文件不可访问", match
        evidence = "文件存在" if passed else "未找到文件"
    elif kind in {"contains", "answer_min_chars"}:
        match = next((event for event in reversed(events) if event.get("kind") == "assistant_message"
                      and not event.get("has_tool_calls")), {})
        if not isinstance(match.get("content"), str):
            return "unverified", "无最终答复", match
        content = match["content"].strip()
        passed = expected in content if kind == "contains" else len(content) >= int(expected)
        evidence = f"最终答复 {len(content)} 字符"
    else:
        tool = rule.get("tool") or ("protocol_http_request" if kind == "http_status" else "")
        calls = [event for event in events if event.get("kind") == "tool_end"
                 and not event.get("skipped") and (not tool or event.get("tool") == tool)]
        if kind == "tool_limit":
            if not any(event.get("kind") == "user_message" for event in events):
                return "unverified", "本轮记录不完整", match
            passed = len(calls) <= int(expected)
            evidence = f"已执行 {len(calls)} 次"
        elif not calls:
            return "unverified", "无匹配的工具结果", match
        elif kind == "tool_succeeded":
            match = next((event for event in reversed(calls) if event.get("ok") is True), calls[-1])
            passed = match.get("ok") is True
            evidence = "调用成功" if passed else "调用未成功"
        else:
            match = calls[-1]
            if match.get("ok") is not True or match.get("skipped") or match.get("repeat_failure"):
                return "unverified", "工具未成功完成", match
            result: Any = None
            if match.get("result_truncated") or match.get("truncated"):
                result = _resolve_retained_tool_payload(store, run_id, match)
                if result is None:
                    return "unverified", "结果已精简", match
            else:
                try:
                    result = json.loads(match["result_preview"])
                except (KeyError, TypeError, ValueError, RecursionError):
                    return "unverified", "结果不完整或字段不可用", match
                if isinstance(result, dict) and result.get("truncated") is True:
                    resolved = _resolve_retained_tool_payload(store, run_id, match)
                    if resolved is not None:
                        result = resolved
            try:
                if not isinstance(result, dict) or result.get("error") or result.get("ok") is False or result.get("truncated"):
                    return "unverified", "非完整成功结果", match
                path = "status_code" if kind == "http_status" else rule["path"]
                for segment in path.split("."):
                    result = result[int(segment)] if isinstance(result, list) and segment.isdecimal() else result[segment]
            except (KeyError, IndexError, TypeError, ValueError, RecursionError):
                return "unverified", "结果不完整或字段不可用", match
            if kind == "http_status":
                if type(result) is not int or not 100 <= result <= 599:
                    return "unverified", "无有效 HTTP 状态码", match
                passed, evidence = result == int(expected), f"HTTP {result}"
            else:
                try:
                    target = json.loads(expected)
                except (ValueError, RecursionError):
                    target = expected
                passed = json.dumps(result, sort_keys=True) == json.dumps(target, sort_keys=True)
                evidence = "字段值匹配" if passed else "字段值不匹配"
    return "passed" if passed else "failed", evidence, match


def evaluate_rules(store: Any, run_id: str, events: list[dict], rules: list[dict]) -> dict[str, Any]:
    checks = []
    for rule in validate_rules(rules):
        status, evidence, event = _check(store, run_id, events, rule)
        checks.append({
            "name": rule["name"], "kind": rule["kind"], "passed": status == "passed", "required": True,
            "status": status, "evidence": evidence, "event_seq": event.get("event_seq", 0),
            "evidence_tool_call_id": event.get("tool_call_id", ""),
        })
    passed = sum(check["passed"] for check in checks)
    return {
        "goal": "操作员验收规则", "ok": bool(checks) and passed == len(checks), "checks": checks,
        "passed": passed, "total": len(checks), "required_total": len(checks), "required_failed": len(checks) - passed,
    }


def init_execution_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS task_executions (
        execution_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        parent_execution_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, started_at REAL NOT NULL,
        ended_at REAL, baseline INTEGER NOT NULL DEFAULT 0, summary_json TEXT NOT NULL,
        timeline_json TEXT NOT NULL DEFAULT '[]')""")
    conn.execute("CREATE INDEX IF NOT EXISTS task_exec_by_run ON task_executions(run_id,started_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS task_exec_baselines ON task_executions(started_at DESC) WHERE baseline = 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_execution_frames (
        execution_id TEXT NOT NULL REFERENCES task_executions(execution_id) ON DELETE CASCADE,
        event_seq INTEGER NOT NULL, image BLOB NOT NULL, PRIMARY KEY(execution_id,event_seq))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_execution_signoffs (
        execution_id TEXT PRIMARY KEY REFERENCES task_executions(execution_id) ON DELETE CASCADE,
        approved INTEGER NOT NULL, reviewed_at REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS regression_monitors (
        run_id TEXT PRIMARY KEY REFERENCES agent_runs(id) ON DELETE CASCADE,
        baseline_id TEXT NOT NULL, minutes INTEGER NOT NULL, next_at REAL NOT NULL,
        checked_at REAL, state TEXT NOT NULL DEFAULT 'waiting', issues TEXT NOT NULL DEFAULT '[]',
        execution_id TEXT NOT NULL DEFAULT '')""")


def _tag(value: Any) -> str:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else ""


def _number(value: Any) -> float:
    return float(value) if type(value) in (int, float) and 0 <= value <= 1e14 and math.isfinite(value) else 0.0


def _turns(run_id: str, events: list[dict]) -> dict[str, list[dict]]:
    turns: dict[str, list[dict]] = {}
    current = ""
    has_boundaries = any(isinstance(event, dict) and (event.get("kind") == "user_message" or _tag(event.get("execution_id")))
                         for event in events)
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        execution_id = _tag(event.get("execution_id"))
        if execution_id:
            current = execution_id
        elif event.get("kind") == "user_message" or (not current and not has_boundaries):
            marker = event.get("event_seq") or event.get("ts") or index
            current = "legacy_" + uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}:{marker}").hex
        elif not current:
            continue
        turns.setdefault(current, []).append(event)
    return turns


def _compact(event: dict, index: int) -> dict:
    item: dict[str, Any] = {
        "kind": event["kind"], "ts": _number(event.get("ts")),
        "seq": int(_number(event.get("event_seq"))) or index + 1,
    }
    for key in ("tool", "status", "error_kind", "stop_code", "validation"):
        if tag := _tag(event.get(key)):
            item[key] = tag
    if event["kind"] == "tool_end":
        item["duration_ms"] = int(_number(event.get("duration_ms")))
        item["ok"] = event.get("ok") if isinstance(event.get("ok"), bool) else None
    if event["kind"] == "task_validation" and isinstance(event.get("report"), dict):
        report = event["report"]
        item["checks"] = int(_number(report.get("total")))
        item["passed"] = int(_number(report.get("passed")))
        item["validation"] = "passed" if report.get("ok") is True else "failed"
        if isinstance(report.get("checks"), list) and not report.get("ok"):
            pending = {str(check.get("status")) for check in report["checks"] if isinstance(check, dict) and not check.get("passed")}
            item["manual"] = "manual" in pending
            if pending == {"manual"}:
                item["validation"] = "manual"
            elif pending and pending <= {"manual", "unverified"}:
                item["validation"] = "unverified"
    return item


def _summary(items: list[dict], status: str) -> dict:
    tools = [item for item in items if item["kind"] == "tool_end"]
    failures = [item for item in tools if item["ok"] is False]
    last_check = next((item for item in reversed(items) if item["kind"] == "task_validation"), {})
    completion = next((item for item in reversed(items) if item["kind"] == "task_completion"), {})
    validation = completion.get("validation", last_check.get("validation", "not_run"))
    if validation == "failed" and last_check.get("validation") in ("unverified", "manual"):
        validation = last_check["validation"]
    cause = ""
    if status == "validation_failed":
        cause = "validation"
    elif status in ("error", "stopped", "waiting_for_human"):
        cause = next((item["error_kind"] for item in reversed(items)
                      if item["kind"] == "error" and item.get("error_kind")), "")
        if not cause:
            cause = next((item.get("stop_code") or item.get("error_kind") for item in reversed(items)
                          if item.get("stop_code") or item.get("error_kind")), "")
        if status == "waiting_for_human":
            cause = "authorization"
        elif any(item["kind"] == "budget_exceeded" for item in items):
            cause = "budget"
        elif not cause:
            cause = "interrupted" if status == "stopped" else "unknown"
    return {
        "duration_ms": max(0, round((items[-1]["ts"] - items[0]["ts"]) * 1000)) if items else 0,
        "tools": len(tools), "failures": len(failures), "checks": last_check.get("checks", 0),
        "passed": last_check.get("passed", 0), "validation": validation, "cause": cause,
        "proposals": sum(item["kind"].endswith("_proposal_created") for item in items),
    }


def capture_executions(conn: sqlite3.Connection, run_id: str, status: str, events: list[dict]) -> None:
    turns = _turns(run_id, events)
    if not turns:
        return
    latest = next(reversed(turns))
    if len(turns) > 1:
        placeholders = ",".join("?" for _ in turns)
        known = conn.execute(f"SELECT execution_id,status FROM task_executions WHERE run_id=? AND execution_id IN ({placeholders})",
                             (run_id, *turns))
        for existing_id, previous in known:
            if existing_id != latest and previous in _TERMINAL:
                del turns[existing_id]
    for execution_id, group in turns.items():
        existing = conn.execute(
            "SELECT status, ended_at, summary_json, timeline_json FROM task_executions WHERE execution_id=? AND run_id=?",
            (execution_id, run_id),
        ).fetchone()
        if existing is not None:
            prev_status, prev_ended_at, prev_summary_json, prev_timeline_json = existing
            rows = json.loads(prev_timeline_json)
        else:
            prev_status = prev_ended_at = prev_summary_json = prev_timeline_json = None
            rows = []
        last = execution_id == latest
        by_seq = {row["seq"]: row for row in rows}
        for index, event in enumerate(group):
            if isinstance(event.get("kind"), str) and event["kind"] in _EVENT_KINDS:
                item = _compact(event, index)
                by_seq[item["seq"]] = item
        if not by_seq:
            continue
        items = [by_seq[key] for key in sorted(by_seq)]
        state = status if last else next((item["status"] for item in reversed(items)
                                        if item.get("status") in _TERMINAL), "unknown")
        ended_at = items[-1]["ts"] if state in _TERMINAL else None
        summary_json = json.dumps(_summary(items, state))
        timeline_json = json.dumps(items)
        if (
            existing is not None
            and prev_status == state
            and prev_ended_at == ended_at
            and prev_summary_json == summary_json
            and prev_timeline_json == timeline_json
        ):
            continue
        parent_id = _tag(group[0].get("parent_execution_id"))
        conn.execute("""INSERT INTO task_executions
            (execution_id,run_id,parent_execution_id,status,started_at,ended_at,summary_json,timeline_json)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(execution_id) DO UPDATE SET
            status=excluded.status, ended_at=excluded.ended_at, summary_json=excluded.summary_json,
            timeline_json=excluded.timeline_json WHERE task_executions.run_id=excluded.run_id""",
            (execution_id, run_id, parent_id, state, items[0]["ts"], ended_at,
             summary_json, timeline_json))


def _backfill(conn: sqlite3.Connection, run_id: str) -> None:
    if conn.execute("SELECT 1 FROM task_executions WHERE run_id=? LIMIT 1", (run_id,)).fetchone():
        return
    row = conn.execute("SELECT status,events_json,messages_json FROM agent_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise HTTPException(404, "任务不存在")
    events = json.loads(row[1])
    if not events:
        events = [{"kind": "user_message", "event_seq": index + 1, "ts": message.get("ts")}
                  for index, message in enumerate(json.loads(row[2])) if _is_visible_round_start(message)]
    capture_executions(conn, run_id, row[0], events)


def _latest_events(conn: sqlite3.Connection, run_id: str, execution_id: str) -> list[dict]:
    row = conn.execute("SELECT events_json FROM agent_runs WHERE id=?", (run_id,)).fetchone()
    return _turns(run_id, json.loads(row[0])).get(execution_id, []) if row else []


def _item(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["summary"] = json.loads(result.pop("summary_json"))
    return result


def compare_executions(store: Any, execution_id: str, baseline_id: str) -> dict:
    with store._connect() as conn:
        rows = conn.execute("SELECT execution_id, summary_json FROM task_executions WHERE execution_id IN (?,?)",
                            (execution_id, baseline_id)).fetchall()
    summaries = {row[0]: json.loads(row[1]) for row in rows}
    current, baseline = summaries[execution_id], summaries[baseline_id]
    metrics = [{"key": key, "current": current[key], "baseline": baseline[key], "delta": current[key] - baseline[key]}
               for key in _METRICS]
    regressions = []
    if current["failures"] > baseline["failures"]:
        regressions.append("failures")
    if baseline["validation"] == "passed" and current["validation"] != "passed":
        regressions.append("validation")
    if current["checks"] < baseline["checks"]:
        regressions.append("checks")
    return {"execution_id": execution_id, "baseline_id": baseline_id, "metrics": metrics,
            "regressions": regressions, "validation": current["validation"], "baseline_validation": baseline["validation"]}


class _Recheck(BaseModel):
    rules: list[dict[str, str]] = Field(min_length=1, max_length=20)
    through_seq: int | None = Field(default=None, ge=1)


class _Pin(BaseModel):
    enabled: bool


class _Signoff(BaseModel):
    approved: bool = Field(strict=True)


def _no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def build_execution_router(ctx: AppContext) -> APIRouter:
    store = ctx.store
    router = APIRouter(prefix="/api", dependencies=[Depends(_no_cache)])

    @router.get("/agent/runs/{run_id}/executions")
    def executions(run_id: str) -> dict:
        with store._lock, store._connect() as conn:
            _backfill(conn, run_id)
            rows = conn.execute("""SELECT execution_id,run_id,parent_execution_id,status,started_at,ended_at,baseline,summary_json
                                   FROM task_executions WHERE run_id=? ORDER BY started_at DESC, rowid DESC""", (run_id,)).fetchall()
        return {"items": redact_secret_values([_item(row) for row in rows], store.require_redaction_pairs(), apply_patterns=True)}

    @router.get("/executions/baselines")
    def baselines() -> dict:
        with store._connect() as conn:
            rows = conn.execute("""SELECT x.execution_id, x.run_id, x.started_at, r.title
                                   FROM task_executions x JOIN agent_runs r ON r.id=x.run_id
                                   WHERE x.baseline=1 ORDER BY x.started_at DESC LIMIT 200""").fetchall()
        return {"items": redact_secret_values([dict(row) for row in rows], store.require_redaction_pairs(), apply_patterns=True)}

    @router.get("/executions/{execution_id}")
    def detail(execution_id: str) -> dict:
        with store._lock, store._connect() as conn:
            row = conn.execute("SELECT * FROM task_executions WHERE execution_id=?", (execution_id,)).fetchone()
            if not row:
                raise HTTPException(404, "执行记录不存在")
            result = _item(row)
            events = _latest_events(conn, result["run_id"], execution_id)
            frames = conn.execute("SELECT event_seq FROM task_execution_frames WHERE execution_id=? ORDER BY event_seq",
                                  (execution_id,)).fetchall()
            signoff = conn.execute("SELECT approved, reviewed_at FROM task_execution_signoffs WHERE execution_id=?",
                                   (execution_id,)).fetchone()
        user = next((event for event in events if event.get("kind") == "user_message"), {})
        report = next((event.get("report") for event in reversed(events) if event.get("kind") == "task_validation"), {})
        checks = report.get("checks") if isinstance(report, dict) else []
        timeline = json.loads(result.pop("timeline_json"))
        calls = {event.get("event_seq"): _tag(event.get("tool_call_id")) for event in events
                 if event.get("kind") == "tool_end" and type(event.get("event_seq")) is int}
        for step in timeline:
            if step["kind"] == "tool_end" and calls.get(step["seq"]):
                step["tool_call_id"] = calls[step["seq"]]
        result.update({
            "timeline": timeline, "frames": [frame[0] for frame in frames],
            "prompt": str(user.get("content") or "").split("\n\n[操作员手动引用]", 1)[0],
            "rules": user.get("rules") if isinstance(user.get("rules"), list) else [],
            "checks": checks if isinstance(checks, list) else [],
            "history_available": bool(user),
            "signoff": dict(signoff) if signoff else None,
            "reply": str(next((event.get("content") for event in reversed(events)
                               if event.get("kind") == "assistant_message" and not event.get("has_tool_calls")), "") or ""),
        })
        return redact_secret_values(result, store.require_redaction_pairs(), apply_patterns=True)

    @router.post("/executions/{execution_id}/signoff")
    def signoff(execution_id: str, body: _Signoff) -> dict:
        with store._lock, store._connect(immediate=True) as conn:
            row = conn.execute("SELECT run_id,status,timeline_json FROM task_executions WHERE execution_id=?",
                               (execution_id,)).fetchone()
            if not row:
                raise HTTPException(404, "执行记录不存在")
            check = next((item for item in reversed(json.loads(row["timeline_json"])) if item["kind"] == "task_validation"), {})
            if row["status"] not in _TERMINAL or not check.get("manual"):
                raise HTTPException(409, "此轮次无需人工签收")
            reviewed_at = time.time()
            changed = conn.execute("INSERT OR IGNORE INTO task_execution_signoffs VALUES(?,?,?)",
                                   (execution_id, body.approved, reviewed_at)).rowcount
            if not changed:
                raise HTTPException(409, "此记录已签收，请刷新后查看")
            store._insert_audit_in_conn(conn, "execution", "signoff", {
                "run_id": row["run_id"], "execution_id": execution_id, "approved": body.approved,
            })
        return {"approved": int(body.approved), "reviewed_at": reviewed_at}

    @router.post("/executions/{execution_id}/recheck")
    def recheck(execution_id: str, body: _Recheck) -> dict:
        with store._lock, store._connect() as conn:
            row = conn.execute("SELECT run_id FROM task_executions WHERE execution_id=?", (execution_id,)).fetchone()
            if not row:
                raise HTTPException(404, "执行记录不存在")
            events = _latest_events(conn, row[0], execution_id)
        if body.through_seq is not None:
            events = [event for index, event in enumerate(events)
                      if (_number(event.get("event_seq")) or index + 1) <= body.through_seq]
        if not any(event.get("kind") == "user_message" for event in events):
            raise HTTPException(409, "本轮历史已精简，仅可查看摘要")
        pairs = store.require_redaction_pairs()
        try:
            report = evaluate_rules(store, row[0], redact_secret_values(events, pairs, apply_patterns=True), body.rules)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return redact_secret_values(report, pairs, apply_patterns=True)

    @router.put("/executions/{execution_id}/baseline")
    def pin(execution_id: str, body: _Pin) -> dict:
        with store._lock, store._connect() as conn:
            row = conn.execute("SELECT status FROM task_executions WHERE execution_id=?", (execution_id,)).fetchone()
            if not row:
                raise HTTPException(404, "执行记录不存在")
            if body.enabled and row[0] not in _TERMINAL:
                raise HTTPException(409, "请先等待执行结束")
            conn.execute("UPDATE task_executions SET baseline=? WHERE execution_id=?", (body.enabled, execution_id))
        return {"baseline": body.enabled}

    @router.get("/executions/{execution_id}/compare/{baseline_id}")
    def compare(execution_id: str, baseline_id: str) -> dict:
        try:
            return compare_executions(store, execution_id, baseline_id)
        except KeyError as exc:
            raise HTTPException(404, "执行记录不存在") from exc

    @router.post("/executions/{execution_id}/frames/{seq}")
    async def upload_frame(execution_id: str, seq: int, request: Request, confirmed: bool = False) -> dict:
        if not confirmed:
            raise HTTPException(400, "请先确认图片不含敏感信息")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > _MAX_FRAME:
                raise HTTPException(413, "关键帧不能超过 2 MiB")
            data.extend(chunk)
        info = detect_raster_image(bytes(data))
        if not info or info[0] not in {"image/png", "image/jpeg"} or not all(0 < side <= 4096 for side in info[1:]):
            raise HTTPException(422, "仅支持尺寸不超过 4096px 的 PNG / JPEG 图片")
        with store._lock, store._connect(immediate=True) as conn:
            row = conn.execute("SELECT timeline_json FROM task_executions WHERE execution_id=?", (execution_id,)).fetchone()
            if not row or not any(event["seq"] == seq for event in json.loads(row[0])):
                raise HTTPException(404, "执行事件不存在")
            count = conn.execute("SELECT COUNT(*) FROM task_execution_frames WHERE execution_id=? AND event_seq<>?",
                                 (execution_id, seq)).fetchone()[0]
            if count >= 10:
                raise HTTPException(409, "每轮最多保存 10 张关键帧")
            conn.execute("INSERT OR REPLACE INTO task_execution_frames(execution_id,event_seq,image) VALUES (?,?,?)",
                         (execution_id, seq, data))
        return {"event_seq": seq}

    @router.get("/executions/{execution_id}/frames/{seq}")
    def get_frame(execution_id: str, seq: int) -> Response:
        with store._connect() as conn:
            row = conn.execute("SELECT image FROM task_execution_frames WHERE execution_id=? AND event_seq=?",
                               (execution_id, seq)).fetchone()
        info = detect_raster_image(row[0]) if row else None
        if not info:
            raise HTTPException(404, "关键帧不存在")
        return Response(row[0], media_type=info[0], headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.delete("/executions/{execution_id}/frames/{seq}")
    def delete_frame(execution_id: str, seq: int) -> dict:
        with store._lock, store._connect() as conn:
            conn.execute("DELETE FROM task_execution_frames WHERE execution_id=? AND event_seq=?", (execution_id, seq))
        return {"deleted": True}

    return router

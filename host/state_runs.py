"""Agent run, folder, budget, browser-profile and site-memory persistence mixin."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from typing import Any
from .state_common import (
    _protect_hitl_history,
    build_secret_redactor,
)
from .budget import normalize_budget_limits
from .document_parser import normalize_document_site

_INLINE_SECRET_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_\-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bBearer\s+[A-Za-z0-9._\-]{20,}\b)"
)
_BROWSER_PROFILE_META_COLS = (
    "id, name, site, proxy_region, locale, timezone, notes, "
    "cookie_count, origin_count, fingerprint_json, created_at, updated_at, "
    "LENGTH(storage_state_enc) AS enc_len, SUBSTR(storage_state_enc, -24) AS enc_tail"
)

_PROFILE_FP_KEYS = {
    "os", "window", "webgl_config", "cpu", "fonts",
    "fingerprint_preset", "canvas_noise", "block_webrtc",
    "block_webgl", "disable_coop", "humanize", "enable_cache",
}


def _normalize_profile_fingerprint(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("fingerprint 必须为 JSON 对象")
    unknown = sorted(set(raw) - _PROFILE_FP_KEYS)
    if unknown:
        raise ValueError(f"fingerprint 包含不支持的字段：{', '.join(map(str, unknown))}")
    out: dict[str, Any] = {}
    if raw.get("os") is not None:
        os_name = str(raw["os"]).strip().lower()
        if os_name not in {"windows", "macos", "linux"}:
            raise ValueError("fingerprint.os 仅支持 windows / macos / linux")
        out["os"] = os_name
    if raw.get("window") is not None:
        win = raw["window"]
        if not isinstance(win, (list, tuple)) or len(win) != 2 or not all(isinstance(v, int) and not isinstance(v, bool) for v in win):
            raise ValueError("fingerprint.window 必须是 [width, height] 整数数组")
        if not (320 <= win[0] <= 3840 and 320 <= win[1] <= 2160):
            raise ValueError("fingerprint.window 超出 320..3840 × 320..2160 范围")
        out["window"] = [int(win[0]), int(win[1])]
    if raw.get("webgl_config") is not None:
        wg = raw["webgl_config"]
        if not isinstance(wg, (list, tuple)) or len(wg) != 2 or not all(isinstance(v, str) and v.strip() for v in wg):
            raise ValueError("fingerprint.webgl_config 必须是两个非空字符串")
        out["webgl_config"] = [str(v).strip() for v in wg]
    if raw.get("cpu") is not None:
        cpu = raw["cpu"]
        if not isinstance(cpu, dict) or set(cpu) - {"arch", "manufacturer"}:
            raise ValueError("fingerprint.cpu 仅支持 arch / manufacturer")
        clean_cpu: dict[str, str] = {}
        if cpu.get("arch") is not None:
            arch = str(cpu["arch"]).strip().lower()
            if arch not in {"x86", "arm"}:
                raise ValueError("fingerprint.cpu.arch 仅支持 x86 / arm")
            clean_cpu["arch"] = arch
        if cpu.get("manufacturer") is not None:
            manufacturer = str(cpu["manufacturer"]).strip().lower()
            if not manufacturer or len(manufacturer) > 32 or not re.fullmatch(r"[a-z0-9_-]+", manufacturer):
                raise ValueError("fingerprint.cpu.manufacturer 格式无效")
            clean_cpu["manufacturer"] = manufacturer
        if clean_cpu:
            out["cpu"] = clean_cpu
    if raw.get("fonts") is not None:
        fonts = raw["fonts"]
        if not isinstance(fonts, list) or len(fonts) > 64 or not all(isinstance(v, str) and v.strip() for v in fonts):
            raise ValueError("fingerprint.fonts 必须是最多 64 个字体名称")
        out["fonts"] = [v.strip()[:128] for v in fonts]
    for key in _PROFILE_FP_KEYS - {"os", "window", "webgl_config", "cpu", "fonts"}:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"fingerprint.{key} 必须是布尔值")
            out[key] = raw[key]
    return out


class RunsMixin:
    def delete_run_folder(self, folder_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE agent_runs SET folder_id = '' WHERE folder_id = ?", (folder_id,))
            cur = conn.execute("DELETE FROM run_folders WHERE id = ?", (folder_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("run_folder", "delete", {"folder_id": folder_id})
        return deleted

    def save_agent_run(
        self,
        run_id: str,
        *,
        title: str,
        provider_id: str,
        status: str,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        folder_id: str | None = None,
        usage: dict[str, Any] | None = None,
        checkpoint: dict[str, Any] | None = None,
        workflow_plan: dict[str, Any] | None = None,
        compaction: dict[str, Any] | None = None,
        messages_json_override: str | None = None,
        events_json_override: str | None = None,
        skip_messages_update: bool = False,
        skip_events_update: bool = False,
        skip_execution_capture: bool = False,
    ) -> None:
        now = time.time()
        clean_folder = (folder_id or "").strip()
        usage_json = json.dumps(usage or {}, ensure_ascii=False)
        cp_json = json.dumps(checkpoint or {}, ensure_ascii=False)
        plan_json = json.dumps(workflow_plan or {}, ensure_ascii=False)
        comp_json = json.dumps(compaction or {}, ensure_ascii=False)

        def _get_ev_json() -> str:
            return (
                events_json_override
                if events_json_override is not None
                else json.dumps(events[-300:], ensure_ascii=False)
            )

        def _get_msg_json() -> str:
            return (
                messages_json_override
                if messages_json_override is not None
                else json.dumps(_protect_hitl_history(messages), ensure_ascii=False)
            )

        with self._lock, self._connect() as conn:
            if clean_folder:
                exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (clean_folder,)).fetchone()
                if not exists:
                    clean_folder = ""
            did_fast_update = False
            if skip_messages_update and skip_events_update:
                cur = conn.execute(
                    """
                    UPDATE agent_runs
                    SET status = ?,
                        updated_at = ?,
                        usage_json = ?,
                        checkpoint_json = CASE WHEN ? = '{}' THEN agent_runs.checkpoint_json ELSE ? END,
                        plan_json = CASE WHEN ? = '{}' THEN agent_runs.plan_json ELSE ? END,
                        compaction_json = CASE WHEN ? = '{}' THEN agent_runs.compaction_json ELSE ? END
                    WHERE id = ?
                    """,
                    (
                        status,
                        now,
                        usage_json,
                        cp_json,
                        cp_json,
                        plan_json,
                        plan_json,
                        comp_json,
                        comp_json,
                        run_id,
                    ),
                )
                did_fast_update = cur.rowcount > 0
            elif skip_messages_update:
                ev_json = _get_ev_json()
                cur = conn.execute(
                    """
                    UPDATE agent_runs
                    SET status = ?,
                        updated_at = ?,
                        events_json = ?,
                        usage_json = ?,
                        checkpoint_json = CASE WHEN ? = '{}' THEN agent_runs.checkpoint_json ELSE ? END,
                        plan_json = CASE WHEN ? = '{}' THEN agent_runs.plan_json ELSE ? END,
                        compaction_json = CASE WHEN ? = '{}' THEN agent_runs.compaction_json ELSE ? END
                    WHERE id = ?
                    """,
                    (
                        status,
                        now,
                        ev_json,
                        usage_json,
                        cp_json,
                        cp_json,
                        plan_json,
                        plan_json,
                        comp_json,
                        comp_json,
                        run_id,
                    ),
                )
                did_fast_update = cur.rowcount > 0
            elif skip_events_update:
                msg_json = _get_msg_json()
                cur = conn.execute(
                    """
                    UPDATE agent_runs
                    SET status = ?,
                        updated_at = ?,
                        messages_json = ?,
                        usage_json = ?,
                        checkpoint_json = CASE WHEN ? = '{}' THEN agent_runs.checkpoint_json ELSE ? END,
                        plan_json = CASE WHEN ? = '{}' THEN agent_runs.plan_json ELSE ? END,
                        compaction_json = CASE WHEN ? = '{}' THEN agent_runs.compaction_json ELSE ? END
                    WHERE id = ?
                    """,
                    (
                        status,
                        now,
                        msg_json,
                        usage_json,
                        cp_json,
                        cp_json,
                        plan_json,
                        plan_json,
                        comp_json,
                        comp_json,
                        run_id,
                    ),
                )
                did_fast_update = cur.rowcount > 0
            if not did_fast_update:
                msg_json = _get_msg_json()
                ev_json = _get_ev_json()
                conn.execute(
                    """
                    INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, folder_id, messages_json, events_json, usage_json, checkpoint_json, plan_json, compaction_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        messages_json=excluded.messages_json,
                        events_json=excluded.events_json,
                        usage_json=excluded.usage_json,
                        checkpoint_json=CASE WHEN excluded.checkpoint_json = '{}' THEN agent_runs.checkpoint_json ELSE excluded.checkpoint_json END,
                        plan_json=CASE WHEN excluded.plan_json = '{}' THEN agent_runs.plan_json ELSE excluded.plan_json END,
                        compaction_json=CASE WHEN excluded.compaction_json = '{}' THEN agent_runs.compaction_json ELSE excluded.compaction_json END
                    """,
                    (
                        run_id,
                        title[:120],
                        provider_id,
                        status,
                        now,
                        now,
                        clean_folder,
                        msg_json,
                        ev_json,
                        usage_json,
                        cp_json,
                        plan_json,
                        comp_json,
                    ),
                )
            if not skip_execution_capture:
                from .executions import capture_executions
                for event in reversed(events):
                    if isinstance(event, dict) and event.get("kind") == "user_message" and event.get("execution_id"):
                        if event.get("project_id") and not conn.execute(
                            "SELECT 1 FROM task_executions WHERE execution_id=?", (event["execution_id"],)
                        ).fetchone():
                            conn.execute(
                                "INSERT OR IGNORE INTO project_runs(project_id,run_id) SELECT id,? FROM projects WHERE id=?",
                                (run_id, event["project_id"]),
                            )
                        break
                capture_executions(conn, run_id, status, events)

    def update_agent_run_compaction(self, run_id: str, compaction: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET compaction_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(compaction or {}, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def commit_run_compaction(
        self,
        run_id: str,
        *,
        expected_msg_count: int,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        usage: dict[str, Any],
        compaction: dict[str, Any],
    ) -> str:
        """Atomically commit manual compaction to an existing idle SQLite run (UPDATE only).

        Returns `"ok"`, `"not_found"`, `"busy"`, or `"changed"` so concurrent deletion or
        run startup can never resurrect a deleted row or clobber a newly started run.
        """
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT status, messages_json FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return "not_found"
            if str(row["status"] or "") in ("running", "waiting_for_human"):
                return "busy"
            try:
                cur_msgs = json.loads(row["messages_json"] or "[]")
            except (TypeError, ValueError):
                cur_msgs = []
            if not isinstance(cur_msgs, list) or len(cur_msgs) != expected_msg_count:
                return "changed"
            conn.execute(
                """
                UPDATE agent_runs
                SET messages_json = ?, events_json = ?, usage_json = ?, compaction_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(_protect_hitl_history(messages), ensure_ascii=False),
                    json.dumps(events[-300:], ensure_ascii=False),
                    json.dumps(usage or {}, ensure_ascii=False),
                    json.dumps(compaction or {}, ensure_ascii=False),
                    time.time(),
                    run_id,
                ),
            )
            return "ok"

    def create_forked_agent_run(
        self,
        *,
        source_run_id: str,
        new_run_id: str,
        title: str,
        provider_id: str,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        folder_id: str = "",
        usage: dict[str, Any] | None = None,
        audit_detail: dict[str, Any] | None = None,
        require_source_exists: bool = True,
    ) -> list[tuple[str, str]]:
        """Atomically persist a forked run + its audit entry inside a single IMMEDIATE transaction.

        Prepares redaction pairs BEFORE opening the write transaction so redaction failures never
        leave orphan rows, and rolls back automatically if source was concurrently deleted or
        audit insertion fails (P1-04).
        """
        secret_pairs = self.require_redaction_pairs()
        now = time.time()
        clean_folder = (folder_id or "").strip()
        msg_json = json.dumps(_protect_hitl_history(messages), ensure_ascii=False)
        ev_json = json.dumps(events[-300:], ensure_ascii=False)
        usage_json = json.dumps(usage or {}, ensure_ascii=False)
        detail = dict(audit_detail or {})
        detail.setdefault("source_run_id", source_run_id)
        detail.setdefault("new_run_id", new_run_id)

        with self._lock, self._connect(immediate=True) as conn:
            if require_source_exists:
                src_exists = conn.execute(
                    "SELECT 1 FROM agent_runs WHERE id = ?",
                    (source_run_id,),
                ).fetchone()
                if not src_exists:
                    raise KeyError(f"Source run not found: {source_run_id}")
            if clean_folder:
                exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (clean_folder,)).fetchone()
                if not exists:
                    clean_folder = ""
            conn.execute(
                """
                INSERT INTO agent_runs (
                    id, title, provider_id, status, created_at, updated_at,
                    folder_id, messages_json, events_json, usage_json,
                    checkpoint_json, plan_json, compaction_json
                )
                VALUES (?, ?, ?, 'stopped', ?, ?, ?, ?, ?, ?, '{}', '{}', '{}')
                """,
                (
                    new_run_id,
                    title[:120],
                    provider_id,
                    now,
                    now,
                    clean_folder,
                    msg_json,
                    ev_json,
                    usage_json,
                ),
            )
            self._insert_audit_in_conn(conn, "agent_run", "fork", detail)
        return secret_pairs

    def update_agent_run_checkpoint(self, run_id: str, checkpoint: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET checkpoint_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(checkpoint, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def update_agent_run_plan(self, run_id: str, workflow_plan: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET plan_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(workflow_plan or {}, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def list_interrupted_agent_runs(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, provider_id, status FROM agent_runs WHERE status IN ('running', 'waiting_for_human')"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _format_run_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["is_pinned"] = bool(d.get("is_pinned", 0))
        d["is_archived"] = bool(d.get("is_archived", 0))
        d["folder_id"] = str(d.get("folder_id") or "")
        return d

    def list_agent_runs(
        self,
        *,
        archived: bool = False,
        include_all: bool = False,
        search: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_all:
            clauses.append("is_archived = ?")
            params.append(1 if archived else 0)
        kw = search.strip()
        if kw:
            clauses.append("title LIKE ?")
            params.append(f"%{kw}%")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id
                FROM agent_runs
                {where_sql}
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._format_run_row(r) for r in rows]

    def list_active_agent_run_ids(self) -> list[str]:
        """Return IDs of all agent runs currently `running` or `waiting_for_human` in SQLite."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM agent_runs WHERE status IN ('running', 'waiting_for_human')"
            ).fetchall()
        return [str(r["id"]) for r in rows if r["id"]]

    def count_agent_runs(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END), 0) AS active_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END), 0) AS archived_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 0 AND is_pinned = 1 THEN 1 ELSE 0 END), 0) AS pinned_cnt
                FROM agent_runs
                """
            ).fetchone()
        return {
            "active": int(row["active_cnt"] if row else 0),
            "archived": int(row["archived_cnt"] if row else 0),
            "pinned": int(row["pinned_cnt"] if row else 0),
        }

    def get_agent_run_meta(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        return self._format_run_row(row) if row else None

    def get_agent_run(self, run_id: str, *, include_messages: bool = True) -> dict[str, Any] | None:
        message_column = ", messages_json" if include_messages else ""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id, events_json, usage_json, checkpoint_json, plan_json, compaction_json{message_column} FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        d = self._format_run_row(row)
        if include_messages:
            d["messages"] = _protect_hitl_history(json.loads(d.pop("messages_json", "[]")))
        d["events"] = json.loads(d.pop("events_json", "[]"))
        try:
            d["usage"] = json.loads(d.pop("usage_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["usage"] = {}
        try:
            d["checkpoint"] = json.loads(d.pop("checkpoint_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["checkpoint"] = {}
        try:
            d["workflow_plan"] = json.loads(d.pop("plan_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["workflow_plan"] = {}
        try:
            d["compaction"] = json.loads(d.pop("compaction_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["compaction"] = {}
        return d

    def update_agent_run_meta(
        self,
        run_id: str,
        *,
        title: str | None = None,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any] | None:
        cleaned_title: str | None = None
        if title is not None:
            cleaned_title = title.strip()[:120]
            if not cleaned_title:
                raise ValueError("会话名称不能为空")

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if not row:
                return None

            next_title = cleaned_title if cleaned_title is not None else row["title"]
            next_pinned = int(bool(is_pinned)) if is_pinned is not None else int(row["is_pinned"])
            next_archived = int(bool(is_archived)) if is_archived is not None else int(row["is_archived"])
            next_folder = str(row["folder_id"] or "")
            if folder_id is not None:
                cand = folder_id.strip()
                if cand:
                    exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (cand,)).fetchone()
                    if not exists:
                        raise ValueError("目标目录不存在")
                next_folder = cand

            if is_archived is True and is_pinned is None:
                next_pinned = 0
            elif is_pinned is True and is_archived is None:
                next_archived = 0

            conn.execute(
                "UPDATE agent_runs SET title = ?, is_pinned = ?, is_archived = ?, folder_id = ? WHERE id = ?",
                (next_title, next_pinned, next_archived, next_folder, run_id),
            )
            updated = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()

        result = self._format_run_row(updated)
        self.log_audit(
            "agent_run",
            "update_meta",
            {
                "run_id": run_id,
                "title": result["title"],
                "is_pinned": result["is_pinned"],
                "is_archived": result["is_archived"],
                "folder_id": result["folder_id"],
            },
        )
        return result

    def get_run_analysis(self, run_id: str) -> tuple[str, list[str]]:
        with self._connect() as conn:
            row = conn.execute('SELECT mode, selected_json FROM run_analysis WHERE run_id=?', (run_id,)).fetchone()
        return (row['mode'], self._json_load(row['selected_json'], [])) if row else ('auto', [])

    def set_run_analysis(self, run_id: str, mode: str, selected: list[str]) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            if not conn.execute('SELECT 1 FROM agent_runs WHERE id=?', (run_id,)).fetchone():
                raise KeyError(run_id)
            conn.execute(
                'INSERT INTO run_analysis VALUES (?,?,?) ON CONFLICT(run_id) DO UPDATE SET '
                'mode=excluded.mode, selected_json=excluded.selected_json',
                (run_id, mode, json.dumps(selected)),
            )

    def delete_agent_run(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM agent_runs WHERE id = ?", (run_id,))
            deleted = cur.rowcount > 0
            conn.execute('DELETE FROM run_analysis WHERE run_id=?', (run_id,))
            for doc in conn.execute(
                "SELECT id, evidence_json, source_run_id FROM research_documents WHERE evidence_json != '[]'"
            ).fetchall():
                refs = self._json_load(doc['evidence_json'], [])
                kept = [ref for ref in refs if self.document_reference(ref, doc['source_run_id'])[0] != run_id]
                if len(kept) != len(refs):
                    conn.execute('UPDATE research_documents SET evidence_json=? WHERE id=?', (json.dumps(kept), doc['id']))
        if deleted:
            self.log_audit("agent_run", "delete", {"run_id": run_id})
        return deleted

    def update_agent_run_budget(
        self,
        run_id: str,
        *,
        max_steps: int = 0,
        max_tokens: int = 0,
        max_cost_usd: float = 0.0,
    ) -> dict[str, Any] | None:
        normalized = normalize_budget_limits(
            max_steps=max_steps,
            max_tokens=max_tokens,
            max_cost_usd=max_cost_usd,
        )
        limits_dict = {
            "max_steps": normalized.max_steps,
            "max_tokens": normalized.max_tokens,
            "max_cost_usd": normalized.max_cost_usd,
        }
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT usage_json FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            usage = self._json_load(row["usage_json"], {})
            if not isinstance(usage, dict):
                usage = {}
            usage["budget_limits"] = limits_dict
            usage["budget_limits_custom"] = True
            conn.execute(
                "UPDATE agent_runs SET usage_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(usage, ensure_ascii=False), time.time(), run_id),
            )
        return usage

    def upsert_browser_profile(
        self,
        *,
        profile_id: str = "",
        name: str,
        site: str = "",
        proxy_region: str = "any",
        locale: str = "en-US",
        timezone: str = "UTC",
        notes: str = "",
        storage_state: dict[str, Any] | None = None,
        fingerprint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:120]
        if not clean_name:
            raise ValueError("环境档案名称不能为空")
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
        clean_region = (proxy_region or "any").strip().lower()[:32] or "any"
        clean_locale = (locale or "en-US").strip()[:32] or "en-US"
        clean_tz = (timezone or "UTC").strip()[:64] or "UTC"
        clean_notes = (notes or "").strip()[:1000]
        pid = (profile_id or "").strip() or f"bprof_{uuid.uuid4().hex[:12]}"
        now = time.time()

        with self._lock, self._connect(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
            if fingerprint is not None:
                if not isinstance(fingerprint, dict):
                    raise ValueError("fingerprint 必须为 JSON 对象")
                clean_fp = _normalize_profile_fingerprint(fingerprint)
                fp_json = json.dumps(clean_fp, ensure_ascii=False, sort_keys=True)
                if len(fp_json.encode("utf-8")) > 16_384:
                    raise ValueError("浏览器环境档案 fingerprint 超出 16KB 上限")
            elif existing is not None:
                fp_json = str(existing["fingerprint_json"] or "{}") if "fingerprint_json" in existing.keys() else "{}"
            else:
                fp_json = "{}"
            if storage_state is not None:
                if not isinstance(storage_state, dict):
                    raise ValueError("storage_state 必须为 JSON 对象")
                raw_cookies = storage_state.get("cookies")
                raw_origins = storage_state.get("origins")
                cookies = [c for c in raw_cookies if isinstance(c, dict)] if isinstance(raw_cookies, list) else []
                origins = [o for o in raw_origins if isinstance(o, dict)] if isinstance(raw_origins, list) else []
                normalized_state = {"cookies": cookies[:2000], "origins": origins[:200]}
                serialized = json.dumps(normalized_state, ensure_ascii=False)
                if len(serialized.encode("utf-8")) > 2 * 1024 * 1024:
                    raise ValueError("浏览器环境档案存储态超出 2MB 上限")
                state_enc = self.encrypt_secret(serialized)
                cookie_count = len(cookies)
                origin_count = len(origins)
            elif existing is not None:
                state_enc = str(existing["storage_state_enc"] or "")
                cookie_count = int(existing["cookie_count"] or 0)
                origin_count = int(existing["origin_count"] or 0)
            else:
                state_enc = self.encrypt_secret(json.dumps({"cookies": [], "origins": []}))
                cookie_count = 0
                origin_count = 0

            created_at = float(existing["created_at"]) if existing is not None else now
            conn.execute(
                """
                INSERT INTO browser_profiles (
                    id, name, site, proxy_region, locale, timezone, notes,
                    cookie_count, origin_count, storage_state_enc, fingerprint_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    site=excluded.site,
                    proxy_region=excluded.proxy_region,
                    locale=excluded.locale,
                    timezone=excluded.timezone,
                    notes=excluded.notes,
                    cookie_count=excluded.cookie_count,
                    origin_count=excluded.origin_count,
                    storage_state_enc=excluded.storage_state_enc,
                    fingerprint_json=excluded.fingerprint_json,
                    updated_at=excluded.updated_at
                """,
                (
                    pid,
                    clean_name,
                    clean_site,
                    clean_region,
                    clean_locale,
                    clean_tz,
                    clean_notes,
                    cookie_count,
                    origin_count,
                    state_enc,
                    fp_json,
                    created_at,
                    now,
                ),
            )
            self._insert_audit_in_conn(
                conn,
                "browser_profile",
                "upsert",
                {"profile_id": pid, "name": clean_name, "site": clean_site, "cookie_count": cookie_count},
                ts=now,
            )
            key_tag = self._get_vault_key_tag()
            if storage_state is not None or existing is None:
                unreadable_now = False
            else:
                _, unreadable_now = self.verify_encrypted_field(state_enc)
            if len(self._profile_verify_cache) >= 512:
                self._profile_verify_cache.clear()
            self._profile_verify_cache[(pid, now, len(state_enc), state_enc[-24:], key_tag)] = bool(unreadable_now)
        prof = self.get_browser_profile(pid, include_state=False)
        assert prof is not None
        return prof

    def _resolve_profile_unreadable_batch(
        self, conn: sqlite3.Connection, rows: list[sqlite3.Row]
    ) -> dict[str, bool]:
        key_tag = self._get_vault_key_tag()
        result: dict[str, bool] = {}
        missing_ids: list[str] = []
        row_cache_keys: dict[str, tuple[str, float, int, str, bytes]] = {}
        for r in rows:
            pid = str(r["id"])
            upd = float(r["updated_at"] or 0.0)
            enc_len = int(r["enc_len"] or 0)
            enc_tail = str(r["enc_tail"] or "")
            ckey = (pid, upd, enc_len, enc_tail, key_tag)
            row_cache_keys[pid] = ckey
            cached = self._profile_verify_cache.get(ckey)
            if cached is not None:
                result[pid] = cached
            else:
                missing_ids.append(pid)
        if missing_ids:
            placeholders = ",".join("?" for _ in missing_ids)
            enc_rows = conn.execute(
                f"SELECT id, storage_state_enc FROM browser_profiles WHERE id IN ({placeholders})",
                tuple(missing_ids),
            ).fetchall()
            if len(self._profile_verify_cache) >= 512:
                self._profile_verify_cache.clear()
            for er in enc_rows:
                pid = str(er["id"])
                _, unreadable = self.verify_encrypted_field(str(er["storage_state_enc"] or ""))
                result[pid] = bool(unreadable)
                ckey = row_cache_keys.get(pid)
                if ckey is not None:
                    self._profile_verify_cache[ckey] = bool(unreadable)
        return result

    def list_browser_profiles(self, *, site: str = "") -> list[dict[str, Any]]:
        clean_site = (normalize_document_site(site) or site.strip().lower()) if (site or "").strip() else ""
        with self._lock, self._connect() as conn:
            if clean_site:
                rows = conn.execute(
                    f"SELECT {_BROWSER_PROFILE_META_COLS} FROM browser_profiles WHERE LOWER(site) = LOWER(?) ORDER BY updated_at DESC",
                    (clean_site,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_BROWSER_PROFILE_META_COLS} FROM browser_profiles ORDER BY updated_at DESC"
                ).fetchall()
            unreadable_map = self._resolve_profile_unreadable_batch(conn, rows)
        return [
            self._row_to_browser_profile(
                r, include_state=False, preverified_unreadable=unreadable_map.get(str(r["id"]), False)
            )
            for r in rows
        ]

    def get_browser_profile(self, profile_id: str, *, include_state: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            if include_state:
                row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (profile_id,)).fetchone()
                if not row:
                    return None
                return self._row_to_browser_profile(row, include_state=True)
            row = conn.execute(
                f"SELECT {_BROWSER_PROFILE_META_COLS} FROM browser_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if not row:
                return None
            unreadable_map = self._resolve_profile_unreadable_batch(conn, [row])
            return self._row_to_browser_profile(
                row, include_state=False, preverified_unreadable=unreadable_map.get(str(row["id"]), False)
            )

    def _row_to_browser_profile(
        self,
        row: sqlite3.Row,
        *,
        include_state: bool = False,
        preverified_unreadable: bool | None = None,
    ) -> dict[str, Any]:
        if include_state:
            enc = str(row["storage_state_enc"] or "")
            plain, _, unreadable = self._inspect_encrypted_field(enc)
        elif preverified_unreadable is not None:
            plain = ""
            unreadable = bool(preverified_unreadable)
        else:
            enc = str(row["storage_state_enc"] or "") if "storage_state_enc" in row.keys() else ""
            plain = ""
            _, unreadable = self.verify_encrypted_field(enc)
        raw_fp_json = str(row["fingerprint_json"] or "{}") if "fingerprint_json" in row.keys() else "{}"
        parsed_fp = self._json_load(raw_fp_json, {})
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "name": str(row["name"] or ""),
            "site": str(row["site"] or ""),
            "proxy_region": str(row["proxy_region"] or "any"),
            "locale": str(row["locale"] or "en-US"),
            "timezone": str(row["timezone"] or "UTC"),
            "notes": str(row["notes"] or ""),
            "fingerprint": parsed_fp if isinstance(parsed_fp, dict) else {},
            "cookie_count": int(row["cookie_count"] or 0),
            "origin_count": int(row["origin_count"] or 0),
            "state_unreadable": bool(unreadable),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if include_state:
            if unreadable:
                raise ValueError("浏览器环境档案密钥材料已变更或损坏，无法解密存储态")
            parsed = self._json_load(plain, {"cookies": [], "origins": []}) if plain else {"cookies": [], "origins": []}
            item["storage_state"] = parsed if isinstance(parsed, dict) else {"cookies": [], "origins": []}
        return item

    def delete_browser_profile(self, profile_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM browser_profiles WHERE id = ?", (profile_id,))
            if cur.rowcount > 0:
                for k in [k for k in self._profile_verify_cache if k[0] == profile_id]:
                    self._profile_verify_cache.pop(k, None)
                self._insert_audit_in_conn(conn, "browser_profile", "delete", {"profile_id": profile_id})
                return True
        return False

    def record_site_resource_outcome(
        self,
        kind: str,
        resource_key: str,
        site: str,
        *,
        ok: bool,
        reason: str = "",
    ) -> None:
        clean_kind = (kind or "").strip().lower()[:32]
        clean_key = (resource_key or "").strip()[:160]
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()[:120]) if raw_site else ""
        if clean_kind not in ("proxy", "mail_domain") or not clean_key or not clean_site:
            return
        if clean_site in ("通用", "general", "manual", "default"):
            return
        now = time.time()
        clean_reason = (reason or "").strip()[:240]
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT ok_count, fail_count, consecutive_fails FROM site_resource_stats WHERE kind = ? AND resource_key = ? AND site = ?",
                (clean_kind, clean_key, clean_site),
            ).fetchone()
            ok_cnt = int(row["ok_count"] or 0) if row else 0
            fail_cnt = int(row["fail_count"] or 0) if row else 0
            consec = int(row["consecutive_fails"] or 0) if row else 0
            if ok:
                ok_cnt += 1
                consec = 0
                cooldown_until = 0.0
                status = "ok"
            else:
                fail_cnt += 1
                consec += 1
                status = "blocked"
                if consec >= 3:
                    cooldown_until = now + min(3600.0, 300.0 * (2 ** min(consec - 3, 4)))
                else:
                    cooldown_until = 0.0
            conn.execute(
                """
                INSERT INTO site_resource_stats (
                    kind, resource_key, site, ok_count, fail_count, consecutive_fails,
                    cooldown_until, last_status, last_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, resource_key, site) DO UPDATE SET
                    ok_count=excluded.ok_count,
                    fail_count=excluded.fail_count,
                    consecutive_fails=excluded.consecutive_fails,
                    cooldown_until=excluded.cooldown_until,
                    last_status=excluded.last_status,
                    last_reason=excluded.last_reason,
                    updated_at=excluded.updated_at
                """,
                (
                    clean_kind,
                    clean_key,
                    clean_site,
                    ok_cnt,
                    fail_cnt,
                    consec,
                    cooldown_until,
                    status,
                    clean_reason,
                    now,
                ),
            )

    def get_site_resource_penalties(self, kind: str, site: str) -> dict[str, dict[str, Any]]:
        clean_kind = (kind or "").strip().lower()
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()) if raw_site else ""
        if not clean_kind or not clean_site:
            return {}
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM site_resource_stats WHERE kind = ? AND LOWER(site) = LOWER(?)",
                (clean_kind, clean_site),
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            cd = float(r["cooldown_until"] or 0.0)
            out[str(r["resource_key"])] = {
                "ok_count": int(r["ok_count"] or 0),
                "fail_count": int(r["fail_count"] or 0),
                "consecutive_fails": int(r["consecutive_fails"] or 0),
                "cooling": cd > now,
                "cooldown_until": cd,
                "last_status": str(r["last_status"] or ""),
            }
        return out

    def list_site_resource_stats(self, *, site: str = "", kind: str = "", limit: int = 100) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if (kind or "").strip():
            clauses.append("kind = ?")
            params.append(kind.strip().lower())
        if (site or "").strip():
            norm_site = normalize_document_site(site) or site.strip().lower()
            clauses.append("LOWER(site) = LOWER(?)")
            params.append(norm_site)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        capped = max(1, min(int(limit or 100), 300))
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM site_resource_stats {where_sql} ORDER BY updated_at DESC LIMIT ?",
                (*params, capped),
            ).fetchall()
        return [
            {
                "kind": str(r["kind"]),
                "resource_key": str(r["resource_key"]),
                "site": str(r["site"]),
                "ok_count": int(r["ok_count"] or 0),
                "fail_count": int(r["fail_count"] or 0),
                "consecutive_fails": int(r["consecutive_fails"] or 0),
                "cooling": float(r["cooldown_until"] or 0.0) > now,
                "cooldown_until": float(r["cooldown_until"] or 0.0),
                "last_status": str(r["last_status"] or ""),
                "last_reason": str(r["last_reason"] or ""),
                "updated_at": float(r["updated_at"] or 0.0),
            }
            for r in rows
        ]

    def find_site_memory_documents(
        self,
        prompt_text: str,
        *,
        explicit_sites: list[str] | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Match archived site research documents mentioned in `prompt_text` or `explicit_sites`."""
        text_low = (prompt_text or "").lower()
        explicit_norm: set[str] = set()
        for raw_s in explicit_sites or []:
            ns = normalize_document_site(str(raw_s or ""))
            if ns and ns not in ("通用", "general"):
                explicit_norm.add(ns.lower())
        # Extract domain-like tokens from prompt text
        for m in re.finditer(r"(?:https?://)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)", text_low):
            dom = normalize_document_site(m.group(1))
            if dom and dom not in ("通用", "general"):
                explicit_norm.add(dom.lower())

        with self._lock, self._connect() as conn:
            distinct_sites = [
                str(r["site"] or "").strip()
                for r in conn.execute(
                    "SELECT DISTINCT site FROM research_documents WHERE TRIM(site) != '' AND LOWER(TRIM(site)) NOT IN ('通用', 'general')"
                ).fetchall()
            ]
            matched_sites: set[str] = set()
            for ds in distinct_sites:
                ds_low = ds.lower()
                if ds_low in explicit_norm:
                    matched_sites.add(ds_low)
                    continue
                for cand in explicit_norm:
                    if cand == ds_low or cand.endswith(f".{ds_low}") or ds_low.endswith(f".{cand}"):
                        matched_sites.add(ds_low)
                        break
                else:
                    if len(ds_low) >= 4 and ds_low in text_low:
                        matched_sites.add(ds_low)

            if not matched_sites:
                return []
            placeholders = ",".join("?" for _ in matched_sites)
            capped = max(1, min(int(limit or 3), 6))
            rows = conn.execute(
                f"""
                SELECT doc.id, site, title, summary, body_md, confidence, updated_at
                FROM research_documents doc LEFT JOIN knowledge_document_lifecycle life ON life.id=doc.id
                WHERE LOWER(TRIM(site)) IN ({placeholders})
                  AND (life.id IS NULL OR (life.status='verified' AND life.doc_updated_at=doc.updated_at
                       AND (life.expires_at=0 OR life.expires_at>?) AND (life.review_at=0 OR life.review_at>?)))
                ORDER BY
                    CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    updated_at DESC
                LIMIT ?
                """,
                (*tuple(matched_sites), time.time(), time.time(), capped),
            ).fetchall()

        secret_pairs = [*self.get_vault_secret_pairs(), *self.get_provider_secret_pairs()]
        redactor = build_secret_redactor(secret_pairs, apply_patterns=True)
        results: list[dict[str, Any]] = []
        for r in rows:
            body_excerpt = str(r["body_md"] or "").strip()[:600]
            clean_title = _INLINE_SECRET_RE.sub(
                "[REDACTED]",
                str(redactor(str(r["title"] or ""))),
            )
            clean_summary = _INLINE_SECRET_RE.sub(
                "[REDACTED]",
                str(redactor(str(r["summary"] or ""))),
            )[:300]
            clean_excerpt = _INLINE_SECRET_RE.sub(
                "[REDACTED]",
                str(redactor(body_excerpt)),
            )
            results.append(
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "title": clean_title,
                    "summary": clean_summary,
                    "excerpt": clean_excerpt,
                    "confidence": str(r["confidence"] or "medium"),
                    "updated_at": float(r["updated_at"] or 0.0),
                }
            )
        return results

"""Source Library Batch Concurrent Jobs & True Cron Scheduler coordination."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import sqlite3
import time
import uuid
from typing import Any

from .cron_expr import next_cron_timestamp, validate_cron_expression
from .log_utils import log_exception
from .mail_site_usage import (
    SYSTEM_TAG_PAUSE_ID,
    SYSTEM_TAG_PAUSE_NAME,
    SYSTEM_TAG_PREFER_ID,
    SYSTEM_TAG_PREFER_NAME,
    normalize_site_key,
)
from .source_params import EXECUTABLE_SOURCE_LANGUAGES
from .state_common import json_load, redact_secret_values

_MAX_BATCH_ITEMS = 200
_MIN_CONCURRENCY = 1
_MAX_CONCURRENCY = 16
_TERMINAL_EXEC_STATUSES = frozenset({"succeeded", "failed", "stopped", "timeout", "cancelled"})
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def ensure_source_batch_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add Cron columns to `source_scripts` and create batch job tables."""
    has_sources = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'source_scripts'"
        ).fetchone()
        is not None
    )
    if has_sources:
        src_cols = {r["name"] for r in conn.execute("PRAGMA table_info(source_scripts)").fetchall()}
        if "schedule_cron" not in src_cols:
            conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_cron TEXT NOT NULL DEFAULT ''")
        if "schedule_tz" not in src_cols:
            conn.execute("ALTER TABLE source_scripts ADD COLUMN schedule_tz TEXT NOT NULL DEFAULT 'UTC'")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS source_batch_jobs (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_title TEXT NOT NULL DEFAULT '',
            site TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'queued',
            concurrency INTEGER NOT NULL DEFAULT 1,
            total_items INTEGER NOT NULL DEFAULT 0,
            completed_items INTEGER NOT NULL DEFAULT 0,
            succeeded_items INTEGER NOT NULL DEFAULT 0,
            failed_items INTEGER NOT NULL DEFAULT 0,
            cancelled_items INTEGER NOT NULL DEFAULT 0,
            use_proxy INTEGER NOT NULL DEFAULT 1,
            proxy_region TEXT NOT NULL DEFAULT 'any',
            use_mail INTEGER NOT NULL DEFAULT 1,
            mail_provider TEXT NOT NULL DEFAULT 'any',
            mail_domain TEXT NOT NULL DEFAULT '',
            auto_save_vault INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            started_at REAL NOT NULL DEFAULT 0,
            ended_at REAL NOT NULL DEFAULT 0,
            error_message TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_source_batch_jobs_source
            ON source_batch_jobs(source_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_source_batch_jobs_created
            ON source_batch_jobs(created_at DESC);

        CREATE TABLE IF NOT EXISTS source_batch_items (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            label TEXT NOT NULL DEFAULT '',
            params_json TEXT NOT NULL DEFAULT '{}',
            mail_email TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            exec_id TEXT NOT NULL DEFAULT '',
            exit_code INTEGER DEFAULT NULL,
            error_message TEXT NOT NULL DEFAULT '',
            outputs_json TEXT NOT NULL DEFAULT '[]',
            started_at REAL NOT NULL DEFAULT 0,
            ended_at REAL NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_source_batch_items_job
            ON source_batch_items(job_id, idx ASC);
        """
    )


def _audit(store: Any, conn: sqlite3.Connection | None, category: str, action: str, detail: dict[str, Any], ts: float | None = None) -> None:
    if conn is not None and hasattr(store, "_insert_audit_in_conn"):
        store._insert_audit_in_conn(conn, category, action, detail, ts=ts)
    elif hasattr(store, "log_audit"):
        store.log_audit(category, action, detail)


def get_source_cron_state(store: Any, source_id: str) -> dict[str, Any] | None:
    """Return Cron & schedule metadata for a source script."""
    with store._lock, store._connect() as conn:
        ensure_source_batch_schema(conn)
        row = conn.execute(
            """
            SELECT id, schedule_enabled, schedule_cron, schedule_tz, schedule_interval_min,
                   next_run_at, last_scheduled_at
            FROM source_scripts
            WHERE id = ?
            """,
            (source_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "source_id": str(row["id"]),
        "enabled": bool(row["schedule_enabled"]),
        "cron_expr": str(row["schedule_cron"] or ""),
        "tz_name": str(row["schedule_tz"] or "UTC") or "UTC",
        "interval_min": int(row["schedule_interval_min"] or 0),
        "next_run_at": float(row["next_run_at"] or 0.0),
        "last_scheduled_at": float(row["last_scheduled_at"] or 0.0),
    }


def update_source_cron(
    store: Any,
    source_id: str,
    *,
    enabled: bool,
    cron_expr: str = "",
    tz_name: str = "UTC",
    interval_min: int = 0,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and persist a Cron (or legacy interval) schedule for a source script."""
    raw_cron = str(cron_expr or "").strip()
    normalized_cron = validate_cron_expression(raw_cron) if raw_cron else ""
    clean_tz = str(tz_name or "UTC").strip()[:64] or "UTC"
    try:
        clean_interval = max(0, min(int(interval_min or 0), 43200))
    except (TypeError, ValueError) as exc:
        raise ValueError("定时间隔必须为整数分钟") from exc

    now = time.time()
    eff_enabled = bool(enabled)

    if eff_enabled:
        if normalized_cron:
            next_run_at = next_cron_timestamp(normalized_cron, after=now, tz_name=clean_tz)
            # Keep interval_min at 0 in Cron mode so the legacy interval poller never double-fires.
            stored_interval = 0
        else:
            stored_interval = clean_interval if clean_interval >= 5 else 60
            next_run_at = now + stored_interval * 60.0
    else:
        next_run_at = 0.0
        stored_interval = 0 if normalized_cron else clean_interval

    with store._lock, store._connect(immediate=True) as conn:
        ensure_source_batch_schema(conn)
        row = conn.execute("SELECT id, schedule_params_json FROM source_scripts WHERE id = ?", (source_id,)).fetchone()
        if not row:
            raise KeyError(source_id)

        if params is not None:
            if not isinstance(params, dict):
                raise ValueError("定时调度参数必须为 JSON 对象")
            raw_json = json.dumps(params, ensure_ascii=False)
            if len(raw_json.encode("utf-8")) > 65536:
                raise ValueError("定时调度参数体积超出上限（最大 64KB）")
            if params and hasattr(store, "encrypt_secret"):
                stored_params = store.encrypt_secret(raw_json)
            else:
                stored_params = raw_json if params else "{}"
        else:
            stored_params = str(row["schedule_params_json"] or "{}")

        conn.execute(
            """
            UPDATE source_scripts
            SET schedule_enabled = ?,
                schedule_cron = ?,
                schedule_tz = ?,
                schedule_interval_min = ?,
                schedule_params_json = ?,
                next_run_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                1 if eff_enabled else 0,
                normalized_cron,
                clean_tz,
                stored_interval,
                stored_params,
                next_run_at,
                now,
                source_id,
            ),
        )
        _audit(
            store,
            conn,
            "source_schedule",
            "update",
            {
                "source_id": source_id,
                "enabled": eff_enabled,
                "cron_expr": normalized_cron,
                "tz_name": clean_tz,
                "interval_min": stored_interval,
                "next_run_at": next_run_at,
            },
            ts=now,
        )

    script = store.get_source_script(source_id)
    if not script:
        raise KeyError(source_id)
    script["schedule_cron"] = normalized_cron
    script["schedule_tz"] = clean_tz
    return script


def claim_due_cron_sources(store: Any, *, now: float | None = None) -> list[dict[str, Any]]:
    """Atomically claim due Cron-scheduled scripts and advance `next_run_at`."""
    ts = time.time() if now is None else float(now)
    claimed_meta: list[tuple[str, str, str]] = []
    with store._lock, store._connect(immediate=True) as conn:
        ensure_source_batch_schema(conn)
        rows = conn.execute(
            """
            SELECT id, schedule_cron, schedule_tz
            FROM source_scripts
            WHERE schedule_enabled = 1
              AND schedule_cron != ''
              AND next_run_at > 0
              AND next_run_at <= ?
              AND language IN ('python', 'bash')
            ORDER BY next_run_at ASC
            LIMIT 10
            """,
            (ts,),
        ).fetchall()
        for r in rows:
            sid = str(r["id"])
            cron_expr = str(r["schedule_cron"] or "").strip()
            tz_name = str(r["schedule_tz"] or "UTC").strip() or "UTC"
            try:
                next_ts = next_cron_timestamp(cron_expr, after=ts, tz_name=tz_name)
            except Exception as exc:
                log_exception(f"claim_due_cron_sources.next_ts({sid})", exc)
                conn.execute("UPDATE source_scripts SET next_run_at = 0 WHERE id = ?", (sid,))
                continue
            conn.execute(
                "UPDATE source_scripts SET last_scheduled_at = ?, next_run_at = ? WHERE id = ?",
                (ts, next_ts, sid),
            )
            claimed_meta.append((sid, cron_expr, tz_name))

    out: list[dict[str, Any]] = []
    for sid, cron_expr, tz_name in claimed_meta:
        script = store.get_source_script(sid)
        if script:
            script["schedule_cron"] = cron_expr
            script["schedule_tz"] = tz_name
            out.append(script)
    return out


def _neutralize_csv_formula(text: str) -> str:
    if not text:
        return ""
    stripped_leading = text.lstrip(" \t\r\n")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped_leading and stripped_leading[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def _summarize_outputs(outputs: list[Any]) -> str:
    if not outputs:
        return ""
    parts: list[str] = []
    for item in outputs[:10]:
        if isinstance(item, dict):
            compact = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            parts.append(compact[:180])
        else:
            parts.append(str(item)[:180])
    summary = " | ".join(parts)
    if len(outputs) > 10:
        summary += f" (+{len(outputs) - 10} more)"
    return summary[:1000]


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "source_id": str(row["source_id"]),
        "source_title": str(row["source_title"] or ""),
        "site": str(row["site"] or ""),
        "status": str(row["status"] or "queued"),
        "concurrency": int(row["concurrency"] or 1),
        "total_items": int(row["total_items"] or 0),
        "completed_items": int(row["completed_items"] or 0),
        "succeeded_items": int(row["succeeded_items"] or 0),
        "failed_items": int(row["failed_items"] or 0),
        "cancelled_items": int(row["cancelled_items"] or 0),
        "use_proxy": bool(row["use_proxy"]),
        "proxy_region": str(row["proxy_region"] or "any"),
        "use_mail": bool(row["use_mail"]),
        "mail_provider": str(row["mail_provider"] or "any"),
        "mail_domain": str(row["mail_domain"] or ""),
        "auto_save_vault": bool(row["auto_save_vault"]),
        "created_at": float(row["created_at"] or 0.0),
        "started_at": float(row["started_at"] or 0.0),
        "ended_at": float(row["ended_at"] or 0.0),
        "error_message": str(row["error_message"] or ""),
    }


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    params = json_load(row["params_json"], {})
    outputs = json_load(row["outputs_json"], [])
    return {
        "id": str(row["id"]),
        "job_id": str(row["job_id"]),
        "idx": int(row["idx"] or 0),
        "label": str(row["label"] or ""),
        "params": params if isinstance(params, dict) else {},
        "mail_email": str(row["mail_email"] or ""),
        "status": str(row["status"] or "pending"),
        "exec_id": str(row["exec_id"] or ""),
        "exit_code": row["exit_code"],
        "error_message": str(row["error_message"] or ""),
        "outputs": outputs if isinstance(outputs, list) else [],
        "started_at": float(row["started_at"] or 0.0),
        "ended_at": float(row["ended_at"] or 0.0),
        "duration_ms": float(row["duration_ms"] or 0.0),
    }


class SourceBatchCoordinator:
    """Manage concurrent batch executions of Source Library scripts with mailbox pool integration."""

    def __init__(self, store: Any, source_runner: Any) -> None:
        self.store = store
        self.source_runner = source_runner
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_execs: dict[str, set[str]] = {}
        self._cancelled_jobs: set[str] = set()
        with self.store._lock, self.store._connect() as conn:
            ensure_source_batch_schema(conn)

    def _select_mailboxes_from_pool(
        self,
        *,
        count: int,
        tag: str = "",
        provider: str = "any",
        exclude_site: str | bool = "",
        site: str = "",
        domain: str = "",
    ) -> list[str]:
        capped_count = max(1, min(int(count or 1), _MAX_BATCH_ITEMS))
        prov = str(provider or "any").strip().lower()
        clean_domain = str(domain or "").strip().lower().lstrip("@")
        clean_tag = str(tag or "").strip()

        raw_exclude_site = ""
        if isinstance(exclude_site, bool):
            raw_exclude_site = str(site or "").strip() if exclude_site else ""
        else:
            raw_exclude_site = str(exclude_site or site or "").strip()

        norm_site = ""
        if raw_exclude_site:
            try:
                norm_site = normalize_site_key(raw_exclude_site)
            except ValueError:
                norm_site = raw_exclude_site.lower()

        where_parts: list[str] = [
            "a.has_token = 1",
            "a.status NOT IN ('invalid', 'pending_lease', 'cleanup_pending')",
        ]
        sql_params: list[Any] = []

        if prov in ("microsoft", "hotmail", "outlook"):
            where_parts.append("(a.source = 'hotmail' OR a.kind = 'microsoft')")
        elif prov == "icloud":
            where_parts.append("(a.source = 'icloud' OR a.kind LIKE 'icloud%')")
        elif prov in ("domain", "cf_temp_email", "cloudflare"):
            where_parts.append("(a.source = 'domain' OR a.kind LIKE 'cf_temp_email%')")

        if clean_domain:
            where_parts.append("LOWER(a.email) LIKE ?")
            sql_params.append(f"%@{clean_domain}")

        with self.store._lock, self.store._connect() as conn:
            # Exclude system-paused mailboxes.
            pause_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM mail_tags WHERE id = ? OR name_norm = ?",
                    (SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold()),
                ).fetchall()
            ]
            if pause_ids:
                ph = ",".join("?" for _ in pause_ids)
                where_parts.append(
                    f"NOT EXISTS (SELECT 1 FROM mail_account_tags pat WHERE pat.email = a.email AND pat.tag_id IN ({ph}))"
                )
                sql_params.extend(pause_ids)

            # Optional tag filter (by tag id or normalized tag name).
            if clean_tag:
                where_parts.append(
                    """
                    EXISTS (
                        SELECT 1 FROM mail_account_tags mat
                        JOIN mail_tags mt ON mt.id = mat.tag_id
                        WHERE mat.email = a.email AND (mt.id = ? OR mt.name_norm = ?)
                    )
                    """
                )
                sql_params.extend([clean_tag, clean_tag.casefold()])

            # Exclude mailboxes already actively occupied for the target site.
            if norm_site:
                where_parts.append(
                    """
                    NOT EXISTS (
                        SELECT 1 FROM mail_site_usages u
                        WHERE LOWER(u.email) = LOWER(a.email)
                          AND LOWER(u.site_key) = LOWER(?)
                          AND u.status IN ('reserved', 'registered', 'unknown')
                    )
                    """
                )
                sql_params.append(norm_site)

            prefer_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM mail_tags WHERE id = ? OR name_norm = ?",
                    (SYSTEM_TAG_PREFER_ID, SYSTEM_TAG_PREFER_NAME.casefold()),
                ).fetchall()
            ]

            where_sql = " AND ".join(where_parts)
            if prefer_ids:
                ph = ",".join("?" for _ in prefer_ids)
                rows = conn.execute(
                    f"""
                    SELECT a.email
                    FROM mail_accounts a
                    WHERE {where_sql}
                    ORDER BY
                        CASE WHEN EXISTS (
                            SELECT 1 FROM mail_account_tags pr
                            WHERE pr.email = a.email AND pr.tag_id IN ({ph})
                        ) THEN 0 ELSE 1 END ASC,
                        a.email ASC
                    LIMIT ?
                    """,
                    [*sql_params, *prefer_ids, capped_count],
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT a.email
                    FROM mail_accounts a
                    WHERE {where_sql}
                    ORDER BY a.email ASC
                    LIMIT ?
                    """,
                    [*sql_params, capped_count],
                ).fetchall()

        emails = [str(r["email"]).strip().lower() for r in rows if str(r["email"] or "").strip()]
        if not emails:
            raise ValueError("邮箱池中没有符合条件的可用邮箱（请检查标签、供应商或站点去重条件）")
        return emails

    def list_jobs(self, *, source_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit or 30), 200))
        sid = str(source_id or "").strip()
        with self.store._lock, self.store._connect() as conn:
            ensure_source_batch_schema(conn)
            if sid:
                rows = conn.execute(
                    """
                    SELECT * FROM source_batch_jobs
                    WHERE source_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (sid, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM source_batch_jobs
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (capped,),
                ).fetchall()
        return [_row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.store._lock, self.store._connect() as conn:
            ensure_source_batch_schema(conn)
            row = conn.execute("SELECT * FROM source_batch_jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    def get_job_detail(self, job_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        with self.store._lock, self.store._connect() as conn:
            ensure_source_batch_schema(conn)
            job_row = conn.execute("SELECT * FROM source_batch_jobs WHERE id = ?", (job_id,)).fetchone()
            if not job_row:
                return None
            item_rows = conn.execute(
                "SELECT * FROM source_batch_items WHERE job_id = ? ORDER BY idx ASC",
                (job_id,),
            ).fetchall()
        return _row_to_job(job_row), [_row_to_item(r) for r in item_rows]

    def _recompute_job_counts_in_conn(self, conn: sqlite3.Connection, job_id: str) -> dict[str, int]:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM source_batch_items WHERE job_id = ? GROUP BY status",
            (job_id,),
        ).fetchall()
        by_status = {str(r["status"]): int(r["cnt"] or 0) for r in rows}
        succeeded = by_status.get("succeeded", 0)
        failed = by_status.get("failed", 0)
        cancelled = by_status.get("cancelled", 0)
        completed = succeeded + failed + cancelled
        conn.execute(
            """
            UPDATE source_batch_jobs
            SET completed_items = ?, succeeded_items = ?, failed_items = ?, cancelled_items = ?
            WHERE id = ?
            """,
            (completed, succeeded, failed, cancelled, job_id),
        )
        return {
            "completed": completed,
            "succeeded": succeeded,
            "failed": failed,
            "cancelled": cancelled,
        }

    async def create_and_start_job(
        self,
        source_id: str,
        *,
        concurrency: int = 3,
        items: list[dict[str, Any]] | None = None,
        mail_auto_select: dict[str, Any] | None = None,
        base_params: dict[str, Any] | None = None,
        use_proxy: bool | None = None,
        proxy_region: str | None = None,
        use_mail: bool | None = None,
        mail_provider: str | None = None,
        mail_domain: str | None = None,
        auto_save_vault: bool = False,
        timeout_sec: float = 300.0,
        vault_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        script = self.store.get_source_script(source_id)
        if not script:
            raise KeyError(source_id)
        lang = str(script.get("language") or "python").strip().lower()
        if lang not in EXECUTABLE_SOURCE_LANGUAGES:
            raise ValueError(f"当前仅支持批量执行 Python / Bash 脚本（该源码语言为：{lang}）")

        eff_concurrency = max(_MIN_CONCURRENCY, min(int(concurrency or 1), _MAX_CONCURRENCY))
        eff_use_proxy = bool(script.get("default_use_proxy", True)) if use_proxy is None else bool(use_proxy)
        eff_proxy_region = (
            str(proxy_region).strip().lower()
            if proxy_region is not None and str(proxy_region).strip()
            else str(script.get("default_proxy_region") or "any").strip().lower() or "any"
        )
        eff_use_mail = bool(script.get("default_use_mail", True)) if use_mail is None else bool(use_mail)
        eff_mail_provider = (
            str(mail_provider).strip().lower()
            if mail_provider is not None and str(mail_provider).strip()
            else str(script.get("default_mail_provider") or "any").strip().lower() or "any"
        )
        eff_mail_domain = (
            str(mail_domain).strip().lower()
            if mail_domain is not None
            else str(script.get("default_mail_domain") or "").strip().lower()
        )
        eff_site = str(script.get("site") or "").strip()
        base = dict(base_params) if isinstance(base_params, dict) else {}

        resolved_items: list[dict[str, Any]] = []
        if items is not None and len(items) > 0:
            if len(items) > _MAX_BATCH_ITEMS:
                raise ValueError(f"单次批量作业最多支持 {_MAX_BATCH_ITEMS} 个子任务（当前 {len(items)} 个）")
            for idx, raw_item in enumerate(items):
                if not isinstance(raw_item, dict):
                    raise ValueError(f"第 {idx + 1} 个子任务参数格式错误")
                raw_p = raw_item.get("params")
                item_params = {**base, **(raw_p if isinstance(raw_p, dict) else {})}
                mail_email = str(raw_item.get("mail_email") or item_params.get("email") or "").strip().lower()
                if mail_email and "email" not in item_params:
                    item_params["email"] = mail_email
                label = str(raw_item.get("label") or mail_email or f"#{idx + 1}").strip()[:120]
                resolved_items.append(
                    {
                        "idx": idx,
                        "label": label,
                        "params": item_params,
                        "mail_email": mail_email,
                    }
                )
        elif mail_auto_select is not None and isinstance(mail_auto_select, dict):
            sel_count = int(mail_auto_select.get("count") or 1)
            if sel_count < 1 or sel_count > _MAX_BATCH_ITEMS:
                raise ValueError(f"自动分配邮箱数量须在 1-{_MAX_BATCH_ITEMS} 之间")
            sel_tag = str(mail_auto_select.get("tag") or "").strip()
            sel_provider = str(mail_auto_select.get("provider") or eff_mail_provider or "any").strip().lower()
            sel_domain = str(mail_auto_select.get("domain") or eff_mail_domain or "").strip().lower()
            sel_site = str(mail_auto_select.get("site") or eff_site or "").strip()
            sel_exclude_site = mail_auto_select.get("exclude_site", "")
            if sel_exclude_site == "" and sel_site:
                sel_exclude_site = sel_site
            emails = self._select_mailboxes_from_pool(
                count=sel_count,
                tag=sel_tag,
                provider=sel_provider,
                exclude_site=sel_exclude_site,
                site=sel_site,
                domain=sel_domain,
            )
            for idx, email in enumerate(emails):
                resolved_items.append(
                    {
                        "idx": idx,
                        "label": email,
                        "params": {**base, "email": email},
                        "mail_email": email,
                    }
                )
        else:
            raise ValueError("请提供批量子任务列表（items）或配置邮箱池自动分配（mail_auto_select）")

        job_id = f"bjob_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self.store._lock, self.store._connect(immediate=True) as conn:
            ensure_source_batch_schema(conn)
            conn.execute(
                """
                INSERT INTO source_batch_jobs (
                    id, source_id, source_title, site, status, concurrency,
                    total_items, completed_items, succeeded_items, failed_items, cancelled_items,
                    use_proxy, proxy_region, use_mail, mail_provider, mail_domain,
                    auto_save_vault, created_at, started_at, ended_at, error_message
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, 0, 0, 0, 0, ?, ?, ?, ?, ?, ?, ?, 0, 0, '')
                """,
                (
                    job_id,
                    source_id,
                    str(script.get("title") or ""),
                    eff_site,
                    eff_concurrency,
                    len(resolved_items),
                    1 if eff_use_proxy else 0,
                    eff_proxy_region,
                    1 if eff_use_mail else 0,
                    eff_mail_provider,
                    eff_mail_domain,
                    1 if auto_save_vault else 0,
                    now,
                ),
            )
            for item in resolved_items:
                item_id = f"bitem_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO source_batch_items (
                        id, job_id, idx, label, params_json, mail_email, status,
                        exec_id, exit_code, error_message, outputs_json,
                        started_at, ended_at, duration_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', NULL, '', '[]', 0, 0, 0)
                    """,
                    (
                        item_id,
                        job_id,
                        item["idx"],
                        item["label"],
                        json.dumps(item["params"], ensure_ascii=False),
                        item["mail_email"],
                    ),
                )
            _audit(
                self.store,
                conn,
                "source_batch",
                "create",
                {
                    "job_id": job_id,
                    "source_id": source_id,
                    "total_items": len(resolved_items),
                    "concurrency": eff_concurrency,
                    "mail_auto_select": bool(mail_auto_select and not items),
                },
                ts=now,
            )

        self._active_execs[job_id] = set()
        task = asyncio.create_task(
            self._run_job(job_id, timeout_sec=timeout_sec, vault_ids=vault_ids),
            name=f"source-batch-{job_id}",
        )
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: self._tasks.pop(jid, None))

        job = self.get_job(job_id)
        assert job is not None
        return job

    async def _wait_for_execution(
        self,
        exec_id: str,
        *,
        initial_record: dict[str, Any],
        timeout_sec: float,
    ) -> dict[str, Any]:
        init_status = str(initial_record.get("status") or "").lower()
        if init_status in _TERMINAL_EXEC_STATUSES:
            return initial_record

        deadline = time.monotonic() + max(10.0, float(timeout_sec or 300.0)) + 30.0

        # Fast path: await the runner's active stream_task directly when present.
        active_map = getattr(self.source_runner, "_active", None)
        if isinstance(active_map, dict):
            sess = active_map.get(exec_id)
            stream_task = getattr(sess, "stream_task", None) if sess is not None else None
            if isinstance(stream_task, asyncio.Task) and not stream_task.done():
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(asyncio.shield(stream_task), timeout=remaining)
                except asyncio.TimeoutError:
                    try:
                        await self.source_runner.stop_execution(exec_id)
                    except Exception:
                        pass
                    return {
                        "id": exec_id,
                        "status": "timeout",
                        "exit_code": -1,
                        "error_message": "批量子任务等待执行超时",
                        "outputs": [],
                    }

        # Poll persisted execution status until terminal (also handles mock runners in tests).
        poll_interval = 0.02
        while True:
            rec = self.store.get_source_execution(exec_id)
            if rec and str(rec.get("status") or "").lower() in _TERMINAL_EXEC_STATUSES:
                return rec
            if time.monotonic() >= deadline:
                try:
                    await self.source_runner.stop_execution(exec_id)
                except Exception:
                    pass
                return {
                    "id": exec_id,
                    "status": "timeout",
                    "exit_code": -1,
                    "error_message": "批量子任务执行超时",
                    "outputs": [],
                }
            await asyncio.sleep(poll_interval)
            poll_interval = min(0.2, poll_interval * 1.5)

    async def _run_job(
        self,
        job_id: str,
        *,
        timeout_sec: float = 300.0,
        vault_ids: list[str] | None = None,
    ) -> None:
        detail = self.get_job_detail(job_id)
        if not detail:
            return
        job, items = detail

        started_ts = time.time()
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                "UPDATE source_batch_jobs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
                (started_ts, job_id),
            )

        sem = asyncio.Semaphore(max(_MIN_CONCURRENCY, min(int(job["concurrency"] or 1), _MAX_CONCURRENCY)))

        async def _run_one(item: dict[str, Any]) -> None:
            item_id = item["id"]
            if job_id in self._cancelled_jobs:
                self._mark_item_cancelled(job_id, item_id)
                return

            async with sem:
                if job_id in self._cancelled_jobs:
                    self._mark_item_cancelled(job_id, item_id)
                    return

                t0 = time.perf_counter()
                item_started = time.time()
                with self.store._lock, self.store._connect() as conn:
                    cur = conn.execute(
                        "UPDATE source_batch_items SET status = 'running', started_at = ? WHERE id = ? AND status = 'pending'",
                        (item_started, item_id),
                    )
                    if cur.rowcount == 0:
                        return

                exec_id = ""
                try:
                    record = await self.source_runner.start_execution(
                        job["source_id"],
                        params=item["params"],
                        use_proxy=job["use_proxy"],
                        proxy_region=job["proxy_region"],
                        use_mail=job["use_mail"],
                        mail_provider=job["mail_provider"],
                        mail_domain=job["mail_domain"],
                        timeout_sec=timeout_sec,
                        vault_ids=vault_ids,
                        auto_save_vault=job["auto_save_vault"],
                        trigger_kind="batch",
                    )
                    exec_id = str(record.get("id") or record.get("exec_id") or "")
                    if exec_id:
                        self._active_execs.setdefault(job_id, set()).add(exec_id)
                        with self.store._lock, self.store._connect() as conn:
                            conn.execute(
                                "UPDATE source_batch_items SET exec_id = ? WHERE id = ?",
                                (exec_id, item_id),
                            )

                    final_rec = await self._wait_for_execution(
                        exec_id,
                        initial_record=record,
                        timeout_sec=timeout_sec,
                    )
                except asyncio.CancelledError:
                    if exec_id:
                        try:
                            await asyncio.shield(self.source_runner.stop_execution(exec_id))
                        except BaseException:
                            pass
                        self._active_execs.get(job_id, set()).discard(exec_id)
                    self._mark_item_cancelled(job_id, item_id, duration_ms=(time.perf_counter() - t0) * 1000.0)
                    raise
                except Exception as exc:
                    ended_ts = time.time()
                    dur_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    if exec_id:
                        self._active_execs.get(job_id, set()).discard(exec_id)
                    with self.store._lock, self.store._connect() as conn:
                        conn.execute(
                            """
                            UPDATE source_batch_items
                            SET status = 'failed', exit_code = -1, error_message = ?,
                                ended_at = ?, duration_ms = ?
                            WHERE id = ?
                            """,
                            (str(exc)[:1000], ended_ts, dur_ms, item_id),
                        )
                        self._recompute_job_counts_in_conn(conn, job_id)
                    return

                if exec_id:
                    self._active_execs.get(job_id, set()).discard(exec_id)

                ended_ts = time.time()
                exec_status = str(final_rec.get("status") or "").lower()
                exit_code = final_rec.get("exit_code")
                err_msg = str(final_rec.get("error_message") or "")[:1000]
                outputs = final_rec.get("outputs") if isinstance(final_rec.get("outputs"), list) else []
                dur_ms = float(final_rec.get("duration_ms") or 0.0)
                if dur_ms <= 0:
                    dur_ms = round((time.perf_counter() - t0) * 1000.0, 1)

                if job_id in self._cancelled_jobs or exec_status in ("stopped", "cancelled"):
                    item_status = "cancelled"
                elif exit_code == 0 or (exec_status == "succeeded" and exit_code is None):
                    item_status = "succeeded"
                else:
                    item_status = "failed"

                outputs_json = json.dumps(outputs[:100], ensure_ascii=False)
                if len(outputs_json) > 131072:
                    outputs_json = json.dumps(outputs[:20], ensure_ascii=False)

                with self.store._lock, self.store._connect() as conn:
                    conn.execute(
                        """
                        UPDATE source_batch_items
                        SET status = ?, exit_code = ?, error_message = ?, outputs_json = ?,
                            ended_at = ?, duration_ms = ?
                        WHERE id = ?
                        """,
                        (item_status, exit_code, err_msg, outputs_json, ended_ts, dur_ms, item_id),
                    )
                    self._recompute_job_counts_in_conn(conn, job_id)

        worker_tasks = [asyncio.create_task(_run_one(it)) for it in items]
        try:
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for wt in worker_tasks:
                if not wt.done():
                    wt.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            raise
        finally:
            ended_ts = time.time()
            was_cancelled = job_id in self._cancelled_jobs
            with self.store._lock, self.store._connect() as conn:
                if was_cancelled:
                    conn.execute(
                        """
                        UPDATE source_batch_items
                        SET status = 'cancelled', ended_at = ?
                        WHERE job_id = ? AND status IN ('pending', 'running')
                        """,
                        (ended_ts, job_id),
                    )
                counts = self._recompute_job_counts_in_conn(conn, job_id)
                total = int(job["total_items"] or len(items))
                if was_cancelled:
                    final_job_status = "cancelled"
                elif counts["failed"] == 0 and counts["cancelled"] == 0 and counts["succeeded"] == total:
                    final_job_status = "completed"
                elif counts["succeeded"] > 0:
                    final_job_status = "partial"
                else:
                    final_job_status = "failed"
                conn.execute(
                    "UPDATE source_batch_jobs SET status = ?, ended_at = ? WHERE id = ?",
                    (final_job_status, ended_ts, job_id),
                )
            self._active_execs.pop(job_id, None)
            self._cancelled_jobs.discard(job_id)

    def _mark_item_cancelled(self, job_id: str, item_id: str, *, duration_ms: float = 0.0) -> None:
        now = time.time()
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                """
                UPDATE source_batch_items
                SET status = 'cancelled', ended_at = ?, duration_ms = CASE WHEN duration_ms > 0 THEN duration_ms ELSE ? END
                WHERE id = ? AND status IN ('pending', 'running')
                """,
                (now, round(duration_ms, 1), item_id),
            )
            self._recompute_job_counts_in_conn(conn, job_id)

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        detail = self.get_job_detail(job_id)
        if not detail:
            raise KeyError(job_id)
        job, items = detail

        self._cancelled_jobs.add(job_id)
        now = time.time()

        # Mark all queued/pending items cancelled immediately so workers won't start them.
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                """
                UPDATE source_batch_items
                SET status = 'cancelled', ended_at = ?
                WHERE job_id = ? AND status = 'pending'
                """,
                (now, job_id),
            )
            self._recompute_job_counts_in_conn(conn, job_id)

        # Stop active executions associated with this job.
        exec_ids: set[str] = set(self._active_execs.get(job_id, set()))
        for it in items:
            if it["status"] == "running" and it["exec_id"]:
                exec_ids.add(it["exec_id"])

        for eid in list(exec_ids):
            try:
                await self.source_runner.stop_execution(eid)
            except Exception as exc:
                log_exception(f"SourceBatchCoordinator.cancel_job.stop({eid})", exc)

        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        end_ts = time.time()
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                """
                UPDATE source_batch_items
                SET status = 'cancelled', ended_at = ?
                WHERE job_id = ? AND status IN ('pending', 'running')
                """,
                (end_ts, job_id),
            )
            self._recompute_job_counts_in_conn(conn, job_id)
            conn.execute(
                "UPDATE source_batch_jobs SET status = 'cancelled', ended_at = ? WHERE id = ?",
                (end_ts, job_id),
            )
            _audit(self.store, conn, "source_batch", "cancel", {"job_id": job_id, "stopped_execs": len(exec_ids)}, ts=end_ts)

        self._active_execs.pop(job_id, None)
        self._cancelled_jobs.discard(job_id)
        updated = self.get_job(job_id)
        assert updated is not None
        return updated

    async def retry_failed_items(self, job_id: str) -> dict[str, Any]:
        detail = self.get_job_detail(job_id)
        if not detail:
            raise KeyError(job_id)
        orig_job, orig_items = detail
        failed_items = [it for it in orig_items if it["status"] in ("failed", "cancelled")]
        if not failed_items:
            raise ValueError("该批量作业没有失败或已取消的子任务可重试")

        retry_payload = [
            {
                "label": it["label"],
                "params": dict(it["params"]),
                "mail_email": it["mail_email"],
            }
            for it in failed_items
        ]
        new_job = await self.create_and_start_job(
            orig_job["source_id"],
            concurrency=orig_job["concurrency"],
            items=retry_payload,
            use_proxy=orig_job["use_proxy"],
            proxy_region=orig_job["proxy_region"],
            use_mail=orig_job["use_mail"],
            mail_provider=orig_job["mail_provider"],
            mail_domain=orig_job["mail_domain"],
            auto_save_vault=orig_job["auto_save_vault"],
        )
        _audit(
            self.store,
            None,
            "source_batch",
            "retry_failed",
            {
                "source_job_id": job_id,
                "new_job_id": new_job["id"],
                "retried_items": len(retry_payload),
            },
        )
        return new_job

    def export_job_csv(self, job_id: str) -> tuple[str, str]:
        detail = self.get_job_detail(job_id)
        if not detail:
            raise KeyError(job_id)
        job, items = detail

        secret_pairs: list[tuple[str, str]] = []
        if hasattr(self.store, "require_redaction_pairs"):
            secret_pairs = self.store.require_redaction_pairs()

        def _safe_text(raw: Any) -> str:
            text = str(raw or "")
            if text:
                text = str(redact_secret_values(text, secret_pairs, apply_patterns=True))
            return _neutralize_csv_formula(text)

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(
            [
                "idx",
                "label",
                "mail_email",
                "status",
                "exit_code",
                "duration_ms",
                "error_message",
                "outputs_summary",
            ]
        )
        for it in items:
            outputs_summary = _summarize_outputs(it.get("outputs") or [])
            writer.writerow(
                [
                    it["idx"],
                    _safe_text(it["label"]),
                    _safe_text(it["mail_email"]),
                    _safe_text(it["status"]),
                    "" if it["exit_code"] is None else it["exit_code"],
                    round(float(it["duration_ms"] or 0.0), 1),
                    _safe_text(it["error_message"]),
                    _safe_text(outputs_summary),
                ]
            )

        safe_slug = _SAFE_FILENAME_RE.sub("_", str(job["id"])).strip("._") or "batch"
        filename = f"batch_{safe_slug}.csv"
        _audit(self.store, None, "source_batch", "export", {"job_id": job_id, "rows": len(items)})
        return filename, buf.getvalue()

    async def shutdown(self) -> None:
        """Cleanly cancel all running batch jobs and stop active sandbox executions."""
        job_ids = list(self._tasks.keys())
        for jid in job_ids:
            self._cancelled_jobs.add(jid)
        all_exec_ids: list[str] = []
        for eids in list(self._active_execs.values()):
            all_exec_ids.extend(eids)
        for eid in all_exec_ids:
            try:
                await self.source_runner.stop_execution(eid)
            except Exception:
                pass
        tasks = [t for t in list(self._tasks.values()) if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._active_execs.clear()
        self._cancelled_jobs.clear()

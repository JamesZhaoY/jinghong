"""Bounded cross-turn evidence memory.

The memory stores small, redacted references and conclusions per run in SQLite so a later
turn can re-hydrate what evidence was already read without replaying large payloads.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .evidence_store import (
    _EVIDENCE_RE,
    _RUN_ID_RE,
    _build_secret_replacements,
    _clean_text,
    _redact_text,
    redact_evidence_value,
)

_MEMORY_DB_NAME = "evidence_memory.sqlite3"
MAX_READ_IDS = 100
MAX_RECENT_REFS = 50
MAX_CONCLUSIONS = 20
MAX_CONCLUSION_EVIDENCE_IDS = 50
MAX_REF_LINE_CHARS = 400
MAX_QUERY_CHARS = 240
MAX_PATH_CHARS = 240
MAX_SUMMARY_CHARS = 2000
MAX_RUNS = 1000
MAX_SNAPSHOT_CHARS = 32000
_SQLITE_TIMEOUT = 0.5
_SQLITE_BUSY_TIMEOUT_MS = 500
_SQLITE_RETRIES = 3

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS evidence_memory (
        run_id TEXT PRIMARY KEY,
        read_ids_json TEXT NOT NULL DEFAULT '[]',
        recent_refs_json TEXT NOT NULL DEFAULT '[]',
        conclusions_json TEXT NOT NULL DEFAULT '[]',
        meta_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evidence_memory_updated ON evidence_memory(updated_at ASC)",
)


def _is_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _parse_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class EvidenceMemory:
    """Run-scoped memory for read evidence IDs, recent reference lines, and conclusions."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._db_path_cache: Path | None = None
        self._initialized = False

    def _db_path(self) -> Path:
        if self._db_path_cache is not None:
            return self._db_path_cache
        store = self.store
        data_dir = getattr(store, "data_dir", None)
        if data_dir is None and isinstance(store, (str, Path)):
            data_dir = store
        if data_dir is None:
            db_path = getattr(store, "db_path", None)
            if db_path is not None:
                data_dir = Path(db_path).parent
        if data_dir is None:
            raise RuntimeError("EvidenceMemory 需要 store.data_dir")
        self._db_path_cache = Path(data_dir) / _MEMORY_DB_NAME
        return self._db_path_cache

    def _open(self) -> sqlite3.Connection:
        path = self._db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(path),
            timeout=_SQLITE_TIMEOUT,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def _retry(self, fn: Any) -> Any:
        last_exc: BaseException | None = None
        for attempt in range(_SQLITE_RETRIES):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if not _is_lock_error(exc) or attempt + 1 >= _SQLITE_RETRIES:
                    raise
                time.sleep(min(0.5, 0.03 * (2**attempt)))
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("sqlite operation failed")

    def _ensure_schema(self) -> None:
        path = self._db_path()
        if self._initialized and path.exists():
            return
        with self._lock:
            if self._initialized and path.exists():
                return

            def _create() -> None:
                conn = self._open()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA_STATEMENTS:
                        conn.execute(statement)
                    columns = {
                        str(row["name"])
                        for row in conn.execute("PRAGMA table_info(evidence_memory)").fetchall()
                    }
                    if "meta_json" not in columns:
                        conn.execute(
                            "ALTER TABLE evidence_memory ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'"
                        )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()

            self._retry(_create)
            self._initialized = True

    def _read(self, fn: Any) -> Any:
        self._ensure_schema()

        def _op() -> Any:
            conn = self._open()
            try:
                return fn(conn)
            finally:
                conn.close()

        return self._retry(_op)

    def _write(self, fn: Any) -> Any:
        self._ensure_schema()

        def _op() -> Any:
            conn = self._open()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        return self._retry(_op)

    @staticmethod
    def _validate_run_id(run_id: str) -> str:
        raw = "" if run_id is None else str(run_id)
        if not _RUN_ID_RE.fullmatch(raw):
            raise ValueError("非法的 run_id")
        return raw

    @staticmethod
    def _validate_evidence_id(evidence_id: str) -> str:
        raw = "" if evidence_id is None else str(evidence_id)
        if not _EVIDENCE_RE.fullmatch(raw):
            raise ValueError("非法的 evidence_id")
        return raw

    def _known_secret_pairs(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for method_name in ("get_vault_secret_pairs", "get_provider_secret_pairs"):
            getter = getattr(self.store, method_name, None)
            if not callable(getter):
                continue
            try:
                raw_pairs = getter() or []
            except Exception:
                continue
            for pair in raw_pairs:
                if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    pairs.append((str(pair[0] or ""), str(pair[1] or "")))
        return pairs

    @staticmethod
    def _empty_snapshot(run_id: str) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "read_ids": [],
            "recent_refs": [],
            "conclusions": [],
            "last_query": "",
            "last_path": "",
            "updated_at": 0.0,
        }

    def _row_snapshot(
        self,
        run_id: str,
        row: sqlite3.Row | dict[str, Any] | None,
        *,
        secret_pairs: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        if row is None:
            return self._empty_snapshot(run_id)
        replacements = _build_secret_replacements(secret_pairs)
        read_ids = [
            str(item)
            for item in _parse_list(row["read_ids_json"])
            if isinstance(item, str) and _EVIDENCE_RE.fullmatch(item)
        ][-MAX_READ_IDS:]
        recent_refs = [
            _redact_text(str(item), replacements)[:MAX_REF_LINE_CHARS]
            for item in _parse_list(row["recent_refs_json"])
            if isinstance(item, str) and item
        ][-MAX_RECENT_REFS:]
        conclusions: list[dict[str, Any]] = []
        for item in _parse_list(row["conclusions_json"])[-MAX_CONCLUSIONS:]:
            if not isinstance(item, dict):
                continue
            ids = [
                str(ev)
                for ev in (item.get("evidence_ids") or [])
                if isinstance(ev, str) and _EVIDENCE_RE.fullmatch(ev)
            ][:MAX_CONCLUSION_EVIDENCE_IDS]
            conclusions.append(
                {
                    "summary": _redact_text(
                        str(item.get("summary") or ""), replacements
                    )[:MAX_SUMMARY_CHARS],
                    "evidence_ids": ids,
                    "created_at": float(item.get("created_at") or 0.0),
                }
            )
        meta = _parse_dict(row["meta_json"]) if "meta_json" in row.keys() else {}
        snapshot = {
            "run_id": run_id,
            "read_ids": read_ids,
            "recent_refs": recent_refs,
            "conclusions": conclusions,
            "last_query": _redact_text(
                str(meta.get("last_query") or ""), replacements
            )[:MAX_QUERY_CHARS],
            "last_path": _redact_text(
                str(meta.get("last_path") or ""), replacements
            )[:MAX_PATH_CHARS],
            "updated_at": float(row["updated_at"] or 0.0),
        }
        while len(json.dumps(snapshot, ensure_ascii=False)) > MAX_SNAPSHOT_CHARS:
            if snapshot["conclusions"]:
                snapshot["conclusions"].pop(0)
            elif snapshot["recent_refs"]:
                snapshot["recent_refs"].pop(0)
            elif len(snapshot["read_ids"]) > 1:
                snapshot["read_ids"].pop(0)
            else:
                break
        return snapshot

    def _load_row(self, run_id: str) -> sqlite3.Row | None:
        def _op(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute(
                "SELECT * FROM evidence_memory WHERE run_id = ?",
                (run_id,),
            ).fetchone()

        return self._read(_op)

    @staticmethod
    def _enforce_run_limit(conn: sqlite3.Connection) -> None:
        count_row = conn.execute("SELECT COUNT(*) AS n FROM evidence_memory").fetchone()
        run_count = int(count_row["n"] if count_row is not None else 0)
        if run_count > MAX_RUNS:
            conn.execute(
                """
                DELETE FROM evidence_memory WHERE run_id IN (
                    SELECT run_id FROM evidence_memory
                    ORDER BY updated_at ASC, run_id ASC
                    LIMIT ?
                )
                """,
                (run_count - MAX_RUNS,),
            )

    def snapshot(self, run_id: str) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        row = self._load_row(rid)
        if row is None:
            return self._empty_snapshot(rid)
        return self._row_snapshot(rid, row, secret_pairs=self._known_secret_pairs())

    def hydrate(self, run_id: str) -> dict[str, Any]:
        """Return the persisted memory snapshot ready for the next turn."""
        return self.snapshot(run_id)

    def record(
        self,
        run_id: str,
        evidence_id: str,
        ref_line: str = "",
        query: str = "",
        path: str = "",
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        ev_id = self._validate_evidence_id(evidence_id)
        secret_pairs = self._known_secret_pairs()
        clean_ref = _clean_text(
            redact_evidence_value(str(ref_line or ""), secret_pairs=secret_pairs),
            MAX_REF_LINE_CHARS,
        )
        clean_query = _clean_text(
            redact_evidence_value(str(query or ""), secret_pairs=secret_pairs),
            MAX_QUERY_CHARS,
        )
        clean_path = _clean_text(
            redact_evidence_value(str(path or ""), secret_pairs=secret_pairs),
            MAX_PATH_CHARS,
        )
        now = time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM evidence_memory WHERE run_id = ?",
                (rid,),
            ).fetchone()
            read_ids = [
                str(item)
                for item in _parse_list(row["read_ids_json"] if row else [])
                if isinstance(item, str) and _EVIDENCE_RE.fullmatch(item)
            ]
            recent_refs = [
                str(item)
                for item in _parse_list(row["recent_refs_json"] if row else [])
                if isinstance(item, str) and item
            ]
            conclusions = _parse_list(row["conclusions_json"] if row else [])
            meta = _parse_dict(row["meta_json"] if row else {})
            if clean_query:
                meta["last_query"] = clean_query
            if clean_path:
                meta["last_path"] = clean_path
            if ev_id in read_ids:
                read_ids.remove(ev_id)
            read_ids.append(ev_id)
            read_ids = read_ids[-MAX_READ_IDS:]
            if clean_ref:
                if clean_ref in recent_refs:
                    recent_refs.remove(clean_ref)
                recent_refs.append(clean_ref)
                recent_refs = recent_refs[-MAX_RECENT_REFS:]
            conn.execute(
                """
                INSERT INTO evidence_memory (
                    run_id, read_ids_json, recent_refs_json, conclusions_json, meta_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    read_ids_json = excluded.read_ids_json,
                    recent_refs_json = excluded.recent_refs_json,
                    conclusions_json = excluded.conclusions_json,
                    meta_json = excluded.meta_json,
                    updated_at = excluded.updated_at
                """,
                (
                    rid,
                    json.dumps(read_ids, ensure_ascii=False),
                    json.dumps(recent_refs, ensure_ascii=False),
                    json.dumps(conclusions[-MAX_CONCLUSIONS:], ensure_ascii=False),
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            self._enforce_run_limit(conn)
            updated = conn.execute(
                "SELECT * FROM evidence_memory WHERE run_id = ?",
                (rid,),
            ).fetchone()
            return self._row_snapshot(rid, updated, secret_pairs=secret_pairs)

        return self._write(_op)

    def mark_conclusion(
        self,
        run_id: str,
        summary: str,
        evidence_ids: Iterable[str] | None,
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        secret_pairs = self._known_secret_pairs()
        clean_summary = _clean_text(
            redact_evidence_value(str(summary or ""), secret_pairs=secret_pairs),
            MAX_SUMMARY_CHARS,
        )
        if not clean_summary:
            raise ValueError("结论摘要不能为空")
        ids: list[str] = []
        if isinstance(evidence_ids, str):
            evidence_items: list[Any] = [evidence_ids]
        else:
            evidence_items = list(evidence_ids or [])
        for item in evidence_items:
            ev_id = self._validate_evidence_id(str(item))
            if ev_id not in ids:
                ids.append(ev_id)
            if len(ids) >= MAX_CONCLUSION_EVIDENCE_IDS:
                break
        now = time.time()
        conclusion = {
            "summary": clean_summary,
            "evidence_ids": ids,
            "created_at": now,
        }

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM evidence_memory WHERE run_id = ?",
                (rid,),
            ).fetchone()
            read_ids = _parse_list(row["read_ids_json"] if row else [])
            recent_refs = _parse_list(row["recent_refs_json"] if row else [])
            conclusions = _parse_list(row["conclusions_json"] if row else [])
            meta = _parse_dict(row["meta_json"] if row else {})
            conclusions.append(conclusion)
            conclusions = conclusions[-MAX_CONCLUSIONS:]
            conn.execute(
                """
                INSERT INTO evidence_memory (
                    run_id, read_ids_json, recent_refs_json, conclusions_json, meta_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    read_ids_json = excluded.read_ids_json,
                    recent_refs_json = excluded.recent_refs_json,
                    conclusions_json = excluded.conclusions_json,
                    meta_json = excluded.meta_json,
                    updated_at = excluded.updated_at
                """,
                (
                    rid,
                    json.dumps(read_ids, ensure_ascii=False),
                    json.dumps(recent_refs, ensure_ascii=False),
                    json.dumps(conclusions, ensure_ascii=False),
                    json.dumps(meta, ensure_ascii=False),
                    now,
                ),
            )
            self._enforce_run_limit(conn)
            return conclusion

        return self._write(_op)

    def clear_run(self, run_id: str) -> None:
        rid = self._validate_run_id(run_id)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM evidence_memory WHERE run_id = ?", (rid,))

        self._write(_op)


__all__ = ["EvidenceMemory"]

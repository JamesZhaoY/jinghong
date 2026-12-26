"""Unified metadata index, search, retention and comparison for retained evidence.

The payload bodies stay in :class:`host.evidence_store.EvidenceStore`; this module keeps a
small SQLite index keyed by ``(run_id, evidence_id)`` and exposes a run-scoped API.
All reads resolve paths through ``EvidenceStore`` and return only redacted content.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Iterable

from .evidence_store import (
    DEFAULT_EVIDENCE_TTL_SECONDS,
    EvidenceStore,
    _EVIDENCE_RE,
    _MAX_KIND_CHARS,
    _MAX_RETAIN_REASON_CHARS,
    _MAX_SOURCE_CALL_ID_CHARS,
    _MAX_TOOL_CHARS,
    _build_secret_replacements,
    _clean_tags,
    _clean_text,
    _coerce_float,
    _extract_payload,
    _redact_text,
    _safe_run_dir,
    redact_evidence_value,
    serialized_run,
    summarize,
)

_INDEX_DB_NAME = "evidence_index.sqlite3"
_MAX_LIST_LIMIT = 500
_MAX_SEARCH_LIMIT = 200
_MAX_QUERY_CHARS = 240
_MAX_SEARCH_TEXT_CHARS = 16000
_MAX_COMPARE_CHARS = 20000
_SQLITE_TIMEOUT = 0.5
_SQLITE_BUSY_TIMEOUT_MS = 500
_SQLITE_RETRIES = 3
_ORIG_INDEX_SQLITE_CONNECT = sqlite3.connect


class _PooledIndexConn:
    """Thread-local SQLite connection holder for EvidenceIndex."""

    __slots__ = ("conn", "gen", "db_id", "in_use", "closed", "__weakref__")

    def __init__(
        self,
        conn: sqlite3.Connection,
        gen: int,
        db_id: tuple[int, int] | None = None,
    ) -> None:
        self.conn = conn
        self.gen = gen
        self.db_id = db_id
        self.in_use = False
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.conn.close()
        except Exception:
            pass

    def __del__(self) -> None:
        self.close()

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS evidence_index (
        run_id TEXT NOT NULL,
        evidence_id TEXT NOT NULL,
        tool TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL DEFAULT 0,
        chars INTEGER NOT NULL DEFAULT 0,
        sha256 TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'tool',
        tags_json TEXT NOT NULL DEFAULT '[]',
        source_call_id TEXT NOT NULL DEFAULT '',
        expires_at REAL,
        retained INTEGER NOT NULL DEFAULT 0,
        retain_reason TEXT NOT NULL DEFAULT '',
        summary_json TEXT NOT NULL DEFAULT '{}',
        file_mtime REAL NOT NULL DEFAULT 0,
        file_size INTEGER NOT NULL DEFAULT 0,
        indexed_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, evidence_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_evidence_run_created ON evidence_index(run_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_run_kind ON evidence_index(run_id, kind)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_run_sha ON evidence_index(run_id, sha256)",
)

_UPSERT_SQL = """
INSERT INTO evidence_index (
    run_id, evidence_id, tool, created_at, chars, sha256, kind, tags_json,
    source_call_id, expires_at, retained, retain_reason, summary_json,
    file_mtime, file_size, indexed_at
) VALUES (
    :run_id, :evidence_id, :tool, :created_at, :chars, :sha256, :kind, :tags_json,
    :source_call_id, :expires_at, :retained, :retain_reason, :summary_json,
    :file_mtime, :file_size, :indexed_at
)
ON CONFLICT(run_id, evidence_id) DO UPDATE SET
    tool = excluded.tool,
    created_at = excluded.created_at,
    chars = excluded.chars,
    sha256 = excluded.sha256,
    kind = excluded.kind,
    tags_json = excluded.tags_json,
    source_call_id = excluded.source_call_id,
    expires_at = excluded.expires_at,
    retained = excluded.retained,
    retain_reason = excluded.retain_reason,
    summary_json = excluded.summary_json,
    file_mtime = excluded.file_mtime,
    file_size = excluded.file_size,
    indexed_at = excluded.indexed_at
"""


def _is_lock_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if not isinstance(raw, str) or not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _build_search_text(payload: Any, *, limit: int = _MAX_SEARCH_TEXT_CHARS) -> str:
    chunks: list[str] = []
    size = 0

    def _add(value: Any) -> bool:
        nonlocal size
        if size >= limit:
            return False
        text = str(value)
        if not text:
            return True
        remaining = limit - size
        piece = text[:remaining]
        chunks.append(piece)
        size += len(piece) + 1
        return size < limit

    def _walk(node: Any) -> None:
        if size >= limit:
            return
        if isinstance(node, str):
            _add(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if not _add(key):
                    break
                _walk(value)
                if size >= limit:
                    break
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)
                if size >= limit:
                    break
        elif node is not None:
            _add(node)

    _walk(payload)
    return " ".join(chunks)[:limit]


def _node_hits_needles(node: Any, needles: tuple[str, ...]) -> bool:
    """Return True if any string key or value inside `node` contains a needle."""
    if not needles:
        return False
    if isinstance(node, str):
        for n in needles:
            if n in node:
                return True
        return False
    if isinstance(node, dict):
        for k, v in node.items():
            sk = str(k)
            for n in needles:
                if n in sk:
                    return True
            if _node_hits_needles(v, needles):
                return True
        return False
    if isinstance(node, (list, tuple)):
        for item in node:
            if _node_hits_needles(item, needles):
                return True
        return False
    return False


class EvidenceIndex:
    """Lazy SQLite metadata index with per-thread connection pooling and lock-retry handling."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._initialized_db_id: tuple[int, int] | None = None
        self._tls = threading.local()
        self._pool_lock = threading.RLock()
        self._conn_gen = 0
        self._open_conns: weakref.WeakSet[_PooledIndexConn] = weakref.WeakSet()

    def _db_file_id(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.db_path)
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def _open(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=_SQLITE_TIMEOUT,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def _evict_holder(self, holder: _PooledIndexConn) -> None:
        if getattr(self._tls, "holder", None) is holder:
            self._tls.holder = None
        with self._pool_lock:
            self._open_conns.discard(holder)
        holder.close()

    def reset_connections(self) -> None:
        """Close all idle pooled connections and invalidate active ones."""
        with self._lock:
            self._initialized_db_id = None
        with self._pool_lock:
            self._conn_gen += 1
            holders = list(self._open_conns)
            for h in holders:
                if not h.in_use:
                    self._open_conns.discard(h)
        for h in holders:
            if not h.in_use:
                h.close()
        cur_holder = getattr(self._tls, "holder", None)
        if cur_holder is not None and not cur_holder.in_use:
            self._tls.holder = None
            cur_holder.close()

    def close(self) -> None:
        """Close all pooled connections held by this index."""
        self.reset_connections()

    def _acquire_conn(self) -> tuple[sqlite3.Connection, _PooledIndexConn | None]:
        cur_holder: _PooledIndexConn | None = getattr(self._tls, "holder", None)
        can_pool = (
            sqlite3.connect is _ORIG_INDEX_SQLITE_CONNECT
            and not (cur_holder is not None and cur_holder.in_use)
        )
        if not can_pool:
            return self._open(), None
        cur_db_id = self._db_file_id()
        with self._pool_lock:
            open_gen = self._conn_gen
            if (
                cur_holder is not None
                and not cur_holder.closed
                and cur_holder.gen == open_gen
                and cur_db_id is not None
                and cur_holder.db_id == cur_db_id
            ):
                cur_holder.in_use = True
                return cur_holder.conn, cur_holder
        if cur_holder is not None:
            self._evict_holder(cur_holder)
        raw_conn = self._open()
        opened_db_id = self._db_file_id()
        if cur_db_id is not None and opened_db_id is not None and cur_db_id != opened_db_id:
            open_gen = -1
        with self._pool_lock:
            holder = _PooledIndexConn(raw_conn, open_gen, opened_db_id)
            holder.in_use = True
            self._open_conns.add(holder)
        self._tls.holder = holder
        return raw_conn, holder

    def _release_conn(self, conn: sqlite3.Connection, holder: _PooledIndexConn | None) -> None:
        if holder is None:
            try:
                conn.close()
            except Exception:
                pass
            return
        stale = False
        with self._pool_lock:
            holder.in_use = False
            if holder.closed or holder.gen != self._conn_gen:
                stale = True
                self._open_conns.discard(holder)
        if stale:
            if getattr(self._tls, "holder", None) is holder:
                self._tls.holder = None
            holder.close()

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
        cur_id = self._db_file_id()
        if cur_id is not None and self._initialized_db_id == cur_id:
            return
        with self._lock:
            cur_id = self._db_file_id()
            if cur_id is not None and self._initialized_db_id == cur_id:
                return

            def _create() -> tuple[int, int] | None:
                conn, holder = self._acquire_conn()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA_STATEMENTS:
                        conn.execute(statement)
                    if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                        conn.execute("UPDATE evidence_index SET file_mtime = -1")
                        conn.execute("PRAGMA user_version = 1")
                    conn.execute("COMMIT")
                    return self._db_file_id()
                except BaseException:
                    if conn.in_transaction:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                    raise
                finally:
                    self._release_conn(conn, holder)

            self._initialized_db_id = self._retry(_create)

    def _read(self, fn: Any) -> Any:
        self._ensure_schema()

        def _op() -> Any:
            conn, holder = self._acquire_conn()
            try:
                return fn(conn)
            except sqlite3.DatabaseError as exc:
                msg = str(exc).lower()
                if holder is not None and (
                    "closed" in msg or "malformed" in msg or "disk i/o" in msg or "readonly" in msg
                ):
                    self._evict_holder(holder)
                raise
            finally:
                self._release_conn(conn, holder)

        return self._retry(_op)

    def _write(self, fn: Any) -> Any:
        self._ensure_schema()

        def _op() -> Any:
            conn, holder = self._acquire_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException as exc:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                if holder is not None and isinstance(exc, sqlite3.DatabaseError):
                    msg = str(exc).lower()
                    if "closed" in msg or "malformed" in msg or "disk i/o" in msg or "readonly" in msg:
                        self._evict_holder(holder)
                raise
            finally:
                self._release_conn(conn, holder)

        return self._retry(_op)

    def upsert(self, row: dict[str, Any]) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(_UPSERT_SQL, row)

        self._write(_op)

    def upsert_many(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return

        def _op(conn: sqlite3.Connection) -> None:
            conn.executemany(_UPSERT_SQL, rows)

        self._write(_op)

    def get_row(self, run_id: str, evidence_id: str) -> dict[str, Any] | None:
        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM evidence_index WHERE run_id = ? AND evidence_id = ?",
                (run_id, evidence_id),
            ).fetchone()
            return dict(row) if row is not None else None

        return self._read(_op)

    def list_rows(self, run_id: str) -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT * FROM evidence_index WHERE run_id = ? ORDER BY created_at DESC, evidence_id ASC",
                (run_id,),
            ).fetchall()
            return [dict(row) for row in rows]

        return self._read(_op)

    def file_state(self, run_id: str) -> dict[str, tuple[float, int]]:
        def _op(conn: sqlite3.Connection) -> dict[str, tuple[float, int]]:
            rows = conn.execute(
                "SELECT evidence_id, file_mtime, file_size FROM evidence_index WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            return {
                str(row["evidence_id"]): (float(row["file_mtime"] or 0.0), int(row["file_size"] or 0))
                for row in rows
            }

        return self._read(_op)

    def has_run(self, run_id: str) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT 1 FROM evidence_index WHERE run_id = ? LIMIT 1",
                (run_id,),
            ).fetchone()
            return row is not None

        return bool(self._read(_op))

    def delete_row(self, run_id: str, evidence_id: str) -> int:
        def _op(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "DELETE FROM evidence_index WHERE run_id = ? AND evidence_id = ?",
                (run_id, evidence_id),
            )
            return int(cur.rowcount or 0)

        return int(self._write(_op))

    def delete_run(self, run_id: str) -> int:
        def _op(conn: sqlite3.Connection) -> int:
            cur = conn.execute("DELETE FROM evidence_index WHERE run_id = ?", (run_id,))
            return int(cur.rowcount or 0)

        return int(self._write(_op))

    def delete_missing(self, run_id: str, keep_ids: set[str]) -> int:
        def _op(conn: sqlite3.Connection) -> int:
            rows = conn.execute(
                "SELECT evidence_id FROM evidence_index WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            stale = [(run_id, str(row["evidence_id"])) for row in rows if str(row["evidence_id"]) not in keep_ids]
            if stale:
                conn.executemany(
                    "DELETE FROM evidence_index WHERE run_id = ? AND evidence_id = ?",
                    stale,
                )
            return len(stale)

        return int(self._write(_op))

    def expired_rows(self, run_id: str | None, now: float) -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if run_id is None:
                rows = conn.execute(
                    "SELECT * FROM evidence_index WHERE retained = 0 AND expires_at IS NOT NULL AND expires_at <= ?",
                    (now,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM evidence_index WHERE run_id = ? AND retained = 0 "
                    "AND expires_at IS NOT NULL AND expires_at <= ?",
                    (run_id, now),
                ).fetchall()
            return [dict(row) for row in rows]

        return self._read(_op)

    @staticmethod
    def row_to_item(row: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        retained = bool(row.get("retained", False))
        expires_at = _coerce_float(row.get("expires_at"))
        expired = bool((not retained) and expires_at is not None and expires_at <= current)
        return {
            "run_id": str(row.get("run_id") or ""),
            "evidence_id": str(row.get("evidence_id") or ""),
            "tool": str(row.get("tool") or ""),
            "created_at": float(row.get("created_at") or 0.0),
            "chars": int(row.get("chars") or 0),
            "sha256": str(row.get("sha256") or ""),
            "kind": str(row.get("kind") or "tool"),
            "tags": [str(tag) for tag in _parse_json_list(row.get("tags_json"))],
            "source_call_id": str(row.get("source_call_id") or ""),
            "expires_at": expires_at,
            "retained": retained,
            "retain_reason": str(row.get("retain_reason") or ""),
            "summary": _parse_json_dict(row.get("summary_json")),
            "expired": expired,
        }


class EvidenceCenter:
    """Run-scoped evidence catalog layered over an ``EvidenceStore``."""

    def __init__(self, evidence_store: EvidenceStore, store: Any) -> None:
        self.evidence_store = evidence_store
        self.store = store
        self._index: EvidenceIndex | None = None
        self._index_lock = threading.RLock()

    def _get_index(self) -> EvidenceIndex:
        if self._index is not None:
            return self._index
        with self._index_lock:
            if self._index is None:
                root = getattr(self.evidence_store, "root", None)
                if root is None:
                    raise RuntimeError("EvidenceStore 缺少 root")
                self._index = EvidenceIndex(Path(root) / _INDEX_DB_NAME)
            return self._index

    @property
    def index_path(self) -> Path:
        return self._get_index().db_path

    def close(self) -> None:
        if self._index is not None:
            self._index.close()

    def reset_connections(self) -> None:
        if self._index is not None:
            self._index.reset_connections()

    def _validate_run_id(self, run_id: str) -> str:
        raw = "" if run_id is None else str(run_id)
        if not raw or len(raw) > 160 or "\x00" in raw:
            raise ValueError("非法的 run_id")
        _safe_run_dir(Path(self.evidence_store.root), raw)
        return raw

    def _known_secret_pairs(self) -> list[tuple[str, str]]:
        strict_getter = getattr(self.store, "require_redaction_pairs", None)
        if callable(strict_getter):
            return strict_getter()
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

    def _resolve_secret_pairs(
        self, secret_pairs: Iterable[tuple[str, str]] | None
    ) -> list[tuple[str, str]]:
        if secret_pairs is None:
            return self._known_secret_pairs()
        return [
            (str(pair[0] or ""), str(pair[1] or ""))
            for pair in secret_pairs
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        ]

    @staticmethod
    def _redact_shaped_strings(value: Any, replacements: list[tuple[str, str]]) -> Any:
        if isinstance(value, str):
            return _redact_text(value, replacements)
        if isinstance(value, dict):
            return {
                _redact_text(str(key), replacements): EvidenceCenter._redact_shaped_strings(
                    item, replacements
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                EvidenceCenter._redact_shaped_strings(item, replacements)
                for item in value
            ]
        return value

    def _finalize_item(
        self,
        item: dict[str, Any],
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        pairs = self._resolve_secret_pairs(secret_pairs)
        if not pairs:
            return item
        replacements = _build_secret_replacements(pairs)
        out = dict(item)
        for key in ("tool", "source_call_id", "retain_reason"):
            out[key] = _redact_text(str(out.get(key) or ""), replacements)
        out["tags"] = [
            _redact_text(str(tag), replacements) for tag in (out.get("tags") or [])
        ]
        out["summary"] = self._redact_shaped_strings(out.get("summary"), replacements)
        return out

    def _derive_entry(
        self,
        run_id: str,
        evidence_id: str,
        raw: Any,
        mtime: float,
        file_size: int,
        existing_row: dict[str, Any] | None,
        secret_pairs: list[tuple[str, str]],
    ) -> tuple[dict[str, Any], dict[str, Any], Any]:
        meta = raw if isinstance(raw, dict) and "payload" in raw else {}
        existing = existing_row or {}
        payload = redact_evidence_value(_extract_payload(raw), secret_pairs=secret_pairs)
        serialized = json.dumps(payload, ensure_ascii=False)
        chars = len(serialized)
        sha256 = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        created_at = _coerce_float(meta.get("created_at")) if "created_at" in meta else None
        if created_at is None or created_at <= 0:
            created_at = _coerce_float(existing.get("created_at"))
        if created_at is None or created_at <= 0:
            created_at = float(mtime)

        expires_at = _coerce_float(meta.get("expires_at")) if "expires_at" in meta else None
        if expires_at is None:
            expires_at = _coerce_float(existing.get("expires_at"))
        if expires_at is None:
            expires_at = created_at + DEFAULT_EVIDENCE_TTL_SECONDS

        if "retained" in meta:
            retained = bool(meta.get("retained"))
        else:
            retained = bool(existing.get("retained", False))

        reason_src = (
            meta.get("retain_reason")
            if "retain_reason" in meta
            else existing.get("retain_reason", "")
        )
        retain_reason = _clean_text(
            redact_evidence_value(str(reason_src or ""), secret_pairs=secret_pairs),
            _MAX_RETAIN_REASON_CHARS,
        )

        tool_src = meta.get("tool") if isinstance(meta.get("tool"), str) and meta.get("tool") else existing.get("tool")
        tool = _clean_text(redact_evidence_value(str(tool_src or ""), secret_pairs=secret_pairs), _MAX_TOOL_CHARS) or "unknown"

        kind_src = meta.get("kind") if isinstance(meta.get("kind"), str) and meta.get("kind") else existing.get("kind")
        kind = _clean_text(redact_evidence_value(str(kind_src or ""), secret_pairs=secret_pairs), _MAX_KIND_CHARS) or "tool"

        tags_src = meta.get("tags") if "tags" in meta else _parse_json_list(existing.get("tags_json"))
        tags = _clean_tags(tags_src, secret_pairs=secret_pairs)

        source_src = meta.get("source_call_id") if "source_call_id" in meta else existing.get("source_call_id", "")
        source_call_id = _clean_text(
            redact_evidence_value(str(source_src or ""), secret_pairs=secret_pairs),
            _MAX_SOURCE_CALL_ID_CHARS,
        )

        record: dict[str, Any] = dict(raw) if isinstance(raw, dict) and "payload" in raw else {}
        record.update(
            {
                "evidence_id": evidence_id,
                "tool": tool,
                "created_at": created_at,
                "chars": chars,
                "sha256": sha256,
                "payload": payload,
                "kind": kind,
                "tags": tags,
                "source_call_id": source_call_id,
                "expires_at": expires_at,
                "retained": retained,
                "retain_reason": retain_reason,
            }
        )
        row = self._row_from_record(run_id, evidence_id, record, mtime, file_size)
        row["file_mtime"] = float(mtime)
        row["file_size"] = int(file_size)
        return record, row, payload

    @staticmethod
    def _row_from_record(
        run_id: str,
        evidence_id: str,
        record: dict[str, Any],
        mtime: float,
        file_size: int,
        *,
        summary: Any | None = None,
    ) -> dict[str, Any]:
        resolved_summary = summarize(record.get("payload")) if summary is None else summary
        tags = [str(tag) for tag in (record.get("tags") or [])]
        return {
            "run_id": run_id,
            "evidence_id": evidence_id,
            "tool": str(record.get("tool") or "unknown"),
            "created_at": float(record.get("created_at") or 0.0),
            "chars": int(record.get("chars") or 0),
            "sha256": str(record.get("sha256") or ""),
            "kind": str(record.get("kind") or "tool"),
            "tags_json": json.dumps(tags, ensure_ascii=False),
            "source_call_id": str(record.get("source_call_id") or ""),
            "expires_at": _coerce_float(record.get("expires_at")),
            "retained": 1 if record.get("retained") else 0,
            "retain_reason": str(record.get("retain_reason") or ""),
            "summary_json": json.dumps(resolved_summary, ensure_ascii=False),
            "file_mtime": float(mtime),
            "file_size": int(file_size),
            "indexed_at": time.time(),
        }

    def _persist_record_and_row(
        self,
        run_id: str,
        evidence_id: str,
        fp: Path,
        raw: Any,
        record: dict[str, Any],
        row: dict[str, Any],
        *,
        summary: Any | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw, dict) or record != raw:
            saved, mtime = self.evidence_store.save_record(run_id, evidence_id, record)
            row = self._row_from_record(
                run_id, evidence_id, saved, mtime, fp.stat().st_size, summary=summary
            )
        else:
            stat = fp.stat()
            row["file_mtime"] = float(stat.st_mtime)
            row["file_size"] = int(stat.st_size)
        self._get_index().upsert(row)
        return row

    @serialized_run
    def _sync_run(self, run_id: str) -> None:
        index = self._get_index()
        run_dir = self.evidence_store._run_dir(run_id)
        disk_state: dict[str, tuple[float, int]] = {}
        if run_dir.is_dir():
            for fp in run_dir.glob("ev_*.json"):
                evidence_id = fp.stem
                if not _EVIDENCE_RE.fullmatch(evidence_id):
                    continue
                try:
                    if fp.is_symlink():
                        continue
                    resolved = fp.resolve()
                    resolved.relative_to(run_dir.resolve())
                    if resolved.parent != run_dir.resolve():
                        continue
                    stat = fp.stat()
                except (OSError, ValueError):
                    continue
                disk_state[evidence_id] = (float(stat.st_mtime), int(stat.st_size))
        stored_state = index.file_state(run_id) if index.has_run(run_id) else {}
        if disk_state == stored_state:
            return
        changed_ids = [
            evidence_id
            for evidence_id, state in disk_state.items()
            if stored_state.get(evidence_id) != state
        ]
        stale_ids = [evidence_id for evidence_id in stored_state if evidence_id not in disk_state]
        if stale_ids:
            index.delete_missing(run_id, set(disk_state))
        if not changed_ids:
            return
        secret_pairs = self._known_secret_pairs()
        existing = {str(row["evidence_id"]): row for row in index.list_rows(run_id)}
        rows: list[dict[str, Any]] = []
        for evidence_id in changed_ids:
            fp = run_dir / f"{evidence_id}.json"
            load = self.evidence_store.load_record(run_id, evidence_id)
            if load is None:
                index.delete_row(run_id, evidence_id)
                continue
            _loaded_fp, raw, mtime = load
            try:
                file_size = int(fp.stat().st_size)
            except OSError:
                index.delete_row(run_id, evidence_id)
                continue
            record, row, _payload = self._derive_entry(
                run_id,
                evidence_id,
                raw,
                mtime,
                file_size,
                existing.get(evidence_id),
                secret_pairs,
            )
            if not isinstance(raw, dict) or record != raw:
                saved, new_mtime = self.evidence_store.save_record(run_id, evidence_id, record)
                row = self._row_from_record(
                    run_id, evidence_id, saved, new_mtime, fp.stat().st_size
                )
            rows.append(row)
        if rows:
            index.upsert_many(rows)

    @serialized_run
    def index_existing(self, run_id: str) -> int:
        """Scan one run's evidence files, normalize metadata and update the index."""
        rid = self._validate_run_id(run_id)
        index = self._get_index()
        secret_pairs = self._known_secret_pairs()
        records = self.evidence_store.iter_records(rid)
        existing = {str(row["evidence_id"]): row for row in index.list_rows(rid)}
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for fp, raw, mtime in records:
            evidence_id = fp.stem
            seen.add(evidence_id)
            try:
                file_size = int(fp.stat().st_size)
            except OSError:
                continue
            record, row, _payload = self._derive_entry(
                rid, evidence_id, raw, mtime, file_size, existing.get(evidence_id), secret_pairs
            )
            if not isinstance(raw, dict) or record != raw:
                saved, new_mtime = self.evidence_store.save_record(rid, evidence_id, record)
                row = self._row_from_record(rid, evidence_id, saved, new_mtime, fp.stat().st_size)
            rows.append(row)
        if rows:
            index.upsert_many(rows)
        index.delete_missing(rid, seen)
        return len(rows)

    @serialized_run
    def register(
        self,
        run_id: str,
        evidence_id: str,
        *,
        source_call_id: str = "",
        kind: str = "tool",
        tags: Iterable[str] | None = None,
        pre_redacted_record: dict[str, Any] | None = None,
        summary: Any | None = None,
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        if not isinstance(evidence_id, str) or not _EVIDENCE_RE.fullmatch(evidence_id):
            raise ValueError("非法的 evidence_id")
        index = self._get_index()
        secret_pairs = self._known_secret_pairs()

        # Fast path 1: caller supplied pre_redacted_record (re-verify & re-redact against current
        # secret_pairs so stale callers can NEVER write newly added secrets into SQLite or disk).
        # Fast path 2: EvidenceStore.put() just persisted & redacted this exact file (verified by
        # full stat key (dev, ino, mtime_ns, size) + secret superset; entry is popped on use).
        fast_record: dict[str, Any] | None = None
        fast_summary: Any | None = summary
        fast_fp: Path | None = None
        fast_mtime = 0.0
        fast_size = 0
        from_pre_redacted = False

        if pre_redacted_record is not None:
            fp = self.evidence_store._evidence_path(rid, evidence_id)
            if not fp.is_file():
                raise KeyError(f"证据不存在或已过期：{evidence_id}")
            st = fp.stat()
            fast_record = dict(pre_redacted_record)
            fast_fp = fp
            fast_mtime = float(st.st_mtime)
            fast_size = int(st.st_size)
            from_pre_redacted = True
        else:
            recent_pop = getattr(self.evidence_store, "pop_recent_put", None)
            if not callable(recent_pop):
                recent_pop = getattr(self.evidence_store, "get_recent_put", None)
            cached = recent_pop(rid, evidence_id) if callable(recent_pop) else None
            if cached is not None:
                c_fp, c_stat_key, c_mtime, c_meta, c_summary, c_pairs_set = cached
                try:
                    if c_fp.is_file():
                        st = c_fp.stat()
                        cur_stat_key = (st.st_dev, st.st_ino, st.st_mtime_ns, int(st.st_size))
                        if cur_stat_key == c_stat_key:
                            cur_pairs_set = {
                                (str(a or ""), str(b or ""))
                                for a, b in secret_pairs
                                if str(b or "")
                            }
                            if cur_pairs_set.issubset(c_pairs_set):
                                fast_record = dict(c_meta)
                                fast_summary = c_summary if fast_summary is None else fast_summary
                                fast_fp = c_fp
                                fast_mtime = c_mtime
                                fast_size = int(st.st_size)
                except OSError:
                    fast_record = None

        if fast_record is not None and fast_fp is not None:
            replacements = _build_secret_replacements(secret_pairs)
            changed_meta = False
            if from_pre_redacted:
                # Re-redact all metadata fields and summary against current secret_pairs before upsert.
                cur_tool = _clean_text(
                    redact_evidence_value(str(fast_record.get("tool") or ""), secret_pairs=secret_pairs),
                    _MAX_TOOL_CHARS,
                ) or "unknown"
                if fast_record.get("tool") != cur_tool:
                    fast_record["tool"] = cur_tool
                    changed_meta = True
                cur_kind_val = _clean_text(
                    redact_evidence_value(str(fast_record.get("kind") or ""), secret_pairs=secret_pairs),
                    _MAX_KIND_CHARS,
                ) or "tool"
                if fast_record.get("kind") != cur_kind_val:
                    fast_record["kind"] = cur_kind_val
                    changed_meta = True
                cur_tags_val = _clean_tags(fast_record.get("tags"), secret_pairs=secret_pairs)
                if list(fast_record.get("tags") or []) != cur_tags_val:
                    fast_record["tags"] = cur_tags_val
                    changed_meta = True
                cur_src_val = _clean_text(
                    redact_evidence_value(str(fast_record.get("source_call_id") or ""), secret_pairs=secret_pairs),
                    _MAX_SOURCE_CALL_ID_CHARS,
                )
                if str(fast_record.get("source_call_id") or "") != cur_src_val:
                    fast_record["source_call_id"] = cur_src_val
                    changed_meta = True
                cur_reason_val = _clean_text(
                    redact_evidence_value(str(fast_record.get("retain_reason") or ""), secret_pairs=secret_pairs),
                    _MAX_RETAIN_REASON_CHARS,
                )
                if str(fast_record.get("retain_reason") or "") != cur_reason_val:
                    fast_record["retain_reason"] = cur_reason_val
                    changed_meta = True
                if "payload" in fast_record and replacements:
                    needles = tuple(n for n, _ in replacements)
                    if _node_hits_needles(fast_record["payload"], needles):
                        clean_payload = redact_evidence_value(
                            fast_record["payload"], secret_pairs=secret_pairs
                        )
                        serialized = json.dumps(clean_payload, ensure_ascii=False)
                        fast_record["payload"] = clean_payload
                        fast_record["chars"] = len(serialized)
                        fast_record["sha256"] = hashlib.sha256(
                            serialized.encode("utf-8")
                        ).hexdigest()
                        fast_summary = summarize(clean_payload)
                        changed_meta = True
                if fast_summary is not None:
                    fast_summary = self._redact_shaped_strings(fast_summary, replacements)

            clean_kind = _clean_text(
                redact_evidence_value(str(kind or ""), secret_pairs=secret_pairs),
                _MAX_KIND_CHARS,
            ) or "tool"
            if clean_kind != "tool" and fast_record.get("kind") != clean_kind:
                fast_record["kind"] = clean_kind
                changed_meta = True
            if tags is not None:
                new_tags = _clean_tags(tags, secret_pairs=secret_pairs)
                if list(fast_record.get("tags") or []) != new_tags:
                    fast_record["tags"] = new_tags
                    changed_meta = True
            if str(source_call_id or "").strip():
                new_src = _clean_text(
                    redact_evidence_value(str(source_call_id), secret_pairs=secret_pairs),
                    _MAX_SOURCE_CALL_ID_CHARS,
                )
                if fast_record.get("source_call_id") != new_src:
                    fast_record["source_call_id"] = new_src
                    changed_meta = True

            can_finish_fast = True
            if changed_meta:
                if "payload" in fast_record:
                    saved, new_mtime = self.evidence_store.save_record(rid, evidence_id, fast_record)
                    fast_record = saved
                    fast_mtime = float(new_mtime)
                    fast_size = int(fast_fp.stat().st_size)
                else:
                    # Lightweight cache intentionally omits payload; fall back to full disk load
                    # when metadata updates require rewriting the file.
                    can_finish_fast = False
            elif fast_summary is None and "payload" not in fast_record:
                can_finish_fast = False

            if can_finish_fast:
                row = self._row_from_record(
                    rid,
                    evidence_id,
                    fast_record,
                    fast_mtime,
                    fast_size,
                    summary=fast_summary,
                )
                index.upsert(row)
                return self._finalize_item(index.row_to_item(row), secret_pairs)

        load = self.evidence_store.load_record(rid, evidence_id)
        if load is None:
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        fp, raw, mtime = load
        existing = index.get_row(rid, evidence_id)
        file_size = int(fp.stat().st_size)
        record, row, _payload = self._derive_entry(
            rid,
            evidence_id,
            raw,
            mtime,
            file_size,
            existing,
            secret_pairs,
        )
        derived_summary = _parse_json_dict(row.get("summary_json")) if summary is None else summary
        clean_kind = _clean_text(
            redact_evidence_value(str(kind or ""), secret_pairs=secret_pairs),
            _MAX_KIND_CHARS,
        ) or "tool"
        if clean_kind != "tool":
            record["kind"] = clean_kind
        if tags is not None:
            record["tags"] = _clean_tags(tags, secret_pairs=secret_pairs)
        if str(source_call_id or "").strip():
            record["source_call_id"] = _clean_text(
                redact_evidence_value(str(source_call_id), secret_pairs=secret_pairs),
                _MAX_SOURCE_CALL_ID_CHARS,
            )
        row = self._row_from_record(
            rid, evidence_id, record, mtime, file_size, summary=derived_summary
        )
        row = self._persist_record_and_row(
            rid, evidence_id, fp, raw, record, row, summary=derived_summary
        )
        return self._finalize_item(index.row_to_item(row), secret_pairs)

    @serialized_run
    def get(self, run_id: str, evidence_id: str) -> dict[str, Any] | None:
        rid = self._validate_run_id(run_id)
        if not isinstance(evidence_id, str) or not _EVIDENCE_RE.fullmatch(evidence_id):
            return None
        load = self.evidence_store.load_record(rid, evidence_id)
        index = self._get_index()
        if load is None:
            index.delete_row(rid, evidence_id)
            return None
        fp, raw, mtime = load
        try:
            file_size = int(fp.stat().st_size)
        except OSError:
            index.delete_row(rid, evidence_id)
            return None
        row = index.get_row(rid, evidence_id)
        if (
            row is None
            or abs(float(row.get("file_mtime") or 0.0) - float(mtime)) > 1e-6
            or int(row.get("file_size") or 0) != file_size
        ):
            secret_pairs = self._known_secret_pairs()
            record, row, _payload = self._derive_entry(
                rid, evidence_id, raw, mtime, file_size, row, secret_pairs
            )
            row = self._persist_record_and_row(rid, evidence_id, fp, raw, record, row)
        return self._finalize_item(index.row_to_item(row))

    @staticmethod
    def _row_haystack(row: dict[str, Any]) -> str:
        tags = " ".join(str(tag) for tag in _parse_json_list(row.get("tags_json")))
        parts = (
            row.get("run_id"),
            row.get("evidence_id"),
            row.get("tool"),
            row.get("kind"),
            row.get("source_call_id"),
            tags,
            row.get("summary_json"),
        )
        return "\n".join(str(part or "") for part in parts).casefold()

    def _filter_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        query: str,
        kind: str,
        include_expired: bool,
        now: float,
    ) -> list[tuple[dict[str, Any], int]]:
        query_text = _clean_text(redact_evidence_value(str(query or "")), _MAX_QUERY_CHARS).casefold()
        tokens = [token for token in query_text.split() if token]
        kind_text = str(kind or "").strip().casefold()
        matched: list[tuple[dict[str, Any], int]] = []
        for row in rows:
            retained = bool(row.get("retained", False))
            expires_at = _coerce_float(row.get("expires_at"))
            if not include_expired and not retained and expires_at is not None and expires_at <= now:
                continue
            if kind_text and str(row.get("kind") or "").casefold() != kind_text:
                continue
            score = 0
            if tokens:
                haystack = self._row_haystack(row)
                if not all(token in haystack for token in tokens):
                    continue
                score = sum(haystack.count(token) for token in tokens)
            matched.append((row, score))
        return matched

    def list(
        self,
        run_id: str,
        query: str = "",
        kind: str = "",
        limit: int = 100,
        offset: int = 0,
        include_expired: bool = False,
        *,
        for_archive: bool = False,
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        self._sync_run(rid)
        now = time.time()
        rows = self._get_index().list_rows(rid)
        matched = self._filter_rows(
            rows,
            query=query,
            kind=kind,
            include_expired=include_expired,
            now=now,
        )
        matched.sort(key=lambda pair: (-float(pair[0].get("created_at") or 0.0), str(pair[0].get("evidence_id") or "")))
        total = len(matched)
        try:
            start = max(0, int(offset or 0))
        except (TypeError, ValueError):
            start = 0
        try:
            cap = 10000 if for_archive else _MAX_LIST_LIMIT
            span = 100 if limit is None else max(0, min(int(limit), cap))
        except (TypeError, ValueError):
            span = 100
        page_rows = matched[start : start + span]
        secret_pairs = self._known_secret_pairs() if page_rows else []
        items = [
            self._finalize_item(self._get_index().row_to_item(row, now=now), secret_pairs)
            for row, _score in page_rows
        ]
        return {"items": items, "total": total}

    def search(self, run_id: str, query: str, limit: int = 50) -> list[dict[str, Any]]:
        rid = self._validate_run_id(run_id)
        self._sync_run(rid)
        now = time.time()
        rows = self._get_index().list_rows(rid)
        active = [row for row, _score in self._filter_rows(
            rows, query="", kind="", include_expired=False, now=now
        )]
        query_text = _clean_text(
            redact_evidence_value(str(query or "")), _MAX_QUERY_CHARS
        ).casefold()
        tokens = [token for token in query_text.split() if token]
        secret_pairs = self._known_secret_pairs()
        if not tokens:
            active.sort(
                key=lambda row: (-float(row.get("created_at") or 0.0), str(row.get("evidence_id") or ""))
            )
            try:
                span = 50 if limit is None else max(0, min(int(limit), _MAX_SEARCH_LIMIT))
            except (TypeError, ValueError):
                span = 50
            return [
                self._finalize_item(self._get_index().row_to_item(row, now=now), secret_pairs)
                for row in active[:span]
            ]
        matched: list[tuple[dict[str, Any], int]] = []
        for row in active:
            meta_haystack = self._row_haystack(row)
            meta_score = sum(meta_haystack.count(token) for token in tokens)
            matched_all = all(token in meta_haystack for token in tokens)
            score = meta_score
            if not matched_all:
                load = self.evidence_store.load_record(rid, str(row.get("evidence_id") or ""))
                if load is None:
                    continue
                _fp, raw, _mtime = load
                payload = redact_evidence_value(
                    _extract_payload(raw), secret_pairs=secret_pairs
                )
                body_haystack = _build_search_text(payload).casefold()
                combined = meta_haystack + "\n" + body_haystack
                if not all(token in combined for token in tokens):
                    continue
                score += sum(body_haystack.count(token) for token in tokens)
            matched.append((row, score))
        matched.sort(
            key=lambda pair: (
                -pair[1],
                -float(pair[0].get("created_at") or 0.0),
                str(pair[0].get("evidence_id") or ""),
            )
        )
        try:
            span = 50 if limit is None else max(0, min(int(limit), _MAX_SEARCH_LIMIT))
        except (TypeError, ValueError):
            span = 50
        return [
            self._finalize_item(self._get_index().row_to_item(row, now=now), secret_pairs)
            for row, _score in matched[:span]
        ]

    def read(
        self,
        run_id: str,
        evidence_id: str,
        *,
        path: str = "",
        offset: int = 0,
        limit: int = 8000,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        pairs = self._resolve_secret_pairs(secret_pairs)
        return self.evidence_store.read(
            rid,
            evidence_id,
            path=path,
            offset=offset,
            limit=limit,
            secret_pairs=pairs,
        )

    def compare(
        self,
        run_id: str,
        left_id: str,
        right_id: str,
        path: str = "",
        *,
        secret_pairs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        pairs = self._resolve_secret_pairs(secret_pairs)
        left_res = self.evidence_store.read(
            rid,
            left_id,
            path=path,
            offset=0,
            limit=_MAX_COMPARE_CHARS,
            secret_pairs=pairs,
        )
        right_res = self.evidence_store.read(
            rid,
            right_id,
            path=path,
            offset=0,
            limit=_MAX_COMPARE_CHARS,
            secret_pairs=pairs,
        )
        left_content = str(left_res.get("content") or "")
        right_content = str(right_res.get("content") or "")
        left_truncated = "next_offset" in left_res
        right_truncated = "next_offset" in right_res
        truncated = bool(left_truncated or right_truncated)
        prefix_same = left_content == right_content
        if not truncated:
            same: bool | None = prefix_same
        elif not prefix_same:
            same = False
        elif int(left_res.get("total_chars") or 0) != int(right_res.get("total_chars") or 0):
            same = False
        else:
            same = None
        return {
            "left": str(left_content),
            "right": str(right_content),
            "truncated": truncated,
            "left_truncated": left_truncated,
            "right_truncated": right_truncated,
            "same": same,
            "prefix_same": prefix_same,
            "path": str(path or ""),
            "left_total_chars": int(left_res.get("total_chars") or 0),
            "right_total_chars": int(right_res.get("total_chars") or 0),
        }

    @serialized_run
    def retain(self, run_id: str, evidence_id: str, reason: str) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        if not isinstance(evidence_id, str) or not _EVIDENCE_RE.fullmatch(evidence_id):
            raise ValueError("非法的 evidence_id")
        load = self.evidence_store.load_record(rid, evidence_id)
        if load is None:
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        fp, raw, mtime = load
        index = self._get_index()
        existing = index.get_row(rid, evidence_id)
        secret_pairs = self._known_secret_pairs()
        record, row, _payload = self._derive_entry(
            rid, evidence_id, raw, mtime, int(fp.stat().st_size), existing, secret_pairs
        )
        record["retained"] = True
        record["retain_reason"] = _clean_text(
            redact_evidence_value(str(reason or ""), secret_pairs=secret_pairs),
            _MAX_RETAIN_REASON_CHARS,
        )
        row = self._row_from_record(
            rid, evidence_id, record, fp.stat().st_mtime, int(fp.stat().st_size)
        )
        row = self._persist_record_and_row(rid, evidence_id, fp, raw, record, row)
        return self._finalize_item(index.row_to_item(row), secret_pairs)

    @serialized_run
    def release(self, run_id: str, evidence_id: str) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        if not isinstance(evidence_id, str) or not _EVIDENCE_RE.fullmatch(evidence_id):
            raise ValueError("非法的 evidence_id")
        load = self.evidence_store.load_record(rid, evidence_id)
        if load is None:
            raise KeyError(f"证据不存在或已过期：{evidence_id}")
        fp, raw, mtime = load
        index = self._get_index()
        existing = index.get_row(rid, evidence_id)
        secret_pairs = self._known_secret_pairs()
        record, row, _payload = self._derive_entry(
            rid, evidence_id, raw, mtime, int(fp.stat().st_size), existing, secret_pairs
        )
        record["retained"] = False
        record["retain_reason"] = ""
        row = self._row_from_record(
            rid, evidence_id, record, fp.stat().st_mtime, int(fp.stat().st_size)
        )
        row = self._persist_record_and_row(rid, evidence_id, fp, raw, record, row)
        return self._finalize_item(index.row_to_item(row), secret_pairs)

    def purge_expired(
        self,
        run_id: str | None = None,
        *,
        now: float | None = None,
    ) -> int:
        current = time.time() if now is None else float(now)
        root = Path(self.evidence_store.root)
        if not root.exists():
            return 0
        if run_id is not None:
            run_ids = [self._validate_run_id(run_id)]
        else:
            run_ids = []
            for path in root.iterdir():
                if not path.is_dir() or path.is_symlink() or path.name.startswith("."):
                    continue
                try:
                    _safe_run_dir(root, path.name)
                except ValueError:
                    continue
                run_ids.append(path.name)
            run_ids.sort()
        removed = 0
        for rid in run_ids:
            try:
                removed += self._purge_expired_run(rid, current)
            except (OSError, ValueError):
                continue
        return removed

    @serialized_run
    def _purge_expired_run(self, run_id: str, current: float) -> int:
        self._sync_run(run_id)
        index = self._get_index()
        removed = 0
        for row in index.expired_rows(run_id, current):
            evidence_id = str(row["evidence_id"])
            try:
                load = self.evidence_store.load_record(run_id, evidence_id)
                if load is not None:
                    _, raw, mtime = load
                    retained, expires_at = self.evidence_store._retention_state(raw, mtime)
                    if retained or expires_at > current:
                        continue
                    if not self.evidence_store.delete_evidence(run_id, evidence_id):
                        continue
            except (OSError, ValueError, TypeError):
                continue
            index.delete_row(run_id, evidence_id)
            removed += 1
        return removed

    @serialized_run
    def purge_run(self, run_id: str) -> None:
        rid = self._validate_run_id(run_id)
        self.evidence_store.purge_run(rid)
        self._get_index().delete_run(rid)


__all__ = ["EvidenceCenter", "EvidenceIndex"]

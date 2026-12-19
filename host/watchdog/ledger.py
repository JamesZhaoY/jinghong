"""Redacted SQLite event ledger for System Watchdog."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..log_utils import _redact as redact_log_patterns, log_exception
from .detectors import secret_digest

_FORBIDDEN_DETAIL_KEYS = frozenset(
    {
        "secret",
        "plaintext",
        "raw",
        "raw_value",
        "mapping",
        "placeholder_map",
        "password",
        "passwd",
        "api_key",
        "token",
        "cookie",
        "cvv",
        "cvc",
        "card_number",
        "pan",
    }
)


def _scrub_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(detail, dict):
        return {}
    clean: dict[str, Any] = {}
    for k, v in detail.items():
        sk = str(k or "").strip()[:64]
        if not sk or sk.lower() in _FORBIDDEN_DETAIL_KEYS:
            continue
        if isinstance(v, (bool, int, float)) or v is None:
            clean[sk] = v
        elif isinstance(v, str):
            clean[sk] = redact_log_patterns(v)[:240]
        elif isinstance(v, list):
            clean[sk] = [redact_log_patterns(str(x))[:80] for x in v[:16]]
        elif isinstance(v, dict):
            clean[sk] = _scrub_detail(v)
        else:
            clean[sk] = redact_log_patterns(str(v))[:120]
    return clean


class WatchdogLedger:
    """Thread-safe redacted watchdog ledger backed by `watchdog_events` in SQLite.

    Stores only metadata (direction, data_type, rule_id, action, target, digest hash,
    mode, outcome, timestamp). Plaintext secrets, placeholder mappings, and raw sensitive
    payloads are strictly excluded.
    """

    def __init__(self, store: Any | None = None, *, db_path: Path | None = None) -> None:
        self._store = store
        self._db_path = db_path
        self._mem_lock = threading.Lock()
        self._mem_events: list[dict[str, Any]] = []
        self._next_mem_id = 1
        self._write_failures = 0
        self._last_write_error = ""
        self._last_write_error_ts = 0.0
        self._degraded = False
        if self._store is None and self._db_path is not None:
            self._init_standalone_db()

    def _record_write_failure(self, exc: BaseException) -> None:
        msg = redact_log_patterns(f"{type(exc).__name__}: {exc}")[:200]
        with self._mem_lock:
            self._write_failures += 1
            self._last_write_error = msg
            self._last_write_error_ts = time.time()
            self._degraded = True
        log_exception("WatchdogLedger.record", exc)

    def _record_write_ok(self) -> None:
        if self._degraded:
            with self._mem_lock:
                self._degraded = False

    def health(self) -> dict[str, Any]:
        with self._mem_lock:
            return {
                "degraded": bool(self._degraded),
                "write_failures": int(self._write_failures),
                "last_error": self._last_write_error,
                "last_error_ts": float(self._last_write_error_ts),
            }

    def _init_standalone_db(self) -> None:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._mem_lock:
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS watchdog_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        run_id TEXT NOT NULL DEFAULT '',
                        direction TEXT NOT NULL,
                        data_type TEXT NOT NULL DEFAULT '',
                        rule_id TEXT NOT NULL DEFAULT '',
                        action TEXT NOT NULL,
                        target TEXT NOT NULL DEFAULT '',
                        digest_sha256 TEXT NOT NULL DEFAULT '',
                        mode TEXT NOT NULL DEFAULT 'protect',
                        outcome TEXT NOT NULL DEFAULT '',
                        detail_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE INDEX IF NOT EXISTS idx_watchdog_events_ts ON watchdog_events(ts DESC);
                    CREATE INDEX IF NOT EXISTS idx_watchdog_events_dir ON watchdog_events(direction, action);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _has_store_db(self) -> bool:
        return (
            self._store is not None
            and hasattr(self._store, "_lock")
            and hasattr(self._store, "_connect")
        )

    def _safe_target(self, target: str) -> str:
        text = redact_log_patterns(str(target or "").strip())
        return text[:180]

    def record(
        self,
        *,
        direction: str,
        action: str,
        rule_id: str = "",
        data_type: str = "",
        target: str = "",
        digest_sha256: str = "",
        raw_for_digest: str = "",
        run_id: str = "",
        mode: str = "protect",
        outcome: str = "",
        detail: dict[str, Any] | None = None,
        ts: float | None = None,
    ) -> None:
        now = float(time.time() if ts is None else ts)
        digest = str(digest_sha256 or "").strip()[:64]
        if not digest and raw_for_digest:
            digest = secret_digest(raw_for_digest)
        clean_target = self._safe_target(target)
        clean_detail = _scrub_detail(detail)
        row = (
            now,
            str(run_id or "")[:80],
            str(direction or "outbound")[:24],
            str(data_type or "")[:48],
            str(rule_id or "")[:64],
            str(action or "flagged")[:32],
            clean_target,
            digest,
            str(mode or "protect")[:16],
            str(outcome or "")[:48],
            json.dumps(clean_detail, ensure_ascii=False),
        )
        try:
            if self._has_store_db():
                with self._store._lock, self._store._connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO watchdog_events
                            (ts, run_id, direction, data_type, rule_id, action, target, digest_sha256, mode, outcome, detail_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        row,
                    )
                    conn.commit()
                self._record_write_ok()
                return
            if self._db_path is not None:
                with self._mem_lock:
                    conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
                    try:
                        conn.execute(
                            """
                            INSERT INTO watchdog_events
                                (ts, run_id, direction, data_type, rule_id, action, target, digest_sha256, mode, outcome, detail_json)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            row,
                        )
                        conn.commit()
                    finally:
                        conn.close()
                self._record_write_ok()
                return
        except Exception as exc:
            # Never break the agent run or leak sensitive data on ledger persistence errors,
            # but surface degraded status explicitly instead of failing silently.
            self._record_write_failure(exc)
            return
        with self._mem_lock:
            ev_id = self._next_mem_id
            self._next_mem_id += 1
            self._mem_events.append(
                {
                    "id": ev_id,
                    "ts": row[0],
                    "run_id": row[1],
                    "direction": row[2],
                    "data_type": row[3],
                    "rule_id": row[4],
                    "action": row[5],
                    "target": row[6],
                    "digest_sha256": row[7],
                    "mode": row[8],
                    "outcome": row[9],
                    "detail": clean_detail,
                }
            )
            if len(self._mem_events) > 2000:
                self._mem_events = self._mem_events[-1000:]

    def list_events(
        self,
        *,
        direction: str = "",
        action: str = "",
        rule_id: str = "",
        run_id: str = "",
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(int(limit or 50), 200))
        off = max(0, int(offset or 0))
        if self._has_store_db() or self._db_path is not None:
            where: list[str] = []
            params: list[Any] = []
            if direction:
                where.append("direction = ?")
                params.append(direction)
            if action:
                where.append("action = ?")
                params.append(action)
            if rule_id:
                where.append("rule_id = ?")
                params.append(rule_id)
            if run_id:
                where.append("run_id = ?")
                params.append(run_id)
            if query:
                like = f"%{query}%"
                where.append("(rule_id LIKE ? OR data_type LIKE ? OR target LIKE ? OR outcome LIKE ? OR detail_json LIKE ?)")
                params.extend([like, like, like, like, like])
            clause = f"WHERE {' AND '.join(where)}" if where else ""
            if self._has_store_db():
                with self._store._lock, self._store._connect() as conn:
                    total = int(conn.execute(f"SELECT COUNT(*) FROM watchdog_events {clause}", tuple(params)).fetchone()[0])
                    rows = conn.execute(
                        f"SELECT * FROM watchdog_events {clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                        (*params, lim, off),
                    ).fetchall()
            else:
                assert self._db_path is not None
                with self._mem_lock:
                    conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
                    conn.row_factory = sqlite3.Row
                    try:
                        total = int(conn.execute(f"SELECT COUNT(*) FROM watchdog_events {clause}", tuple(params)).fetchone()[0])
                        rows = conn.execute(
                            f"SELECT * FROM watchdog_events {clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                            (*params, lim, off),
                        ).fetchall()
                    finally:
                        conn.close()
            events = []
            for r in rows:
                try:
                    detail = json.loads(str(r["detail_json"] or "{}"))
                except (TypeError, ValueError):
                    detail = {}
                events.append(
                    {
                        "id": int(r["id"]),
                        "ts": float(r["ts"]),
                        "run_id": str(r["run_id"] or ""),
                        "direction": str(r["direction"] or ""),
                        "data_type": str(r["data_type"] or ""),
                        "rule_id": str(r["rule_id"] or ""),
                        "action": str(r["action"] or ""),
                        "target": str(r["target"] or ""),
                        "digest_sha256": str(r["digest_sha256"] or ""),
                        "mode": str(r["mode"] or "protect"),
                        "outcome": str(r["outcome"] or ""),
                        "detail": detail if isinstance(detail, dict) else {},
                    }
                )
            return {"events": events, "total": total, "limit": lim, "offset": off}

        with self._mem_lock:
            filtered = [
                ev
                for ev in reversed(self._mem_events)
                if (not direction or ev["direction"] == direction)
                and (not action or ev["action"] == action)
                and (not rule_id or ev["rule_id"] == rule_id)
                and (not run_id or ev["run_id"] == run_id)
                and (
                    not query
                    or query.lower()
                    in f"{ev['rule_id']} {ev['data_type']} {ev['target']} {ev['outcome']} {json.dumps(ev['detail'], ensure_ascii=False)}".lower()
                )
            ]
            return {"events": filtered[off : off + lim], "total": len(filtered), "limit": lim, "offset": off}

    def summary(self, *, window_sec: float = 86400.0) -> dict[str, Any]:
        cutoff = time.time() - max(60.0, float(window_sec))
        by_direction: dict[str, int] = {"outbound": 0, "inbound": 0, "gate": 0, "config": 0}
        by_action: dict[str, int] = {}
        total_24h = 0
        total_all = 0
        last_ts = 0.0

        if self._has_store_db() or self._db_path is not None:
            try:
                if self._has_store_db():
                    with self._store._lock, self._store._connect() as conn:
                        total_all = int(conn.execute("SELECT COUNT(*) FROM watchdog_events").fetchone()[0])
                        last_row = conn.execute("SELECT MAX(ts) FROM watchdog_events").fetchone()
                        last_ts = float(last_row[0] or 0.0) if last_row else 0.0
                        d_rows = conn.execute(
                            "SELECT direction, COUNT(*) AS cnt FROM watchdog_events WHERE ts >= ? GROUP BY direction",
                            (cutoff,),
                        ).fetchall()
                        a_rows = conn.execute(
                            "SELECT action, COUNT(*) AS cnt FROM watchdog_events WHERE ts >= ? GROUP BY action",
                            (cutoff,),
                        ).fetchall()
                else:
                    assert self._db_path is not None
                    with self._mem_lock:
                        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
                        conn.row_factory = sqlite3.Row
                        try:
                            total_all = int(conn.execute("SELECT COUNT(*) FROM watchdog_events").fetchone()[0])
                            last_row = conn.execute("SELECT MAX(ts) FROM watchdog_events").fetchone()
                            last_ts = float(last_row[0] or 0.0) if last_row else 0.0
                            d_rows = conn.execute(
                                "SELECT direction, COUNT(*) AS cnt FROM watchdog_events WHERE ts >= ? GROUP BY direction",
                                (cutoff,),
                            ).fetchall()
                            a_rows = conn.execute(
                                "SELECT action, COUNT(*) AS cnt FROM watchdog_events WHERE ts >= ? GROUP BY action",
                                (cutoff,),
                            ).fetchall()
                        finally:
                            conn.close()
                for r in d_rows:
                    key = str(r["direction"] or "")
                    cnt = int(r["cnt"] or 0)
                    by_direction[key] = cnt
                    total_24h += cnt
                for r in a_rows:
                    by_action[str(r["action"] or "")] = int(r["cnt"] or 0)
            except Exception:
                pass
        else:
            with self._mem_lock:
                total_all = len(self._mem_events)
                for ev in self._mem_events:
                    last_ts = max(last_ts, float(ev["ts"]))
                    if ev["ts"] >= cutoff:
                        total_24h += 1
                        by_direction[ev["direction"]] = by_direction.get(ev["direction"], 0) + 1
                        by_action[ev["action"]] = by_action.get(ev["action"], 0) + 1

        return {
            "total_all": total_all,
            "total_24h": total_24h,
            "last_event_ts": last_ts,
            "by_direction_24h": by_direction,
            "by_action_24h": by_action,
            "redacted_24h": by_action.get("redacted", 0),
            "blocked_24h": by_action.get("blocked", 0),
            "approval_required_24h": by_action.get("approval_required", 0),
            "flagged_24h": by_action.get("flagged", 0),
        }

    def prune(self, *, max_rows: int = 5000) -> int:
        cap = max(100, int(max_rows))
        if not self._has_store_db():
            return 0
        try:
            with self._store._lock, self._store._connect() as conn:
                row = conn.execute("SELECT COUNT(*) FROM watchdog_events").fetchone()
                total = int(row[0] or 0) if row else 0
                if total <= cap:
                    return 0
                drop = total - cap
                conn.execute(
                    "DELETE FROM watchdog_events WHERE id IN (SELECT id FROM watchdog_events ORDER BY id ASC LIMIT ?)",
                    (drop,),
                )
                conn.commit()
                return drop
        except Exception:
            return 0

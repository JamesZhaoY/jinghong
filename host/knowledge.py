"""Document lifecycle, imported Markdown skills."""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .skill_library import SKILL_SCHEMA, skill_router
from .routes._ctx import AppContext


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class Lifecycle(_Payload):
    version: int = Field(ge=1)
    updated_at: float
    revision: int = Field(ge=0)
    status: Literal["draft", "pending", "verified", "review_due", "expired", "archived"]
    applicability: str = Field(default="", max_length=120)
    review_at: float = Field(default=0, ge=0, le=253402300799)
    expires_at: float = Field(default=0, ge=0, le=253402300799)


KNOWLEDGE_LIFECYCLE_TABLE = "knowledge_document_lifecycle"
_LIFECYCLE_COLUMNS = frozenset(
    {"id", "revision", "status", "applicability", "doc_updated_at", "verified_at", "review_at", "expires_at"}
)

KNOWLEDGE_SCHEMA = SKILL_SCHEMA + f"""
CREATE TABLE IF NOT EXISTS {KNOWLEDGE_LIFECYCLE_TABLE} (
    id TEXT PRIMARY KEY REFERENCES research_documents(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL, status TEXT NOT NULL, applicability TEXT NOT NULL,
    doc_updated_at REAL NOT NULL, verified_at REAL NOT NULL, review_at REAL NOT NULL, expires_at REAL NOT NULL
);
"""


def init_knowledge_schema(conn: sqlite3.Connection) -> None:
    """Create document lifecycle & installed skill tables without colliding with legacy `knowledge_documents`."""
    conn.executescript(KNOWLEDGE_SCHEMA)
    # If an earlier dev build stored lifecycle rows in a new-schema `knowledge_documents` table,
    # migrate them seamlessly; if `knowledge_documents` is the legacy v1.x table (site/title/current_version),
    # leave it untouched so legacy foreign keys remain intact.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_documents'").fetchone():
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(knowledge_documents)").fetchall()}
        if _LIFECYCLE_COLUMNS.issubset(cols):
            conn.execute(
                f"""INSERT OR IGNORE INTO {KNOWLEDGE_LIFECYCLE_TABLE}
                    (id, revision, status, applicability, doc_updated_at, verified_at, review_at, expires_at)
                    SELECT id, revision, status, applicability, doc_updated_at, verified_at, review_at, expires_at
                    FROM knowledge_documents
                    WHERE id IN (SELECT id FROM research_documents)"""
            )


_DOCS = f"""SELECT doc.id, doc.version, doc.updated_at, life.revision, life.status, life.applicability,
    life.doc_updated_at, life.verified_at, life.review_at, life.expires_at
    FROM research_documents doc LEFT JOIN {KNOWLEDGE_LIFECYCLE_TABLE} life ON doc.id=life.id"""


def _document(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    tracked = bool(data["revision"])
    stale = data.pop("doc_updated_at") != data["updated_at"]
    now = time.time()
    status = data["status"] or "draft"
    if status != "archived":
        if data["expires_at"] and data["expires_at"] <= now:
            status = "expired"
        elif status in {"verified", "pending"} and (stale or (data["review_at"] and data["review_at"] <= now)):
            status = "review_due"
    for key in ("revision", "verified_at", "review_at", "expires_at"):
        data[key] = data[key] or 0
    return {**data, "status": status, "tracked": tracked, "applicability": data["applicability"] or ""}


def document_usable(store: Any, doc_id: str) -> bool:
    """Unmanaged documents keep their original behavior until explicitly enrolled."""
    with store._lock, store._connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (KNOWLEDGE_LIFECYCLE_TABLE,),
        ).fetchone():
            return True
        row = conn.execute(_DOCS + " WHERE doc.id=?", (doc_id,)).fetchone()
    return bool(row and (not row["revision"] or _document(row)["status"] == "verified"))


def build_knowledge_router(ctx: AppContext) -> APIRouter:
    store = ctx.store

    def no_cache(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(prefix="/api/knowledge", dependencies=[Depends(no_cache)])

    @router.get("/documents")
    def documents():
        with store._lock, store._connect() as conn:
            items = [_document(row) for row in conn.execute(_DOCS)]
        return {"documents": items, "due_count": sum(item["status"] in {"review_due", "expired"} for item in items)}

    @router.put("/documents/{doc_id}")
    def save_lifecycle(doc_id: str, payload: Lifecycle):
        now = time.time()
        if payload.status == "verified" and any(stamp and stamp <= now for stamp in (payload.review_at, payload.expires_at)):
            raise HTTPException(422, "请设置未来的复核和过期日期。Choose future dates.")
        if payload.review_at and payload.expires_at and payload.review_at > payload.expires_at:
            raise HTTPException(422, "复核日不能晚于过期日。Review must precede expiry.")
        with store._lock, store._connect(immediate=True) as conn:
            row = conn.execute(_DOCS + " WHERE doc.id=?", (doc_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Document not found")
            current = _document(row)
            if any(current[key] != getattr(payload, key) for key in ("revision", "version", "updated_at")):
                raise HTTPException(409, "文档已更新，请刷新。Document changed; reload first.")
            conn.execute(f"""INSERT INTO {KNOWLEDGE_LIFECYCLE_TABLE} VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,status=excluded.status,
                applicability=excluded.applicability, doc_updated_at=excluded.doc_updated_at,
                verified_at=excluded.verified_at,review_at=excluded.review_at,expires_at=excluded.expires_at""",
                (doc_id, payload.revision + 1, payload.status, payload.applicability, payload.updated_at,
                 now if payload.status == "verified" else current["verified_at"], payload.review_at, payload.expires_at))
            store._insert_audit_in_conn(conn, "knowledge", "lifecycle", {"doc_id": doc_id, "status": payload.status})
            return _document(conn.execute(_DOCS + " WHERE doc.id=?", (doc_id,)).fetchone())

    router.include_router(skill_router(store))
    return router

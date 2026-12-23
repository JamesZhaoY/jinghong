"""Local, read-only comparisons for completed task turns. No external actions."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .executions import compare_executions
from .routes._ctx import AppContext
from .state_common import redact_secret_values


class Monitor(BaseModel):
    baseline_id: str = Field(default="", max_length=120)
    minutes: Literal[0, 15, 60, 360, 1440] = 0


def check_due(store: Any, *, now: float | None = None) -> int:
    stamp = time.time() if now is None else now
    with store._connect() as conn:
        jobs = conn.execute("""SELECT run_id, baseline_id, next_at, minutes FROM regression_monitors
            WHERE next_at <= ? ORDER BY next_at LIMIT 100""", (stamp,)).fetchall()
    for job in jobs:
        with store._connect() as conn:
            latest = conn.execute("""SELECT execution_id, status FROM task_executions
                WHERE run_id=? AND ended_at IS NOT NULL ORDER BY started_at DESC, rowid DESC LIMIT 1""",
                (job["run_id"],)).fetchone()
            baseline = conn.execute("SELECT baseline FROM task_executions WHERE execution_id=?", (job["baseline_id"],)).fetchone()
        state, issues = "waiting", []
        if not baseline or not baseline[0]:
            state = "unavailable"
        elif latest and latest[0] != job["baseline_id"]:
            try:
                comparison = compare_executions(store, latest[0], job["baseline_id"])
                issues = list(comparison["regressions"])
                if latest[1] != "completed":
                    issues.append("status")
                state = "changed" if issues else "stable"
                if not issues and (comparison["validation"] != "passed" or comparison["baseline_validation"] != "passed"):
                    state = "unverified"
            except KeyError:
                state = "unavailable"
        with store._connect() as conn:
            conn.execute("""UPDATE regression_monitors SET checked_at=?, next_at=?, state=?, issues=?, execution_id=?
                WHERE run_id=? AND baseline_id=? AND next_at=? AND minutes=?""",
                (stamp, stamp + job["minutes"] * 60, state, json.dumps(issues), latest[0] if latest else "",
                 job["run_id"], job["baseline_id"], job["next_at"], job["minutes"]))
    return len(jobs)


def build_regression_router(ctx: AppContext) -> APIRouter:
    router = APIRouter(prefix="/api")
    store = ctx.store
    with store._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS regression_monitors (
            run_id TEXT PRIMARY KEY REFERENCES agent_runs(id) ON DELETE CASCADE,
            baseline_id TEXT NOT NULL, minutes INTEGER NOT NULL, next_at REAL NOT NULL,
            checked_at REAL, state TEXT NOT NULL DEFAULT 'waiting', issues TEXT NOT NULL DEFAULT '[]',
            execution_id TEXT NOT NULL DEFAULT '')""")

    @router.get("/agent/runs/{run_id}/regression")
    def get_monitor(run_id: str) -> dict:
        with store._connect() as conn:
            row = conn.execute("SELECT * FROM regression_monitors WHERE run_id=?", (run_id,)).fetchone()
        return {**dict(row), "issues": json.loads(row["issues"])} if row else {"minutes": 0, "baseline_id": ""}

    @router.put("/agent/runs/{run_id}/regression")
    def set_monitor(run_id: str, settings: Monitor) -> dict:
        with store._lock, store._connect(immediate=True) as conn:
            if not settings.minutes:
                conn.execute("DELETE FROM regression_monitors WHERE run_id=?", (run_id,))
                return {"minutes": 0, "baseline_id": ""}
            if not conn.execute("SELECT 1 FROM agent_runs WHERE id=?", (run_id,)).fetchone():
                raise HTTPException(404, "任务不存在")
            if not conn.execute("SELECT 1 FROM task_executions WHERE execution_id=? AND baseline=1", (settings.baseline_id,)).fetchone():
                raise HTTPException(409, "请选择有效基线")
            conn.execute("INSERT OR REPLACE INTO regression_monitors(run_id,baseline_id,minutes,next_at) VALUES(?,?,?,0)",
                         (run_id, settings.baseline_id, settings.minutes))
        check_due(store)
        return get_monitor(run_id)

    @router.get("/control-center")
    async def control_center() -> dict:
        waiting = {run.run_id: ("authorization" if run.pending_reference else "human")
                   for run in ctx.orchestrator.active_runs.values() if run.status == "waiting_for_human" or run.pending_reference}
        def collect() -> dict:
            with store._connect() as conn:
                alerts = [dict(row) for row in conn.execute("""SELECT id,title,status,updated_at FROM agent_runs
                    WHERE is_archived=0 AND status IN ('error','validation_failed','waiting_for_human','running')
                    ORDER BY CASE status WHEN 'waiting_for_human' THEN 0 WHEN 'running' THEN 1 ELSE 2 END, updated_at DESC LIMIT 100""")]
                changed = [dict(row) for row in conn.execute("""SELECT r.id,r.title,m.state FROM regression_monitors m
                    JOIN agent_runs r ON r.id=m.run_id WHERE r.is_archived=0 AND m.state IN ('changed','unavailable','unverified')
                    ORDER BY checked_at DESC LIMIT 20""")]
                due_count = conn.execute("""SELECT count(*) FROM knowledge_document_lifecycle life
                    JOIN research_documents doc ON doc.id=life.id WHERE life.status!='archived' AND
                    ((life.expires_at>0 AND life.expires_at<=?) OR (life.status IN ('verified','pending') AND
                    (life.doc_updated_at!=doc.updated_at OR (life.review_at>0 AND life.review_at<=?))))""",
                    (time.time(), time.time())).fetchone()[0]
            for item in alerts:
                item["status"] = waiting.get(item["id"], item["status"])
            return redact_secret_values({"alerts": alerts, "changes": changed, "due_count": due_count},
                                        store.require_redaction_pairs(), apply_patterns=True)

        return await asyncio.to_thread(collect)

    return router

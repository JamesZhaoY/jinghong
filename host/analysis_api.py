from __future__ import annotations

import copy
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from .agent_orchestrator import AgentOrchestrator
from .state_db import redact_secret_values


class AnalysisMode(BaseModel):
    mode: Literal["auto", "index_first", "deep", "manual"]
    evidence_ids: list[str] = Field(default_factory=list, max_length=6)


class Compare(BaseModel):
    left_id: str
    right_id: str
    path: str = Field(default="", max_length=512)


class Retention(BaseModel):
    retained: bool


class DocumentLink(BaseModel):
    doc_id: str
    linked: bool


async def no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def analysis_router(engine: AgentOrchestrator) -> APIRouter:
    router = APIRouter(prefix="/api", dependencies=[Depends(no_cache)])
    store = engine.store
    center = engine.evidence_center
    base = "/agent/runs/{run_id}/evidence"

    def require_run(run_id: str) -> None:
        if run_id not in engine.active_runs and store.get_agent_run_meta(run_id) is None:
            raise HTTPException(404, "任务不存在")
        try:
            engine.evidence._run_dir(run_id)
        except ValueError:
            raise HTTPException(404, "证据目录不可用") from None

    def require_item(run_id: str, key: str) -> dict[str, Any]:
        try:
            item = center.get(run_id, key)
        except (ValueError, KeyError):
            item = None
        if not item or item.get("expired"):
            raise HTTPException(404, "证据不存在或已过期")
        return item

    def secrets(run_id: str) -> list[tuple[str, str]]:
        pairs = store.require_redaction_pairs()
        run = engine.active_runs.get(run_id)
        if run:
            pairs.extend(engine._collect_redaction_pairs(run, include_mail_otp=True))
        return pairs

    @router.get("/agent/runs/{run_id}/diagnostics")
    def diagnostics(run_id: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
        active = engine.active_runs.get(run_id)
        if active:
            status, events = active.status, list(active.events)
            persisted = None if active.persist_dirty or active.persist_inflight else active.last_persist_ok
        else:
            saved = store.get_agent_run(run_id, include_messages=False)
            if not saved:
                raise HTTPException(404, "任务不存在")
            status, events, persisted = saved["status"], saved["events"], True
        result = engine.diagnostics.list_traces(run_id, limit, offset)
        outcome = {"status": status, "persisted": persisted, "stop_code": "", "error_kind": ""}
        for event in reversed(events):
            if not isinstance(event, dict):
                continue
            kind = event.get("kind")
            if kind == "user_message":
                break
            if kind == "status_change" and not outcome["stop_code"]:
                outcome["stop_code"] = event.get("stop_code", "")
            if kind == "task_completion":
                outcome["validation"] = event.get("validation", "not_run")
            if kind == "error" and status == "error":
                outcome["error_kind"] = event.get("error_kind") or "unknown"
        if persisted is False:
            outcome["error_kind"] = "persist"
        elif status == "validation_failed":
            outcome["error_kind"] = "validation"
        elif status == "stopped":
            outcome["error_kind"] = outcome["stop_code"] or "stopped"
        perf_metrics = copy.deepcopy(active.perf_metrics) if (active and isinstance(getattr(active, "perf_metrics", None), dict)) else None
        return {**result, "outcome": outcome, **({"perf_metrics": perf_metrics} if perf_metrics is not None else {})}

    @router.get(base)
    def evidence_list(run_id: str, query: str = Query("", max_length=256), kind: str = Query("", max_length=64),
                      limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        require_run(run_id)
        mode, selected = store.get_run_analysis(run_id)
        selected = [key for key in selected if (item := center.get(run_id, key)) and not item.get("expired")]
        result = center.list(run_id, query=query, kind=kind, limit=limit, offset=offset)
        links = store.evidence_documents(run_id)
        items = [{**item, "documents": links.get(item["evidence_id"], [])} for item in result["items"]]
        memory = engine.evidence_memory.snapshot(run_id)
        return redact_secret_values({**result, "items": items, "mode": mode, "selected_ids": selected,
                                     "memory": memory}, secrets(run_id), apply_patterns=True)

    @router.put(base + "/mode")
    def set_mode(run_id: str, payload: AnalysisMode):
        require_run(run_id)
        selected = list(dict.fromkeys(payload.evidence_ids)) if payload.mode in ("manual", "deep") else []
        if payload.mode in ("manual", "deep") and not selected:
            raise HTTPException(422, "请至少选择一条证据")
        for key in selected:
            require_item(run_id, key)
        try:
            store.set_run_analysis(run_id, payload.mode, selected)
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        return {"mode": payload.mode, "selected_ids": selected}

    @router.post(base + "/compare")
    def compare(run_id: str, payload: Compare):
        require_run(run_id)
        if payload.left_id == payload.right_id:
            raise HTTPException(422, "请选择不同的证据")
        require_item(run_id, payload.left_id)
        require_item(run_id, payload.right_id)
        pairs = secrets(run_id)
        try:
            result = center.compare(run_id, payload.left_id, payload.right_id, path=payload.path, secret_pairs=pairs)
        except (KeyError, ValueError, FileNotFoundError):
            raise HTTPException(404, "证据或字段不存在") from None
        return redact_secret_values(result, pairs, apply_patterns=True)

    @router.get(base + "/{evidence_id}")
    def detail(run_id: str, evidence_id: str, path: str = Query("", max_length=512),
               offset: int = Query(0, ge=0), limit: int = Query(8000, ge=1, le=40000)):
        require_run(run_id)
        item = require_item(run_id, evidence_id)
        pairs = secrets(run_id)
        try:
            page = engine.evidence.read(run_id, evidence_id, path=path, offset=offset, limit=limit, secret_pairs=pairs)
        except (KeyError, ValueError, FileNotFoundError):
            raise HTTPException(404, "证据或字段不存在") from None
        documents = store.evidence_documents(run_id).get(evidence_id, [])
        return redact_secret_values({**page, "item": item, "documents": documents}, pairs, apply_patterns=True)

    @router.post(base + "/{evidence_id}/retain")
    def retention(run_id: str, evidence_id: str, payload: Retention):
        require_run(run_id)
        require_item(run_id, evidence_id)
        try:
            if payload.retained:
                center.retain(run_id, evidence_id, reason="operator")
            else:
                center.release(run_id, evidence_id)
        except (KeyError, ValueError, FileNotFoundError):
            raise HTTPException(404, "证据不存在或已过期") from None
        current = center.get(run_id, evidence_id) or {}
        return {"retained": bool(current.get("retained")), "expires_at": current.get("expires_at")}

    @router.post(base + "/{evidence_id}/documents")
    def link(run_id: str, evidence_id: str, payload: DocumentLink):
        require_run(run_id)
        require_item(run_id, evidence_id)
        try:
            store.link_document(payload.doc_id, run_id, evidence_id, payload.linked)
        except KeyError:
            raise HTTPException(404, "文档或任务不存在") from None
        return {"linked": payload.linked}

    @router.get("/documents/{doc_id}/evidence")
    def document_evidence(doc_id: str):
        doc = store.get_document(doc_id)
        if not doc:
            raise HTTPException(404, "文档不存在")
        items = []
        for ref in doc["evidence"]:
            run_id, key = store.document_reference(ref, doc["source_run_id"])
            if not run_id or not store.get_agent_run_meta(run_id):
                continue
            try:
                item = center.get(run_id, key)
            except (ValueError, FileNotFoundError):
                continue
            if item and not item.get("expired"):
                items.append({"run_id": run_id, "evidence_id": key, "tool": item.get("tool"),
                              "created_at": item.get("created_at")})
        return {"items": items}

    return router

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState
from host.app import create_workbench_app
from host.context_compactor import build_summarizer_transcript, generate_compaction_summary, valid_summary


async def test_fallback_keeps_required_ids_or_declines_compaction():
    previous = "前序" * 1500 + " ev_99999999"
    messages = [{"role": "tool", "name": "read", "content": f"ev_{idx:08d}"} for idx in range(25)]
    kwargs = dict(llm_gw=None, provider=None, messages_slice=messages, previous_summary=previous)
    summary, used, _ = await generate_compaction_summary(**kwargs)
    transcript = build_summarizer_transcript(messages, previous_summary=previous)
    assert not used and valid_summary(summary, transcript, previous)
    assert "ev_99999999" in summary and all(msg["content"] in summary for msg in messages[-12:])
    summary, _, _ = await generate_compaction_summary(**kwargs, sanitizer=lambda text: text.replace("ev_99999999", ""))
    assert not summary


async def test_analysis_config_failure_denies_stale_selection(tmp_path, monkeypatch):
    engine = create_workbench_app(tmp_path).state.orchestrator
    run = ActiveRunState("run_config01", "Test", "p1")
    key = engine.evidence.put(run.run_id, {"data": "test"}, tool="read")["evidence_id"]
    run.selected_evidence = [key]

    def unavailable(run_id):
        raise sqlite3.OperationalError("busy")

    monkeypatch.setattr(engine.store, "get_run_analysis", unavailable)
    engine._prepare_analysis(run)
    assert run.analysis_mode == "manual" and run.selected_evidence == []
    assert "error" in await engine._execute_tool(run, "result_read", {"evidence_id": key})
    monkeypatch.setattr(engine.store, "get_run_analysis", lambda _: ("manual", [key]))
    engine._prepare_analysis(run)
    assert "content" in await engine._execute_tool(run, "result_read", {"evidence_id": key})


def test_index_first_limits_nested_result_without_losing_payload(tmp_path):
    engine = create_workbench_app(tmp_path).state.orchestrator
    run = ActiveRunState("run_budget01", "Test", "p1", analysis_mode="index_first")
    data = {f"group{group}": {f"sub{sub}": {f"field{field}": 1 for field in range(10)}
                             for sub in range(10)} for group in range(10)}
    reply = engine._shape_tool_result(run, "read", data)
    assert len(reply) <= 1200 < len(json.dumps(data))
    key = json.loads(reply)["evidence_id"]
    assert engine.evidence.read(run.run_id, key, path="group9.sub9.field9")["content"] == "1"
    run.deleted = True
    engine.evidence_center.purge_run(run.run_id)
    with pytest.raises(KeyError):
        engine._retain_result(run, "read", data, "late")
    assert not (engine.evidence.root / run.run_id).exists()


@pytest.mark.parametrize("bad", ["OK", "HTTP 503 Service Unavailable", '{"error":"invalid request"}',
                                 "API error: quota exceeded", "一份完全丢失前序证据编号的摘要"])
def test_bad_compaction_retains_context(bad):
    gateway = AsyncMock()
    gateway.complete.return_value = SimpleNamespace(content=bad, usage={"prompt_tokens": 500})
    summary, used, usage = asyncio.run(generate_compaction_summary(
        llm_gw=gateway, provider={"id": "provider"}, previous_summary="已核对 ev_12345678",
        messages_slice=[{"role": "user", "content": "继续检查文档"}],
    ))
    assert not used and bad not in summary and usage == {"prompt_tokens": 500}
    assert "ev_12345678" in summary and "继续检查文档" in summary


def test_analysis_isolation_and_roundtrip(tmp_path):
    app = create_workbench_app(tmp_path)
    app.state.auth.set_account("admin", "LocalTestOnly!5678")
    engine = app.state.orchestrator
    store = app.state.store
    run_id = "run_analysis01"
    other = "run_analysis02"
    for key in (run_id, other):
        store.save_agent_run(key, title="Review", provider_id="p1", status="completed", messages=[], events=[])
    base = f"/api/agent/runs/{run_id}"
    url = base + "/evidence"
    run = ActiveRunState(run_id, "Review", "p1", analysis_mode="index_first")
    payload = {"data": "a" * 2000, "password": "never-export-this"}
    first = json.loads(engine._shape_tool_result(run, "sandbox_fs", payload, "call_a"))["evidence_id"]
    second = engine.evidence.put(run_id, {"data": "second"}, tool="task_checkpoint")["evidence_id"]
    foreign = engine.evidence.put(other, {"data": "other"}, tool="task_checkpoint")["evidence_id"]
    doc = store.create_document(site="example.org", title="Findings", body_md="Verified")
    backlink = f"/api/documents/{doc['id']}/evidence"
    with TestClient(app) as client:
        assert client.get(url).status_code == 401
        assert client.post("/api/auth/login", json={"username": "admin", "password": "LocalTestOnly!5678"}).is_success
        result = client.get(url, params={"query": "sandbox_fs", "kind": "workspace"}).json()
        assert result["total"] == 1 and result["items"][0]["source_call_id"] == "call_a"
        assert "never-export-this" not in client.get(f"{url}/{first}").text
        assert client.get(f"{url}/{foreign}").status_code == 404
        diagnostics = client.get(base + "/diagnostics")
        assert diagnostics.json()["total"] == 0 and "no-store" in diagnostics.headers["cache-control"]
        with engine.diagnostics.scope(run_id, "model", 2):
            trace = engine.diagnostics.mark_started(provider={"id": "p1", "model": "example"})
            trace.finish("error", error_kind="network")
        assert client.get(base + "/diagnostics").json()["items"][0]["error_kind"] == "network"
        assert client.post(url + "/compare", json={"left_id": first, "right_id": foreign}).status_code == 404
        diff = client.post(url + "/compare", json={"left_id": first, "right_id": second, "path": "data"}).json()
        assert diff["left"] == payload["data"] and diff["right"] == "second"
        assert client.post(f"{url}/{first}/retain", json={"retained": True}).json()["retained"]
        assert not client.post(f"{url}/{first}/retain", json={"retained": False}).json()["retained"]
        assert client.put(url + "/mode", json={"mode": "manual"}).status_code == 422
        assert client.put(url + "/mode", json={"mode": "deep", "evidence_ids": [foreign]}).status_code == 404
        assert client.put(url + "/mode", json={"mode": "manual", "evidence_ids": [first]}).is_success
        engine._prepare_analysis(run)
        assert first in run.evidence_context and second not in run.evidence_context
        assert "error" in asyncio.run(engine._execute_tool(run, "result_read", {"evidence_id": second}))
        assert asyncio.run(engine._execute_tool(run, "result_read", {"evidence_id": first, "path": "data"}))["content"] == payload["data"]
        assert client.get(url).json()["memory"]["read_ids"] == [first]
        resumed = ActiveRunState(run_id, "Review", "p1")
        engine._prepare_analysis(resumed)
        assert "已读" in resumed.evidence_context and resumed.analysis_mode == "manual"
        for linked in (True, False, True):
            link = client.post(f"{url}/{first}/documents", json={"doc_id": doc["id"], "linked": linked})
            assert link.json()["linked"] is linked
            assert bool(client.get(backlink).json()["items"]) is linked
            assert bool(client.get(f"{url}/{first}").json()["documents"]) is linked
        engine.active_runs[run_id] = run
        run.status = "validation_failed"
        assert client.get(base + "/diagnostics").json()["outcome"]["error_kind"] == "validation"
        run.last_persist_ok = False
        assert client.get(base + "/diagnostics").json()["outcome"]["error_kind"] == "persist"
        engine.docker_mgr = AsyncMock()
        assert client.delete(base).is_success
        assert client.get(url).status_code == 404 and not client.get(backlink).json()["items"]
        assert not store.get_document(doc["id"])["evidence"]
        assert not engine.evidence_memory.snapshot(run_id)["read_ids"]
        assert engine.diagnostics.list_traces(run_id)["total"] == 0
        assert engine.evidence_center.get(other, foreign)
        assert store.get_run_analysis(run_id) == ("auto", [])


@pytest.mark.asyncio
async def test_document_evidence_approval_and_context(tmp_path):
    engine = create_workbench_app(tmp_path).state.orchestrator
    store = engine.store
    run = ActiveRunState("run_review01", "Report", "p1")
    run.messages = [{"role": "user", "content": "请把研究结果归档到文档管理"}]
    store.save_agent_run(run.run_id, title=run.title, provider_id="p1", status="completed", messages=run.messages, events=[])
    result = {"report": "b" * 5000}
    assert json.loads(engine._shape_tool_result(run, "sandbox_fs", result)) == result
    run.usage_totals.update(context_window=32000, last_turn_prompt_tokens=25000)
    ref = json.loads(engine._shape_tool_result(run, "sandbox_fs", result, "call_b"))
    key = ref["evidence_id"]
    store.set_run_analysis(run.run_id, "deep", [key])
    engine._prepare_analysis(run)
    wire = engine._inject_site_memory_wire(run, run.messages)
    assert key in wire[0]["content"] and "fields=report" in wire[0]["content"]
    assert key not in run.messages[0]["content"] and result["report"] not in str(wire)
    args = {"site": "example.org", "title": "Report", "body_md": "Reviewed", "evidence_ids": [key]}
    response = await engine._execute_tool(run, "document_propose_archive", args)
    proposal = store.get_proposal(response["proposal_id"])
    assert not store.evidence_documents(run.run_id)
    approved = store.approve_proposal(proposal["id"], expected_hash=proposal["content_hash"])
    assert store.evidence_documents(run.run_id)[key][0]["id"] == approved["target_id"]
    store.delete_document(approved["target_id"])
    assert not store.evidence_documents(run.run_id)
    await engine._flush_persist(run)

"""Exercise the task settings, orchestrator, persistence and review APIs together."""

import asyncio
import io
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import AsyncMock

import httpx
import pytest

from host.app import create_workbench_app
from host.agent_orchestrator import ActiveRunState
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.regression import check_due


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    store.upsert_provider(name="Mock", model="offline", base_url="https://unit.invalid/v1", protocol="openai_chat")
    engine = app.state.orchestrator
    monkeypatch.setattr(engine, "_auto_title_new_run", AsyncMock())
    monkeypatch.setattr(engine, "_cleanup_intermediate_files", AsyncMock())
    monkeypatch.setattr(engine.llm_gw, "stream_complete", AsyncMock())
    yield app, engine, store
    store.reset_connections()


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/",
                            headers={"X-Requested-With": "jinghong"})


async def _turn(client, engine, payload):
    response = await client.post("agent/start", json=payload)
    assert response.status_code == 200, response.text
    run = engine.active_runs[response.json()["run_id"]]
    await run.task
    assert (await engine._flush_persist(run))[0]
    return run


@pytest.mark.asyncio
async def test_template_to_execution_and_offline_comparison(workbench):
    app, engine, store = workbench
    engine.llm_gw.stream_complete.side_effect = [
        NormalizedLLMResponse(content="Verified example", tool_calls=[]),
        NormalizedLLMResponse(content="Unexpected result", tool_calls=[]),
    ]
    async with _client(app) as client:
        project = (await client.post("projects", json={"name": "QA"})).json()["id"]
        template = (await client.post("task-templates", json={
            "name": "Check", "prompt": "Review {{item}}", "project_id": project,
            "parameters": [{"name": "item"}], "max_steps": 4,
            "rules": [{"kind": "contains", "name": "Answer", "expected": "Verified"}],
        })).json()
        draft = (await client.post(f"task-templates/{template['id']}/preview", json={
            "version": 1, "values": {"item": "example"},
        })).json()
        assert not engine.active_runs
        payload = {key: draft.pop(key) for key in ("prompt", "max_steps", "max_tokens", "max_cost_usd")}
        run = await _turn(client, engine, {**payload, "task_options": draft})
        assert run.status == "completed" and run.validation_passed and run.policy == "readonly"
        assert not run.execution_events
        assert (await client.get(f"projects/{project}/resources/runs")).json()["items"][0]["id"] == run.run_id
        base = run.execution_id
        assert (await client.put(f"executions/{base}/baseline", json={"enabled": True})).status_code == 200
        path = f"agent/runs/{run.run_id}"
        monitor = await client.put(path + "/regression", json={"minutes": 15, "baseline_id": base})
        assert monitor.json()["state"] == "waiting"
        del engine.active_runs[run.run_id]
        second = await _turn(client, engine, {"prompt": "Another example", "run_id": run.run_id,
                                              "task_options": {"rules": draft["rules"]}})
        assert second.policy == "readonly" and second.status == "validation_failed"
        assert second.execution_id != base
        assert check_due(store, now=time.time() + 1000) == 1
        assert "validation" in (await client.get(path + "/regression")).json()["issues"]
        center = (await client.get("control-center")).json()
        assert center["alerts"][0]["status"] == "validation_failed"
        assert center["changes"][0]["state"] == "changed"
        assert len((await client.get(path + "/executions")).json()["items"]) == 2
        with zipfile.ZipFile(io.BytesIO((await client.get(path + "/bundle")).content)) as archive:
            assert len(json.loads(archive.read("manifest.json"))["turns"]) == 2
            assert b"Unexpected result" not in archive.read("report.md")
            assert b"validation_failed" in archive.read("report.md")
        assert (await client.put(path + "/regression", json={"minutes": 0})).json()["minutes"] == 0
        assert check_due(store, now=time.time() + 2000) == 0
        assert engine.llm_gw.stream_complete.await_count == 2


@pytest.mark.asyncio
async def test_restricted_tools_and_reviewed_skill(workbench, monkeypatch):
    app, engine, store = workbench
    engine.llm_gw.stream_complete.side_effect = [
        NormalizedLLMResponse(content="", tool_calls=[NormalizedToolCall(id="trial", name="sandbox_run_python", arguments={})]),
        NormalizedLLMResponse(content="OK", tool_calls=[]),
    ]
    async with _client(app) as client:
        skill = (await client.post("knowledge/skills/import", json={
            "source": "zip", "confirmed": True,
            "skills": [{"name": "review", "description": "Read", "body": "Compare totals"}],
        })).json()["imported"][0]
        options = {"policy": "custom", "permissions": [], "skill_id": skill["id"], "skill_version": 1}
        payload = {"prompt": "Check", "task_options": options, "max_steps": 3}
        response = await client.post("agent/start", json={**payload, "reference_targets": [{"kind": "vault", "id": "fake"}]})
        assert response.status_code == 400 and not engine.active_runs
        monkeypatch.setattr(engine.watchdog, "evaluate_gate", lambda *args, **kwargs: pytest.fail("policy must block first"))
        run = await _turn(client, engine, payload)
        assert run.status == "completed"
        wire = engine.llm_gw.stream_complete.await_args_list[0].kwargs
        assert "Compare totals" in wire["messages"][-1]["content"]
        assert {tool["name"] for tool in wire["tools"]} == {"task_validate", "task_checkpoint", "task_plan"}
        assert any(event.get("error_kind") == "policy_denied" for event in run.events)
        assert (await engine._execute_tool(run, "vault_reference", {}))["error_kind"] == "policy_denied"
        assert not run.skill_context
        saved_run = store.get_agent_run(run.run_id)
        assert "Compare totals" not in json.dumps(saved_run)
        user_ev = next(ev for ev in run.events if ev.get("kind") == "user_message")
        assert user_ev.get("skill_name") == "review"
        assert {"id": skill["id"], "kind": "skill", "label": "review", "site": "v1"} in (user_ev.get("references") or [])
        saved_user_msg = next(m for m in saved_run["messages"] if m.get("role") == "user")
        assert {"id": skill["id"], "kind": "skill", "label": "review", "site": "v1"} in (saved_user_msg.get("references") or [])


@pytest.mark.asyncio
async def test_final_state_not_lost_before_worker_starts(workbench, monkeypatch):
    _, engine, store = workbench
    run = ActiveRunState(run_id="run_short", title="Short", provider_id="mock", status="running")
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    unblock = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(unblock.wait, 5)
        monkeypatch.setattr(loop, "run_in_executor", lambda executor, fn, *args: submit(pool, fn, *args))
        try:
            engine._record_event(run, "user_message", {"content": "Test"})
            run.status = "completed"
            engine._record_event(run, "status_change", {"status": run.status})
        finally:
            unblock.set()
        assert (await engine._flush_persist(run))[0]
        assert store.get_agent_run(run.run_id)["status"] == "completed"

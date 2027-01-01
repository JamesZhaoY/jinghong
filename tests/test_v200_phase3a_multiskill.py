"""Phase 3A (B1) regression tests for multi-skill composition & Codex contract rules."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from host.app import create_workbench_app
from host.llm_gateway import NormalizedLLMResponse
from host.skill_library import (
    MAX_MULTI_SKILL_BODY_CHARS,
    MAX_SINGLE_SKILL_BODY_CHARS,
    SkillValidationError,
    resolve_skills_bundle,
)


@pytest.fixture
def multiskill_workbench(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBENCH_ENV", "development")
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    store = app.state.store
    store.upsert_provider(
        name="Mock",
        model="offline",
        base_url="https://unit.invalid/v1",
        protocol="openai_chat",
    )
    engine = app.state.orchestrator
    monkeypatch.setattr(engine, "_auto_title_new_run", AsyncMock())
    monkeypatch.setattr(engine, "_cleanup_intermediate_files", AsyncMock())
    monkeypatch.setattr(
        engine.llm_gw,
        "stream_complete",
        AsyncMock(return_value=NormalizedLLMResponse(content="Done.", tool_calls=[])),
    )
    yield app, engine, store
    store.reset_connections()


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/",
        headers={"X-Requested-With": "jinghong"},
    )


async def _import_skill(client: httpx.AsyncClient, name: str, body: str) -> dict:
    resp = await client.post(
        "knowledge/skills/import",
        json={
            "source": "zip",
            "confirmed": True,
            "skills": [{"name": name, "description": f"desc-{name}", "body": body}],
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["imported"][0]


async def _start_and_wait(client: httpx.AsyncClient, engine, payload: dict):
    resp = await client.post("agent/start", json=payload)
    assert resp.status_code == 200, resp.text
    run_id = resp.json()["run_id"]
    run = engine.active_runs[run_id]
    if run.task:
        await run.task
    assert (await engine._flush_persist(run))[0]
    return run, resp.json()


@pytest.mark.asyncio
async def test_multiskill_composition_and_event_refs(multiskill_workbench):
    app, engine, store = multiskill_workbench
    async with _client(app) as client:
        s1 = await _import_skill(client, "alpha-skill", "Alpha instructions body")
        s2 = await _import_skill(client, "beta-skill", "Beta instructions body")
        s3 = await _import_skill(client, "gamma-skill", "Gamma instructions body")

        # Duplicate same (id, version) must dedupe while preserving order.
        payload = {
            "prompt": "Run multi skill",
            "task_options": {
                "skills": [
                    {"id": s2["id"], "version": 1},
                    {"id": s1["id"], "version": 1},
                    {"id": s2["id"], "version": 1},
                    {"id": s3["id"], "version": 1},
                ],
                "skill_id": s2["id"],
                "skill_version": 1,
            },
            "max_steps": 2,
        }
        run, _ = await _start_and_wait(client, engine, payload)
        assert run.status == "completed"

        # LLM prompt received all 3 skill bodies in order
        wire_msg = engine.llm_gw.stream_complete.await_args_list[0].kwargs["messages"][-1]["content"]
        pos_b = wire_msg.find("Beta instructions body")
        pos_a = wire_msg.find("Alpha instructions body")
        pos_g = wire_msg.find("Gamma instructions body")
        assert 0 <= pos_b < pos_a < pos_g

        # Persisted run must NEVER store raw skill body text
        saved = store.get_agent_run(run.run_id)
        dumped = json.dumps(saved, ensure_ascii=False)
        assert "Alpha instructions body" not in dumped
        assert "Beta instructions body" not in dumped

        # User event and persisted user message carry all 3 skill references + legacy backfill
        user_ev = next(ev for ev in run.events if ev.get("kind") == "user_message")
        assert user_ev["skill_id"] == s2["id"]
        assert user_ev["skill_name"] == "beta-skill"
        assert user_ev["skill_version"] == 1
        assert [s["id"] for s in user_ev["skills"]] == [s2["id"], s1["id"], s3["id"]]
        ref_ids = [(r["id"], r["label"], r.get("site")) for r in user_ev["references"] if r["kind"] == "skill"]
        assert ref_ids == [
            (s2["id"], "beta-skill", "v1"),
            (s1["id"], "alpha-skill", "v1"),
            (s3["id"], "gamma-skill", "v1"),
        ]
        saved_user_msg = next(m for m in saved["messages"] if m.get("role") == "user")
        saved_ref_ids = [
            (r["id"], r["label"], r.get("site"))
            for r in (saved_user_msg.get("references") or [])
            if r["kind"] == "skill"
        ]
        assert saved_ref_ids == ref_ids


@pytest.mark.asyncio
async def test_multiskill_validation_422_rules(multiskill_workbench):
    app, engine, _ = multiskill_workbench
    async with _client(app) as client:
        skills = [await _import_skill(client, f"sk-{i}", f"body-{i}") for i in range(7)]

        # 1) >6 skills in `skills` -> Pydantic 422
        r_over = await client.post(
            "agent/start",
            json={
                "prompt": "too many",
                "task_options": {"skills": [{"id": s["id"], "version": 1} for s in skills]},
            },
        )
        assert r_over.status_code == 422

        # 2) 6 in `skills` + 7th distinct in legacy `skill_id` -> SkillValidationError 422
        r_over_merged = await client.post(
            "agent/start",
            json={
                "prompt": "too many merged",
                "task_options": {
                    "skills": [{"id": s["id"], "version": 1} for s in skills[:6]],
                    "skill_id": skills[6]["id"],
                    "skill_version": 1,
                },
            },
        )
        assert r_over_merged.status_code == 422

        # 3) Same id with conflicting versions -> 422
        r_conflict = await client.post(
            "agent/start",
            json={
                "prompt": "version conflict",
                "task_options": {
                    "skills": [
                        {"id": skills[0]["id"], "version": 1},
                        {"id": skills[0]["id"], "version": 2},
                    ]
                },
            },
        )
        assert r_conflict.status_code == 422

        # 4) Extra field `name` inside `skills[]` -> Pydantic extra="forbid" 422
        r_extra = await client.post(
            "agent/start",
            json={
                "prompt": "extra name",
                "task_options": {
                    "skills": [{"id": skills[0]["id"], "version": 1, "name": "sk-0"}]
                },
            },
        )
        assert r_extra.status_code == 422

        # 5) Missing/disabled skill -> 422
        r_missing = await client.post(
            "agent/start",
            json={
                "prompt": "missing",
                "task_options": {"skills": [{"id": "nonexistent", "version": 1}]},
            },
        )
        assert r_missing.status_code == 422
        assert not engine.active_runs


@pytest.mark.asyncio
async def test_single_skill_32k_compat_and_multi_skill_24k_budget(multiskill_workbench):
    app, engine, store = multiskill_workbench
    async with _client(app) as client:
        # Single skill with full 32,000 raw body chars remains supported (Codex decision #1).
        big_single = await _import_skill(client, "big-single", "a" * MAX_SINGLE_SKILL_BODY_CHARS)
        run, _ = await _start_and_wait(
            client,
            engine,
            {
                "prompt": "single 32k",
                "task_options": {"skills": [{"id": big_single["id"], "version": 1}]},
                "max_steps": 2,
            },
        )
        assert run.status == "completed"

        # Two skills totaling exactly 24,000 raw body chars succeed (wrapper JSON is NOT counted against body budget).
        s_half_a = await _import_skill(client, "half-a", "x" * 12000)
        s_half_b = await _import_skill(client, "half-b", "y" * 12000)
        prompt_text, metas = resolve_skills_bundle(store, [(s_half_a["id"], 1), (s_half_b["id"], 1)])
        assert len(metas) == 2
        assert len(prompt_text) > MAX_MULTI_SKILL_BODY_CHARS  # wrapper + JSON exceeds 24k, raw body == 24k

        # Two skills totaling 24,001 raw body chars -> 422
        s_plus_one = await _import_skill(client, "plus-one", "z" * 12001)
        r_over_budget = await client.post(
            "agent/start",
            json={
                "prompt": "over 24k",
                "task_options": {
                    "skills": [
                        {"id": s_half_a["id"], "version": 1},
                        {"id": s_plus_one["id"], "version": 1},
                    ]
                },
            },
        )
        assert r_over_budget.status_code == 422
        with pytest.raises(SkillValidationError):
            resolve_skills_bundle(store, [(s_half_a["id"], 1), (s_plus_one["id"], 1)])

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from host.agent_orchestrator import AgentOrchestrator
from host.llm_gateway import NormalizedLLMResponse
from host.notifications import NotificationDispatcher
from host.state_db import HostStateStore


def _make_store_and_provider(tmp_path: Path) -> tuple[HostStateStore, dict[str, Any]]:
    store = HostStateStore(tmp_path)
    prov = store.upsert_provider(
        name="SteerCancelModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="test-model",
        api_key="sk-test",
    )
    return store, prov


class _NullNotifier(NotificationDispatcher):
    def __init__(self) -> None:
        super().__init__(config_loader=lambda: {"enabled": False})

    def emit(self, event: str, **kwargs: Any) -> None:  # type: ignore[override]
        return None


def test_cancel_sole_pending_steer_prevents_extra_step(tmp_path: Path) -> None:
    store, prov = _make_store_and_provider(tmp_path)
    step1_started = asyncio.Event()
    allow_step1_finish = asyncio.Event()
    calls = 0

    class _LLM:
        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            nonlocal calls
            calls += 1
            step1_started.set()
            await allow_step1_finish.wait()
            return NormalizedLLMResponse(content="第一阶段直接结束。", tool_calls=[])

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(content="插话撤回测试", tool_calls=[])

    events: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_LLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, data: events.append(data),
        notifier=_NullNotifier(),
    )

    async def scenario() -> None:
        started = await orch.start_or_continue_run(prompt="测试任务", provider_id=prov["id"])
        run_id = started["run_id"]
        await asyncio.wait_for(step1_started.wait(), timeout=3.0)

        steer = orch.steer_run(run_id, content="这条插话我反悔了")
        sid = steer["steer_id"]
        assert steer["queued"] == 1

        cancelled = orch.cancel_steer(run_id, sid)
        assert cancelled == {
            "ok": True,
            "run_id": run_id,
            "steer_id": sid,
            "content": "这条插话我反悔了",
            "references": [],
            "attachments": [],
            "remaining": 0,
        }

        # Double-cancelling must raise ValueError (mapped to HTTP 409)
        with pytest.raises(ValueError, match="无法撤回"):
            orch.cancel_steer(run_id, sid)

        allow_step1_finish.set()
        run = orch.active_runs[run_id]
        assert run.task is not None
        await run.task

        # Because the only steer was cancelled, step 2 never ran!
        assert calls == 1
        dropped = [e for e in run.events if e.get("kind") == "steer_dropped"]
        assert len(dropped) == 1
        assert dropped[0]["steer_ids"] == [sid]
        assert dropped[0]["reason"] == "user_cancelled"
        assert not any(e.get("kind") == "steer_applied" for e in run.events)

    asyncio.run(scenario())


def test_cancel_one_of_two_steers_preserves_remaining_steer(tmp_path: Path) -> None:
    store, prov = _make_store_and_provider(tmp_path)
    step1_started = asyncio.Event()
    allow_step1_finish = asyncio.Event()
    seen_messages: list[list[dict[str, Any]]] = []

    class _LLM:
        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            seen_messages.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            if len(seen_messages) == 1:
                step1_started.set()
                await allow_step1_finish.wait()
                return NormalizedLLMResponse(content="阶段一完成。", tool_calls=[])
            return NormalizedLLMResponse(content="已按剩余插话完成。", tool_calls=[])

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(content="部分撤回测试", tool_calls=[])

    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_LLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, _data: None,
        notifier=_NullNotifier(),
    )

    async def scenario() -> None:
        started = await orch.start_or_continue_run(prompt="测试双插话", provider_id=prov["id"])
        run_id = started["run_id"]
        await asyncio.wait_for(step1_started.wait(), timeout=3.0)

        s1 = orch.steer_run(run_id, content="不要执行这条")
        s2 = orch.steer_run(run_id, content="只执行这条纠偏")
        res = orch.cancel_steer(run_id, s1["steer_id"])
        assert res["remaining"] == 1

        allow_step1_finish.set()
        run = orch.active_runs[run_id]
        assert run.task is not None
        await run.task

        assert len(seen_messages) == 2
        step2_user_texts = [str(m.get("content", "")) for m in seen_messages[1] if m.get("role") == "user"]
        assert any("只执行这条纠偏" in t for t in step2_user_texts)
        assert not any("不要执行这条" in t for t in step2_user_texts)

        # Already-applied steer cannot be cancelled afterwards
        with pytest.raises(ValueError, match="无法撤回"):
            orch.cancel_steer(run_id, s2["steer_id"])

        # Unknown run raises KeyError (mapped to HTTP 404)
        with pytest.raises(KeyError):
            orch.cancel_steer("run_missing", s2["steer_id"])

    asyncio.run(scenario())


def test_cancel_steer_does_not_leak_reference_grants(tmp_path: Path) -> None:
    store, prov = _make_store_and_provider(tmp_path)
    vault_entry = store.create_vault_entry(
        site="secret.example.com",
        label="Prod Secret",
        account="alice",
        secret="s3cr3t-pass",
        kind="account",
    )
    doc = store.create_document(
        title="Allowed Doc",
        site="docs.example.com",
        body_md="allowed content",
        summary="summary",
    )
    step1_started = asyncio.Event()
    allow_step1_finish = asyncio.Event()
    grants_seen_at_step2: dict[str, str] = {}

    class _LLM:
        def __init__(self) -> None:
            self.calls = 0

        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            self.calls += 1
            if self.calls == 1:
                step1_started.set()
                await allow_step1_finish.wait()
                return NormalizedLLMResponse(content="阶段一完成。", tool_calls=[])
            grants_seen_at_step2.update(orch.active_runs[run_id_box[0]].reference_picks)
            return NormalizedLLMResponse(content="阶段二完成。", tool_calls=[])

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(content="引用权限测试", tool_calls=[])

    run_id_box: list[str] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_LLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, _data: None,
        notifier=_NullNotifier(),
    )

    async def scenario() -> None:
        started = await orch.start_or_continue_run(prompt="测试引用权限隔离", provider_id=prov["id"])
        run_id = started["run_id"]
        run_id_box.append(run_id)
        await asyncio.wait_for(step1_started.wait(), timeout=3.0)
        run = orch.active_runs[run_id]

        s_vault = orch.steer_run(
            run_id,
            content="用这个密钥",
            reference_targets=[{"id": vault_entry["id"], "kind": "vault"}],
        )
        # Before drain, reference_picks must NOT yet contain the vault grant!
        assert vault_entry["id"] not in run.reference_picks

        s_doc = orch.steer_run(
            run_id,
            content="只看这个文档",
            reference_targets=[{"id": doc["id"], "kind": "document"}],
        )
        assert s_doc["queued"] == 2
        assert doc["id"] not in run.reference_picks

        cancelled = orch.cancel_steer(run_id, s_vault["steer_id"])
        assert cancelled["references"]
        assert cancelled["references"][0]["id"] == vault_entry["id"]
        assert vault_entry["id"] not in run.reference_picks

        allow_step1_finish.set()
        assert run.task is not None
        await run.task

        # Drained steer authorized ONLY the doc; cancelled steer's vault entry never leaked!
        assert grants_seen_at_step2.get(doc["id"]) == "document"
        assert vault_entry["id"] not in grants_seen_at_step2
        assert vault_entry["id"] not in run.reference_picks

    asyncio.run(scenario())


def test_cancel_steer_http_endpoint_auth_and_status_codes(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from host.app import create_workbench_app

    app = create_workbench_app(tmp_path)
    app.state.auth.set_account("admin", "AdminPass123!")

    with TestClient(app) as client:
        # Unauthenticated -> 401
        r_unauth = client.delete("/api/agent/runs/run_missing/steer/steer_1")
        assert r_unauth.status_code == 401

        login = client.post("/api/auth/login", json={"username": "admin", "password": "AdminPass123!"})
        assert login.status_code == 200

        # Unknown run -> 404
        r_missing = client.delete("/api/agent/runs/run_missing/steer/steer_1")
        assert r_missing.status_code == 404

        # Finishing run -> 409; active queued steer -> 200 then 409 on replay
        orch = app.state.orchestrator
        from host.agent_orchestrator import ActiveRunState

        fake_run = ActiveRunState(
            run_id="run_fake_http",
            title="HTTP Test",
            provider_id="prov_x",
            status="running",
            steer_queue=[{"id": "steer_abc", "content": "撤回我", "references": [], "attachments": []}],
        )
        orch.active_runs[fake_run.run_id] = fake_run

        r_ok = client.delete("/api/agent/runs/run_fake_http/steer/steer_abc")
        assert r_ok.status_code == 200
        assert r_ok.json()["content"] == "撤回我"

        r_dup = client.delete("/api/agent/runs/run_fake_http/steer/steer_abc")
        assert r_dup.status_code == 409

        fake_run.steer_queue.append({"id": "steer_fin", "content": "x"})
        fake_run.finishing = True
        r_fin = client.delete("/api/agent/runs/run_fake_http/steer/steer_fin")
        assert r_fin.status_code == 409

        fake_run.deleted = True
        r_del = client.delete("/api/agent/runs/run_fake_http/steer/steer_fin")
        assert r_del.status_code == 404


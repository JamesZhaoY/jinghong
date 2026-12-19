from __future__ import annotations

import asyncio
import json
import secrets
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.feishu_app import build_notification_card
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall, UnifiedLLMGateway
from host.notifications import NotificationDispatcher
from host.remote_approval import RemoteApprovalManager, render_mobile_approval_html
from host.state_db import HostStateStore


@pytest.fixture
def orchestrator(tmp_path: Path) -> AgentOrchestrator:
    store = HostStateStore(data_dir=tmp_path)
    instance = AgentOrchestrator(
        store=store, docker_mgr=AsyncMock(), mail_gw=AsyncMock(),
        llm_gw=UnifiedLLMGateway(), event_broadcaster=lambda *_: None,
    )
    instance._cleanup_intermediate_files = AsyncMock()
    return instance


@pytest.mark.parametrize("action", ["submit", "cancel"])
async def test_sensitive_reply_never_reaches_model_or_transcript(
    orchestrator: AgentOrchestrator, action: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = orchestrator.store
    provider = store.upsert_provider(
        name="test", protocol="anthropic_messages", base_url="https://example.test", model="test", api_key=secrets.token_hex(16),
    )
    run = ActiveRunState("private_test", "review", provider["id"], messages=[{"role": "user", "content": "review"}])
    orchestrator.active_runs[run.run_id] = run
    remote = RemoteApprovalManager(orchestrator=orchestrator)
    marker = "synthetic-private-input-42"
    requests: list[str] = []
    handles: list[str] = []

    async def stream(_client: Any, _provider: Any, _system: str, messages: list, *_args: Any, **_kwargs: Any) -> NormalizedLLMResponse:
        requests.append(json.dumps(messages))
        if len(requests) == 1:
            return NormalizedLLMResponse(tool_calls=[NormalizedToolCall(
                id="private_input", name="browser_wait_for_human",
                arguments={"kind": "input", "secret": True, "reason": "Test"},
            )])
        handles.extend(run.vault_handles)
        return NormalizedLLMResponse(content="Done", finish_reason="stop")

    monkeypatch.setattr(orchestrator.llm_gw, "_stream_anthropic", stream)
    task = asyncio.create_task(orchestrator._agent_loop(run, max_steps=2))
    try:
        async with asyncio.timeout(3):
            while not run.pending_hitl_secret and not task.done():
                await asyncio.sleep(0.005)
        assert run.pending_hitl_secret
        context = remote.build_card_context("waiting_for_human", run.run_id)
        card = build_notification_card(event="waiting_for_human", title="review", summary="test", card_ctx=context)
        raw = json.dumps(card, ensure_ascii=False)
        assert "返回 Jinghong 工作台" in raw and "human_input" not in raw and "jh_token" not in raw
        token = remote.mint_token(event="waiting_for_human", run_id=run.run_id, event_seq=run.event_seq)
        html = render_mobile_approval_html(token, remote.inspect_pending_state(token, orchestrator))
        assert 'type="password"' in html and 'id="note-in" class="inp" type="text"' not in html
        await remote.submit_action(token, {"action": action, "note": marker, "custom_text": marker}, orchestrator=orchestrator)
        with pytest.raises(ValueError):
            orchestrator.resume_from_human(run.run_id, note=marker)
        await asyncio.wait_for(task, timeout=3)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert run.status == "completed" and len(requests) == 2
    assert marker not in "".join(requests) and marker not in json.dumps([run.events, run.messages])
    assert not run.human_response and not run.human_note and not run.vault_handles and not run.watchdog_runtime_secrets
    if action == "submit":
        assert len(handles) == 1 and handles[0] in requests[1]
    else:
        assert not handles
    assert (await orchestrator._flush_persist(run))[0]
    with store._connect() as conn:
        row = conn.execute("SELECT messages_json, events_json FROM agent_runs WHERE id = ?", (run.run_id,)).fetchone()
        assert marker not in row[0] and marker not in row[1]


def test_sensitive_reply_handle_is_single_use(orchestrator: AgentOrchestrator) -> None:
    run = ActiveRunState("test_once", "review", "test")
    reply = orchestrator._protect_human_reply(run, {"resumed_by_human": True, "operator_note": "synthetic-value"})
    handle = reply["secret_handle"]
    grant = run.vault_handles[handle]
    assert grant.remaining_uses == 1 and grant.turn_id == run.turn_seq and grant.scope == "once"
    assert "synthetic-value" not in repr(run)
    args = {"text": handle}
    _, error, _ = orchestrator._resolve_vault_handles_for_tool(run, "browser_type", args)
    assert not error and handle not in run.vault_handles
    _, error, _ = orchestrator._resolve_vault_handles_for_tool(run, "browser_type", args)
    assert error and error["ok"] is False


def test_legacy_reply_is_hidden_on_reload_without_affecting_regular_input(orchestrator: AgentOrchestrator) -> None:
    store = orchestrator.store
    messages = []
    for call_id, sensitive in [("private", True), ("normal", False)]:
        messages.extend([
            {"role": "assistant", "tool_calls": [
                {"id": call_id, "name": "browser_wait_for_human", "arguments": {"kind": "input", "secret": sensitive}},
            ]},
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps({"operator_note": call_id + "-reply"})},
        ])
    store.save_agent_run("old", title="review", provider_id="test", status="completed", events=[], messages=messages)
    with store._connect() as conn:
        assert "private-reply" not in conn.execute("SELECT messages_json FROM agent_runs WHERE id='old'").fetchone()[0]
        conn.execute("UPDATE agent_runs SET messages_json = ? WHERE id = 'old'", (json.dumps(messages),))
    loaded = store.get_agent_run("old")["messages"]
    assert "private-reply" not in json.dumps(loaded) and "normal-reply" in json.dumps(loaded)


async def test_notification_uses_one_fresh_vault_snapshot(orchestrator: AgentOrchestrator) -> None:
    store = orchestrator.store
    remote = RemoteApprovalManager(orchestrator=orchestrator)
    sender = AsyncMock()
    orchestrator.notifier = NotificationDispatcher(
        lambda: {"enabled": True, "channel": "feishu", "feishu_mode": "app"},
        card_context_builder=remote.build_card_context, feishu_app_sender=sender,
    )
    marker = "synthetic-vault-value"
    run = ActiveRunState("snapshot", marker, "test", status="waiting_for_human")
    run.events.append({
        "kind": "waiting_for_human", "event_seq": 1, "hitl_kind": "choice", "reason": marker,
        "options": [{"value": str(index), "label": marker} for index in range(12)],
    })
    orchestrator.active_runs[run.run_id] = run
    with patch.object(store, "get_vault_secret_pairs", wraps=store.get_vault_secret_pairs) as reads:
        context = remote.build_card_context("waiting_for_human", run.run_id)
        assert reads.call_count == 1 and len(context["options"]) == 12
        store.create_vault_entry(site="example.test", kind="api_key", account="", label="test", secret=marker)
        reads.reset_mock()
        orchestrator._notify_safe("waiting_for_human", run=run, title=marker, summary=marker, run_id=run.run_id)
        await asyncio.gather(*orchestrator.notifier._pending_tasks)
        assert reads.call_count == 1
        assert marker not in json.dumps(sender.send_card.await_args.kwargs["card"])
        state = remote.inspect_pending_state(context["token"], orchestrator)
        assert reads.call_count == 2 and marker not in json.dumps(state)


async def test_feishu_dispatcher_coalesces_refresh_and_rotates_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = {
        "enabled": True, "channel": "feishu", "feishu_mode": "app", "feishu_app_id": "cli_test",
        "feishu_app_secret": "synthetic-first", "feishu_receive_id": "ou_test", "feishu_receive_id_type": "open_id",
    }
    auth_requests = 0
    sent = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal auth_requests
        if request.url.path.endswith("/internal"):
            auth_requests += 1
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"code": 0, "tenant_access_token": f"test-{auth_requests}", "expire": 7200})
        sent.append(request.headers["Authorization"])
        return httpx.Response(200, json={"code": 0})

    monkeypatch.setattr("host.feishu_app._build_safe_transport", lambda **_: httpx.MockTransport(respond))
    dispatcher = NotificationDispatcher(lambda: dict(cfg))
    await asyncio.gather(*(dispatcher.emit("waiting_for_human", title="test", summary="test") for _ in range(3)))
    await dispatcher.send_test()
    assert auth_requests == 1 and sent == ["Bearer test-1"] * 4
    cfg["feishu_app_secret"] = "synthetic-second"
    await dispatcher.send_test()
    assert auth_requests == 2 and sent[-1] == "Bearer test-2"
    await dispatcher.aclose()

"""End-to-end integration tests for v1.6 short-term platform upgrades:
1. Encrypted Webhook Notifications API + orchestrator event dispatch
2. Security Audit Log API + secret redaction
3. Vault TOTP 2FA API + agent `vault_totp_code` scoped authorization
4. Context window usage metrics, per-run budget guardrails, and mid-run steer queue
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from host.agent_orchestrator import ActiveRunState, AgentOrchestrator
from host.app import create_workbench_app
from host.llm_gateway import NormalizedLLMResponse, NormalizedToolCall
from host.notifications import NotificationDispatcher
from host.state_db import HostStateStore

TOTP_SEED_B32 = "JBSWY3DPEHPK3PXP"
TOTP_URI = f"otpauth://totp/Acme:qa@acme.example?secret={TOTP_SEED_B32}&issuer=Acme&digits=6&period=30"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("JINGHONG_VAULT_KEY", raising=False)
    monkeypatch.setenv("JINGHONG_AUTH_DISABLED", "1")
    app = create_workbench_app(data_dir=tmp_path)
    with TestClient(app) as client:
        yield client, app.state.store


def test_notifications_api_encryption_channel_isolation_and_test_endpoint(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store = env

    # Initial defaults: disabled, zero secrets.
    r0 = client.get("/api/system/notifications")
    assert r0.status_code == 200
    n0 = r0.json()["notifications"]
    assert n0["enabled"] is False
    assert n0["has_webhook_url"] is False

    # Rejects private / internal / http URLs (SSRF protection).
    for bad_url in (
        "http://hooks.example.com/abc",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://sandbox:9000/hook",
    ):
        bad = client.put(
            "/api/system/notifications",
            json={"enabled": True, "channel": "generic", "webhook_url": bad_url},
        )
        assert bad.status_code == 400, (bad_url, bad.text)

    # Save encrypted webhook URL + signing secret.
    secret_url = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-998877"
    signing = "feishu-sign-secret-xyz"
    saved = client.put(
        "/api/system/notifications",
        json={
            "enabled": True,
            "channel": "feishu",
            "webhook_url": secret_url,
            "signing_secret": signing,
            "events": {
                "waiting_for_human": True,
                "reference_requested": False,
                "proposal_created": True,
                "run_finished": True,
            },
        },
    )
    assert saved.status_code == 200
    ns = saved.json()["notifications"]
    assert ns["enabled"] is True
    assert ns["channel"] == "feishu"
    assert ns["has_webhook_url"] is True
    assert ns["has_signing_secret"] is True
    assert ns["events"]["reference_requested"] is False
    # Never leaks raw secret URL or signing secret over HTTP or in secrets.json plaintext!
    assert "secret-token-998877" not in saved.text
    assert signing not in saved.text
    raw_disk = store.secrets_path.read_text(encoding="utf-8")
    assert "secret-token-998877" not in raw_disk
    assert signing not in raw_disk

    # Switching channel clears old channel's saved URL/secret so they cannot leak across channels.
    switched = client.put(
        "/api/system/notifications",
        json={"enabled": False, "channel": "wecom"},
    )
    assert switched.status_code == 200
    sw = switched.json()["notifications"]
    assert sw["channel"] == "wecom"
    assert sw["has_webhook_url"] is False
    assert sw["has_signing_secret"] is False

    # Test endpoint returns 400 when no webhook is configured.
    t_missing = client.post("/api/system/notifications/test", json={"channel": "wecom"})
    assert t_missing.status_code == 400

    # Mock outgoing sender to verify test endpoint succeeds cleanly.
    async def _fake_send(channel: str, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "channel": channel, "status_code": 200, "latency_ms": 12}

    monkeypatch.setattr("host.notifications.send_notification", _fake_send)
    t_ok = client.post(
        "/api/system/notifications/test",
        json={"channel": "generic", "webhook_url": "https://hooks.example.com/notify/live"},
    )
    assert t_ok.status_code == 200, t_ok.text
    assert t_ok.json()["ok"] is True

    # Steer HTTP endpoint returns 404 for unknown run_id.
    steer_404 = client.post("/api/agent/runs/run_nonexistent/steer", json={"content": "hello"})
    assert steer_404.status_code == 404


def test_audit_logs_api_filtering_pagination_and_secret_redaction(env) -> None:
    client, store = env
    sensitive = "VaultSecretForAuditTest!9912"
    entry = store.create_vault_entry(
        site="acme.example",
        kind="api_key",
        label="Audit Redact Key",
        account="svc@acme.example",
        secret=sensitive,
    )
    store.log_audit("notification", "sent", {"event": "run_finished", "note": f"leaked {sensitive}"})
    store.log_audit("auth", "login", {"username": "admin", "ip": "127.0.0.1"})

    resp = client.get("/api/system/audit-logs?limit=20&offset=0")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] >= 3
    assert {"vault", "notification", "auth"} <= set(data["categories"])
    # Vault secrets must be scrubbed even if an older audit detail accidentally included one.
    assert sensitive not in resp.text
    assert f"{{{{vault:{entry['id']}}}}}" in resp.text

    filtered = client.get("/api/system/audit-logs?category=notification&q=run_finished")
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["logs"][0]["action"] == "sent"


def test_vault_totp_api_and_agent_scoped_authorization(env) -> None:
    client, store = env

    # Invalid TOTP seed rejected cleanly without echoing the invalid value.
    bad_seed = "NOT-VALID-BASE32-SECRET-!!!"
    bad = client.post(
        "/api/vault/entries",
        json={"site": "acme.example", "kind": "totp", "label": "Bad 2FA", "secret": bad_seed},
    )
    assert bad.status_code == 400
    assert bad_seed not in bad.text

    # Valid otpauth:// URI creates a totp vault entry.
    created = client.post(
        "/api/vault/entries",
        json={
            "site": "acme.example",
            "kind": "totp",
            "label": "Acme 2FA",
            "account": "qa@acme.example",
            "secret": TOTP_URI,
        },
    )
    assert created.status_code == 200
    entry = created.json()["entry"]
    assert entry["kind"] == "totp"
    assert TOTP_SEED_B32 not in created.text

    # Confirmation required.
    assert client.post(f"/api/vault/entries/{entry['id']}/totp", json={"confirm": False}).status_code == 400

    # Valid TOTP generation returns 6-digit code + remaining seconds, never the seed, and logs audit.
    code_resp = client.post(
        f"/api/vault/entries/{entry['id']}/totp",
        json={"confirm": True, "purpose": "copy"},
    )
    assert code_resp.status_code == 200
    cdata = code_resp.json()
    assert len(cdata["code"]) == 6 and cdata["code"].isdigit()
    assert 1 <= cdata["remaining_seconds"] <= 30
    assert TOTP_SEED_B32 not in code_resp.text
    audit = store.list_audit_logs(category="vault", action="totp_code")
    assert audit["total"] >= 1

    # Non-totp entry rejected by /totp endpoint.
    acct = client.post(
        "/api/vault/entries",
        json={"site": "acme.example", "kind": "account", "label": "Login", "account": "u", "secret": "Pass1234!"},
    ).json()["entry"]
    assert client.post(f"/api/vault/entries/{acct['id']}/totp", json={"confirm": True}).status_code == 400

    # Agent tool `vault_totp_code`: pauses for approval, scopes session grant to single entry, never leaks seed.
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_: None,
    )
    run = ActiveRunState(run_id="run_totp_01", title="2FA 登录测试", provider_id="p1")
    orch.active_runs[run.run_id] = run

    async def scenario() -> None:
        task = asyncio.create_task(orch._execute_tool(run, "vault_totp_code", {"entry_id": entry["id"]}))
        await asyncio.sleep(0.05)
        req_ev = [e for e in run.events if e["kind"] == "reference_requested"][-1]
        assert req_ev["tool"] == "vault_totp_code"
        assert req_ev["target_kind"] == "vault"
        orch.resolve_reference_approval(run.run_id, "approve", "session", request_id=req_ev["request_id"])
        res = await task
        assert res["ok"] is True
        assert len(res["code"]) == 6 and res["code"].isdigit()
        assert TOTP_SEED_B32 not in json.dumps(res, ensure_ascii=False)
        # Session grant must remain strictly scoped to this entry ID, never wildcard "*".
        assert ("vault_totp_code", entry["id"]) in run.reference_grants
        assert ("vault_totp_code", "*") not in run.reference_grants
        used = [e for e in run.events if e["kind"] == "reference_used"]
        assert any(e["id"] == entry["id"] and e.get("entry_kind") == "totp" for e in used)

    asyncio.run(scenario())


def test_context_metrics_budget_guardrail_mid_run_steer_and_notifications(tmp_path: Path) -> None:
    store = HostStateStore(tmp_path)
    prov = store.upsert_provider(
        name="BudgetModel",
        protocol="openai_chat",
        base_url="https://llm.example/v1",
        model="claude-sonnet-4",
        api_key="sk-test",
        context_window=200_000,
        input_price_per_1m=3.0,
        output_price_per_1m=15.0,
    )
    store.update_settings(
        {
            "default_max_steps_per_run": 5,
            "default_max_tokens_per_run": 50_000,
            "default_max_cost_usd_per_run": 0.0,
        }
    )

    emitted_notifs: list[tuple[str, dict[str, Any]]] = []

    class _FakeNotifier(NotificationDispatcher):
        def __init__(self) -> None:
            super().__init__(config_loader=lambda: {"enabled": False})

        def emit(self, event: str, **kwargs: Any) -> None:  # type: ignore[override]
            emitted_notifs.append((event, kwargs))
            return None

    # Scenario 1: Mid-run steering injects operator note before step 2 without stopping the run.
    seen_messages_per_step: list[list[dict[str, Any]]] = []
    step_num = 0
    step1_started = asyncio.Event()
    allow_step1_finish = asyncio.Event()

    class _SteerLLM:
        async def stream_complete(self, _prov: Any, *, messages: list[dict[str, Any]], **_k: Any) -> NormalizedLLMResponse:
            nonlocal step_num
            step_num += 1
            seen_messages_per_step.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            if step_num == 1:
                step1_started.set()
                await allow_step1_finish.wait()
                return NormalizedLLMResponse(
                    content="第一阶段完成。",
                    tool_calls=[],
                    usage={"prompt_tokens": 10_000, "completion_tokens": 500, "cached_tokens": 0},
                )
            return NormalizedLLMResponse(
                content="已按插话纠偏完成最终结论。",
                tool_calls=[],
                usage={"prompt_tokens": 12_000, "completion_tokens": 600, "cached_tokens": 2_000},
            )

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(content="预算与插话测试", tool_calls=[])

    broadcast_events: list[dict[str, Any]] = []
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_SteerLLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda _ev, data: broadcast_events.append(data),
        notifier=_FakeNotifier(),
    )

    async def run_steer_scenario() -> None:
        started = await orch.start_or_continue_run(prompt="开始分析目标站点", provider_id=prov["id"])
        run_id = started["run_id"]
        await asyncio.wait_for(step1_started.wait(), timeout=3.0)

        # Queue a mid-run steer while step 1 is still streaming its final reply!
        steer_res = orch.steer_run(run_id, content="先跳过浏览器，直接核对登录 API")
        assert steer_res["ok"] is True
        assert steer_res["queued"] == 1
        allow_step1_finish.set()

        run = orch.active_runs[run_id]
        assert run.task is not None
        await run.task
        await orch._flush_persist(run, timeout=5.0)

        # Because a steer was queued during step 1, the loop absorbed it and ran step 2!
        assert len(seen_messages_per_step) == 2
        assert any(
            m.get("role") == "user" and "先跳过浏览器，直接核对登录 API" in str(m.get("content", ""))
            for m in seen_messages_per_step[1]
        )
        assert any(e["kind"] == "user_steer" for e in run.events)
        assert any(e["kind"] == "steer_applied" for e in run.events)

        # Context metrics & estimated cost were tracked and broadcast in usage events.
        usage_evs = [e for e in broadcast_events if e.get("kind") == "usage"]
        assert usage_evs[-1]["last_turn_prompt_tokens"] == 12_000
        assert usage_evs[-1]["context_window"] == 200_000
        assert usage_evs[-1]["context_window_estimated"] is False
        assert usage_evs[-1]["estimated_cost_usd"] > 0

        # Steer on a completed run must raise ValueError (mapped to 409 in API).
        with pytest.raises(ValueError, match="未在执行中"):
            orch.steer_run(run_id, content="太晚了")

        # Run-finished notification emitted!
        assert any(ev == "run_finished" and meta.get("status") == "completed" for ev, meta in emitted_notifs)

    asyncio.run(run_steer_scenario())

    # Scenario 2: Per-run token budget guardrail pauses the run cleanly before step 2.
    emitted_notifs.clear()

    class _HeavyLLM:
        async def stream_complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(
                content="",
                tool_calls=[NormalizedToolCall(id="tc_pw", name="password_generate", arguments={"length": 16})],
                usage={"prompt_tokens": 45_000, "completion_tokens": 10_000, "cached_tokens": 0},
            )

        async def complete(self, *_a: Any, **_k: Any) -> NormalizedLLMResponse:
            return NormalizedLLMResponse(content="预算熔断测试", tool_calls=[])

    orch_budget = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=_HeavyLLM(),  # type: ignore[arg-type]
        event_broadcaster=lambda *_: None,
        notifier=_FakeNotifier(),
    )

    async def run_budget_scenario() -> None:
        started = await orch_budget.start_or_continue_run(
            prompt="测试预算熔断",
            provider_id=prov["id"],
            max_tokens=50_000,
        )
        run = orch_budget.active_runs[started["run_id"]]
        assert run.task is not None
        await run.task
        await orch_budget._flush_persist(run, timeout=5.0)
        assert run.status == "stopped"
        budget_evs = [e for e in run.events if e["kind"] == "budget_exceeded"]
        assert len(budget_evs) == 1
        assert budget_evs[0]["reason"] == "max_tokens"
        assert any(ev == "run_finished" and meta.get("status") == "stopped" for ev, meta in emitted_notifs)

    asyncio.run(run_budget_scenario())


def test_review_regressions_security_budget_totp_audit_and_steer(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from host.llm_gateway import UnifiedLLMGateway
    from host.usage import normalize_usage

    client, store = env

    # 1. P1-1 & P2-6: Changing or clearing webhook_url clears old signing_secret; channel switch clears telegram_chat_id.
    store.update_notification_settings(
        {
            "enabled": True,
            "channel": "generic",
            "webhook_url": "https://a.example.com/hook",
            "signing_secret": "sig-bound-to-a",
        }
    )
    store.update_notification_settings({"webhook_url": "https://b.example.com/hook"})
    cfg_b = store.get_notification_settings(include_secrets=True)
    assert cfg_b["webhook_url"] == "https://b.example.com/hook"
    assert cfg_b["signing_secret"] == ""

    store.update_notification_settings(
        {
            "enabled": False,
            "channel": "telegram",
            "bot_token": "123456:AAH_token_example_value",
            "telegram_chat_id": "-10012345",
        }
    )
    store.update_notification_settings({"enabled": False, "channel": "feishu"})
    assert store.get_notification_settings()["telegram_chat_id"] == ""

    # 2. P1-3 & P1-5: vault_reference rejects kind="totp" even when pre-selected, and denied vault_totp_code does not mutate last_used_at.
    totp_entry = store.create_vault_entry(
        site="acme.example",
        kind="totp",
        label="Acme 2FA",
        account="qa@acme.example",
        secret=TOTP_URI,
    )
    orch = AgentOrchestrator(
        store=store,
        docker_mgr=AsyncMock(),
        mail_gw=AsyncMock(),
        llm_gw=AsyncMock(),
        event_broadcaster=lambda *_: None,
    )
    run = ActiveRunState(run_id="run_reg_totp", title="totp reg", provider_id="p1")
    orch.active_runs[run.run_id] = run
    orch._accept_reference_picks(run, [{"id": totp_entry["id"], "kind": "vault"}])

    ref_res = asyncio.run(orch._execute_tool(run, "vault_reference", {"entry_id": totp_entry["id"]}))
    assert ref_res.get("ok") is False
    assert ref_res.get("error_kind") == "totp_requires_totp_tool"
    assert run.vault_handles == {}

    # Denied vault_totp_code must NOT bump last_used_at.
    run2 = ActiveRunState(run_id="run_reg_deny", title="deny", provider_id="p1")
    orch.active_runs[run2.run_id] = run2
    before_used = store.get_vault_entry(totp_entry["id"], reveal=False)["last_used_at"]

    async def _deny_totp() -> dict[str, Any]:
        task = asyncio.create_task(orch._execute_tool(run2, "vault_totp_code", {"entry_id": totp_entry["id"]}))
        await asyncio.sleep(0.05)
        req_id = [e for e in run2.events if e["kind"] == "reference_requested"][-1]["request_id"]
        orch.resolve_reference_approval(run2.run_id, "deny", "once", request_id=req_id)
        return await task

    denied = asyncio.run(_deny_totp())
    assert denied["ok"] is False
    assert store.get_vault_entry(totp_entry["id"], reveal=False)["last_used_at"] == before_used

    # Expired totp entry is rejected by HTTP /totp without bumping last_used_at.
    store.update_vault_entry(totp_entry["id"], {"status": "expired"})
    exp_resp = client.post(f"/api/vault/entries/{totp_entry['id']}/totp", json={"confirm": True})
    assert exp_resp.status_code == 400
    assert store.get_vault_entry(totp_entry["id"], reveal=False)["last_used_at"] == before_used

    # 3. P1-4, P1-6, P2-1, P2-4: TOTP inner Base32 seed redaction, no audit search oracle, safe large offset, compact TOTP proposal mask.
    prop = store.create_proposal(
        kind="credential",
        title="Acme 2FA",
        site="acme.example",
        summary="totp seed",
        payload={"site": "acme.example", "kind": "totp", "label": "Acme 2FA"},
        secret=TOTP_SEED_B32,
    )
    assert len(prop["secret_masked"]) < 10
    assert TOTP_SEED_B32[-4:] not in prop["secret_masked"]

    notif_secret = "SuperNotificationSecret9988"
    store.update_notification_settings(
        {
            "enabled": False,
            "channel": "generic",
            "webhook_url": "https://hooks.example.com/hook/token_xyz_12345",
            "signing_secret": notif_secret,
        }
    )
    store.log_audit("test_audit", "leak_check", {"raw_seed": TOTP_SEED_B32, "sig": notif_secret})
    al_all = store.list_audit_logs(category="test_audit")
    assert TOTP_SEED_B32 not in json.dumps(al_all["logs"])
    assert notif_secret not in json.dumps(al_all["logs"])
    # Searching raw secret via q= must return 0 (no raw-secret oracle).
    assert store.list_audit_logs(category="test_audit", query=TOTP_SEED_B32)["total"] == 0
    assert store.list_audit_logs(category="test_audit", query=notif_secret)["total"] == 0
    # Huge offset must not raise OverflowError.
    assert store.list_audit_logs(offset=2**63)["logs"] == []

    # 4. P1-7 & P2-2: Incremental per-step cost accounting across model switch + Anthropic cache normalization + non-finite float rejection.
    p_free = store.upsert_provider(
        name="FreeM", protocol="openai_chat", base_url="https://x.test/v1", model="deepseek-chat", api_key="k1"
    )
    p_paid = store.upsert_provider(
        name="PaidM",
        protocol="openai_chat",
        base_url="https://x.test/v1",
        model="claude-sonnet-4",
        api_key="k2",
        input_price_per_1m=3.0,
        output_price_per_1m=15.0,
    )
    run_cost = ActiveRunState(run_id="run_reg_cost", title="cost", provider_id=p_free["id"])
    orch._accumulate_usage(run_cost, {"prompt_tokens": 500_000, "completion_tokens": 10_000}, step=1, provider=p_free)
    assert run_cost.usage_totals["estimated_cost_usd"] is None
    orch._accumulate_usage(run_cost, {"prompt_tokens": 1_000, "completion_tokens": 100}, step=2, provider=p_paid)
    assert run_cost.usage_totals["estimated_cost_usd"] == pytest.approx(0.0045, abs=1e-6)
    assert run_cost.turn_cost_usd == pytest.approx(0.0045, abs=1e-6)

    anth_usage = normalize_usage(
        {"input_tokens": 50, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 2_000, "output_tokens": 300}
    )
    assert anth_usage == {"prompt_tokens": 102_050, "completion_tokens": 300, "cached_tokens": 100_000}

    # 5. P1-8 & P1-9 & P2-3: Anthropic & Gemini merge consecutive user turns; steer bounds & finishing lockout.
    gw = UnifiedLLMGateway()
    msgs = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_1", "name": "vault_search", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "tc_1", "name": "vault_search", "content": '{"ok": true}'},
        {"role": "user", "content": "[操作员运行中插话纠偏] 换个站点", "steered": True},
    ]
    _, _, body_a = gw._build_anthropic_request(
        {"protocol": "anthropic_messages", "base_url": "https://api.anthropic.com", "model": "claude-sonnet-4", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    assert [m["role"] for m in body_a["messages"]] == ["user", "assistant", "user"]
    _, _, body_g = gw._build_gemini_request(
        {"protocol": "gemini_native", "base_url": "https://generativelanguage.googleapis.com", "model": "gemini-2.5-pro", "api_key": "k"},
        "sys",
        msgs,
        [],
        stream=False,
    )
    assert [c["role"] for c in body_g["contents"]] == ["user", "model", "user"]

    # Finishing lockout & length / queue caps on steer_run.
    async def _test_steer_guards() -> None:
        run_s = ActiveRunState(run_id="run_reg_steer", title="s", provider_id="p1")
        blocker = asyncio.Event()
        run_s.task = asyncio.create_task(blocker.wait())
        orch.active_runs[run_s.run_id] = run_s
        try:
            with pytest.raises(ValueError, match="过长"):
                orch.steer_run(run_s.run_id, content="x" * 4001)
            for idx in range(8):
                orch.steer_run(run_s.run_id, content=f"note {idx}")
            with pytest.raises(ValueError, match="队列已满"):
                orch.steer_run(run_s.run_id, content="overflow")
            # Multiple queued steers drain into ONE user message.
            drained = orch._drain_steer_queue(run_s)
            assert drained == 8
            assert len(run_s.messages) == 1
            assert "note 0" in run_s.messages[0]["content"] and "note 7" in run_s.messages[0]["content"]
            # Finishing flag blocks late steers cleanly.
            run_s.finishing = True
            with pytest.raises(ValueError, match="正在结束"):
                orch.steer_run(run_s.run_id, content="too late")
        finally:
            blocker.set()
            await run_s.task

    asyncio.run(_test_steer_guards())
